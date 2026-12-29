"""SIG-5: Public Hacker News Algolia API signal (launches, traction, community sentiment)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.utils.normalize import extract_domain, truncate

logger = logging.getLogger(__name__)


def _story_matches_company(hit: dict[str, Any], name_lower: str, domain: str | None) -> bool:
    title = str(hit.get("title") or "").lower()
    url = str(hit.get("url") or "").lower()
    # On shared platforms the article may be about a tenant, not the host.
    if domain in {"github.com", "huggingface.co", "youtube.com", "medium.com"}:
        brand = domain.split(".")[0]
        return bool(re.search(rf"(?<!\w){brand}(?!\w)", title.replace("hugging face", "huggingface")))
    if domain:
        story_domain = extract_domain(url)
        if story_domain and (story_domain == domain or story_domain.endswith("." + domain)):
            return True
        # "Linear" and "Apple" occur in unrelated headlines. A title alone
        # must identify the domain explicitly when the input supplied one.
        return bool(re.search(rf"(?<![\w.-]){re.escape(domain)}(?![\w.-])", title))
    return len(name_lower) >= 4 and bool(re.search(rf"\b{re.escape(name_lower)}\b", title))


async def enrich_hn_news(
    ctx: CompanyContext,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> SignalResult:
    """Search Hacker News public stories via the keyless Algolia API."""
    start = time.monotonic()
    query = ctx.domain or ctx.name
    if not query:
        return SignalResult(
            signal_ref="SIG-5",
            signal_key="hn_news",
            engine="http_hn_algolia_api",
            status="skipped",
            source_url=None,
            summary="No company name or domain available for Hacker News lookup.",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(10.0),
        headers={"User-Agent": settings.http_user_agent, "Accept": "application/json"},
    )
    params = {"query": query, "tags": "story", "hitsPerPage": 12}
    search_url = str(httpx.URL("https://hn.algolia.com/api/v1/search", params=params))

    try:
        resp = await http.get(
            "https://hn.algolia.com/api/v1/search",
            params=params,
        )
        if resp.status_code == 429:
            return SignalResult(
                signal_ref="SIG-5",
                signal_key="hn_news",
                engine="http_hn_algolia_api",
                status="rate_limited",
                source_url=search_url,
                summary="Hacker News Algolia API returned 429 rate limit.",
                error_message="HN API rate limited",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
        if resp.status_code != 200:
            return SignalResult(
                signal_ref="SIG-5",
                signal_key="hn_news",
                engine="http_hn_algolia_api",
                status="error",
                source_url=search_url,
                summary=f"Hacker News Algolia API returned HTTP {resp.status_code}.",
                error_message=f"HTTP {resp.status_code}",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        hits = resp.json().get("hits") or []
        name_lower = ctx.name.strip().lower()
        matched = [h for h in hits if isinstance(h, dict) and _story_matches_company(h, name_lower, ctx.domain)]
        matched.sort(key=lambda h: int(h.get("points") or 0), reverse=True)

        if not matched:
            return SignalResult(
                signal_ref="SIG-5",
                signal_key="hn_news",
                engine="http_hn_algolia_api",
                status="empty",
                source_url=search_url,
                summary=f"No relevant Hacker News story matches found for '{query}'.",
                data={"query": query, "total_raw_hits": len(hits)},
                elapsed_ms=int((time.monotonic() - start) * 1000),
                observed_urls=[search_url],
            )

        stories: list[dict[str, Any]] = []
        observed_urls = [search_url]
        total_points = 0
        for h in matched[:5]:
            oid = h.get("objectID")
            hn_link = f"https://news.ycombinator.com/item?id={oid}" if oid else None
            story_url = h.get("url") or hn_link
            pts = int(h.get("points") or 0)
            total_points += pts
            if hn_link:
                observed_urls.append(hn_link)
            if story_url:
                observed_urls.append(str(story_url))
            stories.append(
                {
                    "title": truncate(h.get("title") or "", 180),
                    "url": story_url,
                    "hn_url": hn_link,
                    "points": pts,
                    "num_comments": int(h.get("num_comments") or 0),
                    "created_at": h.get("created_at"),
                }
            )

        summary = (
            f"Found {len(matched)} matching Hacker News story(ies) ({total_points} combined points across top {len(stories)}). "
            f"Top: '{stories[0]['title']}' ({stories[0]['points']} pts)."
        )
        return SignalResult(
            signal_ref="SIG-5",
            signal_key="hn_news",
            engine="http_hn_algolia_api",
            status="ok",
            source_url=stories[0]["hn_url"] or search_url,
            summary=truncate(summary, 360),
            data={"query": query, "matched_count": len(matched), "top_stories": stories,
                  "matched_by": "domain" if ctx.domain else "name_only"},
            elapsed_ms=int((time.monotonic() - start) * 1000),
            observed_urls=list(dict.fromkeys(observed_urls)),
        )
    except Exception as exc:
        logger.debug("HN signal failed for %s: %s", query, exc)
        return SignalResult(
            signal_ref="SIG-5",
            signal_key="hn_news",
            engine="http_hn_algolia_api",
            status="error",
            source_url=search_url,
            summary=f"Hacker News lookup failed: {truncate(str(exc), 160)}",
            error_message=truncate(str(exc), 300),
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    finally:
        if owns_client:
            await http.aclose()
