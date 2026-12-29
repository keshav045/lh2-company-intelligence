"""Independent business description. Discard ambiguous title matches."""

from __future__ import annotations

import time
from urllib.parse import quote

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.enrichers.playwright_site import _extract_page_snapshot, public_page
from app.utils.normalize import compact_whitespace, extract_domain


async def enrich_encyclopedia(ctx: CompanyContext, settings: Settings) -> SignalResult:
    start = time.monotonic()
    title = quote(compact_whitespace(ctx.name).replace(" ", "_"), safe="")
    url = f"https://en.wikipedia.org/wiki/{title}"
    result = SignalResult(
        "SIG-6", "encyclopedia", "playwright_chromium", "empty", url,
        "No public profile verified against the supplied domain.",
    )
    if not ctx.domain or settings.browser_mode == "disabled":
        result.status = "skipped"
        return result

    async with public_page(settings) as (page, engine):
        result.engine = engine
        for attempt in range(2):
            snapshot = await _extract_page_snapshot(page, url, min(10000, settings.browser_timeout_ms))
            result.source_url = snapshot["final_url"]
            result.observed_urls.append(snapshot["final_url"])
            if snapshot["block_reason"]:
                result.status = "blocked"
                result.error_message = result.summary = snapshot["block_reason"]
                break
            if snapshot["http_status"] != 200 or extract_domain(page.url) != "en.wikipedia.org":
                break
            # Require a matching official link from the infobox, not a mention
            # or a citation in the body of an unrelated article.
            links = await page.locator("table.infobox a.external[href]").evaluate_all(
                "a => a.map(x => x.href)"
            )
            official = next((v for v in links if extract_domain(v) == ctx.domain), None)
            if official:
                paragraphs = await page.locator(".mw-parser-output > p, .mw-parser-output > section > p").all_inner_texts()
                lead = next((compact_whitespace(t) for t in paragraphs if len(t.strip()) > 80), "")
                if lead:
                    result.status = "ok"
                    result.summary = f"Public company profile links to {ctx.domain}."
                    result.data = {"description": lead[:900], "official_link": official, "matched_by": "domain"}
                break
            if attempt or not snapshot["title"].lower().startswith(ctx.name.strip().lower()):
                break
            # A disambiguation page can link to a company-specific article.
            related = next((
                link["href"] for link in snapshot["links"]
                if link["text"].casefold().startswith(ctx.name.strip().casefold())
                and any(w in link["text"].casefold() for w in ("company", "corporation", "software"))
                and link["href"].startswith("https://en.wikipedia.org/wiki/")
                and link["href"] != page.url
            ), None)
            if not related:
                break
            url = related
    result.elapsed_ms = int((time.monotonic() - start) * 1000)
    return result
