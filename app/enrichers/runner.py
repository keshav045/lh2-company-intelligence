"""Fault-isolated runner coordinating Playwright first, then parallel API enrichers."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

import httpx

from app.config import Settings
from app.enrichers.ats_hiring import enrich_ats_hiring
from app.enrichers.base import CompanyContext, SignalResult
from app.enrichers.encyclopedia import enrich_encyclopedia
from app.enrichers.github_public import enrich_github_public
from app.enrichers.hn_news import enrich_hn_news
from app.enrichers.huggingface_public import enrich_huggingface_public
from app.enrichers.playwright_site import enrich_playwright_site


async def _run_with_timeout(
    signal_ref: str,
    signal_key: str,
    engine: str,
    coro_fn: Callable[[], Awaitable[SignalResult]],
    timeout_seconds: int,
) -> SignalResult:
    start = time.monotonic()
    try:
        return await asyncio.wait_for(coro_fn(), timeout=timeout_seconds)
    except TimeoutError:
        return SignalResult(
            signal_ref=signal_ref,
            signal_key=signal_key,
            engine=engine,
            status="error",
            source_url=None,
            summary=f"Signal timed out after {timeout_seconds}s.",
            error_message=f"Timeout after {timeout_seconds}s",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    except Exception as exc:
        return SignalResult(
            signal_ref=signal_ref,
            signal_key=signal_key,
            engine=engine,
            status="error",
            source_url=None,
            summary=f"Signal failed unexpectedly: {exc}",
            error_message=str(exc)[:400],
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )


async def collect_company_signals(ctx: CompanyContext, settings: Settings) -> list[SignalResult]:
    """Run SIG-1 (Playwright) first to harvest links, then run SIG-2..5 concurrently."""
    sig1 = await _run_with_timeout(
        "SIG-1",
        "playwright_site",
        "playwright_chromium",
        lambda: enrich_playwright_site(ctx, settings),
        timeout_seconds=settings.signal_timeout_seconds + 15,
    )

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(12.0),
        headers={"User-Agent": settings.http_user_agent},
        follow_redirects=False,
    ) as client:
        secondary = await asyncio.gather(
            _run_with_timeout(
                "SIG-2",
                "ats_hiring",
                "http_public_ats_api",
                lambda: enrich_ats_hiring(ctx, settings, client=client),
                settings.signal_timeout_seconds,
            ),
            _run_with_timeout(
                "SIG-3",
                "github_public",
                "http_github_rest_api",
                lambda: enrich_github_public(ctx, settings, client=client),
                settings.signal_timeout_seconds,
            ),
            _run_with_timeout(
                "SIG-4",
                "huggingface_public",
                "http_huggingface_hub_api",
                lambda: enrich_huggingface_public(ctx, settings, client=client),
                settings.signal_timeout_seconds,
            ),
            _run_with_timeout(
                "SIG-5",
                "hn_news",
                "http_hn_algolia_api",
                lambda: enrich_hn_news(ctx, settings, client=client),
                settings.signal_timeout_seconds,
            ),
        )

    needs_profile = (
        settings.fit_profile == "software" and sig1.status in {"ok", "blocked"}
    ) or (settings.fit_profile == "b2b" and sig1.status == "blocked")
    if needs_profile:
        secondary.append(await _run_with_timeout(
            "SIG-6", "encyclopedia", "playwright_chromium",
            lambda: enrich_encyclopedia(ctx, settings), min(28, settings.signal_timeout_seconds),
        ))
    return [sig1, *secondary]
