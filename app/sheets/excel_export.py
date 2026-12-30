"""Build a downloadable workbook from the public dashboard fields."""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from textwrap import wrap

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from app.schemas import CompanySummaryOut

FITS = {
    "STRONG_FIT": ("Strong fit", "DDF6EC"),
    "MODERATE_FIT": ("Moderate fit", "FFF0CC"),
    "WEAK_FIT": ("Weak fit", "FFE4E4"),
    "INSUFFICIENT_DATA": ("Insufficient data", "E9EDF6"),
}
TRACKS = {"DEMAND_BUYER": "AI buyer", "DATA_PARTNER": "Data partner", "BOTH": "Both", "NONE": "Neither"}


def _utc(value: datetime | None) -> datetime | None:
    if value and value.tzinfo:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _format(ws: Worksheet, widths: list[int]) -> None:
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    ws.sheet_view.showGridLines = False
    for col, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col)].width = width
    for index, row in enumerate(ws.iter_rows(), start=1):
        lines = 1
        for cell, width in zip(row, widths, strict=True):
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if index == 1:
                cell.fill = PatternFill("solid", fgColor="152A50")
                cell.font = Font(color="FFFFFF", bold=True)
            elif not cell.fill.patternType and index % 2:
                cell.fill = PatternFill("solid", fgColor="F2F6FC")
            if isinstance(cell.value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm"
            if isinstance(cell.value, str):
                # Keep inputs, quotes and model output literal, even when starting with "=".
                cell.data_type = "s"
                lines = max(lines, len(wrap(cell.value, max(5, int(width * 0.85)))))
        ws.row_dimensions[index].height = min(405, max(32, lines * 16 + 10))


def _append(ws: Worksheet, values: list) -> None:
    ws.append([ILLEGAL_CHARACTERS_RE.sub("", v) if isinstance(v, str) else v for v in values])


def export_results(companies: list[CompanySummaryOut]) -> bytes:
    workbook = Workbook()
    results = workbook.active
    results.title = "Companies"
    evidence = workbook.create_sheet("Evidence")
    results.append([
        "Company Name", "Website", "Status", "Fit Call", "Track", "Confidence", "Reasoning",
        "Follow-up Question", "Citations", "Last Checked (UTC)", "Sheet Sync (UTC)", "Run ID",
    ])
    evidence.append(["Company Name", "Website", "Source", "Claim", "Quote or Fact", "Source URL", "Run ID"])
    for index, c in enumerate(companies, start=2):
        v = c.latest_verdict
        fit, color = FITS.get(v.fit_call if v else "", ("", "FFFFFF"))
        _append(results, [
            c.name, c.website_url, c.status.capitalize(), fit, TRACKS.get(v.fit_track) if v else None,
            v.confidence / 100 if v else None, v.reasoning if v else None,
            v.follow_up_question if v else None, len(v.evidence) if v else None,
            _utc(c.last_enriched_at), _utc(v.synced_to_sheet_at) if v else None, v.run_id if v else None,
        ])
        if v:
            results.cell(index, 4).fill = PatternFill("solid", fgColor=color)
            results.cell(index, 6).number_format = "0%"
            for item in v.evidence:
                _append(evidence, [
                    c.name, c.website_url, item.get("source_type"), item.get("claim"),
                    item.get("quote_or_fact"), item.get("source_url"), v.run_id,
                ])
    _format(results, [25, 33, 16, 23, 20, 17, 72, 50, 15, 25, 24, 42])
    _format(evidence, [25, 33, 25, 54, 62, 55, 42])
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
