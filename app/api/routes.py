"""REST API endpoints for querying intelligence, triggering runs, and health checks."""

from __future__ import annotations

import asyncio
import hmac
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse, Response
from sqlalchemy import desc, select

from app.config import Settings, get_settings
from app.db import check_db_health, get_active_lock, release_pipeline_lock, session_scope
from app.judge.rubric import FIT_RUBRIC
from app.models import Company, PipelineRun, Signal, Verdict, new_uuid
from app.pipeline.lease import RunLease
from app.pipeline.orchestrator import (
    RunAlreadyInProgressError,
    analyze_single_company,
    reserve_run,
    run_pipeline,
    run_uploaded_companies,
)
from app.schemas import (
    AnalyzeCompanyRequest,
    CompanyDetailOut,
    CompanySubmission,
    CompanySummaryOut,
    RunOut,
    SignalOut,
    TriggerRunRequest,
    VerdictOut,
)
from app.sheets.client import GoogleSheetsClient, parse_sheet_values
from app.sheets.excel_export import export_results
from app.sheets.excel_upload import MAX_UPLOAD_BYTES, parse_uploaded_spreadsheet
from app.utils.normalize import build_canonical_key, extract_domain
from app.utils.rate_limit import GlobalCooldown, SlidingWindowRateLimiter
from app.utils.url_safety import UnsafeURLError, validate_public_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")

_trigger_cooldown = GlobalCooldown(cooldown_seconds=60)
_analyze_limiter = SlidingWindowRateLimiter(max_requests=10, window_seconds=3600)
_submission_budget = SlidingWindowRateLimiter(max_requests=20, window_seconds=3600)


def reset_rate_limiters() -> None:
    _trigger_cooldown.reset()
    _analyze_limiter.reset()
    _submission_budget.reset()


def _client_ip(request: Request) -> str:
    # Trust the ASGI server's configured proxy handling, not arbitrary headers.
    return request.client.host if request.client else "unknown"


def _is_valid_trigger_key(provided: str | None, settings: Settings) -> bool:
    expected = settings.trigger_api_key.strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected)


def _verdict_to_out(v: Verdict) -> VerdictOut:
    return VerdictOut(
        id=v.id,
        run_id=v.run_id,
        fit_call=v.fit_call,
        fit_track=v.fit_track,
        confidence=v.confidence,
        raw_confidence=v.raw_confidence,
        reasoning=v.reasoning,
        evidence=v.evidence_json or [],
        follow_up_question=v.follow_up_question,
        grounding_status=v.grounding_status,
        grounding_issues=v.grounding_issues_json or [],
        signals_ok=v.signals_ok,
        signals_total=v.signals_total,
        llm_provider=v.llm_provider,
        llm_model=v.llm_model,
        prompt_version=v.prompt_version,
        latency_ms=v.latency_ms,
        synced_to_sheet_at=v.synced_to_sheet_at,
        created_at=v.created_at,
    )


def _run_to_out(r: PipelineRun) -> RunOut:
    return RunOut(
        id=r.id,
        trigger_type=r.trigger_type,
        status=r.status,
        started_at=r.started_at,
        finished_at=r.finished_at,
        companies_seen=r.companies_seen,
        companies_processed=r.companies_processed,
        companies_skipped=r.companies_skipped,
        companies_succeeded=r.companies_succeeded,
        companies_failed=r.companies_failed,
        duplicates_detected=r.duplicates_detected,
        sheet_rows_updated=r.sheet_rows_updated,
        error_summary=None if get_settings().require_trigger_key else r.error_summary,
        metadata_json={} if get_settings().require_trigger_key else r.metadata_json or {},
    )


@router.get("/health")
async def health_check(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    db_ok, db_detail = check_db_health()
    if not db_ok:
        raise HTTPException(status_code=503, detail="Database connection failed.")
    active_lock = get_active_lock()
    scheduler = getattr(request.app.state, "scheduler", None)
    playwright_installed = False
    try:
        import playwright  # noqa: F401

        playwright_installed = True
    except ImportError:
        playwright_installed = False

    return {
        "status": "ok" if db_ok else "degraded",
        "timestamp": datetime.now(UTC).isoformat(),
        "database": {"ok": db_ok, "dialect": settings.db_dialect, "detail": db_detail},
        "playwright": {"installed": playwright_installed, "browser_mode": settings.browser_mode},
        "demo_csv": settings.demo_csv_enabled,
        "fit_profile": settings.fit_profile,
        "sheets": {
            "configured": settings.sheets_configured,
            "worksheet": settings.google_sheet_worksheet,
            "sheet_url": settings.google_sheet_url,
        },
        "llm": {
            "configured_providers": settings.llm_providers_configured,
            "ready": len(settings.llm_providers_configured) > 0,
        },
        "scheduler": scheduler.status() if scheduler else {"enabled": False, "running": False},
        "active_run_id": active_lock.run_id if active_lock else None,
        "require_trigger_key": settings.require_trigger_key,
        "dashboard_submissions_enabled": settings.dashboard_submissions_enabled,
    }


@router.get("/rubric")
async def get_rubric(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Return the LH2 AI Labs fit thesis, tracks, and confidence caps."""
    if settings.fit_profile == "lh2":
        return FIT_RUBRIC
    b2b = settings.fit_profile == "b2b"
    return {
        "title": "Automation buyer qualification" if b2b else "Business software market",
        "context": (
            "Active software teams with automation workflows. Prefer documented teams of 5 to 1,000. Verify unknown size."
            if b2b else "Repeatable software, developer platforms and payment infrastructure for business customers."
        ),
        "tracks": [],
        "verdicts": [
            {"key": key, "label": label, "criteria": criteria} for key, label, criteria in [
                ("STRONG_FIT", "Strong fit", "At least two independently supported citations and clear product evidence."),
                ("WEAK_FIT", "Outside scope", "The primary business or documented scale is outside the target."),
                ("INSUFFICIENT_DATA", "Insufficient data", "Identity, activity or product evidence is too weak."),
            ]
        ],
        "confidence_caps": FIT_RUBRIC["confidence_caps"],
    }


@router.get("/stats")
async def get_stats() -> dict[str, Any]:
    with session_scope() as session:
        companies = session.execute(select(Company)).scalars().all()
        latest_verdicts = (
            session.scalars(select(Verdict).join(Company, Company.id == Verdict.company_id).where(
                Verdict.is_latest.is_(True), Company.status == "done"
            )).all()
        )
        last_run = (
            session.execute(select(PipelineRun).order_by(desc(PipelineRun.started_at)).limit(1))
            .scalars()
            .first()
        )

    counts = {
        "STRONG_FIT": 0,
        "MODERATE_FIT": 0,
        "WEAK_FIT": 0,
        "INSUFFICIENT_DATA": 0,
    }
    confidences: list[int] = []
    for v in latest_verdicts:
        if v.fit_call in counts:
            counts[v.fit_call] += 1
        confidences.append(v.confidence)

    avg_conf = round(sum(confidences) / len(confidences), 1) if confidences else None
    active_lock = get_active_lock()

    return {
        "total_companies": len(companies),
        "judged_companies": len(latest_verdicts),
        "pending_companies": sum(1 for c in companies if c.status == "pending"),
        "error_companies": sum(1 for c in companies if c.status == "error"),
        "fit_counts": counts,
        "avg_confidence": avg_conf,
        "active_run_id": active_lock.run_id if active_lock else None,
        "last_run": _run_to_out(last_run).model_dump() if last_run else None,
    }


@router.get("/companies", response_model=list[CompanySummaryOut])
async def list_companies(
    fit_call: str | None = Query(default=None),
    fit_track: str | None = Query(default=None),
    status: str | None = Query(default=None),
    q: str | None = Query(default=None),
) -> list[CompanySummaryOut]:
    redact = get_settings().require_trigger_key
    with session_scope() as session:
        companies = (
            session.execute(select(Company).order_by(desc(Company.updated_at))).scalars().all()
        )
        verdicts = (
            session.execute(select(Verdict).where(Verdict.is_latest.is_(True))).scalars().all()
        )
        verdict_by_cid = {v.company_id: _verdict_to_out(v) for v in verdicts}

        out: list[CompanySummaryOut] = []
        needle = (q or "").strip().lower()

        for c in companies:
            lv = verdict_by_cid.get(c.id) if c.status == "done" else None
            if fit_call and (lv is None or lv.fit_call != fit_call.upper()):
                continue
            if fit_track and (lv is None or lv.fit_track != fit_track.upper()):
                continue
            if status and c.status != status.lower():
                continue
            if needle:
                hay = " ".join(
                    [
                        c.name or "",
                        c.domain or "",
                        "" if redact else c.notes or "",
                        lv.reasoning if lv else "",
                        lv.follow_up_question if lv else "",
                    ]
                ).lower()
                if needle not in hay:
                    continue

            out.append(
                CompanySummaryOut(
                    id=c.id,
                    canonical_key=c.canonical_key,
                    name=c.name,
                    website_url=c.website_url,
                    domain=c.domain,
                    notes=None if redact else c.notes,
                    source=c.source,
                    sheet_row_number=None if redact else c.sheet_row_number,
                    status=c.status,
                    last_error=None if redact else c.last_error,
                    last_enriched_at=c.last_enriched_at,
                    last_synced_at=c.last_synced_at,
                    updated_at=c.updated_at,
                    latest_verdict=lv,
                )
            )
        return out


@router.get("/export.xlsx", response_class=Response)
async def download_results(
    company_id: str | None = None,
    q: str = "",
    fit_call: str | None = None,
    fit_track: str | None = None,
    include_tests: bool = False,
) -> Response:
    """Export either the selected company or the current dashboard filters."""
    rows = await list_companies(fit_call=fit_call, fit_track=fit_track, status=None, q=None)
    if company_id:
        rows = [c for c in rows if c.id == company_id]
        if not rows:
            raise HTTPException(status_code=404, detail="Company not found.")
    else:
        needle = q.strip().lower()
        rows = [
            c for c in rows
            if (include_tests or not (c.domain or "").endswith((".invalid", ".test", ".example")))
            and needle in f"{c.name} {c.domain or ''}".lower()
        ]
    content = await asyncio.to_thread(export_results, rows)
    filename = "company-fit.xlsx" if company_id else "company-intelligence.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@router.get("/companies/{company_id}", response_model=CompanyDetailOut)
async def get_company_detail(company_id: str) -> CompanyDetailOut:
    redact = get_settings().require_trigger_key
    with session_scope() as session:
        c = session.get(Company, company_id)
        if c is None:
            raise HTTPException(status_code=404, detail="Company not found")

        verdicts = (
            session.execute(
                select(Verdict)
                .where(Verdict.company_id == company_id)
                .order_by(desc(Verdict.created_at))
            )
            .scalars()
            .all()
        )
        verdict_outs = [_verdict_to_out(v) for v in verdicts]
        # Keep historical decisions in the history. Only show evidence for
        # the current completed decision, never an unrelated earlier run.
        latest = None
        signals = []
        if c.status == "done":
            latest = next((out for v, out in zip(verdicts, verdict_outs, strict=True) if v.is_latest), None)
            if latest:
                signals = session.scalars(
                    select(Signal)
                    .where(Signal.company_id == company_id, Signal.run_id == latest.run_id)
                    .order_by(Signal.signal_ref)
                ).all()

        sig_outs = [
            SignalOut(
                id=s.id,
                signal_ref=s.signal_ref,
                signal_key=s.signal_key,
                engine=s.engine,
                status=s.status,
                source_url=s.source_url,
                summary=s.summary,
                data_json={} if redact else s.data_json or {},
                error_message=None if redact else s.error_message,
                elapsed_ms=s.elapsed_ms,
                fetched_at=s.fetched_at,
            )
            for s in signals
        ]

        return CompanyDetailOut(
            id=c.id,
            canonical_key=c.canonical_key,
            name=c.name,
            website_url=c.website_url,
            domain=c.domain,
            notes=None if redact else c.notes,
            source=c.source,
            sheet_row_number=None if redact else c.sheet_row_number,
            status=c.status,
            last_error=None if redact else c.last_error,
            last_enriched_at=c.last_enriched_at,
            last_synced_at=c.last_synced_at,
            updated_at=c.updated_at,
            latest_verdict=latest,
            signals=sig_outs,
            verdict_history=verdict_outs,
        )


@router.get("/runs", response_model=list[RunOut])
async def list_runs(limit: int = Query(default=25, ge=1, le=100)) -> list[RunOut]:
    with session_scope() as session:
        runs = (
            session.execute(select(PipelineRun).order_by(desc(PipelineRun.started_at)).limit(limit))
            .scalars()
            .all()
        )
        return [_run_to_out(r) for r in runs]


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(run_id: str) -> RunOut:
    with session_scope() as session:
        run = session.get(PipelineRun, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        return _run_to_out(run)


async def _background_run(
    settings: Settings,
    run_id: str,
    trigger_type: str,
    force: bool,
    retry_failed: bool,
    reserved_owner: str | None = None,
    submission: tuple[str, str] | None = None,
) -> None:
    try:
        await run_pipeline(
            settings,
            trigger_type=trigger_type,
            force=force,
            retry_failed=retry_failed,
            run_id=run_id,
            reserved_owner=reserved_owner,
            submission=submission,
        )
    except RunAlreadyInProgressError as exc:
        _finish_interrupted_run(run_id, str(exc))
        logger.info("Background run %s skipped because another run acquired lock.", run_id)
    except Exception as exc:
        _finish_interrupted_run(run_id, "Internal error starting run.")
        logger.error("Background run %s crashed (%s)", run_id, type(exc).__name__)
    finally:
        if reserved_owner:
            release_pipeline_lock(reserved_owner)


def _finish_interrupted_run(run_id: str, reason: str) -> None:
    with session_scope() as session:
        run = session.get(PipelineRun, run_id)
        if run is not None and run.status in {"queued", "running"}:
            run.status = "failed"
            run.finished_at = datetime.now(UTC)
            run.error_summary = reason


@router.post("/runs/trigger", status_code=202)
async def trigger_pipeline_run(
    request: Request,
    background_tasks: BackgroundTasks,
    body: TriggerRunRequest | None = None,
    x_trigger_key: str | None = Header(default=None, alias="X-Trigger-Key"),
    x_trigger_source: str | None = Header(default=None, alias="X-Trigger-Source"),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Trigger a full Google Sheet -> Enrich -> Persist -> Judge -> Sync-back run."""
    authenticated = _is_valid_trigger_key(x_trigger_key, settings)
    if settings.require_trigger_key and not authenticated:
        raise HTTPException(status_code=401, detail="Valid X-Trigger-Key header required.")

    payload = body or TriggerRunRequest()
    if payload.force and not authenticated:
        raise HTTPException(status_code=401, detail="Force refresh requires a valid X-Trigger-Key.")

    active_lock = get_active_lock()
    if active_lock is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Pipeline run already in progress (run_id={active_lock.run_id}).",
        )

    if not authenticated and settings.manual_trigger_cooldown_seconds > 0:
        _trigger_cooldown.cooldown_seconds = settings.manual_trigger_cooldown_seconds
        allowed, retry_after = _trigger_cooldown.check_and_mark()
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Please wait {retry_after}s before triggering another manual run.",
                headers={"Retry-After": str(retry_after)},
            )

    trigger_type = "github_actions" if (authenticated and x_trigger_source == "github_actions") else (
        "dashboard" if x_trigger_source == "dashboard" else "manual_api"
    )
    return _queue_sheet_run(background_tasks, settings, trigger_type, payload)


@router.post("/companies/submit", status_code=202)
async def submit_company(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: CompanySubmission,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Queue just one public domain. Visitors cannot force a run or provide notes."""
    if not settings.dashboard_submissions_enabled:
        raise HTTPException(status_code=403, detail="Company submissions are disabled.")
    if not (settings.sheets_configured or settings.demo_csv_enabled) or not settings.llm_providers_configured:
        raise HTTPException(status_code=503, detail="Company analysis is unavailable.")
    if get_active_lock() is not None:
        raise HTTPException(status_code=409, detail="Another analysis is running. Try again when it finishes.")

    _analyze_limiter.max_requests = settings.analyze_rate_limit_per_hour
    allowed, wait = _analyze_limiter.allow(_client_ip(request))
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Submission limit reached. Try again in {wait}s.",
                            headers={"Retry-After": str(wait)})
    try:
        await asyncio.to_thread(validate_public_url, payload.website_url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=422, detail="Check the website address. It must resolve to a public site.") from exc
    allowed, wait = _submission_budget.allow("all")
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Hourly dashboard limit reached. Try again in {wait}s.",
                            headers={"Retry-After": str(wait)})
    result = _queue_sheet_run(
        background_tasks, settings, "company_form", TriggerRunRequest(),
        submission=(payload.name, payload.website_url),
    )
    result["canonical_key"] = build_canonical_key(payload.name, payload.website_url)
    return result


def _queue_sheet_run(
    background_tasks: BackgroundTasks,
    settings: Settings,
    trigger_type: str,
    payload: TriggerRunRequest,
    submission: tuple[str, str] | None = None,
) -> dict[str, Any]:
    run_id = new_uuid()

    owner = reserve_run(settings, run_id)
    lease = RunLease(owner, run_id, settings.stale_lock_minutes)
    try:
        # Pre-insert queued record so immediate status polls never hit 404
        with lease.transaction() as session:
            session.add(
                PipelineRun(
                    id=run_id,
                    trigger_type=trigger_type,
                    status="queued",
                    metadata_json={"force": payload.force, "retry_failed": payload.retry_failed},
                )
            )

        background_tasks.add_task(
            _background_run,
            settings,
            run_id,
            trigger_type,
            payload.force,
            payload.retry_failed,
            owner,
            submission,
        )
    except Exception:
        release_pipeline_lock(owner)
        raise

    return {
        "run_id": run_id,
        "status": "queued",
        "trigger_type": trigger_type,
        "status_url": f"/api/runs/{run_id}",
    }


@router.post("/companies/analyze")
async def analyze_company_endpoint(
    request: Request,
    payload: AnalyzeCompanyRequest,
    x_trigger_key: str | None = Header(default=None, alias="X-Trigger-Key"),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Analyze a single company on demand (Playwright + APIs + LLM + DB persist)."""
    authenticated = _is_valid_trigger_key(x_trigger_key, settings)
    if settings.require_trigger_key and not authenticated:
        raise HTTPException(status_code=401, detail="Valid X-Trigger-Key header required.")
    if not authenticated:
        _analyze_limiter.max_requests = settings.analyze_rate_limit_per_hour
        allowed, retry_after = _analyze_limiter.allow(_client_ip(request))
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded for on-demand analysis. Retry in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    try:
        run_id, company_id, saved_verdict, err = await analyze_single_company(
            settings,
            name=payload.name,
            website_url=payload.website_url,
            notes=payload.notes,
            force=payload.force,
            trigger_type="on_demand_api",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if err and saved_verdict is None:
        return {
            "status": "error",
            "run_id": run_id,
            "company_id": company_id,
            "error": err,
        }
    detail = await get_company_detail(company_id)
    return {
        "status": "partial_failure" if err else "completed",
        "error": err,
        "run_id": run_id,
        "company": detail.model_dump(),
    }


@router.post("/companies/{company_id}/refresh")
async def refresh_company_endpoint(
    company_id: str,
    request: Request,
    x_trigger_key: str | None = Header(default=None, alias="X-Trigger-Key"),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Re-enrich and re-judge an existing company immediately."""
    authenticated = _is_valid_trigger_key(x_trigger_key, settings)
    if settings.require_trigger_key and not authenticated:
        raise HTTPException(status_code=401, detail="Valid X-Trigger-Key header required.")
    if not authenticated:
        _analyze_limiter.max_requests = settings.analyze_rate_limit_per_hour
        allowed, retry_after = _analyze_limiter.allow(_client_ip(request))
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Retry in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    with session_scope() as session:
        c = session.get(Company, company_id)
        if c is None:
            raise HTTPException(status_code=404, detail="Company not found")
        name, website_url, notes = c.name, c.website_url, c.notes

    run_id, cid, saved_verdict, err = await analyze_single_company(
        settings,
        name=name,
        website_url=website_url,
        notes=notes,
        trigger_type="company_refresh",
    )
    if err and saved_verdict is None:
        raise HTTPException(status_code=502, detail=f"Refresh failed: {err}")

    detail = await get_company_detail(cid)
    return {
        "status": "partial_failure" if err else "completed",
        "error": err,
        "run_id": run_id,
        "company": detail.model_dump(),
    }


@router.get("/demo/worksheet")
async def demo_worksheet(settings: Settings = Depends(get_settings)) -> list[list[str]]:
    """Show the saved demonstration rows. This never reads the Google Sheet."""
    if settings.require_trigger_key or not settings.demo_csv_enabled:
        raise HTTPException(status_code=404, detail="Local CSV demo is disabled.")
    from pathlib import Path

    from app.sheets.csv_demo import DemoWorksheet

    return await asyncio.to_thread(DemoWorksheet(Path("data/demo_companies.csv")).get_all_values)


async def _background_upload_run(
    settings: Settings,
    run_id: str,
    company_ids: list[str],
    filename: str,
    duplicates_detected: int,
    reserved_owner: str,
) -> None:
    try:
        await run_uploaded_companies(
            settings,
            company_ids,
            run_id=run_id,
            trigger_type="excel_upload",
            filename=filename,
            duplicates_detected=duplicates_detected,
            reserved_owner=reserved_owner,
        )
    except RunAlreadyInProgressError:
        _finish_interrupted_run(run_id, "Another run started. Upload the same file again to resume.")
        logger.info("Upload run %s skipped because another run acquired lock.", run_id)
    except Exception as exc:
        _finish_interrupted_run(run_id, "Upload interrupted. Upload the same file again to resume.")
        logger.error("Upload run %s crashed (%s)", run_id, type(exc).__name__)
    finally:
        release_pipeline_lock(reserved_owner)


@router.post("/companies/upload")
async def upload_companies_sheet(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    x_trigger_key: str | None = Header(default=None, alias="X-Trigger-Key"),
    settings: Settings = Depends(get_settings),
) -> Any:
    """Upload an Excel (.xlsx) or CSV (.csv) company list, persist rows, and process them."""
    authenticated = _is_valid_trigger_key(x_trigger_key, settings)
    if settings.require_trigger_key and not authenticated:
        raise HTTPException(status_code=401, detail="Valid X-Trigger-Key header required.")
    if not authenticated:
        _analyze_limiter.max_requests = settings.analyze_rate_limit_per_hour
        allowed, retry_after = _analyze_limiter.allow(_client_ip(request))
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail=f"Rate limit exceeded. Retry in {retry_after}s.",
                headers={"Retry-After": str(retry_after)},
            )

    if get_active_lock() is not None:
        raise HTTPException(status_code=409, detail="A run is in progress. Upload again when it finishes.")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File is too large. Upload a file under 5 MB.")

    filename = file.filename or "upload.xlsx"
    try:
        grid = await asyncio.to_thread(parse_uploaded_spreadsheet, filename, content)
        parsed_rows, _, _ = parse_sheet_values(grid)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not parsed_rows:
        raise HTTPException(status_code=422, detail="No company rows found. Include 'Company Name' and 'Website' columns.")

    seen_keys: set[str] = set()
    to_process_ids: list[str] = []
    added = 0
    updated = 0
    already_done = 0
    duplicates = 0
    invalid = 0

    # Parsing can take seconds. Acquire after it finishes, before the first upsert.
    run_id = new_uuid()
    owner = reserve_run(settings, run_id)
    lease = RunLease(owner, run_id, settings.stale_lock_minutes)
    scheduled = False
    try:
        with lease.transaction() as session:
            for row in parsed_rows:
                if row.validation_error or (settings.fit_profile != "lh2" and not row.website_url):
                    invalid += 1
                    continue
                if row.canonical_key in seen_keys:
                    duplicates += 1
                    continue
                seen_keys.add(row.canonical_key)

                existing = session.scalar(select(Company).where(Company.canonical_key == row.canonical_key))
                if existing is None:
                    c = Company(
                        canonical_key=row.canonical_key,
                        name=row.name,
                        website_url=row.website_url,
                        domain=extract_domain(row.website_url),
                        notes=row.notes,
                        source="upload",
                        content_hash=row.content_hash,
                        status="pending",
                    )
                    session.add(c)
                    session.flush()
                    to_process_ids.append(c.id)
                    added += 1
                else:
                    changed = existing.content_hash != row.content_hash
                    # An upload must not silently replace the authoritative Sheet input.
                    if existing.sheet_row_number is not None:
                        if changed or row.force_refresh:
                            invalid += 1
                        else:
                            already_done += 1
                        continue
                    if changed or row.force_refresh:
                        existing.name = row.name
                        existing.website_url = row.website_url
                        existing.domain = extract_domain(row.website_url)
                        existing.notes = row.notes
                        existing.content_hash = row.content_hash
                        existing.status = "pending"
                        to_process_ids.append(existing.id)
                        updated += 1
                    elif existing.status in {"pending", "processing", "error"}:
                        to_process_ids.append(existing.id)
                    else:
                        already_done += 1

        if not to_process_ids:
            return {
                "status": "completed",
                "run_id": None,
                "filename": filename,
                "rows_found": len(parsed_rows),
                "added": added,
                "updated": updated,
                "already_done": already_done,
                "duplicates": duplicates,
                "invalid": invalid,
                "queued": 0,
                "message": "No new or changed companies to analyze.",
            }

        with lease.transaction() as session:
            session.add(
                PipelineRun(
                    id=run_id,
                    trigger_type="excel_upload",
                    status="queued",
                    metadata_json={"filename": filename, "uploaded_count": len(to_process_ids)},
                )
            )

        background_tasks.add_task(
            _background_upload_run,
            settings,
            run_id,
            to_process_ids,
            filename,
            duplicates,
            owner,
        )
        scheduled = True
    finally:
        if not scheduled:
            release_pipeline_lock(owner)

    return JSONResponse(
        status_code=202,
        content={
            "status": "queued",
            "run_id": run_id,
            "status_url": f"/api/runs/{run_id}",
            "filename": filename,
            "rows_found": len(parsed_rows),
            "added": added,
            "updated": updated,
            "already_done": already_done,
            "duplicates": duplicates,
            "invalid": invalid,
            "queued": len(to_process_ids),
            "message": f"Saved {len(to_process_ids)} companies. Analyzing up to {settings.max_companies_per_run} now…",
        },
    )


@router.get("/sheets/status")
async def sheets_status(settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Read the worksheet header without mutating any cells."""
    client = GoogleSheetsClient(settings)
    ok, detail = await asyncio.to_thread(client.check_connection)
    return {
        "configured": client.is_configured,
        "connected": ok,
        "detail": detail,
        "sheet_url": settings.google_sheet_url,
        "worksheet": settings.google_sheet_worksheet,
    }
