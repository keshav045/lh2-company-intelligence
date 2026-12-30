"""Parse user-uploaded Excel (.xlsx) and CSV (.csv) company lists into 2D grids."""

from __future__ import annotations

import csv
import io
from typing import Any

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_UPLOAD_ROWS = 500


def _cell_to_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def parse_uploaded_spreadsheet(filename: str, content: bytes) -> list[list[str]]:
    """Parse an uploaded .xlsx or .csv file into a 2D list of trimmed strings."""
    if not content:
        raise ValueError("Uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("File is too large. Upload a spreadsheet under 5 MB.")

    lower = (filename or "").strip().lower()
    if lower.endswith(".xlsx"):
        from openpyxl import load_workbook

        try:
            wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError("Could not read this Excel (.xlsx) file. Make sure it is a valid workbook.") from exc
        try:
            ws = wb.active
            if ws is None:
                raise ValueError("Excel workbook contains no worksheets.")
            rows: list[list[str]] = []
            for row in ws.iter_rows(values_only=True):
                str_row = [_cell_to_str(v) for v in row]
                if not any(str_row):
                    continue
                rows.append(str_row)
                if len(rows) > MAX_UPLOAD_ROWS + 1:
                    raise ValueError(f"Too many rows. Upload up to {MAX_UPLOAD_ROWS} companies at a time.")
            return rows
        finally:
            wb.close()

    if lower.endswith(".csv"):
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1", errors="replace")
        rows = []
        for row in csv.reader(io.StringIO(text)):
            str_row = [_cell_to_str(v) for v in row]
            if not any(str_row):
                continue
            rows.append(str_row)
            if len(rows) > MAX_UPLOAD_ROWS + 1:
                raise ValueError(f"Too many rows. Upload up to {MAX_UPLOAD_ROWS} companies at a time.")
        return rows

    if lower.endswith(".xls"):
        raise ValueError("Legacy .xls files are not supported. Save the file as .xlsx or .csv and upload again.")

    raise ValueError("Unsupported file type. Upload an Excel (.xlsx) or CSV (.csv) file.")
