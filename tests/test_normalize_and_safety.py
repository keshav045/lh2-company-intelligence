"""Tests for normalization, canonical deduplication keys, and SSRF protection."""

from __future__ import annotations

import pytest

from app.utils.normalize import (
    build_canonical_key,
    compute_content_hash,
    extract_domain,
    guess_org_slugs,
    normalize_url,
    slugify_name,
)
from app.utils.url_safety import UnsafeURLError, validate_public_url


def test_normalize_url_and_domain() -> None:
    assert normalize_url("huggingface.co") == "https://huggingface.co"
    assert normalize_url("https://www.HuggingFace.co/") == "https://www.huggingface.co"
    assert normalize_url("http://example.com/about/") == "http://example.com/about"
    assert normalize_url("not a url") is None
    assert normalize_url("") is None
    assert extract_domain("https://www.harvey.ai/pricing") == "harvey.ai"


def test_canonical_key_deduplicates_variants() -> None:
    k1 = build_canonical_key("Hugging Face", "https://huggingface.co/")
    k2 = build_canonical_key("Hugging Face Duplicate", "https://www.huggingface.co")
    assert k1 == k2 == "domain:huggingface.co"

    k3 = build_canonical_key("Stealth AI Labs", None)
    assert k3 == "name:stealth"
    assert slugify_name("AI Labs") == "ai-labs"


def test_content_hash_detects_edits() -> None:
    h1 = compute_content_hash("Acme AI", "https://acme.ai", "series A")
    h2 = compute_content_hash("  acme ai ", "https://acme.ai/", "series A")
    h3 = compute_content_hash("Acme AI", "https://acme.ai", "series B")
    assert h1 == h2
    assert h1 != h3


def test_guess_org_slugs_includes_domain_and_name() -> None:
    slugs = guess_org_slugs("Mistral AI", "mistral.ai")
    assert "mistral" in slugs
    assert "mistral-ai" in slugs


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/data",
        "http://localhost:8000/admin",
        "http://127.0.0.1/secret",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://192.168.1.1/router",
        "http://172.16.0.10/metrics",
        "http://service.internal/api",
        "http://printer.local",
        "http://[::1]:8080/",
    ],
)
def test_ssrf_guard_blocks_private_and_bad_schemes(bad_url: str) -> None:
    with pytest.raises(UnsafeURLError):
        validate_public_url(bad_url)


def test_ssrf_guard_allows_public_ip_literal() -> None:
    # 93.184.216.34 is public documentation IP (no DNS needed)
    assert validate_public_url("https://93.184.216.34/") == "https://93.184.216.34/"
