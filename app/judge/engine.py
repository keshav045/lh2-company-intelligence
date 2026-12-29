"""Judge engine combining zero-evidence short-circuit, LLM fallback, and verification."""

from __future__ import annotations

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.judge.providers import invoke_llm_with_fallback
from app.judge.rubric import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt
from app.judge.verifier import verify_and_calibrate_verdict
from app.schemas import VerifiedVerdict


def _build_no_evidence_verdict(ctx: CompanyContext, signals: list[SignalResult]) -> VerifiedVerdict:
    statuses = ", ".join(f"{s.signal_ref}={s.status}" for s in signals) or "none"
    return VerifiedVerdict(
        fit_call="INSUFFICIENT_DATA",
        fit_track="NONE",
        confidence=15,
        raw_confidence=15,
        reasoning=(
            f"Automated enrichment collected zero usable public signals for {ctx.name} "
            f"({statuses}). No defensible fit judgment can be made without verifiable site, "
            "hiring, repository, dataset, or community evidence."
        ),
        evidence=[],
        follow_up_question=(
            f"Can you share {ctx.name}'s canonical public website URL or main AI/product page "
            "so we can verify whether they train models or manage proprietary domain datasets?"
        ),
        grounding_status="insufficient",
        grounding_issues=[
            "Zero enrichment signals returned status='ok'; skipped LLM call to avoid hallucination and preserve quota."
        ],
        signals_ok=0,
        signals_total=len(signals),
        llm_provider="deterministic_guard",
        llm_model="zero_evidence_short_circuit",
        prompt_version=PROMPT_VERSION,
        latency_ms=0,
        raw_llm_output=None,
    )


async def judge_company(
    ctx: CompanyContext,
    signals: list[SignalResult],
    settings: Settings,
) -> VerifiedVerdict:
    """Turn collected enrichment signals into a grounded, calibrated VerifiedVerdict."""
    ok_signals = [s for s in signals if s.status == "ok"]
    if not ok_signals:
        return _build_no_evidence_verdict(ctx, signals)

    user_prompt = build_user_prompt(ctx, signals)
    result = await invoke_llm_with_fallback(settings, SYSTEM_PROMPT, user_prompt)

    return verify_and_calibrate_verdict(
        result.draft,
        signals,
        llm_provider=result.provider,
        llm_model=result.model,
        latency_ms=result.latency_ms,
        raw_llm_output=result.raw_text,
    )
