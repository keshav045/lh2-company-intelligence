import pytest
from scripts.score_verdicts import score


def test_unfinished_and_wrong_decisions_cannot_inflate_accuracy():
    result = score([
        {"Expected Fit": "STRONG_FIT", "Status": "DONE", "Fit Call": "STRONG_FIT"},
        {"Expected Fit": "WEAK_FIT", "Status": "DONE", "Fit Call": "STRONG_FIT"},
        {"Expected Fit": "WEAK_FIT", "Status": "ERROR", "Fit Call": "WEAK_FIT"},
        {"Expected Fit": "INSUFFICIENT_DATA", "Status": "DONE", "Fit Call": "INSUFFICIENT_DATA"},
        {"Expected Fit": "", "Status": "DONE", "Fit Call": "STRONG_FIT"},
    ])
    assert result["reviewed_rows"] == 4
    assert result["exact_match_all_reviewed"] == 0.5
    assert result["missing_or_failed"] == 1
    assert result["strong_fit_precision"] == 0.5
    assert [r["row"] for r in result["review_these_rows"]] == [3, 4]


def test_missing_and_incorrect_labels_are_flagged():
    with pytest.raises(ValueError):
        score([])
    with pytest.raises(ValueError):
        score([{"Expected Fit": "typo"}])
    assert score([{"Expected Fit": "WEAK_FIT"}])["strong_fit_precision"] is None
