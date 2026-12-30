"""Opt-in local worksheet for running the public demo without Google credentials."""

from __future__ import annotations

import csv
import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from gspread.utils import a1_to_rowcol


class DemoWorksheet:
    """Implement just the worksheet operations the Sheet adapter uses.

    Use the normal pipeline lease to serialize writers. Replace the file in
    one operation so readers never observe a partially written CSV.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def get_all_values(self) -> list[list[str]]:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            template = Path(__file__).resolve().parents[2] / "scripts" / "sample_sheet_companies.csv"
            with template.open("rb") as src, self.path.open("xb") as target:
                shutil.copyfileobj(src, target)
        with self.path.open(encoding="utf-8-sig", newline="") as src:
            return list(csv.reader(src))

    def update(self, range_name: str, values: list[list[str]]) -> None:
        self.batch_update([{"range": range_name, "values": values}])

    def append_row(self, values: list[str], **kwargs: str) -> None:
        grid = self.get_all_values()
        grid.append(values)
        self._save(grid)

    def batch_update(self, data: list[dict[str, Any]], value_input_option: str = "RAW") -> None:
        grid = self.get_all_values()
        for item in data:
            row, col = a1_to_rowcol(item["range"].split(":")[0])
            if row > len(grid) and row > 1:
                raise ValueError("The CSV changed during processing.")
            if not grid:
                grid.append([])
            cells = grid[row - 1]
            values = item["values"][0]
            cells.extend([""] * max(0, col - 1 + len(values) - len(cells)))
            for offset, value in enumerate(values):
                text = str(value)
                if text.lstrip().startswith(("=", "-", "+", "@")):
                    text = "'" + text
                cells[col - 1 + offset] = text
        self._save(grid)

    def _save(self, grid: list[list[str]]) -> None:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=self.path.parent, delete=False) as tmp:
            csv.writer(tmp).writerows(grid)
        os.replace(tmp.name, self.path)
