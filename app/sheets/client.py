"""Authenticated Google Sheets two-way sync via Service Account."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import Settings
from app.db import LeaseLostError
from app.utils.normalize import build_canonical_key, compute_content_hash, normalize_url, truncate

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
]

OUTPUT_COLUMNS = [
    "Status",
    "Fit Call",
    "Fit Track",
    "Confidence",
    "Reasoning",
    "Evidence",
    "Follow-up Question",
    "Signals OK",
    "Grounding",
    "Last Checked (UTC)",
    "Run ID",
    "Error",
]

_COMPANY_ALIASES = {"company name", "company", "name", "organization", "startup"}
_WEBSITE_ALIASES = {"website", "website url", "url", "domain", "site", "homepage"}
_NOTES_ALIASES = {"notes", "context", "description", "hint"}
_FORCE_ALIASES = {"force refresh", "refresh", "rerun", "re-run"}


@dataclass
class SheetInputRow:
    """Parsed company input row read from Google Sheets."""

    row_number: int  # 1-indexed Sheet row number (row 1 is header)
    name: str
    website_url: str | None
    notes: str | None
    force_refresh: bool
    canonical_key: str
    content_hash: str
    existing_status: str = ""
    existing_fit_call: str = ""
    force_col_idx: int | None = None
    existing_run_id: str = ""
    validation_error: str = ""
    existing_error: str = ""
    existing_output: tuple[str, ...] = ()


@dataclass
class SheetWriteBack:
    """Structured output row update targeted at a specific Sheet row."""

    row_number: int
    status: str
    fit_call: str = ""
    fit_track: str = ""
    confidence: str | int = ""
    reasoning: str = ""
    evidence: str = ""
    follow_up_question: str = ""
    signals_ok: str = ""
    grounding: str = ""
    last_checked: str = ""
    run_id: str = ""
    error: str = ""
    clear_force_refresh: bool = False
    # Optimistic concurrency check against the input read before enrichment.
    expected_input: SheetInputRow | None = None

    def output_values(self) -> tuple[str, ...]:
        """One field order for writes and comparisons with previously synced cells."""
        return tuple(str(value if value is not None else "").strip() for value in (
            self.status, self.fit_call, self.fit_track, self.confidence, self.reasoning,
            self.evidence, self.follow_up_question, self.signals_ok, self.grounding,
            self.last_checked, self.run_id, self.error,
        ))


def col_index_to_letter(index_zero_based: int) -> str:
    """Convert 0-based column index to A1 column letter (0 -> A, 25 -> Z, 26 -> AA)."""
    idx = index_zero_based + 1
    chars: list[str] = []
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _norm_header(val: str) -> str:
    return " ".join(str(val or "").strip().lower().replace("_", " ").split())


def _parse_bool(val: str) -> bool:
    return str(val or "").strip().lower() in {"true", "yes", "1", "y", "refresh", "rerun"}


def format_evidence_for_sheet(evidence: list[dict[str, Any]]) -> str:
    """Render grounded evidence items into a compact, readable Sheet cell."""
    if not evidence:
        return ""
    lines: list[str] = []
    for item in evidence[:5]:
        ref = item.get("signal_ref", "SIG")
        claim = truncate(item.get("claim") or item.get("quote_or_fact") or "", 110)
        quote = truncate(item.get("quote_or_fact") or "", 130)
        if quote and quote != claim:
            claim = f'{claim} "{quote}"'
        url = item.get("source_url") or ""
        if url:
            lines.append(f"[{ref}] {claim} ({url})")
        else:
            lines.append(f"[{ref}] {claim}")
    return truncate("\n".join(lines), 1800)


# Each worker has its own guard, including when the same client is reused.
_write_guard: ContextVar[Callable[[], None] | None] = ContextVar("sheet_write_guard", default=None)


@contextmanager
def guard_sheet_writes(check: Callable[[], None]) -> Iterator[None]:
    token = _write_guard.set(check)
    try:
        yield
    finally:
        _write_guard.reset(token)


def _checked_write(fn: Callable[[], Any]) -> Any:
    guard = _write_guard.get()
    if guard is not None:
        guard()
    return fn()


def _with_sheets_retry(fn, retries: int = 3, *, writing: bool = False):  # type: ignore[no-untyped-def]
    delay = 1.0
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return _checked_write(fn) if writing else fn()
        except LeaseLostError:
            raise
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            status = getattr(getattr(exc, "response", None), "status_code", None)
            retryable = (
                status in {429, 500, 502, 503, 504}
                or isinstance(exc, (TimeoutError, ConnectionError))
                or any(code in msg for code in ("429", "500", "502", "503", "504", "quota", "rate limit", "temporar"))
            )
            if not retryable or attempt == retries - 1:
                raise
            logger.warning("Transient Sheets failure. Retrying in %ss (attempt %d/%d).", delay, attempt + 2, retries)
            time.sleep(delay)
            delay *= 2
    raise last_exc  # type: ignore[misc]


def map_headers(headers: list[str]) -> dict[str, int]:
    """Return lowercase normalized header -> 0-based column index."""
    mapping: dict[str, int] = {}
    for idx, h in enumerate(headers):
        key = _norm_header(h)
        if key and key not in mapping:
            mapping[key] = idx
    return mapping


def _find_col(header_map: dict[str, int], aliases: set[str]) -> int | None:
    return next((index for key, index in header_map.items() if key in aliases), None)


def parse_sheet_values(values: list[list[str]]) -> tuple[list[SheetInputRow], dict[str, int], list[str]]:
    """Parse raw 2D grid from Google Sheets into SheetInputRow records."""
    if not values:
        return [], {}, []

    headers = list(values[0])
    header_map = map_headers(headers)

    name_col = _find_col(header_map, _COMPANY_ALIASES)
    if name_col is None:
        raise ValueError(
            "Google Sheet is missing a company name column. Add a header named 'Company Name' (or 'Company' / 'Name')."
        )
    site_col = _find_col(header_map, _WEBSITE_ALIASES)
    notes_col = _find_col(header_map, _NOTES_ALIASES)
    force_col = _find_col(header_map, _FORCE_ALIASES)
    status_col = header_map.get("status")
    fit_col = header_map.get("fit call")

    rows: list[SheetInputRow] = []
    for row_idx in range(1, len(values)):
        raw_row = values[row_idx]

        def _cell(col: int | None, _r: list[str] = raw_row) -> str:
            if col is None or col >= len(_r):
                return ""
            return str(_r[col] or "").strip()

        name = _cell(name_col)
        website_raw = _cell(site_col)
        if not name and not website_raw:
            continue
        if not name:
            name = website_raw

        website_url = normalize_url(website_raw)
        notes = _cell(notes_col) or None
        force_refresh = _parse_bool(_cell(force_col))
        canonical_key = build_canonical_key(name, website_url)
        content_hash = compute_content_hash(name, website_url, notes)

        validation_error = ""
        if "\x00" in name or "\x00" in (notes or ""):
            validation_error = "Remove invalid control characters from the company name or notes."
        elif website_raw and not website_url:
            validation_error = "Invalid website. Enter a valid domain or an HTTP(S) URL."
        elif len(name) > 255 or len(canonical_key) > 255 or len(website_url or "") > 1024:
            validation_error = "Company name or website is too long."
        rows.append(
            SheetInputRow(
                row_number=row_idx + 1,
                name=name,
                website_url=website_url,
                notes=notes,
                force_refresh=force_refresh,
                canonical_key=canonical_key,
                content_hash=content_hash,
                existing_status=_cell(status_col),
                existing_fit_call=_cell(fit_col),
                force_col_idx=force_col,
                existing_run_id=_cell(header_map.get("run id")),
                validation_error=validation_error,
                existing_error=_cell(header_map.get("error")),
                existing_output=tuple(_cell(header_map.get(_norm_header(h))) for h in OUTPUT_COLUMNS),
            )
        )

    return rows, header_map, headers


def build_batch_updates(
    updates: list[SheetWriteBack],
    header_map: dict[str, int],
    force_col_idx: int | None = None,
) -> list[dict[str, Any]]:
    """Build Sheets API batch_update payload updating only managed output columns."""
    data: list[dict[str, Any]] = []
    for item in updates:
        row_num = item.row_number
        for name, val in zip(OUTPUT_COLUMNS, item.output_values(), strict=True):
            col_idx = header_map.get(_norm_header(name))
            if col_idx is None:
                continue
            letter = col_index_to_letter(col_idx)
            data.append({"range": f"{letter}{row_num}", "values": [[val]]})

        if item.clear_force_refresh and force_col_idx is not None:
            letter = col_index_to_letter(force_col_idx)
            data.append({"range": f"{letter}{row_num}", "values": [[""]]})

    return data


class SheetWriteError(RuntimeError):
    """A batch did not finish. Only these rows are confirmed written."""

    def __init__(self, reason: str, written_rows: set[int]) -> None:
        super().__init__(reason)
        self.written_rows = written_rows


def sheet_error_detail(exc: Exception) -> str:
    """Keep provider responses, credential paths and sheet contents out of public errors."""
    if isinstance(exc, SheetWriteError):
        return str(exc)
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, PermissionError) or status == 403:
        return "Access denied. Check the Sheets API and Editor access."
    if type(exc).__name__ == "WorksheetNotFound":
        return "The configured worksheet tab was not found."
    if isinstance(exc, ValueError) and str(exc).startswith("Google Sheet is missing"):
        return "Missing company name column. Add a Company Name header."
    if status == 429:
        return "Google Sheets rate limit reached. Retry on the next poll."
    return "Check worksheet configuration and connectivity. Retry on the next poll."


class GoogleSheetsClient:
    """Thin authenticated wrapper around gspread for idempotent two-way Sheet sync."""

    def __init__(self, settings: Settings, worksheet: Any | None = None) -> None:
        self.settings = settings
        self._worksheet = worksheet
        self._header_map: dict[str, int] = {}
        self._force_col_idx: int | None = None

    @property
    def is_configured(self) -> bool:
        return self._worksheet is not None or self.settings.sheets_configured

    def _get_worksheet(self) -> Any:
        if self._worksheet is not None:
            return self._worksheet

        import gspread
        from google.oauth2.service_account import Credentials

        info = self.settings.load_service_account_info()
        if not info or not self.settings.google_sheet_id.strip():
            raise RuntimeError("Google Sheets credentials or GOOGLE_SHEET_ID not configured.")

        creds = Credentials.from_service_account_info(info, scopes=SCOPES)
        gc = gspread.authorize(creds)
        gc.set_timeout((5, 20))
        spreadsheet = _with_sheets_retry(lambda: gc.open_by_key(self.settings.google_sheet_id.strip()))
        ws_name = self.settings.google_sheet_worksheet.strip()
        # Never silently write to a different tab when the configured one is missing.
        ws = _with_sheets_retry(lambda: spreadsheet.worksheet(ws_name) if ws_name else spreadsheet.sheet1)
        self._worksheet = ws
        return ws

    def _ensure_output_headers(self, ws: Any, existing_headers: list[str]) -> dict[str, int]:
        headers = list(existing_headers)
        if not headers:
            headers = ["Company Name", "Website", "Notes", "Force Refresh"]
            if getattr(ws, "col_count", len(headers)) < len(headers):
                _with_sheets_retry(lambda: ws.resize(cols=len(headers)), writing=True)
            _with_sheets_retry(lambda: ws.update(range_name="A1", values=[headers]), writing=True)

        header_map = map_headers(headers)
        missing = [col for col in OUTPUT_COLUMNS if _norm_header(col) not in header_map]
        if missing:
            start_col = len(headers)
            end_col = start_col + len(missing) - 1
            if getattr(ws, "col_count", end_col + 1) < end_col + 1:
                _with_sheets_retry(lambda: ws.resize(cols=end_col + 1), writing=True)
            rng = f"{col_index_to_letter(start_col)}1:{col_index_to_letter(end_col)}1"
            _with_sheets_retry(lambda: ws.update(range_name=rng, values=[missing]), writing=True)
            headers.extend(missing)
            header_map = map_headers(headers)
            logger.info("Added missing output header column(s) to Google Sheet: %s", ", ".join(missing))

        return header_map

    def read_company_rows(self) -> list[SheetInputRow]:
        """Read all rows from the configured Google Sheet and ensure output columns exist."""
        ws = self._get_worksheet()
        values = _with_sheets_retry(lambda: ws.get_all_values())
        # gspread 6.2 can represent a completely empty tab as one empty row.
        # A missing header above real data must still fail validation.
        if not values or values == [[]]:
            self._header_map = self._ensure_output_headers(ws, [])
            self._force_col_idx = _find_col(self._header_map, _FORCE_ALIASES)
            return []

        rows, header_map, raw_headers = parse_sheet_values(values)
        # A column with no header can still contain user data.
        width = max(map(len, values))
        self._header_map = self._ensure_output_headers(ws, raw_headers + [""] * (width - len(raw_headers)))
        self._force_col_idx = _find_col(self._header_map, _FORCE_ALIASES)
        return rows

    def ensure_company_row(self, name: str, website_url: str) -> SheetInputRow:
        """Reuse the authoritative Sheet input or append one literal row under the run lease."""
        key = build_canonical_key(name, website_url)

        def find_row() -> SheetInputRow | None:
            return next((r for r in self.read_company_rows() if r.canonical_key == key), None)

        existing = find_row()
        if existing:
            return existing
        company = _find_col(self._header_map, _COMPANY_ALIASES)
        site = _find_col(self._header_map, _WEBSITE_ALIASES)
        if company is None or site is None:
            raise ValueError("Company Name and Website columns are required for dashboard submissions.")
        cells = [""] * (max(company, site) + 1)
        cells[company], cells[site] = name, website_url
        ws = self._get_worksheet()
        try:
            _checked_write(lambda: ws.append_row(
                cells, value_input_option="RAW", insert_data_option="INSERT_ROWS", table_range="A1"
            ))
        except LeaseLostError:
            raise
        except Exception:
            # A timeout can follow a successful append. Never replay this non-idempotent write.
            if committed := find_row():
                return committed
            raise
        row = find_row()
        if not row:
            raise RuntimeError("Could not confirm the submitted company in the worksheet.")
        return row

    def write_updates(self, updates: list[SheetWriteBack]) -> int:
        """Batch-write updates to the Google Sheet; returns number of rows updated."""
        if not updates:
            return 0
        ws = self._get_worksheet()
        written: set[int] = set()

        def write_chunk(chunk: list[SheetWriteBack]) -> None:
            # Recheck row identities and column positions on EVERY attempt.
            # gspread also qualifies ranges in place, so never reuse its payload.
            current = {r.row_number: r for r in self.read_company_rows()}
            safe = []
            for item in chunk:
                expected = item.expected_input
                row = current.get(item.row_number)
                if row is None or (expected is not None and (
                    row.canonical_key != expected.canonical_key
                    or row.content_hash != expected.content_hash
                    or row.validation_error != expected.validation_error
                    or row.force_refresh != expected.force_refresh
                )):
                    continue
                safe.append(item)
            if not safe:
                return
            payload = build_batch_updates(safe, self._header_map, self._force_col_idx)
            response = _checked_write(lambda: ws.batch_update(payload, value_input_option="RAW"))
            if isinstance(response, dict) and response.get("totalUpdatedRows", len(safe)) != len(safe):
                raise SheetWriteError("Incomplete Sheet write. Retry on the next poll.", written)
            written.update(item.row_number for item in safe)

        # Keep all 12 managed cells and the optional force flag together.
        # Even a large repair must never clear a flag in a separate request.
        chunk_size = 200 // (len(OUTPUT_COLUMNS) + 1)
        for i in range(0, len(updates), chunk_size):
            chunk = updates[i : i + chunk_size]
            try:
                _with_sheets_retry(lambda batch=chunk: write_chunk(batch))
            except LeaseLostError:
                raise
            except Exception as exc:
                raise SheetWriteError(sheet_error_detail(exc), written) from exc
        if len(written) != len(updates):
            raise SheetWriteError("Sheet inputs changed. Deferred affected rows until next poll.", written)
        return len(written)

    def check_connection(self) -> tuple[bool, str]:
        """Verify Sheet credentials and access without mutating rows."""
        if not self.is_configured:
            return False, "not_configured"
        try:
            ws = self._get_worksheet()
            _ = _with_sheets_retry(lambda: ws.row_values(1))
            return True, "ok"
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(exc, PermissionError) or status == 403:
                return False, "Access denied. Check the Sheets API and share this Sheet with the service account as Editor."
            if type(exc).__name__ == "WorksheetNotFound":
                return False, "The configured worksheet tab was not found."
            if status == 429:
                return False, "Google Sheets rate limit reached. Retry shortly."
            # Do not publish raw provider exception messages or credential paths.
            return False, "Could not read Google Sheets. Check the Sheet ID, credentials and connection."

def pipeline_source(settings: Settings) -> GoogleSheetsClient:
    """Explicit local demo uses the same parser and managed cells as live Google Sheets."""
    if settings.demo_csv_enabled:
        from app.sheets.csv_demo import DemoWorksheet

        return GoogleSheetsClient(settings, worksheet=DemoWorksheet(Path("data/demo_companies.csv")))
    return GoogleSheetsClient(settings)
