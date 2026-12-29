"""Score an exported Sheet against a human-reviewed 'Expected Fit' column offline."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

LABELS = ("STRONG_FIT", "MODERATE_FIT", "WEAK_FIT", "INSUFFICIENT_DATA")


def score(rows: Iterable[dict[str, str]]) -> dict:
    confusion: dict[str, Counter[str]] = {label: Counter() for label in LABELS}
    mismatches = []
    reviewed = scored = correct = 0
    for number, row in enumerate(rows, start=2):
        expected = (row.get("Expected Fit") or "").strip().upper()
        if not expected:
            continue
        if expected not in LABELS:
            raise ValueError(f"Unknown Expected Fit on row {number}")
        reviewed += 1
        actual = (row.get("Fit Call") or "").strip().upper()
        status = (row.get("Status") or "").strip().upper()
        if status != "DONE" or actual not in LABELS:
            actual = "NO_RESULT"
        else:
            scored += 1
        confusion[expected][actual] += 1
        if actual == expected:
            correct += 1
        else:
            mismatches.append({"row": number, "expected": expected, "actual": actual})

    if not reviewed:
        raise ValueError("No reviewed labels. Fill Expected Fit before scoring.")
    strong = sum(c["STRONG_FIT"] for c in confusion.values())
    return {
        "reviewed_rows": reviewed,
        "completed_verdicts": scored,
        "correct": correct,
        "missing_or_failed": reviewed - scored,
        "exact_match_all_reviewed": round(correct / reviewed, 4),
        "strong_fit_precision": round(confusion["STRONG_FIT"]["STRONG_FIT"] / strong, 4) if strong else None,
        "expected_by_predicted": confusion,
        "review_these_rows": mismatches,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file", type=Path)
    args = parser.parse_args()
    try:
        with args.csv_file.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if not {"Expected Fit", "Fit Call", "Status"}.issubset(reader.fieldnames or []):
                parser.error("The CSV needs Expected Fit, Fit Call and Status columns.")
            print(json.dumps(score(reader), indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
