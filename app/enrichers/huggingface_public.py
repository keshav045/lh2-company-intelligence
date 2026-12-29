"""SIG-4: Public Hugging Face Hub API signal (open models, datasets, downloads)."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from app.config import Settings
from app.enrichers.base import CompanyContext, SignalResult
from app.utils.normalize import guess_org_slugs, truncate

logger = logging.getLogger(__name__)


async def enrich_huggingface_public(
    ctx: CompanyContext,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> SignalResult:
    """Check Hugging Face Hub for public models and datasets published by the company."""
    start = time.monotonic()
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=httpx.Timeout(10.0),
        headers={"User-Agent": settings.http_user_agent, "Accept": "application/json"},
    )

    guesses = guess_org_slugs(ctx.name, ctx.domain)
    aliases = {s.lower().replace("-", "") for s in guesses}
    linked = [s for s in ctx.discovered_hf_orgs if s.lower().replace("-", "") in aliases]
    candidates = list(dict.fromkeys(linked + guesses))
    # On a hosting platform, trending links belong to third parties.
    if ctx.domain == "huggingface.co":
        candidates = ["huggingface"]
    rate_limited = False

    try:
        for slug in candidates[:4]:
            try:
                models_resp = await http.get(
                    "https://huggingface.co/api/models",
                    params={"author": slug, "sort": "downloads", "direction": -1, "limit": 10},
                )
                datasets_resp = await http.get(
                    "https://huggingface.co/api/datasets",
                    params={"author": slug, "sort": "downloads", "direction": -1, "limit": 10},
                )
            except Exception as exc:
                logger.debug("Hugging Face lookup failed for %s: %s", slug, exc)
                continue

            if models_resp.status_code == 429 or datasets_resp.status_code == 429:
                rate_limited = True
                continue

            models: list[dict[str, Any]] = (
                models_resp.json()
                if models_resp.status_code == 200 and isinstance(models_resp.json(), list)
                else []
            )
            datasets: list[dict[str, Any]] = (
                datasets_resp.json()
                if datasets_resp.status_code == 200 and isinstance(datasets_resp.json(), list)
                else []
            )

            models = [item for item in models if str(item.get("id") or item.get("modelId") or "").split("/")[0].casefold() == slug.casefold()]
            datasets = [item for item in datasets if str(item.get("id") or "").split("/")[0].casefold() == slug.casefold()]
            if not models and not datasets:
                continue

            org_url = f"https://huggingface.co/{slug}"
            model_downloads = sum(int(m.get("downloads") or 0) for m in models)
            dataset_downloads = sum(int(d.get("downloads") or 0) for d in datasets)
            observed_urls = [org_url]
            top_models = []
            for m in models[:4]:
                mid = str(m.get("id") or m.get("modelId") or "")
                murl = f"https://huggingface.co/{mid}" if mid else org_url
                observed_urls.append(murl)
                top_models.append(
                    {
                        "id": mid,
                        "url": murl,
                        "downloads": int(m.get("downloads") or 0),
                        "likes": int(m.get("likes") or 0),
                        "pipeline_tag": m.get("pipeline_tag"),
                    }
                )
            top_datasets = []
            for d in datasets[:4]:
                did = str(d.get("id") or "")
                durl = f"https://huggingface.co/datasets/{did}" if did else org_url
                observed_urls.append(durl)
                top_datasets.append(
                    {
                        "id": did,
                        "url": durl,
                        "downloads": int(d.get("downloads") or 0),
                        "likes": int(d.get("likes") or 0),
                    }
                )

            data = {
                "org_slug": slug,
                "matched_by": "site_link" if slug in linked or ctx.domain == "huggingface.co" else "slug_guess",
                "org_url": org_url,
                "models_sampled": len(models),
                "datasets_sampled": len(datasets),
                "model_downloads_sampled": model_downloads,
                "dataset_downloads_sampled": dataset_downloads,
                "top_models": top_models,
                "top_datasets": top_datasets,
            }
            summary = (
                f"Hugging Face '{slug}': {len(models)} sampled model(s) ({model_downloads:,} downloads) "
                f"and {len(datasets)} sampled dataset(s) ({dataset_downloads:,} downloads)."
            )
            return SignalResult(
                signal_ref="SIG-4",
                signal_key="huggingface_public",
                engine="http_huggingface_hub_api",
                status="ok",
                source_url=org_url,
                summary=truncate(summary, 360),
                data=data,
                elapsed_ms=int((time.monotonic() - start) * 1000),
                observed_urls=list(dict.fromkeys(observed_urls)),
            )

        if rate_limited:
            return SignalResult(
                signal_ref="SIG-4",
                signal_key="huggingface_public",
                engine="http_huggingface_hub_api",
                status="rate_limited",
                source_url=None,
                summary="Hugging Face Hub API returned 429 rate limit.",
                error_message="Hugging Face rate limit",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        return SignalResult(
            signal_ref="SIG-4",
            signal_key="huggingface_public",
            engine="http_huggingface_hub_api",
            status="empty",
            source_url=None,
            summary=f"No public Hugging Face models or datasets found for candidate slug(s): {', '.join(candidates[:4])}.",
            data={"checked_slugs": candidates[:4]},
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    except Exception as exc:
        return SignalResult(
            signal_ref="SIG-4",
            signal_key="huggingface_public",
            engine="http_huggingface_hub_api",
            status="error",
            source_url=None,
            summary=f"Hugging Face lookup failed: {truncate(str(exc), 160)}",
            error_message=truncate(str(exc), 300),
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )
    finally:
        if owns_client:
            await http.aclose()
