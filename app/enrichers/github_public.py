"""SIG-3: Public GitHub REST API signal (org activity, stars, AI/ML/eval/dataset repos)."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.utils.normalize import extract_domain, guess_org_slugs, truncate

logger = logging.getLogger(__name__)

_ML_TOPIC_KEYWORDS = {
    "llm", "ai", "ml", "machine-learning", "deep-learning", "eval", "evals", "evaluation",
    "benchmark", "rl", "rlhf", "reinforcement-learning", "dataset", "datasets", "fine-tuning",
    "agents", "agentic", "transformers", "pytorch", "inference", "nlp", "rag",
}


def _headers(settings: Settings) -> dict[str, str]:
    headers = {
        "User-Agent": settings.http_user_agent,
        "Accept": "application/vnd.github+json",
    }
    if settings.github_token.strip():
        headers["Authorization"] = f"Bearer {settings.github_token.strip()}"
    return headers


def _is_ml_repo(repo: dict[str, Any]) -> bool:
    topics = {str(t).lower() for t in (repo.get("topics") or [])}
    if topics & _ML_TOPIC_KEYWORDS:
        return True
    blob = f"{repo.get('name') or ''} {repo.get('description') or ''}".lower()
    words = blob.replace("-", " ").replace("_", " ")
    return any(re.search(rf"\b{re.escape(kw.replace('-', ' '))}\b", words) for kw in _ML_TOPIC_KEYWORDS)


def _blog_matches_domain(blog: str | None, domain: str | None) -> bool:
    if not blog or not domain:
        return True  # No domain to contradict
    blog_domain = extract_domain(blog)
    return bool(blog_domain and (blog_domain == domain or domain.endswith("." + blog_domain) or blog_domain.endswith("." + domain)))


async def enrich_github_public(
    ctx: CompanyContext,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> SignalResult:
    """Fetch public GitHub organization and repository engineering signals."""
    start = time.monotonic()
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(10.0), headers=_headers(settings))

    candidates = list(dict.fromkeys(ctx.discovered_github_orgs + guess_org_slugs(ctx.name, ctx.domain)))
    discovered_set = {s.lower() for s in ctx.discovered_github_orgs}
    if ctx.domain == "github.com":
        candidates = ["github"]

    try:
        org_data: dict[str, Any] | None = None
        matched_login: str | None = None

        for slug in candidates[:4]:
            try:
                resp = await http.get(f"https://api.github.com/orgs/{slug}", headers=_headers(settings))
            except Exception as exc:
                logger.debug("GitHub org lookup failed for %s: %s", slug, exc)
                continue

            if resp.status_code == 429 or (resp.status_code == 403 and resp.headers.get("X-RateLimit-Remaining") == "0"):
                return SignalResult(
                    signal_ref="SIG-3",
                    signal_key="github_public",
                    engine="http_github_rest_api",
                    status="rate_limited",
                    source_url=f"https://github.com/{slug}",
                    summary="GitHub REST API rate limit reached (set GITHUB_TOKEN to raise limit to 5,000/hr).",
                    error_message="GitHub API rate limit reached",
                    elapsed_ms=int((time.monotonic() - start) * 1000),
                )

            if resp.status_code != 200:
                continue

            candidate = resp.json()
            # A linked partner's profile can explicitly belong to another site.
            blog = (candidate.get("blog") or "").strip()
            if blog and ctx.domain and not _blog_matches_domain(blog, ctx.domain):
                continue
            if slug.lower() not in discovered_set and ctx.domain and not blog:
                continue

            org_data = candidate
            matched_login = candidate.get("login") or slug
            break

        if not org_data or not matched_login:
            return SignalResult(
                signal_ref="SIG-3",
                signal_key="github_public",
                engine="http_github_rest_api",
                status="empty",
                source_url=None,
                summary=f"No verified public GitHub organization matched candidate slug(s): {', '.join(candidates[:4])}.",
                data={"checked_slugs": candidates[:4]},
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        org_url = org_data.get("html_url") or f"https://github.com/{matched_login}"
        repos_resp = await http.get(
            f"https://api.github.com/orgs/{matched_login}/repos",
            params={"sort": "pushed", "per_page": 15, "type": "public"},
            headers=_headers(settings),
        )
        if repos_resp.status_code != 200:
            limited = repos_resp.status_code == 429 or (
                repos_resp.status_code == 403 and repos_resp.headers.get("X-RateLimit-Remaining") == "0"
            )
            return SignalResult(
                "SIG-3", "github_public", "http_github_rest_api",
                "rate_limited" if limited else "error", org_url,
                "GitHub repository activity could not be verified.",
                error_message=f"HTTP {repos_resp.status_code} on repository lookup",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )
        repos_list = repos_resp.json()
        if not isinstance(repos_list, list):
            raise ValueError("Unexpected repository response")

        top_repos = sorted(repos_list, key=lambda r: int(r.get("stargazers_count") or 0), reverse=True)[:5]
        ml_repos = [r for r in repos_list if _is_ml_repo(r)]
        languages = list(dict.fromkeys([str(r["language"]) for r in repos_list if r.get("language")]))[:6]
        total_stars_sampled = sum(int(r.get("stargazers_count") or 0) for r in repos_list)
        observed_urls = [org_url] + [str(r["html_url"]) for r in top_repos if r.get("html_url")]

        data = {
            "org_login": matched_login,
            "matched_by": "site_link" if matched_login.lower() in discovered_set else (
                "domain" if ctx.domain and org_data.get("blog") else "slug_guess"
            ),
            "org_url": org_url,
            "description": truncate(org_data.get("description") or "", 240),
            "blog": org_data.get("blog") or "",
            "public_repos": int(org_data.get("public_repos") or 0),
            "followers": int(org_data.get("followers") or 0),
            "sampled_repos_count": len(repos_list),
            "sampled_stars_total": total_stars_sampled,
            "ml_repos_count": len(ml_repos),
            "languages": languages,
            "top_repos": [
                {
                    "name": r.get("name"),
                    "url": r.get("html_url"),
                    "stars": int(r.get("stargazers_count") or 0),
                    "language": r.get("language"),
                    "description": truncate(r.get("description") or "", 140),
                    "pushed_at": r.get("pushed_at"),
                }
                for r in top_repos
            ],
        }

        summary = (
            f"GitHub org '{matched_login}': {data['public_repos']} public repo(s), "
            f"{data['sampled_stars_total']} star(s) across {len(repos_list)} recent repo(s), "
            f"{len(ml_repos)} AI/ML/eval/dataset repo(s). Languages: {', '.join(languages[:4]) or 'n/a'}."
        )
        return SignalResult(
            signal_ref="SIG-3",
            signal_key="github_public",
            engine="http_github_rest_api",
            status="ok",
            source_url=org_url,
            summary=truncate(summary, 380),
            data=data,
            elapsed_ms=int((time.monotonic() - start) * 1000),
            observed_urls=observed_urls,
        )
    except Exception as exc:
        return SignalResult(
            signal_ref="SIG-3",
            signal_key="github_public",
            engine="http_github_rest_api",
            status="error",
            source_url=None,
            summary=f"GitHub signal lookup failed: {truncate(str(exc), 160)}",
            error_message=truncate(str(exc), 300),
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    finally:
        if owns_client:
            await http.aclose()
