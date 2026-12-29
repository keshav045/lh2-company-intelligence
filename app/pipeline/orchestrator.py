"""End-to-end fault-tolerant company intelligence pipeline orchestrator."""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from app.config import Settings
from app.db import (
    acquire_pipeline_lock,
    refresh_pipeline_lock,
    release_pipeline_lock,
    session_scope,
)
from app.enrichers.base import CompanyContext, SignalResult
from app.enrichers.runner import collect_company_signals
from app.judge.engine import judge_company
from app.judge.rubric import prompt_version_for
from app.models import Company, PipelineRun, Signal, Verdict, new_uuid
from app.sheets.client import (
    GoogleSheetsClient,
    SheetInputRow,
    SheetWriteBack,
    format_evidence_for_sheet,
    pipeline_source,
)
from app.utils.normalize import (
    build_canonical_key,
    compatible_names,
    compute_content_hash,
    extract_domain,
    normalize_url,
    truncate,
)

logger = logging.getLogger(__name__)


class RunAlreadyInProgressError(RuntimeError):
    """Raised when a second pipeline run attempts to start while locked."""

    def __init__(self, active_run_id: str | None) -> None:
        self.active_run_id = active_run_id
        super().__init__(f"Pipeline run already in progress (run_id={active_run_id})")


def _utc_iso(dt: datetime | None = None) -> str:
    value = dt or datetime.now(UTC)
    return value.strftime("%Y-%m-%d %H:%M:%S UTC")


def _owner_id() -> str:
    return f"{socket.gethostname()}-{new_uuid()[:8]}"


def _persist_signals(company_id: str, run_id: str, signals: list[SignalResult]) -> None:
    with session_scope() as session:
        for sig in signals:
            session.add(
                Signal(
                    company_id=company_id,
                    run_id=run_id,
                    signal_ref=sig.signal_ref,
                    signal_key=sig.signal_key,
                    engine=sig.engine,
                    status=sig.status,
                    source_url=sig.source_url,
                    summary=sig.summary,
                    data_json={**sig.data, "observed_urls": sig.observed_urls[:12]},
                    error_message=sig.error_message,
                    elapsed_ms=sig.elapsed_ms,
                )
            )


def _persist_verdict(company_id: str, run_id: str, verdict: Any) -> Verdict:
    now = datetime.now(UTC)
    with session_scope() as session:
        session.execute(
            update(Verdict)
            .where(Verdict.company_id == company_id, Verdict.is_latest.is_(True))
            .values(is_latest=False)
        )
        row = Verdict(
            company_id=company_id,
            run_id=run_id,
            is_latest=True,
            fit_call=verdict.fit_call,
            fit_track=verdict.fit_track,
            confidence=verdict.confidence,
            raw_confidence=verdict.raw_confidence,
            reasoning=verdict.reasoning,
            evidence_json=[e.model_dump() for e in verdict.evidence],
            follow_up_question=verdict.follow_up_question,
            grounding_status=verdict.grounding_status,
            grounding_issues_json=list(verdict.grounding_issues),
            signals_ok=verdict.signals_ok,
            signals_total=verdict.signals_total,
            llm_provider=verdict.llm_provider,
            llm_model=verdict.llm_model,
            prompt_version=verdict.prompt_version,
            raw_llm_output=verdict.raw_llm_output,
            latency_ms=verdict.latency_ms,
        )
        session.add(row)
        company = session.get(Company, company_id)
        if company is not None:
            company.status = "done"
            company.last_error = None
            company.last_enriched_at = now
        session.flush()
        session.expunge(row)
        return row


def _verdict_to_writeback(
    row_number: int,
    verdict: Verdict,
    run_id: str,
    *,
    clear_force: bool = False,
) -> SheetWriteBack:
    return SheetWriteBack(
        row_number=row_number,
        status="DONE",
        fit_call=verdict.fit_call,
        fit_track=verdict.fit_track,
        confidence=verdict.confidence,
        reasoning=truncate(verdict.reasoning, 1200),
        evidence=format_evidence_for_sheet(verdict.evidence_json),
        follow_up_question=truncate(verdict.follow_up_question, 400),
        signals_ok=f"{verdict.signals_ok}/{verdict.signals_total}",
        grounding=verdict.grounding_status.upper(),
        last_checked=_utc_iso(verdict.created_at),
        run_id=run_id[:8],
        error="",
        clear_force_refresh=clear_force,
    )


async def _process_one_company(
    company_id: str,
    run_id: str,
    settings: Settings,
    *,
    enrich_fn=collect_company_signals,  # type: ignore[no-untyped-def]
    judge_fn=judge_company,  # type: ignore[no-untyped-def]
) -> tuple[bool, Verdict | None, str | None]:
    """Enrich, persist raw signals, judge, and persist verdict for one company."""
    with session_scope() as session:
        company = session.get(Company, company_id)
        if company is None:
            return False, None, "Company not found in database"
        company.status = "processing"
        ctx = CompanyContext(
            company_id=company.id,
            name=company.name,
            website_url=company.website_url,
            domain=company.domain,
            notes=company.notes,
        )

    try:
        signals = await asyncio.wait_for(
            enrich_fn(ctx, settings),
            timeout=settings.company_timeout_seconds,
        )
        _persist_signals(company_id, run_id, signals)

        verdict_obj = await asyncio.wait_for(
            judge_fn(ctx, signals, settings),
            timeout=60,
        )
        saved_verdict = _persist_verdict(company_id, run_id, verdict_obj)
        return True, saved_verdict, None
    except Exception as exc:
        err_msg = truncate(str(exc) or type(exc).__name__, 450)
        logger.warning("Company processing failed (company_id=%s): %s", company_id, err_msg)
        with session_scope() as session:
            company = session.get(Company, company_id)
            if company is not None:
                company.status = "error"
                company.last_error = err_msg
        return False, None, err_msg


def _create_run_record(run_id: str, trigger_type: str, metadata: dict[str, Any] | None = None) -> None:
    with session_scope() as session:
        existing = session.get(PipelineRun, run_id)
        if existing is not None:
            existing.status = "running"
            existing.metadata_json = {**(existing.metadata_json or {}), **(metadata or {})}
            return
        session.add(
            PipelineRun(
                id=run_id,
                trigger_type=trigger_type,
                status="running",
                metadata_json=metadata or {},
            )
        )


async def run_pipeline(
    settings: Settings,
    *,
    trigger_type: str = "manual_api",
    force: bool = False,
    retry_failed: bool = True,
    sheets_client: GoogleSheetsClient | None = None,
    run_id: str | None = None,
    enrich_fn=collect_company_signals,  # type: ignore[no-untyped-def]
    judge_fn=judge_company,  # type: ignore[no-untyped-def]
) -> dict[str, Any]:
    """Execute one full end-to-end pipeline run with lock protection & idempotency."""
    rid = run_id or new_uuid()
    owner = _owner_id()

    acquired, active_run_id = acquire_pipeline_lock(
        owner, run_id=rid, ttl_minutes=settings.stale_lock_minutes
    )
    if not acquired:
        raise RunAlreadyInProgressError(active_run_id)

    sheets = sheets_client or pipeline_source(settings)
    errors: list[str] = []
    seen = processed = skipped = succeeded = failed = dupes = sheet_updated = 0
    writebacks: list[SheetWriteBack] = []
    synced_company_ids: list[str] = []
    synced_verdict_ids: list[str] = []
    row_by_company_id: dict[str, int] = {}
    inputs: dict[int, SheetInputRow] = {}
    force_flag_by_company_id: dict[str, bool] = {}

    try:
        _create_run_record(rid, trigger_type, {"force": force, "sheets_configured": settings.sheets_configured, "demo_csv": settings.demo_csv_enabled})
        # Step 1: Source from Google Sheets (if configured)
        if sheets.is_configured:
            try:
                sheet_rows = await asyncio.to_thread(sheets.read_company_rows)
                seen = len(sheet_rows)
                first_row_for_key: dict[str, int] = {}

                strict = settings.fit_profile != "lh2"

                def diagnostic(row: SheetInputRow, status: str, message: str) -> None:
                    nonlocal skipped
                    skipped += 1
                    if (
                        row.existing_status == status and row.existing_error == message
                        and not row.force_refresh and not row.existing_fit_call and not row.existing_run_id
                    ):
                        return
                    writebacks.append(SheetWriteBack(
                        row_number=row.row_number, status=status, error=message,
                        clear_force_refresh=row.force_refresh,
                    ))

                for srow in sheet_rows:
                    inputs[srow.row_number] = srow
                    if srow.validation_error:
                        if not strict:
                            errors.append(f"Row {srow.row_number}: {srow.validation_error}")
                        diagnostic(srow, "INVALID" if strict else "ERROR", srow.validation_error)
                        continue
                    if strict and not srow.website_url:
                        diagnostic(srow, "MISSING", "Missing website. Enter the company's public website URL.")
                        continue
                    if srow.canonical_key in first_row_for_key:
                        first_row = first_row_for_key[srow.canonical_key]
                        if strict and not compatible_names(inputs[first_row].name, srow.name):
                            diagnostic(srow, "MISMATCH", f"Company name conflicts with row {first_row}. Verify the website.")
                            continue
                        dupes += 1
                        diagnostic(srow, "DUPLICATE", f"Duplicate of row {first_row} ({srow.canonical_key})")
                        continue

                    with session_scope() as session:
                        existing = session.execute(
                            select(Company).where(Company.canonical_key == srow.canonical_key)
                        ).scalar_one_or_none()

                        if strict and existing and not compatible_names(existing.name, srow.name):
                            diagnostic(srow, "MISMATCH", "Different company already registered for this domain. Verify the name and URL.")
                            continue
                        first_row_for_key[srow.canonical_key] = srow.row_number
                        if existing is None:
                            company = Company(
                                canonical_key=srow.canonical_key,
                                name=srow.name,
                                website_url=srow.website_url,
                                domain=extract_domain(srow.website_url),
                                notes=srow.notes,
                                source="demo_csv" if settings.demo_csv_enabled else "sheet",
                                sheet_row_number=srow.row_number,
                                content_hash=srow.content_hash,
                                status="pending",
                            )
                            session.add(company)
                            session.flush()
                            cid = company.id
                        else:
                            cid = existing.id
                            existing.sheet_row_number = srow.row_number
                            existing.source = "demo_csv" if settings.demo_csv_enabled else "sheet"
                            changed = existing.content_hash != srow.content_hash
                            if changed:
                                existing.name = srow.name
                                existing.website_url = srow.website_url
                                existing.domain = extract_domain(srow.website_url)
                                existing.notes = srow.notes
                                existing.content_hash = srow.content_hash
                                existing.status = "pending"
                            elif existing.status == "done" and not force:
                                latest = session.scalar(select(Verdict).where(
                                    Verdict.company_id == cid, Verdict.is_latest.is_(True)
                                ))
                                if (
                                    latest is None or (srow.force_refresh and latest.synced_to_sheet_at)
                                    or (strict and latest.prompt_version != prompt_version_for(settings.fit_profile))
                                    or (not strict and latest.prompt_version.startswith(("b2b-", "software-")))
                                ):
                                    existing.status = "pending"
                                elif (
                                    not latest.synced_to_sheet_at
                                    or srow.existing_output != _verdict_to_writeback(
                                        srow.row_number, latest, latest.run_id
                                    ).output_values()
                                ):
                                    writebacks.append(_verdict_to_writeback(
                                        srow.row_number, latest, latest.run_id, clear_force=srow.force_refresh
                                    ))
                                    synced_company_ids.append(cid)
                                    synced_verdict_ids.append(latest.id)
                                else:
                                    skipped += 1
                            elif force or srow.force_refresh or existing.status == "processing":
                                # With the lease held, processing means an interrupted worker.
                                existing.status = "pending"

                        row_by_company_id[cid] = srow.row_number
                        if srow.force_refresh:
                            force_flag_by_company_id[cid] = True

            except Exception as exc:
                err_msg = f"Worksheet read failed: {truncate(str(exc), 280)}"
                logger.warning(err_msg)
                errors.append(err_msg)

        else:
            errors.append("Google Sheets is not configured. Set the Sheet ID and service account.")

        # Never reuse row numbers from an earlier snapshot. Deleted companies
        # remain in the audit history but must not overwrite their replacements.
        with session_scope() as session:
            target_statuses = ["pending"]
            if retry_failed:
                target_statuses.append("error")
            query = select(Company.id).where(
                Company.id.in_(row_by_company_id),
                Company.status.in_(target_statuses),
            ).order_by(Company.updated_at.asc(), Company.id)
            all_candidates = session.scalars(query).all()
            candidate_ids = all_candidates[: settings.max_companies_per_run]
            skipped += len(all_candidates) - len(candidate_ids)

        # Step 3: Process each company sequentially (low RAM for Playwright Chromium)
        for cid in candidate_ids:
            refresh_pipeline_lock(owner, run_id=rid, ttl_minutes=settings.stale_lock_minutes)
            processed += 1
            row_num = row_by_company_id.get(cid)
            clear_force = force_flag_by_company_id.get(cid, False)

            ok, saved_verdict, err = await _process_one_company(
                cid,
                rid,
                settings,
                enrich_fn=enrich_fn,
                judge_fn=judge_fn,
            )
            if ok and saved_verdict is not None:
                succeeded += 1
                if row_num is not None:
                    writebacks.append(
                        _verdict_to_writeback(row_num, saved_verdict, rid, clear_force=clear_force)
                    )
                    synced_company_ids.append(cid)
                    synced_verdict_ids.append(saved_verdict.id)
            else:
                failed += 1
                if err:
                    errors.append(f"{cid[:8]}: {truncate(err, 160)}")
                if row_num is not None:
                    writebacks.append(
                        SheetWriteBack(
                            row_number=row_num,
                            status="ERROR",
                            last_checked=_utc_iso(),
                            run_id=rid[:8],
                            error=truncate(err or "Unknown error", 300),
                            clear_force_refresh=clear_force,
                        )
                    )

        # Step 4: Batch write-back to Google Sheet
        if sheets.is_configured and writebacks:
            try:
                for item in writebacks:
                    item.expected_input = inputs[item.row_number]
                sheet_updated = await asyncio.to_thread(sheets.write_updates, writebacks)
                if sheet_updated != len(writebacks):
                    raise RuntimeError("Incomplete Sheet write. Retry on next poll.")
                now = datetime.now(UTC)
                with session_scope() as session:
                    if synced_company_ids:
                        session.execute(
                            update(Company)
                            .where(Company.id.in_(synced_company_ids))
                            .values(last_synced_at=now)
                        )
                    if synced_verdict_ids:
                        session.execute(
                            update(Verdict)
                            .where(Verdict.id.in_(synced_verdict_ids))
                            .values(synced_to_sheet_at=now)
                        )
            except Exception as exc:
                err_msg = f"Worksheet write-back failed: {truncate(str(exc), 280)}"
                logger.warning(err_msg)
                errors.append(err_msg)

        if not succeeded and (failed or (errors and not sheet_updated)):
            final_status = "failed"
        elif errors or failed > 0:
            final_status = "partial_failure"
        else:
            final_status = "completed"

        error_summary = " | ".join(errors[:5]) if errors else None
        finished = datetime.now(UTC)

        with session_scope() as session:
            run = session.get(PipelineRun, rid)
            if run is not None:
                run.status = final_status
                run.finished_at = finished
                run.companies_seen = seen
                run.companies_processed = processed
                run.companies_skipped = skipped
                run.companies_succeeded = succeeded
                run.companies_failed = failed
                run.duplicates_detected = dupes
                run.sheet_rows_updated = sheet_updated
                run.error_summary = error_summary

        logger.info(
            "Pipeline run %s finished: status=%s seen=%d processed=%d ok=%d failed=%d dupes=%d sheet_updated=%d",
            rid,
            final_status,
            seen,
            processed,
            succeeded,
            failed,
            dupes,
            sheet_updated,
        )
        return {
            "run_id": rid,
            "status": final_status,
            "companies_seen": seen,
            "companies_processed": processed,
            "companies_skipped": skipped,
            "companies_succeeded": succeeded,
            "companies_failed": failed,
            "duplicates_detected": dupes,
            "sheet_rows_updated": sheet_updated,
            "error_summary": error_summary,
        }

    except Exception as fatal_exc:
        logger.exception("Fatal pipeline run error (run_id=%s)", rid)
        with session_scope() as session:
            run = session.get(PipelineRun, rid)
            if run is not None:
                run.status = "failed"
                run.finished_at = datetime.now(UTC)
                run.error_summary = truncate(str(fatal_exc), 450)
        raise
    finally:
        release_pipeline_lock(owner)


async def analyze_single_company(
    settings: Settings,
    *,
    name: str,
    website_url: str | None = None,
    notes: str | None = None,
    trigger_type: str = "single_company",
    sheets_client: GoogleSheetsClient | None = None,
    enrich_fn=collect_company_signals,  # type: ignore[no-untyped-def]
    judge_fn=judge_company,  # type: ignore[no-untyped-def]
) -> tuple[str, str, Verdict | None, str | None]:
    """Upsert and immediately analyze one company on demand.

    Returns (run_id, company_id, saved_verdict, error_message).
    """
    rid = new_uuid()
    owner = _owner_id()
    acquired, active = acquire_pipeline_lock(owner, run_id=rid, ttl_minutes=settings.stale_lock_minutes)
    if not acquired:
        raise RunAlreadyInProgressError(active)
    try:
        norm_url = normalize_url(website_url)
        if settings.fit_profile != "lh2" and not norm_url:
            raise ValueError("Enter a valid public website URL.")
        canonical_key = build_canonical_key(name, norm_url)
        content_hash = compute_content_hash(name, norm_url, notes)

        with session_scope() as session:
            existing = session.execute(
                select(Company).where(Company.canonical_key == canonical_key)
            ).scalar_one_or_none()
            if existing is None:
                company = Company(
                    canonical_key=canonical_key,
                    name=name.strip(),
                    website_url=norm_url,
                    domain=extract_domain(norm_url),
                    notes=notes.strip() if notes else None,
                    source="api",
                    content_hash=content_hash,
                    status="pending",
                )
                session.add(company)
                session.flush()
                company_id = company.id
                row_num = None
            else:
                if settings.fit_profile != "lh2" and not compatible_names(existing.name, name):
                    raise ValueError("Company name conflicts with the registered domain.")
                if existing.notes is not None and notes is None:
                    notes = existing.notes
                    content_hash = compute_content_hash(name, norm_url or existing.website_url, notes)
                existing.name = name.strip()
                if norm_url:
                    existing.website_url = norm_url
                    existing.domain = extract_domain(norm_url)
                if notes is not None:
                    existing.notes = notes.strip() or None
                existing.content_hash = content_hash
                company_id = existing.id
                row_num = existing.sheet_row_number

        _create_run_record(rid, trigger_type, {"single_company_id": company_id, "name": name})
        ok, saved_verdict, err = await _process_one_company(
            company_id, rid, settings, enrich_fn=enrich_fn, judge_fn=judge_fn
        )

        sheet_updated = 0
        sheets = sheets_client or pipeline_source(settings)
        if ok and saved_verdict is not None and row_num is not None and sheets.is_configured:
            try:
                rows = await asyncio.to_thread(sheets.read_company_rows)
                target = next((r for r in rows if r.canonical_key == canonical_key and not r.validation_error), None)
                if target is None or target.content_hash != content_hash:
                    raise RuntimeError("Sheet inputs differ. Next poll will use the current Sheet values.")
                item = _verdict_to_writeback(target.row_number, saved_verdict, rid, clear_force=target.force_refresh)
                item.expected_input = target
                sheet_updated = await asyncio.to_thread(sheets.write_updates, [item])
                if sheet_updated != 1:
                    raise RuntimeError("Incomplete write-back. Retry on next poll.")
                now = datetime.now(UTC)
                with session_scope() as session:
                    c = session.get(Company, company_id)
                    if c:
                        c.last_synced_at = now
                        c.sheet_row_number = target.row_number
                    v = session.get(Verdict, saved_verdict.id)
                    if v:
                        v.synced_to_sheet_at = now
            except Exception as sync_exc:
                err = f"Sheet write-back pending: {truncate(str(sync_exc), 180)}"
                logger.warning("%s", err)

        with session_scope() as session:
            run = session.get(PipelineRun, rid)
            if run is not None:
                run.status = ("partial_failure" if err else "completed") if ok else "failed"
                run.finished_at = datetime.now(UTC)
                run.companies_seen = 1
                run.companies_processed = 1
                run.companies_succeeded = 1 if ok else 0
                run.companies_failed = 0 if ok else 1
                run.sheet_rows_updated = sheet_updated
                run.error_summary = err

        return rid, company_id, saved_verdict, err
    finally:
        release_pipeline_lock(owner)
