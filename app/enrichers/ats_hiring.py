"""SIG-2: Public ATS hiring signal (Greenhouse, Lever, Ashby read-only JSON APIs)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.utils.normalize import guess_org_slugs, truncate

logger = logging.getLogger(__name__)

_AI_ROLE_RE = re.compile(
    r"\b(ai|ml|machine learning|llm|research scientist|research engineer|post[- ]?training|"
    r"rlhf|reinforcement learning|eval|evaluation|benchmark|data scientist|nlp|foundation model|"
    r"applied scientist|fine[- ]?tuning|agent)\b",
    re.I,
)
_DATA_ROLE_RE = re.compile(
    r"\b(data engineer|data quality|annotation|labeling|curator|domain expert|taxonomy|"
    r"dataset|corpus|knowledge graph|mlops|data platform|data infra)\b",
    re.I,
)


def _board_identity(link: str) -> tuple[str, str] | None:
    try:
        u = urlsplit(link)
        provider = {
            "boards.greenhouse.io": "greenhouse", "job-boards.greenhouse.io": "greenhouse",
            "jobs.lever.co": "lever", "jobs.ashbyhq.com": "ashby",
        }.get(u.hostname or "")
    except ValueError:
        return None
    slug = u.path.strip("/").split("/")[0].lower()
    if provider and u.scheme in {"http", "https"} and re.fullmatch("[a-z0-9_.-]+", slug):
        return provider, slug
    return None


def _extract_ats_targets(discovered_links: list[str], name: str, domain: str | None) -> list[tuple[str, str]]:
    """Build ordered (provider, slug) candidates from discovered links first, then guesses."""
    targets: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(provider: str, slug: str) -> None:
        cleaned = slug.strip().lower().strip("/")
        if cleaned and (provider, cleaned) not in seen:
            seen.add((provider, cleaned))
            targets.append((provider, cleaned))

    for link in discovered_links:
        if pair := _board_identity(link):
            _add(*pair)

    for slug in guess_org_slugs(name, domain)[:2]:
        _add("ashby", slug)
        _add("greenhouse", slug)
        _add("lever", slug)

    return targets[:8]


def _parse_jobs(provider: str, slug: str, payload: Any) -> dict[str, Any]:
    titles: list[str] = []
    locations: list[str] = []

    if provider == "greenhouse" and isinstance(payload, dict):
        board_url = f"https://boards.greenhouse.io/{slug}"
        for job in payload.get("jobs") or []:
            if isinstance(job, dict) and job.get("title"):
                titles.append(str(job["title"]).strip())
                loc = (job.get("location") or {}).get("name")
                if loc:
                    locations.append(str(loc).strip())
    elif provider == "lever" and isinstance(payload, list):
        board_url = f"https://jobs.lever.co/{slug}"
        for job in payload:
            if isinstance(job, dict) and job.get("text"):
                titles.append(str(job["text"]).strip())
                loc = (job.get("categories") or {}).get("location")
                if loc:
                    locations.append(str(loc).strip())
    elif provider == "ashby" and isinstance(payload, dict):
        board_url = f"https://jobs.ashbyhq.com/{slug}"
        for job in payload.get("jobs") or []:
            if isinstance(job, dict) and job.get("title"):
                titles.append(str(job["title"]).strip())
                loc = job.get("location")
                if loc:
                    locations.append(str(loc).strip())
    else:
        return {"total_roles": 0, "board_url": None, "titles": []}

    ai_roles = [t for t in titles if _AI_ROLE_RE.search(t)]
    data_roles = [t for t in titles if _DATA_ROLE_RE.search(t)]
    unique_locs = list(dict.fromkeys(locations))[:6]

    return {
        "provider": provider,
        "slug": slug,
        "board_url": board_url,
        "total_roles": len(titles),
        "ai_ml_roles_count": len(ai_roles),
        "data_roles_count": len(data_roles),
        "sample_ai_roles": ai_roles[:8],
        "sample_data_roles": data_roles[:6],
        "sample_all_roles": titles[:8],
        "locations": unique_locs,
    }


def _endpoint_for(provider: str, slug: str) -> str:
    if provider == "greenhouse":
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    if provider == "lever":
        return f"https://api.lever.co/v0/postings/{slug}?mode=json"
    return f"https://api.ashbyhq.com/posting-api/job-board/{slug}"


async def enrich_ats_hiring(
    ctx: CompanyContext,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> SignalResult:
    """Query public Greenhouse/Lever/Ashby job boards for AI/ML/Data hiring signals."""
    start = time.monotonic()
    targets = _extract_ats_targets(ctx.discovered_ats_links, ctx.name, ctx.domain)
    if not targets:
        return SignalResult(
            signal_ref="SIG-2",
            signal_key="ats_hiring",
            engine="http_public_ats_api",
            status="empty",
            source_url=None,
            summary="No public ATS board candidates available.",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(10.0),
        headers={"User-Agent": settings.http_user_agent, "Accept": "application/json"},
        follow_redirects=False,
    )

    rate_limited: set[str] = set()
    try:
        for provider, slug in targets:
            if provider in rate_limited:
                continue
            url = _endpoint_for(provider, slug)
            try:
                resp = await http.get(url)
            except Exception as exc:
                logger.debug("ATS probe failed for %s/%s: %s", provider, slug, exc)
                continue

            if resp.status_code == 429:
                rate_limited.add(provider)
                continue
            if resp.status_code != 200:
                continue

            try:
                parsed = _parse_jobs(provider, slug, resp.json())
            except Exception:
                continue

            if parsed.get("total_roles", 0) > 0:
                linked = next((link for link in ctx.discovered_ats_links if _board_identity(link) == (provider, slug)), None)
                if linked:
                    parsed["verification_link"] = linked
                    parsed["link_source"] = ctx.ats_link_sources.get(linked)
                parsed["matched_by"] = "site_link" if linked else "slug_guess"
                board_url = parsed["board_url"]
                summary = (
                    f"{provider.capitalize()} board '{slug}' lists {parsed['total_roles']} open role(s), "
                    f"including {parsed['ai_ml_roles_count']} AI/ML/research and {parsed['data_roles_count']} data/eval role(s)."
                )
                return SignalResult(
                    signal_ref="SIG-2",
                    signal_key="ats_hiring",
                    engine="http_public_ats_api",
                    status="ok",
                    source_url=board_url,
                    summary=truncate(summary, 360),
                    data=parsed,
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                    observed_urls=[board_url],
                )

        if rate_limited:
            return SignalResult(
                signal_ref="SIG-2",
                signal_key="ats_hiring",
                engine="http_public_ats_api",
                status="rate_limited",
                source_url=None,
                summary="Public ATS API returned 429 rate limit during lookup.",
                error_message="ATS rate limit encountered",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        return SignalResult(
            signal_ref="SIG-2",
            signal_key="ats_hiring",
            engine="http_public_ats_api",
            status="empty",
            source_url=ctx.discovered_careers_urls[0] if ctx.discovered_careers_urls else None,
            summary=f"No active public Greenhouse, Lever, or Ashby board matched {len(targets)} candidate slug(s).",
            data={"checked_targets": [f"{p}:{s}" for p, s in targets]},
            elapsed_ms=int((time.monotonic() - start) * 1000),
            observed_urls=ctx.discovered_careers_urls[:1],
        )
    finally:
        if owns_client:
            await http.aclose()
