"""Tests for Google Sheets header mapping, idempotent batch write-back, and formatting."""

from __future__ import annotations

from typing import Any

import pytest

from app.config import Settings
from app.sheets.client import (
    OUTPUT_COLUMNS,
    GoogleSheetsClient,
    SheetWriteBack,
    build_batch_updates,
    col_index_to_letter,
    format_evidence_for_sheet,
    parse_sheet_values,
)


class FakeWorksheet:
    """In-memory Google Sheet worksheet implementing the gspread calls we use."""

    def __init__(self, grid: list[list[str]]) -> None:
        self.grid = [list(row) for row in grid]
        self.batch_calls: list[list[dict[str, Any]]] = []

    def get_all_values(self) -> list[list[str]]:
        return [list(row) for row in self.grid]

    def row_values(self, row: int) -> list[str]:
        return list(self.grid[row - 1]) if row - 1 < len(self.grid) else []

    def update(self, range_name: str, values: list[list[str]]) -> None:
        # Simple handler for header expansion like "E1:P1" or "A1"
        start_cell = range_name.split(":")[0]
        col_letters = "".join(ch for ch in start_cell if ch.isalpha())
        col_idx = 0
        for ch in col_letters:
            col_idx = col_idx * 26 + (ord(ch.upper()) - 64)
        col_idx -= 1
        row_idx = int("".join(ch for ch in start_cell if ch.isdigit())) - 1
        while len(self.grid) <= row_idx:
            self.grid.append([])
        target_row = self.grid[row_idx]
        for offset, val in enumerate(values[0]):
            pos = col_idx + offset
            while len(target_row) <= pos:
                target_row.append("")
            target_row[pos] = val

    def batch_update(self, data: list[dict[str, Any]], value_input_option: str = "RAW") -> None:
        self.batch_calls.append(data)
        for item in data:
            cell = item["range"]
            val = item["values"][0][0]
            col_letters = "".join(ch for ch in cell if ch.isalpha())
            col_idx = 0
            for ch in col_letters:
                col_idx = col_idx * 26 + (ord(ch.upper()) - 64)
            col_idx -= 1
            row_idx = int("".join(ch for ch in cell if ch.isdigit())) - 1
            while len(self.grid) <= row_idx:
                self.grid.append([])
            while len(self.grid[row_idx]) <= col_idx:
                self.grid[row_idx].append("")
            self.grid[row_idx][col_idx] = val


def test_sheet_access_error_no_credentials_or_raw_provider_text(test_settings, monkeypatch):
    ws = FakeWorksheet([["Company"]])

    def denied(row):
        raise PermissionError("sensitive details")

    monkeypatch.setattr(ws, "row_values", denied)
    ok, detail = GoogleSheetsClient(test_settings, worksheet=ws).check_connection()
    assert not ok and "Editor" in detail and "sensitive" not in detail
    assert ws.batch_calls == []


@pytest.mark.parametrize("grid", [[], [[]]])
def test_blank_sheet_gets_headers_once(test_settings, grid):
    ws = FakeWorksheet(grid)
    client = GoogleSheetsClient(test_settings, worksheet=ws)
    assert client.read_company_rows() == []
    assert client.read_company_rows() == []
    assert ws.grid == [["Company Name", "Website", "Notes", "Force Refresh", *OUTPUT_COLUMNS]]


def test_empty_header_before_real_data_is_not_overwritten(test_settings):
    ws = FakeWorksheet([[], ["Existing", "example.com"]])
    with pytest.raises(ValueError, match="company name column"):
        GoogleSheetsClient(test_settings, worksheet=ws).read_company_rows()
    assert ws.grid == [[], ["Existing", "example.com"]]


def test_col_index_to_letter_handles_past_z() -> None:
    assert col_index_to_letter(0) == "A"
    assert col_index_to_letter(25) == "Z"
    assert col_index_to_letter(26) == "AA"
    assert col_index_to_letter(27) == "AB"


def test_parse_and_write_updates_only_output_columns(test_settings: Settings) -> None:
    ws = FakeWorksheet(
        [
            ["Company", "URL", "Notes", "Force Refresh"],
            ["Hugging Face", "https://huggingface.co", "AI hub", "TRUE"],
            ["", "", "", ""],  # blank row should be skipped
        ]
    )
    client = GoogleSheetsClient(test_settings, worksheet=ws)
    rows = client.read_company_rows()

    assert len(rows) == 1
    assert rows[0].row_number == 2
    assert rows[0].name == "Hugging Face"
    assert rows[0].force_refresh is True
    assert all(col in ws.grid[0] for col in OUTPUT_COLUMNS)

    updated = client.write_updates(
        [
            SheetWriteBack(
                row_number=2,
                status="DONE",
                fit_call="STRONG_FIT",
                fit_track="BOTH",
                confidence=90,
                reasoning="Clear open model & dataset hub.",
                evidence="[SIG-4] 10k models",
                follow_up_question="Any enterprise eval partnerships?",
                signals_ok="5/5",
                grounding="VERIFIED",
                last_checked="2026-12-29 14:00:00 UTC",
                run_id="abcd1234",
                clear_force_refresh=True,
            )
        ]
    )
    assert updated == 1
    # Input columns preserved untouched; Force Refresh cleared!
    assert ws.grid[1][0] == "Hugging Face"
    assert ws.grid[1][1] == "https://huggingface.co"
    assert ws.grid[1][2] == "AI hub"
    assert ws.grid[1][3] == ""
    assert ws.grid[1][4] == "DONE"
    assert ws.grid[1][5] == "STRONG_FIT"


def test_excel_and_csv_upload_endpoint(client, monkeypatch) -> None:
    import io

    from openpyxl import Workbook

    from app.api import routes
    from app.enrichers.base import CompanyContext, SignalResult
    from app.schemas import VerifiedVerdict
    from app.sheets.excel_upload import parse_uploaded_spreadsheet

    # Reject unsupported file type
    bad = client.post(
        "/api/companies/upload",
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad.status_code == 422

    # Build a real in-memory .xlsx workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Company Name", "Website", "Notes"])
    ws.append(["Plausible", "https://plausible.io", "Analytics"])
    ws.append(["Plausible Dup", "https://www.plausible.io/", "Duplicate"])
    ws.append(["Bad Row", "not a url", ""])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx_bytes = buf.getvalue()

    grid = parse_uploaded_spreadsheet("companies.xlsx", xlsx_bytes)
    assert len(grid) == 4
    assert grid[1][0] == "Plausible"

    async def fake_run(settings, company_ids, **kwargs):
        return {
            "run_id": kwargs.get("run_id"),
            "status": "completed",
            "companies_seen": len(company_ids),
            "companies_processed": len(company_ids),
            "companies_skipped": 0,
            "companies_succeeded": len(company_ids),
            "companies_failed": 0,
            "duplicates_detected": kwargs.get("duplicates_detected", 0),
        }

    # Ensure no external network or LLM calls happen
    _ = (CompanyContext, SignalResult, VerifiedVerdict)
    monkeypatch.setattr(routes, "run_uploaded_companies", fake_run)

    resp = client.post(
        "/api/companies/upload",
        files={
            "file": (
                "companies.xlsx",
                xlsx_bytes,
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["added"] == 1
    assert body["duplicates"] == 1
    assert body["invalid"] == 1
    assert body["run_id"]

    # Confirm company persisted with source="upload"
    listed = client.get("/api/companies").json()
    assert len(listed) == 1
    assert listed[0]["name"] == "Plausible"
    assert listed[0]["source"] == "upload"

    # CSV upload with same company is recognized as already saved
    csv_resp = client.post(
        "/api/companies/upload",
        headers={"X-Trigger-Key": "test-secret-key"},
        files={"file": ("list.csv", b"Company Name,Website\nPlausible,https://plausible.io\n", "text/csv")},
    )
    assert csv_resp.status_code == 202
    assert csv_resp.json()["added"] == 0
    assert csv_resp.json()["queued"] == 1


def test_format_evidence_and_batch_update_empty_safe() -> None:
    text = format_evidence_for_sheet(
        [{"signal_ref": "SIG-1", "claim": "Active RL lab", "source_url": "https://example.com"}]
    )
    assert "[SIG-1]" in text and "https://example.com" in text
    rows, header_map, _ = parse_sheet_values([["Company Name", "Status"], ["Acme", ""]])
    assert len(rows) == 1
    assert build_batch_updates([], header_map) == []
