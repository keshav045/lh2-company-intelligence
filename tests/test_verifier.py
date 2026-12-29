"""Tests for deterministic grounding verifier, citation checking, and confidence caps."""

from __future__ import annotations

import pytest

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.judge.engine import judge_company
from app.judge.providers import extract_json_object
from app.judge.verifier import verify_and_calibrate_verdict
from app.schemas import EvidenceItem, LLMVerdictDraft


def _sig(ref: str, key: str, status: str = "ok", url: str | None = "https://example.com") -> SignalResult:
    return SignalResult(
        signal_ref=ref,
        signal_key=key,
        engine="test_engine",
        status=status,
        source_url=url,
        summary={
            "playwright_site": "Post-training frontier reasoning agents",
            "github_public": "acme/eval-kit",
            "ats_hiring": "RL engineer",
            "huggingface_public": "3 datasets with 50k downloads",
        }.get(key, f"{key} summary"),
        observed_urls=[url] if url else [],
    )


def test_verifier_drops_phantom_and_failed_citations_and_caps_confidence() -> None:
    signals = [
        _sig("SIG-1", "playwright_site", "ok", "https://acme.ai"),
        _sig("SIG-2", "ats_hiring", "error", None),
        _sig("SIG-3", "github_public", "empty", None),
    ]
    draft = LLMVerdictDraft(
        fit_call="STRONG_FIT",
        fit_track="DEMAND_BUYER",
        confidence=92,
        reasoning="Acme appears to train custom reasoning models according to its rendered homepage.",
        evidence=[
            EvidenceItem(
                claim="Homepage states they post-train reasoning models",
                signal_ref="SIG-1",
                source_url="https://acme.ai",
                quote_or_fact="Post-training frontier reasoning agents",
                strength="strong",
            ),
            EvidenceItem(
                claim="Hiring 12 RL engineers",
                signal_ref="SIG-2",  # status=error -> must be dropped!
                source_url="https://boards.greenhouse.io/acme",
                quote_or_fact="RL engineer",
                strength="strong",
            ),
            EvidenceItem(
                claim="Made-up citation",
                signal_ref="SIG-99",  # nonexistent -> must be dropped!
                source_url="https://hallucinated.example",
                quote_or_fact="invented",
                strength="weak",
            ),
        ],
        follow_up_question="How are you currently sourcing RLHF grading rubrics for reasoning tasks?",
    )

    verified = verify_and_calibrate_verdict(
        draft, signals, llm_provider="gemini", llm_model="gemini-2.5-flash", latency_ms=400
    )

    assert len(verified.evidence) == 1
    assert verified.evidence[0].signal_ref == "SIG-1"
    # 1 OK signal caps confidence <= 45 (and dropped claims penalized further)
    assert verified.confidence <= 45
    assert verified.raw_confidence == 92
    assert verified.grounding_status == "adjusted"
    assert len(verified.grounding_issues) >= 2


def test_verifier_replaces_unverified_url_and_penalizes_missing_playwright() -> None:
    signals = [
        _sig("SIG-1", "playwright_site", "blocked", "https://acme.ai"),
        _sig("SIG-2", "ats_hiring", "ok", "https://jobs.ashbyhq.com/acme"),
        _sig("SIG-3", "github_public", "ok", "https://github.com/acme"),
    ]
    draft = LLMVerdictDraft(
        fit_call="MODERATE_FIT",
        fit_track="DEMAND_BUYER",
        confidence=80,
        reasoning="Hiring ML researchers and publishing active open-source eval repos on GitHub.",
        evidence=[
            EvidenceItem(
                claim="Open ML evaluation repos",
                signal_ref="SIG-3",
                source_url="https://github.com/acme/nonexistent-fabricated-repo",
                quote_or_fact="acme/eval-kit",
                strength="moderate",
            )
        ],
        follow_up_question="Are your internal evaluations built around proprietary task environments?",
    )
    verified = verify_and_calibrate_verdict(
        draft, signals, llm_provider="groq", llm_model="llama-3.3-70b-versatile", latency_ms=250
    )
    # Unverified URL must be replaced with observed org URL
    assert verified.evidence[0].source_url == "https://github.com/acme"
    # 2 OK signals -> cap 68, minus 12 for blocked SIG-1 -> <= 56
    assert verified.confidence <= 56
    assert verified.grounding_status == "adjusted"
    assert any("playwright" in issue.lower() for issue in verified.grounding_issues)


def test_verifier_clean_full_evidence_stays_verified() -> None:
    signals = [
        _sig("SIG-1", "playwright_site", "ok", "https://acme.ai"),
        _sig("SIG-2", "ats_hiring", "ok", "https://jobs.ashbyhq.com/acme"),
        _sig("SIG-3", "github_public", "ok", "https://github.com/acme"),
        _sig("SIG-4", "huggingface_public", "ok", "https://huggingface.co/acme"),
    ]
    draft = LLMVerdictDraft(
        fit_call="STRONG_FIT",
        fit_track="BOTH",
        confidence=88,
        reasoning="Four independent signals corroborate active post-training work and published datasets.",
        evidence=[
            EvidenceItem(
                claim="Active post-training work",
                signal_ref="SIG-1", quote_or_fact="Post-training frontier reasoning agents",
            ),
            EvidenceItem(
                claim="Hiring in reinforcement learning",
                signal_ref="SIG-2", quote_or_fact="RL engineer",
            ),
            EvidenceItem(
                claim="Published evaluations on GitHub",
                signal_ref="SIG-3", quote_or_fact="acme/eval-kit",
            ),
            EvidenceItem(
                claim="Published open datasets on Hugging Face",
                signal_ref="SIG-4",
                source_url="https://huggingface.co/acme",
                quote_or_fact="3 datasets with 50k downloads",
                strength="strong",
            )
        ],
        follow_up_question="Which domain verticals represent your highest-priority eval gaps next quarter?",
    )
    verified = verify_and_calibrate_verdict(
        draft, signals, llm_provider="gemini", llm_model="gemini-2.5-flash", latency_ms=320
    )
    assert verified.grounding_status == "verified"
    assert verified.confidence == 88
    assert verified.grounding_issues == []


@pytest.mark.asyncio
async def test_judge_short_circuits_on_zero_ok_signals(test_settings: Settings) -> None:
    ctx = CompanyContext("c1", "Ghost Co", "https://ghost.invalid", "ghost.invalid")
    signals = [
        _sig("SIG-1", "playwright_site", "error", "https://ghost.invalid"),
        _sig("SIG-2", "ats_hiring", "empty", None),
    ]
    verdict = await judge_company(ctx, signals, test_settings)
    assert verdict.fit_call == "INSUFFICIENT_DATA"
    assert verdict.confidence <= 20
    assert verdict.llm_provider == "deterministic_guard"
    assert verdict.grounding_status == "insufficient"


def test_extract_json_tolerates_markdown_fences() -> None:
    raw = 'Sure! Here is the verdict:\n```json\n{"fit_call": "WEAK_FIT", "confidence": 30}\n```'
    assert extract_json_object(raw) == {"fit_call": "WEAK_FIT", "confidence": 30}
