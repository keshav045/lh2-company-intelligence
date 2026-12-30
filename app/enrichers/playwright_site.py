"""SIG-1: Real browser automation enricher using Playwright headless Chromium.

Loads public pages only, respects anti-bot/CAPTCHA/login walls without bypassing them,
discovers JS-rendered links (product/pricing/research/careers/GitHub/Hugging Face/ATS),
and uses low-memory flags tuned for free-tier containers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any
from urllib.parse import urljoin, urlparse

from app.config import Settings
from app.enrichers.base import (
    AI_BUILDER_CUES,
    COMMERCIAL_CUES,
    DATA_PARTNER_CUES,
    CompanyContext,
    SignalResult,
    detect_block_or_captcha,
    extract_keyword_hits,
)
from app.utils.normalize import compact_whitespace, extract_domain, truncate
from app.utils.url_safety import UnsafeURLError, validate_public_url

logger = logging.getLogger(__name__)

_SUBPAGE_PRIORITY = [
    ("research", 10),
    ("product", 9),
    ("platform", 9),
    ("pricing", 8),
    ("enterprise", 8),
    ("about", 7),
    ("company", 6),
    ("career", 12),
    ("jobs", 11),
    ("services", 8),
    ("docs", 5),
    ("solutions", 5),
    ("datasets", 10),
    ("data", 8),
    ("evals", 10),
]

_LOW_MEMORY_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-sync",
    "--mute-audio",
    "--no-first-run",
    "--renderer-process-limit=1",
    "--js-flags=--max-old-space-size=128",
]

_STANDARD_ARGS = [
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
]

# A link to a dependency, issue or hosted model is not an organization profile.
_GITHUB_ORG_RE = re.compile(r"^https?://(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/?(?:[?#].*)?$", re.I)
_HF_ORG_RE = re.compile(r"^https?://(?:www\.)?huggingface\.co/([A-Za-z0-9][A-Za-z0-9_.-]*)/?(?:[?#].*)?$", re.I)
_ATS_RE = re.compile(
    r"^https?://(?:boards\.greenhouse\.io|job-boards\.greenhouse\.io|jobs\.lever\.co|jobs\.ashbyhq\.com)/[A-Za-z0-9_.-]+",
    re.I,
)
_IGNORED_GH_PATHS = {
    "features", "pricing", "enterprise", "topics", "collections", "about",
    "login", "signup", "join", "security", "explore", "marketplace", "sponsors",
    "orgs", "apps", "docs", "settings", "site", "contact", "blog",
}
_IGNORED_HF_PATHS = {
    "models", "datasets", "spaces", "docs", "pricing", "blog", "papers", "enterprise",
    "login", "join", "organizations", "tasks", "storage", "chat", "containers",
    "inference", "endpoints", "settings", "security", "changelog", "posts", "learn",
    "collections", "pro", "hardware", "jobs", "brand", "careers", "support",
}


def _score_internal_link(url: str, anchor_text: str, base_domain: str) -> int:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return 0
    link_domain = extract_domain(url)
    if link_domain != base_domain:
        return 0
    path = parsed.path.lower()
    if any(ext in path for ext in (".pdf", ".png", ".jpg", ".svg", ".zip", ".xml", ".css", ".js")):
        return 0
    if any(skip in path for skip in ("/privacy", "/terms", "/cookie", "/legal", "/login", "/signup", "/blog/")):
        return 0
    if path in {"", "/"}:
        return 0
    if path.count("/") > 3:
        return 0

    combined = f"{path} {anchor_text.lower()}"
    best = 0
    for kw, weight in _SUBPAGE_PRIORITY:
        if kw in combined:
            best = max(best, weight)
    return best


def _extract_external_hints(links: list[dict[str, str]]) -> dict[str, list[str]]:
    gh_orgs: list[str] = []
    hf_orgs: list[str] = []
    ats_links: list[str] = []
    careers_urls: list[str] = []

    for item in links:
        href = (item.get("href") or "").strip()
        text = (item.get("text") or "").lower()
        if not href.startswith(("http://", "https://")):
            continue

        gh_match = _GITHUB_ORG_RE.match(href)
        if gh_match:
            slug = gh_match.group(1)
            if slug.lower() not in _IGNORED_GH_PATHS and slug not in gh_orgs:
                gh_orgs.append(slug)

        hf_match = _HF_ORG_RE.match(href)
        if hf_match:
            slug = hf_match.group(1)
            if slug.lower() not in _IGNORED_HF_PATHS and slug not in hf_orgs:
                hf_orgs.append(slug)

        if _ATS_RE.match(href) and href not in ats_links:
            ats_links.append(href)

        if ("career" in href.lower() or "jobs" in href.lower() or "careers" in text or "we're hiring" in text) and href not in careers_urls:
            careers_urls.append(href)

    return {
        "github_orgs": gh_orgs[:3],
        "hf_orgs": hf_orgs[:3],
        "ats_links": ats_links[:3],
        "careers_urls": careers_urls[:3],
    }


async def _extract_page_snapshot(page: Any, target_url: str, timeout_ms: int) -> dict[str, Any]:
    response = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
    # Brief settle for client-side React/Next/Vue hydration without hanging on polling requests
    await page.wait_for_timeout(1200)

    status = response.status if response is not None else None
    final_url = page.url
    title = compact_whitespace(await page.title())
    html_sample = await page.content()

    extracted = await page.evaluate(
        """() => {
            const meta = (sel) => {
                const el = document.querySelector(sel);
                return el ? (el.getAttribute('content') || '').trim() : '';
            };
            const headings = Array.from(document.querySelectorAll('h1, h2'))
                .map(h => (h.innerText || '').trim())
                .filter(Boolean)
                .slice(0, 12);
            const links = Array.from(document.querySelectorAll('a[href],iframe[src]'))
                .map(a => ({ href: a.href || a.src, text: (a.innerText || '').trim().slice(0, 80) }))
                .filter(l => l.href && !l.href.startsWith('javascript:') && !l.href.startsWith('mailto:'))
                .slice(0, 500);
            const bodyText = document.body ? (document.body.innerText || '') : '';
            return {
                meta_description: meta('meta[name="description"]') || meta('meta[property="og:description"]'),
                og_title: meta('meta[property="og:title"]'),
                description: Array.from(document.querySelectorAll('main p, article p, [role="main"] p, p'))
                    .filter(p => !p.closest('nav, footer, header') && p.innerText.trim().length > 65)
                    .slice(0, 4).map(p => p.innerText.trim()).join(' ').slice(0, 800),
                headings,
                links,
                body_text: bodyText.slice(0, 12000),
                scripts_count: document.querySelectorAll('script').length,
            };
        }"""
    )

    body_text = compact_whitespace(extracted.get("body_text", ""))
    # Script-heavy login walls can have very little visible text.
    block_reason = detect_block_or_captcha(title, body_text, status)
    if not block_reason and len(body_text) < 2500:
        block_reason = detect_block_or_captcha(title, html_sample, status)

    return {
        "requested_url": target_url,
        "final_url": final_url,
        "http_status": status,
        "title": title,
        "meta_description": compact_whitespace(extracted.get("meta_description", "")),
        "description": compact_whitespace(extracted.get("description")),
        "og_title": compact_whitespace(extracted.get("og_title", "")),
        "headings": [compact_whitespace(h) for h in extracted.get("headings", []) if compact_whitespace(h)],
        "links": extracted.get("links", []),
        "body_excerpt": truncate(body_text, 2200),
        "full_text": body_text,
        "rendered_chars": len(body_text),
        "scripts_count": int(extracted.get("scripts_count", 0)),
        "block_reason": block_reason,
    }


@contextlib.asynccontextmanager
async def public_page(settings: Settings):
    """Open one routed page, validating every redirect and subresource."""
    from playwright.async_api import async_playwright

    browser = context = None
    try:
        async with async_playwright() as p:
            if settings.browser_ws_endpoint.strip():
                browser = await p.chromium.connect(settings.browser_ws_endpoint.strip(), timeout=settings.browser_timeout_ms)
                engine_name = "playwright_chromium_remote"
            else:
                args = _LOW_MEMORY_ARGS if settings.browser_low_memory_mode else _STANDARD_ARGS
                browser = await p.chromium.launch(headless=True, args=args)
                engine_name = "playwright_chromium"

            context = await browser.new_context(
                user_agent=settings.http_user_agent,
                viewport={"width": 1280, "height": 720},
                java_script_enabled=True,
                ignore_https_errors=False,
                accept_downloads=False,
                service_workers="block",
            )

            # Abort heavy assets to keep RAM low and avoid slow CDN waits
            async def _route_handler(route: Any) -> None:
                req = route.request
                if req.method not in {"GET", "HEAD"} or req.resource_type in {"image", "media", "font", "stylesheet"}:
                    await route.abort()
                    return
                try:
                    await asyncio.to_thread(validate_public_url, req.url, settings.allow_private_urls_for_testing)
                except UnsafeURLError:
                    await route.abort()
                    return
                # Handle redirects one hop at a time so each target goes through
                # URL validation before Chromium can request it.
                try:
                    response = await route.fetch(max_redirects=0, timeout=settings.browser_timeout_ms)
                    try:
                        await route.fulfill(response=response)
                    finally:
                        await response.dispose()
                except Exception:
                    with contextlib.suppress(Exception):
                        await route.abort()

            await context.route("**/*", _route_handler)
            async def _close_socket(socket: Any) -> None:
                await socket.close()

            await context.route_web_socket("**/*", _close_socket)

            page = await context.new_page()
            try:
                yield page, engine_name
            finally:
                # Drain active route callbacks before Playwright stops its
                # connection. Never resume normal routing on a live page.
                with contextlib.suppress(Exception):
                    await page.close()
                    await asyncio.wait_for(context.unroute_all(behavior="wait"), timeout=1.5)
    finally:
        if context is not None:
            with contextlib.suppress(Exception):
                await context.close()
        if browser is not None:
            with contextlib.suppress(Exception):
                await browser.close()


async def enrich_playwright_site(ctx: CompanyContext, settings: Settings) -> SignalResult:
    """Crawl public company pages using real Playwright headless Chromium."""
    start = time.monotonic()

    if settings.browser_mode.lower() == "disabled":
        return SignalResult(
            signal_ref="SIG-1",
            signal_key="playwright_site",
            engine="playwright_chromium",
            status="skipped",
            source_url=ctx.website_url,
            summary="Browser automation disabled via BROWSER_MODE=disabled.",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    if not ctx.website_url:
        return SignalResult(
            signal_ref="SIG-1",
            signal_key="playwright_site",
            engine="playwright_chromium",
            status="skipped",
            source_url=None,
            summary="No website URL provided for company; browser crawl skipped.",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    try:
        safe_url = await asyncio.to_thread(validate_public_url, ctx.website_url, settings.allow_private_urls_for_testing)
    except UnsafeURLError as exc:
        return SignalResult(
            signal_ref="SIG-1",
            signal_key="playwright_site",
            engine="playwright_chromium",
            status="error",
            source_url=ctx.website_url,
            summary=f"URL rejected by safety check: {exc}",
            error_message=str(exc),
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    pages_data: list[dict[str, Any]] = []
    observed_urls: list[str] = []

    try:
        async with public_page(settings) as (page, engine_name):
            home = await _extract_page_snapshot(page, safe_url, settings.browser_timeout_ms)

            # Check if homepage hit anti-bot/CAPTCHA/login wall
            if home["block_reason"]:
                home["final_url"] = home["final_url"].split("?", 1)[0]
                observed_urls.append(home["final_url"])
                status = "rate_limited" if home["http_status"] == 429 else "blocked"
                return SignalResult(
                    signal_ref="SIG-1",
                    signal_key="playwright_site",
                    engine=engine_name,
                    status=status,
                    source_url=home["final_url"],
                    summary=f"Browser reached {home['final_url']} but stopped cleanly: {home['block_reason']}.",
                    data={
                        "http_status": home["http_status"],
                        "title": home["title"],
                        "block_reason": home["block_reason"],
                        "rendered_chars": home["rendered_chars"],
                    },
                    error_message=home["block_reason"],
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    observed_urls=observed_urls,
                )

            if home["http_status"] is None or home["http_status"] >= 400:
                raise RuntimeError(f"Homepage returned HTTP {home['http_status'] or 'no response'}")
            pages_data.append(home)
            observed_urls.append(home["final_url"])

            # Harvest cross-signal links from JS-rendered DOM
            all_links = list(home["links"])
            base_domain = extract_domain(home["final_url"]) or ctx.domain or ""
            # An expired domain may now land on a different business. Keep the
            # redirect for review, but do not score that business as the input.
            if ctx.domain and not (
                base_domain == ctx.domain
                or base_domain.endswith("." + ctx.domain)
                or ctx.domain.endswith("." + base_domain)
            ):
                return SignalResult(
                    signal_ref="SIG-1", signal_key="playwright_site", engine=engine_name,
                    status="empty", source_url=safe_url, observed_urls=observed_urls,
                    summary="Website redirected to a different domain. Verify the current company URL.",
                    data={"redirect_domain": base_domain, "matched_by": "unconfirmed_redirect"},
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                )

            # Pick up to N highest-value same-origin public subpages
            subpage_candidates: list[tuple[int, str]] = []
            seen_sub_urls = {home["final_url"].rstrip("/"), safe_url.rstrip("/")}
            for link in home["links"]:
                try:
                    abs_url = urljoin(home["final_url"], link.get("href", ""))
                except ValueError:
                    continue
                cleaned = abs_url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
                if cleaned in seen_sub_urls:
                    continue
                score = _score_internal_link(cleaned, link.get("text", ""), base_domain)
                if score > 0:
                    seen_sub_urls.add(cleaned)
                    subpage_candidates.append((score, cleaned))

            subpage_candidates.sort(key=lambda item: item[0], reverse=True)
            for index in range(settings.browser_max_subpages):
                if not subpage_candidates:
                    break
                _, sub_url = subpage_candidates.pop(0)
                try:
                    # Reserve time for closing Chromium so a slow optional
                    # navigation cannot discard a successful home snapshot.
                    remaining = settings.signal_timeout_seconds + 2 - (time.monotonic() - start)
                    if remaining < 3:
                        break
                    async with asyncio.timeout(min(remaining, 12)):
                        await asyncio.to_thread(validate_public_url, sub_url, settings.allow_private_urls_for_testing)
                        sub_snap = await _extract_page_snapshot(page, sub_url, min(settings.browser_timeout_ms, 10000))
                    if extract_domain(sub_snap["final_url"]) != base_domain:
                        continue
                    if not sub_snap["block_reason"] and (sub_snap["http_status"] or 500) < 400 and sub_snap["rendered_chars"] >= 80:
                        pages_data.append(sub_snap)
                        observed_urls.append(sub_snap["final_url"])
                        all_links.extend(sub_snap["links"])
                        # Some careers indexes link to internal openings before
                        # an external application. Follow one such page within
                        # the same crawl budget and retain the referring URL.
                        if index == 0 and re.search(r"/(?:careers?|jobs)(?:/|$)", sub_url):
                            for link in sub_snap["links"]:
                                job = link.get("href", "").split("#", 1)[0].split("?", 1)[0].rstrip("/")
                                if (job != sub_url and job.startswith(sub_url + "/")
                                        and extract_domain(job) == base_domain
                                        and not re.search(r"\.(pdf|zip|png|jpg)$", job, re.I)):
                                    subpage_candidates.insert(0, (12, job))
                                    break
                except Exception as sub_exc:
                    logger.debug("Subpage crawl skipped (%s): %s", sub_url, sub_exc)

            # Only the submitted company's own pages can establish board ownership.
            if base_domain != ctx.domain:
                all_links = []
            else:
                for document in pages_data:
                    for link in _extract_external_hints(document["links"])["ats_links"]:
                        ctx.ats_link_sources[link] = document["final_url"]
            hints = _extract_external_hints(all_links)
            ctx.discovered_github_orgs.extend(x for x in hints["github_orgs"] if x not in ctx.discovered_github_orgs)
            ctx.discovered_hf_orgs.extend(x for x in hints["hf_orgs"] if x not in ctx.discovered_hf_orgs)
            ctx.discovered_ats_links.extend(x for x in hints["ats_links"] if x not in ctx.discovered_ats_links)
            ctx.discovered_careers_urls.extend(x for x in hints["careers_urls"] if x not in ctx.discovered_careers_urls)

            combined_text = "\n".join(
                [p["title"] + " " + p["meta_description"] + " " + " ".join(p["headings"]) + " " + p["full_text"] for p in pages_data]
            )
            ai_cues = extract_keyword_hits(combined_text, AI_BUILDER_CUES)
            data_cues = extract_keyword_hits(combined_text, DATA_PARTNER_CUES)
            commercial_cues = extract_keyword_hits(combined_text, COMMERCIAL_CUES)

            pages_summary = [
                {
                    "url": p["final_url"],
                    "http_status": p["http_status"],
                    "title": p["title"],
                    "meta_description": p["meta_description"],
                    "description": p["description"],
                    "headings": p["headings"][:6],
                    "excerpt": p["body_excerpt"][:1200],
                    "rendered_chars": p["rendered_chars"],
                    "scripts_count": p["scripts_count"],
                }
                for p in pages_data
            ]

            total_chars = sum(p["rendered_chars"] for p in pages_data)
            status = "ok" if total_chars >= 60 else "empty"
            summary = (
                f"Playwright Chromium rendered {len(pages_data)} page(s) ({total_chars} chars). "
                f"Title: '{home['title']}'. "
                f"AI cues: {len(ai_cues)} ({', '.join(ai_cues[:4]) or 'none'}). "
                f"Data cues: {len(data_cues)} ({', '.join(data_cues[:4]) or 'none'})."
            )

            return SignalResult(
                signal_ref="SIG-1",
                signal_key="playwright_site",
                engine=engine_name,
                status=status,
                source_url=home["final_url"],
                summary=truncate(summary, 420),
                data={
                    "title": home["title"],
                    "meta_description": home["meta_description"],
                    "http_status": home["http_status"],
                    "pages_visited": len(pages_data),
                    "total_rendered_chars": total_chars,
                    "pages": pages_summary,
                    "ai_builder_cues": ai_cues,
                    "data_partner_cues": data_cues,
                    "commercial_cues": commercial_cues,
                    "discovered_links": hints,
                },
                elapsed_ms=int((time.monotonic() - start) * 1000),
                observed_urls=list(dict.fromkeys(observed_urls)),
            )

    except Exception as exc:
        # Remote browser errors may contain the WebSocket connection URL.
        reason = f"Browser crawl failed ({type(exc).__name__})."
        logger.warning("%s", reason)
        return SignalResult(
            signal_ref="SIG-1",
            signal_key="playwright_site",
            engine="playwright_chromium",
            status="error",
            source_url=safe_url,
            summary=reason,
            error_message=reason,
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
