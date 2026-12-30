"""Deterministic grounding verifier and confidence calibration guardrails."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.enrichers.base import SignalResult
from app.judge.rubric import (
    B2B_PROMPT_VERSION,
    PROMPT_VERSION,
    SOFTWARE_PROMPT_VERSION,
    evidence_passages,
    unconfirmed,
)
from app.schemas import EvidenceItem, LLMVerdictDraft, VerifiedVerdict


def _normalize_fact(value: str) -> str:
    return " ".join(value.casefold().split()).strip(' "\u201c\u201d')


# Require literal local support for workforce and ranking phrases. Numbers
# elsewhere in a document (e.g. open vacancies) cannot substantiate size.
_SCALE = re.compile(
    r"\b(?:fortune|forbes|ftse|global)\s+(?:global\s+)?\d{2,4}\b"
    r"|\b(?:hundreds|thousands|millions|tens)(?: of (?:thousands|millions))? of (?:\w+ ){0,2}(?:staff|employees|workers|people)\b"
    r"|\b(?:more than |over |under |above |below |exceeding |approximately |roughly |about |around |at least )?"
    r"\d[\d,.]*(?:\s*[-–]\s*\d[\d,.]*)?\s*[km]?\+?[-\s]+(?:\w+ ){0,2}(?:employees?|staff|people|workers|person|headcount|team members)\b"
    r"|\b(?:headcount|staff|employees|workforce|team size|employs|team of)\b[^.!?;\n]{0,40}?\d[\d,.]*[km]?\+?"
    r"|\b(?:very large|large|small|mid[- ]?size[d]?|enterprise[- ]scale|massive|huge) (?:enterprise|team|company|employer|workforce|corporation)\b",
    re.I,
)


def unsupported_scale_claims(text: str, citations: list[EvidenceItem]) -> list[str]:
    def clean(value: str) -> str:
        return _normalize_fact(value).replace("‑", "-").replace("–", "-").replace(",", "")
    quotes = [clean(item.quote_or_fact) for item in citations]
    findings = []
    for sentence in re.split(r"(?<=[.?!])\s+|\n", clean(text)):
        sentence = re.sub(r"\bsig-\d+(?:\.\d+)?\b", "", sentence)
        for match in _SCALE.finditer(sentence):
            term = match.group().rstrip(".,")
            # An explicit statement that the data is absent is not a
            # workforce assertion. Keep affirmative or speculative assertions.
            prefix = sentence[:match.start()]
            if re.search(
                r"\bno (?:signals?|evidence|sources?|data|proof) (?:of |suggest\w* |confirms? )"
                r"[^,.;:]{0,55}$", prefix
            ) and not re.search(r"\b(?:but|however|despite|although|yet)\b", prefix):
                continue
            if not any(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", q) for q in quotes):
                findings.append(term)
    return findings


_METRIC = re.compile(
    r"(?<!\w)(?:[$€£]\s*\d[\d,.]*(?:\s*(?:million|billion|thousand|[kmb])\b)?"
    r"|\d[\d,.]*\s*%"
    r"|\d[\d,.]*(?:\s*(?:million|billion|thousand|[kmb])\b)?\+?\s+"
    r"(?:(?:active|paying|daily|monthly|enterprise|registered|open|public|published)\s+){0,2}"
    r"(?:customers?|users?|clients?|downloads?|models?|datasets?|vacancies|positions?|"
    r"roles?|openings?|repositories|repos?|stars?|followers?|dollars?)\b)", re.I
)


def _unsupported_metric(text: str, citations: list[EvidenceItem]) -> bool:
    """Require the number and its unit together. A download is not a customer."""
    def clean(value: str) -> str:
        return re.sub(r"(?<=\d),(?=\d)", "", _normalize_fact(value))

    quotes = [clean(ev.quote_or_fact) for ev in citations]
    return any(
        not any(re.search(r"(?<![\w.,])" + re.escape(m.group()) + r"(?!\w)", q) for q in quotes)
        for m in _METRIC.finditer(clean(text))
    )


def _find_source(item: EvidenceItem, signal: SignalResult) -> tuple[bool, str | None]:
    quote = _normalize_fact(item.quote_or_fact)
    if len(quote) < 3 or not any(ch.isalnum() for ch in quote):
        return False, None
    # Never accept an arbitrary metadata field, organization slug, hidden
    # crawler keyword, or a URL supplied only by the model as evidence.
    # A suffix of a larger quantity or word can reverse a claim. Bind text
    # to token boundaries in the collected passage, before checking metrics.
    left = r"(?<!\w)" if quote[0].isalnum() else ""
    right = r"(?!\w)" if quote[-1].isalnum() else ""
    if quote[0].isdigit():
        left += r"(?<!\d[.,])"
    if quote[-1].isdigit():
        right += r"(?![.,]\d)"
    pattern = re.compile(left + re.escape(quote) + right)
    matches = [
        url for value, url in evidence_passages(signal).values()
        if pattern.search(_normalize_fact(value))
    ]
    if not matches:
        return False, None
    url = item.source_url if item.source_url in matches else matches[0]
    if not url or len(url) > 1024:
        return False, None
    try:
        parts = urlsplit(url)
        if (parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None
                or "\\" in url or any(c.isspace() for c in url)):
            return False, None
    except ValueError:
        return False, None
    return True, url


def _independent_count(evidence: list[EvidenceItem], signals: dict[str, SignalResult]) -> int:
    """Count each channel, underlying page and quoted passage at most once."""
    sources: set[str] = set()
    pages: set[str] = set()
    passages: set[str] = set()
    for ev in evidence:
        sig = signals[ev.signal_ref.upper()]
        url = ev.source_url or ""
        for story in sig.data.get("top_stories", []):
            if story.get("hn_url") == url and story.get("url"):
                url = story["url"]
                break
        try:
            parts = urlsplit(url)
            page = (parts.hostname or "").lower().removeprefix("www.") + parts.path.rstrip("/")
        except ValueError:
            continue
        quote = " ".join(re.findall(r"\w+", _normalize_fact(ev.quote_or_fact)))
        if sig.signal_key in sources or page in pages or quote in passages:
            continue
        sources.add(sig.signal_key)
        pages.add(page)
        passages.add(quote)
    return len(sources)


def verify_and_calibrate_verdict(
    draft: LLMVerdictDraft,
    signals: list[SignalResult],
    *,
    llm_provider: str,
    llm_model: str,
    latency_ms: int,
    raw_llm_output: str | None = None,
    prompt_version: str = PROMPT_VERSION,
) -> VerifiedVerdict:
    """Validate every LLM evidence citation against collected signals and cap confidence."""
    by_ref = {s.signal_ref.upper(): s for s in signals}
    ok_signals = [s for s in signals if evidence_passages(s)]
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
        if unconfirmed(sig):
            dropped_claims += 1
            issues.append(f"Removed unverified organization match on '{ref}'.")
            continue
        if sig.status != "ok":
            dropped_claims += 1
            issues.append(f"Removed evidence citing non-OK signal '{ref}' (status={sig.status}).")
            continue

        passage = evidence_passages(sig).get(item.quote_or_fact.strip().upper())
        if passage:
            item = item.model_copy(update={"quote_or_fact": passage[0], "source_url": passage[1]})
        elif re.fullmatch(r"SIG-\d+\.\d+", item.quote_or_fact.strip(), re.I):
            dropped_claims += 1
            issues.append(f"Removed invalid passage reference on '{ref}'.")
            continue
        supported, corrected_url = _find_source(item, sig)
        if not supported:
            dropped_claims += 1
            issues.append(f"Removed evidence from '{ref}' because the quoted text was not collected.")
            continue
        if item.source_url and item.source_url != corrected_url:
            issues.append(f"Replaced an unverified URL on '{ref}' with the matching source.")

        if any(e.signal_ref == sig.signal_ref and _normalize_fact(e.quote_or_fact)
               == _normalize_fact(item.quote_or_fact) for e in verified_evidence):
            continue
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
    coverage = _independent_count(verified_evidence, by_ref)
    if coverage < len(cited):
        issues.append("Repeated pages or identical passages count as a single source.")
    substantive = _independent_count([e for e in verified_evidence if e.strength != "weak"], by_ref)
    if substantive < coverage:
        issues.append("Weak evidence cannot independently corroborate strong fit or raise the confidence cap.")
        coverage = substantive
    reasoning = draft.reasoning
    question = draft.follow_up_question
    unsupported = unsupported_scale_claims(f"{reasoning}\n{question}", verified_evidence)
    for citation in verified_evidence:
        unsupported.extend(unsupported_scale_claims(citation.claim, [citation]))
    if unsupported:
        issues.append("Unsupported size or ranking claim rejected. Check primary workforce data.")
        fit_call, fit_track = "INSUFFICIENT_DATA", "NONE"
        reasoning = "The citations do not substantiate the stated company scale or ranking. Verify the business and workforce before qualifying it."
        question = "Which current company profile or annual report confirms the workforce and principal business?"
        verified_evidence = [
            item for item in verified_evidence if not unsupported_scale_claims(item.claim, [item])
        ]
    elif verified_evidence and (
        _unsupported_metric(f"{reasoning}\n{question}", verified_evidence)
        or any(_unsupported_metric(item.claim, [item]) for item in verified_evidence)
    ):
        issues.append("Unsupported quantitative claim rejected. Check the original source and unit.")
        fit_call, fit_track = "INSUFFICIENT_DATA", "NONE"
        reasoning = "The cited sources do not establish the reported figures. Verify the underlying activity before qualifying this company."
        question = "Which public report confirms the scale and scope of this activity?"
        verified_evidence = [item for item in verified_evidence if not _unsupported_metric(item.claim, [item])]
    elif not verified_evidence:
        fit_call, fit_track = "INSUFFICIENT_DATA", "NONE"
        if prompt_version.startswith("software-"):
            reasoning = "The sources do not verify an identifiable offering or its buyers. There is insufficient evidence to classify the business."
            question = "Which official page describes your main product and its paying customers?"
        elif prompt_version == B2B_PROMPT_VERSION:
            reasoning = "No cited evidence could be traced to the collected public sources. Confirm active status, business model, and company size before classifying fit."
            question = "Can you share an official public page confirming whether this company is active, software-focused, and within 5-1,000 employees?"
        else:
            reasoning = "No cited evidence could be traced to the collected public sources. A fit decision needs a verifiable example of model development or proprietary data."
            question = "Which public product page or research release best demonstrates your work on model evaluation or domain datasets?"
        issues.append("No verifiable citations. Returned INSUFFICIENT_DATA.")
    elif fit_call == "STRONG_FIT" and coverage < 2:
        if prompt_version == B2B_PROMPT_VERSION:
            fit_call, fit_track = "INSUFFICIENT_DATA", "NONE"
            issues.append("Strong fit needs two independently supported sources; downgraded to INSUFFICIENT_DATA.")
        else:
            fit_call = "MODERATE_FIT"
            issues.append("Strong fit needs two independently supported sources.")
    if fit_call == "WEAK_FIT" or prompt_version == SOFTWARE_PROMPT_VERSION:
        if fit_track != "NONE":
            issues.append("Removed a positive track inconsistent with the selected fit or profile.")
        fit_track = "NONE"
    elif fit_call == "STRONG_FIT" and prompt_version == B2B_PROMPT_VERSION:
        fit_track = "DEMAND_BUYER"
    elif (prompt_version == PROMPT_VERSION and fit_call in {"STRONG_FIT", "MODERATE_FIT"}
          and fit_track == "NONE"):
        fit_call = "INSUFFICIENT_DATA"
        issues.append("Positive fit lacks an identified buyer or data partner track.")
        reasoning = "The assessment did not identify a supported buyer or data partner track. Review the cited activities before qualifying this company."
        question = "Which model evaluation process or institutional dataset is relevant to a partnership?"
    if fit_call == "INSUFFICIENT_DATA":
        fit_track = "NONE"
    cap = {0: 35 if ok_count else 20, 1: 45, 2: 68, 3: 85}.get(coverage, 100)
    if capped_confidence > cap:
        issues.append(f"{coverage} independent cited source(s). Confidence capped at {cap}.")
        capped_confidence = cap
    capped_confidence = max(0, capped_confidence - 10 * dropped_claims)

    # Browser signal check (missing/blocked live site weakens confidence)
    sig1 = by_ref.get("SIG-1")
    if ok_count > 0 and (sig1 is None or not evidence_passages(sig1)):
        status_note = sig1.status if sig1 else "missing"
        adjusted = max(0, capped_confidence - 12)
        if adjusted < capped_confidence:
            capped_confidence = adjusted
        issues.append(f"Primary Playwright site signal unavailable (status={status_note}); applied -12 confidence penalty.")

    if fit_call == "INSUFFICIENT_DATA" and capped_confidence > 35:
        capped_confidence = 35
        issues.append("INSUFFICIENT_DATA verdicts are capped at confidence 35.")

    if fit_call == "INSUFFICIENT_DATA":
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
        prompt_version=prompt_version,
        latency_ms=latency_ms,
        raw_llm_output=raw_llm_output,
    )
