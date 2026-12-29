"""Judge engine combining zero-evidence short-circuit, LLM fallback, and verification."""

from __future__ import annotations

import asyncio

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.judge.providers import LLMJudgeError, invoke_llm_with_fallback
from app.judge.rubric import (
    B2B_SYSTEM_PROMPT,
    GROUNDING_RULES,
    SOFTWARE_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    build_user_prompt,
    evidence_passages,
    prompt_version_for,
    unconfirmed,
)
from app.judge.verifier import verify_and_calibrate_verdict
from app.schemas import VerifiedVerdict


def _build_no_evidence_verdict(
    ctx: CompanyContext,
    signals: list[SignalResult],
    *,
    profile: str = "lh2",
) -> VerifiedVerdict:
    statuses = ", ".join(f"{s.signal_ref}={s.status}" for s in signals) or "none"
    version = prompt_version_for(profile)
    if profile == "b2b":
        reasoning = (
            f"Automated enrichment collected zero usable public signals for {ctx.name} "
            f"({statuses}). No defensible fit judgment can be made without verifiable site, "
            "hiring, repository, dataset, or community evidence."
        )
        question = (
            f"Can you confirm {ctx.name}'s active official website URL, core business model, "
            "and approximate employee count?"
        )
    else:
        reasoning = (
            f"Automated enrichment collected zero usable public signals for {ctx.name} "
            f"({statuses}). No defensible fit judgment can be made without verifiable site, "
            "hiring, repository, dataset, or community evidence."
        )
        question = (
            f"Can you share {ctx.name}'s canonical public website URL or main AI/product page "
            "so we can verify whether they train models or manage proprietary domain datasets?"
        )
    if profile == "software":
        reasoning = f"No verified company offering or buyers could be established for {ctx.name} ({statuses})."
        question = f"Where can we confirm {ctx.name}'s main product and its paying customers?"
    return VerifiedVerdict(
        fit_call="INSUFFICIENT_DATA",
        fit_track="NONE",
        confidence=15,
        raw_confidence=15,
        reasoning=reasoning,
        evidence=[],
        follow_up_question=question,
        grounding_status="insufficient",
        grounding_issues=[
            "Zero enrichment signals returned status='ok'; skipped LLM call to avoid hallucination and preserve quota."
        ],
        signals_ok=0,
        signals_total=len(signals),
        llm_provider="deterministic_guard",
        llm_model="zero_evidence_short_circuit",
        prompt_version=version,
        latency_ms=0,
        raw_llm_output=None,
    )


async def judge_company(
    ctx: CompanyContext,
    signals: list[SignalResult],
    settings: Settings,
) -> VerifiedVerdict:
    """Turn collected enrichment signals into a grounded, calibrated VerifiedVerdict."""
    profile = settings.fit_profile
    eligible = [s for s in signals if not unconfirmed(s)]
    if not any(evidence_passages(s) for s in eligible):
        return _build_no_evidence_verdict(ctx, signals, profile=profile)

    system = {"b2b": B2B_SYSTEM_PROMPT, "software": SOFTWARE_SYSTEM_PROMPT}.get(profile, SYSTEM_PROMPT)
    user_prompt = build_user_prompt(ctx, eligible, profile=profile)

    async def evaluate(instruction: str = "") -> tuple[VerifiedVerdict, bool]:
        result = await invoke_llm_with_fallback(settings, system + GROUNDING_RULES + instruction, user_prompt)
        verdict = verify_and_calibrate_verdict(
            result.draft, signals, llm_provider=result.provider, llm_model=result.model,
            latency_ms=result.latency_ms, raw_llm_output=result.raw_text,
            prompt_version=prompt_version_for(profile),
        )
        return verdict, result.draft.fit_call == "STRONG_FIT"

    start = asyncio.get_running_loop().time()
    first, strong = await evaluate()
    ungrounded = any(issue.startswith("Unsupported ") for issue in first.grounding_issues)
    single = strong and len({ev.signal_ref for ev in first.evidence}) == 1
    missing = not first.evidence and any(
        s.status == "ok" and s.signal_key == "playwright_site" for s in eligible
    )
    no_track = any(issue.startswith("Positive fit lacks") for issue in first.grounding_issues)
    if not (single or ungrounded or missing or no_track):
        return first
    if ungrounded:
        reason = "unsupported quantitative claim"
        correction = "Remove unsupported numbers, rankings and workforce claims. Cite exact passage IDs."
    elif missing:
        reason = "missing or invalid citations"
        correction = (
            "No citations survived. Cite the exact passage ID that best identifies the real business, "
            "even for a negative decision. If the business is unclear, keep INSUFFICIENT_DATA."
        )
    elif no_track:
        reason = "inconsistent fit track"
        correction = "A positive decision requires a supported track. Select one or abstain."
    else:
        reason = "single-source strong fit"
        correction = (
            "Does another confirmed signal independently support qualification? "
            "If yes cite its exact passage ID. Otherwise keep the weaker decision."
        )
    instruction = "\nReview once. " + correction
    try:
        budget = max(0.1, 57.0 - (asyncio.get_running_loop().time() - start))
        revised, _ = await asyncio.wait_for(evaluate(instruction), timeout=budget)
    except (LLMJudgeError, TimeoutError):
        first.grounding_issues.append("Citation review unavailable. Retained the calibrated initial decision.")
        return first
    if not revised.evidence and first.evidence and first.grounding_status != "insufficient":
        first.grounding_issues.append("Review produced no citations. Retained the initial decision.")
        return first
    revised.latency_ms += first.latency_ms
    revised.grounding_issues.append(f"Reviewed {reason}.")
    return revised
