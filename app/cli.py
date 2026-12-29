"""CLI entrypoint for running the pipeline headless (local, Docker, or GitHub Actions)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.config import get_settings
from app.db import check_db_health, init_db
from app.logging_config import configure_logging
from app.pipeline.orchestrator import (
    RunAlreadyInProgressError,
    analyze_single_company,
    run_pipeline,
)
from app.sheets.client import GoogleSheetsClient


async def _cmd_run(args: argparse.Namespace) -> int:
    settings = get_settings()
    init_db(settings)
    try:
        summary = await run_pipeline(
            settings,
            trigger_type=args.trigger_type,
            force=args.force,
            retry_failed=not args.no_retry_failed,
        )
        print(json.dumps(summary, indent=2))
        return 0 if summary["status"] in {"completed", "partial_failure"} else 1
    except RunAlreadyInProgressError as exc:
        print(json.dumps({"status": "skipped", "reason": str(exc)}, indent=2))
        return 0


async def _cmd_analyze(args: argparse.Namespace) -> int:
    settings = get_settings()
    init_db(settings)
    run_id, company_id, verdict, err = await analyze_single_company(
        settings,
        name=args.name,
        website_url=args.url,
        notes=args.notes,
        trigger_type="cli",
    )
    if err and verdict is None:
        print(json.dumps({"status": "error", "run_id": run_id, "error": err}, indent=2))
        return 1
    print(
        json.dumps(
            {
                "status": "partial_failure" if err else "completed",
                "error": err,
                "run_id": run_id,
                "company_id": company_id,
                "fit_call": verdict.fit_call if verdict else None,
                "fit_track": verdict.fit_track if verdict else None,
                "confidence": verdict.confidence if verdict else None,
                "grounding_status": verdict.grounding_status if verdict else None,
                "evidence": verdict.evidence_json if verdict else [],
                "grounding_issues": verdict.grounding_issues_json if verdict else [],
                "reasoning": verdict.reasoning if verdict else None,
                "follow_up_question": verdict.follow_up_question if verdict else None,
            },
            indent=2,
        )
    )
    return 0


def _cmd_status() -> int:
    settings = get_settings()
    init_db(settings)
    db_ok, db_detail = check_db_health()
    sheets_client = GoogleSheetsClient(settings)
    sheets_ok, sheets_detail = sheets_client.check_connection()
    print(
        json.dumps(
            {
                "db_ok": db_ok,
                "db_dialect": settings.db_dialect,
                "db_detail": db_detail,
                "source": "local_csv" if settings.demo_csv_enabled else "google_sheets",
                "fit_profile": settings.fit_profile,
                "sheets_configured": settings.sheets_configured,
                "sheets_ok": sheets_ok,
                "sheets_detail": sheets_detail,
                "llm_providers": settings.llm_providers_configured,
                "browser_mode": settings.browser_mode,
            },
            indent=2,
        )
    )
    return 0 if db_ok and (not settings.sheets_configured or sheets_ok) else 1


def main() -> int:
    settings = get_settings()
    configure_logging(settings.log_level)

    parser = argparse.ArgumentParser(description="LH2 AI Labs Company Intelligence Agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run full Sheet -> Enrich -> Persist -> Judge -> Sync-back pipeline")
    run_p.add_argument("--force", action="store_true", help="Re-process all companies even if unchanged")
    run_p.add_argument("--no-retry-failed", action="store_true", help="Skip companies currently in error status")
    run_p.add_argument("--trigger-type", default="cli", help="Audit label for trigger source")

    analyze_p = sub.add_parser("analyze", help="Analyze a single company on demand")
    analyze_p.add_argument("--name", required=True, help="Company name")
    analyze_p.add_argument("--url", default=None, help="Public website URL")
    analyze_p.add_argument("--notes", default=None, help="Optional context notes")

    sub.add_parser("status", help="Inspect database, Sheets, LLM, and browser configuration")

    args = parser.parse_args()
    if args.command == "run":
        return asyncio.run(_cmd_run(args))
    if args.command == "analyze":
        return asyncio.run(_cmd_analyze(args))
    if args.command == "status":
        return _cmd_status()
    return 2


if __name__ == "__main__":
    sys.exit(main())
