"""Deterministic normalization, canonical keys, and hashing helpers."""

from __future__ import annotations

import hashlib
import re
from urllib.parse import urlparse


def normalize_url(raw_url: str | None) -> str | None:
    """Normalize a user-provided website string to an https:// URL if possible."""
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned) or "\\" in cleaned:
        return None
    if not re.match(r"^https?://", cleaned, flags=re.IGNORECASE):
        if "." not in cleaned or "://" in cleaned:
            return None
        cleaned = f"https://{cleaned}"

    try:
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower().rstrip(".").encode("idna").decode()
        port = parsed.port
    except (ValueError, UnicodeError):
        return None
    if not host or parsed.username is not None or port == 0 or "%" in host:
        return None
    if len(host) > 248 or (":" not in host and not re.fullmatch(r"[a-z0-9.-]+", host)):
        return None
    scheme = parsed.scheme.lower()
    netloc = f"[{host}]" if ":" in host else host
    if port and port != (443 if scheme == "https" else 80):
        netloc = f"{netloc}:{port}"
    path = parsed.path.rstrip("/") or ""
    return f"{scheme}://{netloc}{path}"


def extract_domain(raw_url: str | None) -> str | None:
    """Return canonical lowercase domain without leading www."""
    normalized = normalize_url(raw_url)
    if not normalized:
        return None
    host = (urlparse(normalized).hostname or "").lower().strip(".")
    if host.startswith("www."):
        host = host[4:]
    return host or None


def slugify_name(name: str) -> str:
    """Convert company name into a compact alphanumeric slug."""
    cleaned = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|pvt|co|ai\s+labs?)\b\.?", "", name.lower())
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned).strip("-")
    if not cleaned:
        cleaned = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return cleaned or "unknown-company"


def compatible_names(left: str, right: str) -> bool:
    """Allow spelling, corporate suffix and spacing differences on one domain."""
    def key(name: str) -> str:
        plain = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|pvt|co)\b", "", name.casefold())
        return "".join(ch for ch in plain if ch.isalnum())

    a, b = key(left), key(right)
    return bool(a and b and a == b) or compact_whitespace(left).casefold() == compact_whitespace(right).casefold()


def build_canonical_key(name: str, website_url: str | None) -> str:
    """Build stable deduplication key prioritizing normalized domain."""
    domain = extract_domain(website_url)
    if domain:
        return f"domain:{domain}"
    return f"name:{slugify_name(name)}"


def compute_content_hash(name: str, website_url: str | None, notes: str | None) -> str:
    """Hash user-editable company inputs to detect changes across Sheet polls."""
    canonical_url = normalize_url(website_url) or ""
    payload = "|".join(
        [
            " ".join((name or "").strip().lower().split()),
            canonical_url,
            " ".join((notes or "").strip().split()),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def compact_whitespace(text: str | None) -> str:
    """Collapse arbitrary whitespace into single spaces."""
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def truncate(text: str | None, max_chars: int = 300) -> str:
    """Truncate text cleanly at a word boundary when possible."""
    cleaned = compact_whitespace(text)
    if len(cleaned) <= max_chars:
        return cleaned
    sliced = cleaned[: max(0, max_chars - 1)].rsplit(" ", 1)[0]
    if len(sliced) < max_chars // 2:
        sliced = cleaned[: max(0, max_chars - 1)]
    return sliced.rstrip(" ,.;:") + "…"


def guess_org_slugs(name: str, domain: str | None) -> list[str]:
    """Generate likely GitHub / Hugging Face / ATS slugs from company name and domain."""
    candidates: list[str] = []
    if domain:
        root = domain.split(".")[0]
        if root and len(root) >= 2:
            candidates.append(root)
            if "-" in root:
                candidates.append(root.replace("-", ""))

    slug = slugify_name(name)
    if slug and slug != "unknown-company":
        candidates.append(slug)
        compact = slug.replace("-", "")
        if compact != slug:
            candidates.append(compact)

    # Full cleaned name without stripping 'ai' / 'labs'
    full_slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if full_slug:
        candidates.append(full_slug)
        candidates.append(full_slug.replace("-", ""))

    # Deduplicate preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for item in candidates:
        if item and item not in seen and len(item) >= 2:
            seen.add(item)
            unique.append(item)
    return unique[:5]
