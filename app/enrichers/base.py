"""Shared signal models, domain keyword cues, and anti-bot/login detection helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

SIGNAL_ORDER = [
    ("SIG-1", "playwright_site"),
    ("SIG-2", "ats_hiring"),
    ("SIG-3", "github_public"),
    ("SIG-4", "huggingface_public"),
    ("SIG-5", "hn_news"),
]

# Domain-authentic keyword families aligned with LH2 AI Labs' thesis
AI_BUILDER_CUES = [
    "foundation model",
    "frontier model",
    "llm",
    "large language model",
    "ai agent",
    "agentic",
    "post-training",
    "fine-tuning",
    "fine tuning",
    "sft",
    "rlhf",
    "reinforcement learning",
    "rl environment",
    "reasoning model",
    "multimodal",
    "eval",
    "evaluation",
    "benchmark",
    "inference",
    "ai copilot",
    "generative ai",
    "machine learning",
]

DATA_PARTNER_CUES = [
    "proprietary data",
    "dataset",
    "data platform",
    "clinical",
    "medical",
    "healthcare",
    "biotech",
    "ehr",
    "financial data",
    "legal research",
    "case law",
    "domain expert",
    "annotation",
    "labeling",
    "data labeling",
    "synthetic data",
    "provenance",
    "de-identified",
    "hipaa",
    "enterprise knowledge",
    "corpus",
    "research data",
]

COMMERCIAL_CUES = [
    "pricing",
    "enterprise",
    "api",
    "book a demo",
    "contact sales",
    "soc 2",
    "iso 27001",
    "series a",
    "series b",
    "series c",
    "customers",
    "case study",
    "careers",
    "we're hiring",
    "open roles",
]

_CAPTCHA_PATTERNS = [
    re.compile(r"cf-browser-verification|checking your browser before accessing", re.I),
    re.compile(r"attention required!\s*\|\s*cloudflare", re.I),
    re.compile(r"just a moment\.{0,3}", re.I),
    re.compile(r"verify you are human|are you a robot|human verification", re.I),
    re.compile(r"challenges\.cloudflare\.com/turnstile", re.I),
    re.compile(r"g-recaptcha|hcaptcha\.com/1/api\.js|data-sitekey=", re.I),
    re.compile(r"px-captcha|perimeterx|datadome", re.I),
]

_LOGIN_WALL_PATTERNS = [
    re.compile(r"sign in to continue|log in to continue|please sign in to view", re.I),
]


@dataclass
class CompanyContext:
    """Input metadata and discovered cross-signal hints for one company."""

    company_id: str
    name: str
    website_url: str | None
    domain: str | None
    notes: str | None = None
    discovered_github_orgs: list[str] = field(default_factory=list)
    discovered_hf_orgs: list[str] = field(default_factory=list)
    discovered_ats_links: list[str] = field(default_factory=list)
    ats_link_sources: dict[str, str] = field(default_factory=dict)
    discovered_careers_urls: list[str] = field(default_factory=list)


@dataclass
class SignalResult:
    """Standardized output returned by every independent enricher."""

    signal_ref: str
    signal_key: str
    engine: str
    status: str  # ok | empty | blocked | rate_limited | error | skipped
    source_url: str | None
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None
    elapsed_ms: int = 0
    # URLs explicitly observed by this signal (used by the grounding verifier!)
    observed_urls: list[str] = field(default_factory=list)


def detect_block_or_captcha(title: str, html_or_text: str, http_status: int | None = None) -> str | None:
    """Detect anti-bot gates, CAPTCHAs, or login walls without trying to bypass them."""
    if http_status in {401, 403, 451}:
        return f"HTTP {http_status} access restriction (respecting public-page boundary)"
    if http_status == 429:
        return "HTTP 429 rate limited"

    # Title-level strong block signals
    for pat in _CAPTCHA_PATTERNS[:4]:
        if title and pat.search(title):
            return f"Anti-bot challenge detected in page title ({pat.pattern})"

    sample = (html_or_text or "")[:15000]
    visible_len = len(re.sub(r"\s+", " ", sample).strip())

    for pat in _CAPTCHA_PATTERNS[:4]:
        if pat.search(sample) and visible_len < 2500:
            return "Anti-bot challenge detected in page body"

    for pat in _CAPTCHA_PATTERNS[4:]:
        if pat.search(sample) and visible_len < 4000:
            return f"CAPTCHA widget detected ({pat.pattern})"

    for pat in _LOGIN_WALL_PATTERNS:
        if pat.search(sample) and visible_len < 1500:
            return "Login wall detected (no public content accessible)"

    return None


def extract_keyword_hits(text: str, keywords: list[str]) -> list[str]:
    """Return unique keywords found using word-boundary aware matching (allowing simple plurals)."""
    lower = (text or "").lower()
    hits: list[str] = []
    for kw in keywords:
        escaped = re.escape(kw)
        if re.search(rf"(?<![a-z0-9]){escaped}(?:es|s)?(?![a-z0-9])", lower):
            hits.append(kw)
    return hits
