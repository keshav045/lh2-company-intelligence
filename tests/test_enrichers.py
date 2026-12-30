"""Tests for enricher parsing, anti-bot detection, rate limits, and fault isolation."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings
from app.enrichers.ats_hiring import _parse_jobs, enrich_ats_hiring
from app.enrichers.base import CompanyContext, detect_block_or_captcha
from app.enrichers.github_public import enrich_github_public
from app.enrichers.hn_news import enrich_hn_news
from app.enrichers.huggingface_public import enrich_huggingface_public
from app.enrichers.runner import collect_company_signals


def test_detect_block_and_captcha_markers() -> None:
    assert detect_block_or_captcha("Just a moment...", "<html>cf-browser-verification</html>", 403)
    assert detect_block_or_captcha("Home", "<script src='https://hcaptcha.com/1/api.js'></script>", 200)
    assert detect_block_or_captcha("Gate", "Please sign in to continue", 200)
    assert detect_block_or_captcha("Acme AI", "<html><body>" + ("AI platform " * 200) + "</body></html>", 200) is None


def test_ats_parser_classifies_ai_and_data_roles() -> None:
    payload = {
        "jobs": [
            {"title": "Post-Training Research Scientist", "location": {"name": "Bengaluru"}},
            {"title": "Data Quality & Annotation Lead", "location": {"name": "Remote"}},
            {"title": "Account Executive", "location": {"name": "London"}},
        ]
    }
    parsed = _parse_jobs("greenhouse", "acme", payload)
    assert parsed["total_roles"] == 3
    assert parsed["ai_ml_roles_count"] == 1
    assert parsed["data_roles_count"] == 1
    assert parsed["board_url"] == "https://boards.greenhouse.io/acme"


@pytest.mark.asyncio
async def test_ats_handles_429_rate_limit_cleanly(test_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited")

    ctx = CompanyContext("c1", "Acme", "https://acme.ai", "acme.ai")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sig = await enrich_ats_hiring(ctx, test_settings, client=client)
    assert sig.status == "rate_limited"
    assert sig.signal_ref == "SIG-2"


@pytest.mark.asyncio
async def test_github_handles_rate_limit_and_valid_org(test_settings: Settings) -> None:
    def rate_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}, json={"message": "limit"})

    ctx = CompanyContext("c1", "Acme", "https://acme.ai", "acme.ai", discovered_github_orgs=["acme-ai"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_handler)) as client:
        sig = await enrich_github_public(ctx, test_settings, client=client)
    assert sig.status == "rate_limited"

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/orgs/acme-ai":
            return httpx.Response(
                200,
                json={
                    "login": "acme-ai",
                    "html_url": "https://github.com/acme-ai",
                    "description": "Open evals",
                    "blog": "https://acme.ai",
                    "public_repos": 12,
                    "followers": 300,
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "name": "rl-eval-suite",
                    "html_url": "https://github.com/acme-ai/rl-eval-suite",
                    "stargazers_count": 420,
                    "language": "Python",
                    "description": "RLHF evaluation benchmark",
                    "topics": ["evals", "llm"],
                    "pushed_at": "2026-12-01T00:00:00Z",
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        sig_ok = await enrich_github_public(ctx, test_settings, client=client)
    assert sig_ok.status == "ok"
    assert sig_ok.data["ml_repos_count"] == 1
    assert sig_ok.data["sampled_stars_total"] == 420
    assert "https://github.com/acme-ai/rl-eval-suite" in sig_ok.observed_urls


@pytest.mark.asyncio
async def test_huggingface_and_hn_enrichers_parse_public_apis(test_settings: Settings) -> None:
    def hf_handler(request: httpx.Request) -> httpx.Response:
        if "/api/models" in request.url.path:
            return httpx.Response(
                200,
                json=[{"id": "acme/reasoner-7b", "downloads": 12000, "likes": 85, "pipeline_tag": "text-generation"}],
            )
        return httpx.Response(
            200,
            json=[{"id": "acme/medical-evals", "downloads": 4500, "likes": 40}],
        )

    ctx = CompanyContext("c1", "Acme", "https://acme.ai", "acme.ai", discovered_hf_orgs=["acme"])
    async with httpx.AsyncClient(transport=httpx.MockTransport(hf_handler)) as client:
        hf_sig = await enrich_huggingface_public(ctx, test_settings, client=client)
    assert hf_sig.status == "ok"
    assert hf_sig.data["models_sampled"] == 1
    assert hf_sig.data["datasets_sampled"] == 1

    def hn_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "hits": [
                    {
                        "objectID": "424242",
                        "title": "Launch HN: Acme AI – RL Environments",
                        "url": "https://acme.ai/launch",
                        "points": 180,
                        "num_comments": 45,
                        "created_at": "2026-10-01T00:00:00Z",
                    },
                    {
                        "objectID": "999999",
                        "title": "Unrelated story about bananas",
                        "url": "https://other.example/bananas",
                        "points": 500,
                        "num_comments": 100,
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(hn_handler)) as client:
        hn_sig = await enrich_hn_news(ctx, test_settings, client=client)
    assert hn_sig.status == "ok"
    assert hn_sig.data["matched_count"] == 1
    assert "https://news.ycombinator.com/item?id=424242" in hn_sig.observed_urls


@pytest.mark.asyncio
async def test_runner_isolates_crashing_signal(test_settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.enrichers import runner

    async def boom(*args, **kwargs):
        raise RuntimeError("boom!")

    async def ok_sig(ref: str, key: str):
        from app.enrichers.base import SignalResult

        return SignalResult(ref, key, "mock", "ok", "https://acme.ai", "ok")

    monkeypatch.setattr(runner, "enrich_playwright_site", lambda ctx, s: ok_sig("SIG-1", "playwright_site"))
    monkeypatch.setattr(runner, "enrich_ats_hiring", boom)
    monkeypatch.setattr(runner, "enrich_github_public", lambda ctx, s, client=None: ok_sig("SIG-3", "github_public"))
    monkeypatch.setattr(runner, "enrich_huggingface_public", lambda ctx, s, client=None: ok_sig("SIG-4", "huggingface_public"))
    monkeypatch.setattr(runner, "enrich_hn_news", lambda ctx, s, client=None: ok_sig("SIG-5", "hn_news"))

    ctx = CompanyContext("c1", "Acme", "https://acme.ai", "acme.ai")
    results = await collect_company_signals(ctx, test_settings)
    by_ref = {r.signal_ref: r for r in results}
    assert len(results) == 5
    assert by_ref["SIG-2"].status == "error"
    assert "boom!" in (by_ref["SIG-2"].error_message or "")
    assert by_ref["SIG-1"].status == "ok"
    assert by_ref["SIG-3"].status == "ok"


async def test_stop_probing_rate_limited_hosts(test_settings):
    hosts = []

    def reply(request):
        hosts.append(request.url.host)
        return httpx.Response(429)

    ctx = CompanyContext("1", "Different Name", "https://alias.example", "alias.example")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        assert (await enrich_ats_hiring(ctx, test_settings, http)).status == "rate_limited"
        assert (await enrich_huggingface_public(ctx, test_settings, http)).status == "rate_limited"
    assert len(hosts) == len(set(hosts)) == 4
