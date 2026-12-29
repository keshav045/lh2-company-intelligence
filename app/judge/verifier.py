"""Deterministic grounding verifier and confidence calibration guardrails."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from app.enrichers.base import SignalResult
from app.judge.rubric import PROMPT_VERSION, evidence_passages
from app.schemas import EvidenceItem, LLMVerdictDraft, VerifiedVerdict


def _normalize_fact(value: str) -> str:
    return " ".join(value.casefold().split()).strip(' "\u201c\u201d')


def _facts(data: Any, default_url: str | None) -> Iterator[tuple[str, str | None]]:
    """Collect source text with the URL of its page, story, repo, or job board."""
    if isinstance(data, dict):
        url = data.get("url") or default_url
        for key, value in data.items():
            if key not in {"url", "org_url", "board_url", "hn_url", "discovered_links", "matched_by"}:
                yield from _facts(value, url)
    elif isinstance(data, list):
        for value in data:
            yield from _facts(value, default_url)
    elif isinstance(data, str):
        yield _normalize_fact(data), default_url


def _find_source(item: EvidenceItem, signal: SignalResult) -> tuple[bool, str | None]:
    quote = _normalize_fact(item.quote_or_fact)
    if len(quote) < 3 or not any(ch.isalnum() for ch in quote):
        return False, None
    urls = set(signal.observed_urls)
    if signal.source_url:
        urls.add(signal.source_url)
    matches = [
        url if url in urls else signal.source_url
        for value, url in _facts([signal.data, signal.summary], signal.source_url)
        if quote in value
    ]
    if not matches:
        return False, None
    url = item.source_url if item.source_url in matches else matches[0]
    if url and (len(url) > 1024 or not url.startswith(("https://", "http://"))):
        url = None
    return True, url


def verify_and_calibrate_verdict(
    draft: LLMVerdictDraft,
    signals: list[SignalResult],
    *,
    llm_provider: str,
    llm_model: str,
    latency_ms: int,
    raw_llm_output: str | None = None,
) -> VerifiedVerdict:
    """Validate every LLM evidence citation against collected signals and cap confidence."""
    by_ref = {s.signal_ref.upper(): s for s in signals}
    ok_signals = [s for s in signals if s.status == "ok"]
    ok_count = len(ok_signals)
    total_count = len(signals)
    raw_confidence = int(draft.confidence)
    capped_confidence = raw_confidence
    fit_call = draft.fit_call
    fit_track = draft.fit_track
    issues: list[str] = []

    verified_evidence: list[EvidenceItem] = []
    dropped_claims = 0

    for item in draft.evidence:
        ref = item.signal_ref.upper()
        sig = by_ref.get(ref)
        if sig is None:
            dropped_claims += 1
            issues.append(f"Removed ungrounded evidence citing unknown signal '{ref}'.")
            continue
        if sig.status != "ok":
            dropped_claims += 1
            issues.append(f"Removed evidence citing non-OK signal '{ref}' (status={sig.status}).")
            continue

        passage = evidence_passages(sig).get(item.quote_or_fact.strip().upper())
        if passage:
            item = item.model_copy(update={"quote_or_fact": passage[0], "source_url": passage[1]})
        supported, corrected_url = _find_source(item, sig)
        if not supported:
            dropped_claims += 1
            issues.append(f"Removed evidence from '{ref}' because the quoted text was not collected.")
            continue
        if item.source_url and item.source_url != corrected_url:
            issues.append(f"Replaced an unverified URL on '{ref}' with the matching source.")

        verified_evidence.append(
            EvidenceItem(
                claim=item.claim,
                signal_ref=sig.signal_ref,
                source_type=sig.signal_key,
                source_url=corrected_url,
                quote_or_fact=item.quote_or_fact,
                strength=item.strength,
            )
        )

    # Independent cited signals determine support. A successful request alone
    # does not corroborate the LLM's conclusion.
    cited = {item.signal_ref.upper() for item in verified_evidence}
    confirmed = {ref for ref in cited if by_ref[ref].data.get("matched_by") != "slug_guess"}
    coverage = len(confirmed)
    reasoning = draft.reasoning
    question = draft.follow_up_question
    if not verified_evidence:
        fit_call, fit_track = "INSUFFICIENT_DATA", "NONE"
        reasoning = "No cited evidence could be traced to the collected public sources. A fit decision needs a verifiable example of model development or proprietary data."
        question = "Which public product page or research release best demonstrates your work on model evaluation or domain datasets?"
        issues.append("No verifiable citations. Returned INSUFFICIENT_DATA.")
    elif fit_call == "STRONG_FIT" and coverage < 2:
        fit_call = "MODERATE_FIT"
        issues.append("Strong fit needs two independently supported sources.")
    if fit_call == "INSUFFICIENT_DATA":
        fit_track = "NONE"
    cap = {0: 35 if ok_count else 20, 1: 45, 2: 68, 3: 85}.get(coverage, 100)
    if capped_confidence > cap:
        issues.append(f"{coverage} independent cited source(s). Confidence capped at {cap}.")
        capped_confidence = cap
    capped_confidence = max(0, capped_confidence - 10 * dropped_claims)

    # Browser signal check (missing/blocked live site weakens confidence)
    sig1 = by_ref.get("SIG-1")
    if ok_count > 0 and (sig1 is None or sig1.status != "ok"):
        status_note = sig1.status if sig1 else "missing"
        adjusted = max(0, capped_confidence - 12)
        if adjusted < capped_confidence:
            capped_confidence = adjusted
        issues.append(f"Primary Playwright site signal unavailable (status={status_note}); applied -12 confidence penalty.")

    if fit_call == "INSUFFICIENT_DATA" and capped_confidence > 35:
        capped_confidence = 35
        issues.append("INSUFFICIENT_DATA verdicts are capped at confidence 35.")

    if not verified_evidence:
        grounding_status = "insufficient"
    elif issues:
        grounding_status = "adjusted"
    else:
        grounding_status = "verified"

    return VerifiedVerdict(
        fit_call=fit_call,
        fit_track=fit_track,
        confidence=max(0, min(100, capped_confidence)),
        raw_confidence=raw_confidence,
        reasoning=reasoning,
        evidence=verified_evidence,
        follow_up_question=question,
        grounding_status=grounding_status,
        grounding_issues=issues,
        signals_ok=ok_count,
        signals_total=total_count,
        llm_provider=llm_provider,
        llm_model=llm_model,
        prompt_version=PROMPT_VERSION,
        latency_ms=latency_ms,
        raw_llm_output=raw_llm_output,
    )
