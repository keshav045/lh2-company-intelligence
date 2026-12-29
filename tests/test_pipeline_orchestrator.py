"""End-to-end pipeline orchestrator tests: idempotency, dedup, faults, and locking."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import Settings
from app.db import acquire_pipeline_lock, release_pipeline_lock, session_scope
from app.enrichers.base import CompanyContext, SignalResult
from app.models import Company, Signal, Verdict
from app.pipeline.orchestrator import RunAlreadyInProgressError, run_pipeline
from app.schemas import EvidenceItem, VerifiedVerdict
from app.sheets.client import GoogleSheetsClient
from tests.test_sheets_sync import FakeWorksheet


def _fake_signals(ctx: CompanyContext, _settings: Settings) -> list[SignalResult]:
    return [
        SignalResult("SIG-1", "playwright_site", "playwright_chromium", "ok", ctx.website_url, "Rendered ok", observed_urls=[ctx.website_url or ""]),
        SignalResult("SIG-2", "ats_hiring", "http_public_ats_api", "ok", "https://jobs.ashbyhq.com/x", "2 AI roles", observed_urls=["https://jobs.ashbyhq.com/x"]),
    ]


def _make_fake_judge(fail_names: set[str] | None = None):
    calls: list[str] = []

    async def _judge(ctx: CompanyContext, signals: list[SignalResult], _settings: Settings) -> VerifiedVerdict:
        calls.append(ctx.name)
        if fail_names and ctx.name in fail_names:
            raise RuntimeError("LLM 429 quota exceeded")
        return VerifiedVerdict(
            fit_call="STRONG_FIT",
            fit_track="DEMAND_BUYER",
            confidence=65,
            raw_confidence=80,
            reasoning=f"{ctx.name} shows strong post-training demand signals across rendered site and hiring.",
            evidence=[
                EvidenceItem(
                    claim="Active AI site",
                    signal_ref="SIG-1",
                    source_type="playwright_site",
                    source_url=ctx.website_url,
                    quote_or_fact="Rendered ok",
                    strength="moderate",
                )
            ],
            follow_up_question=f"How does {ctx.name} evaluate post-trained models today?",
            grounding_status="adjusted",
            grounding_issues=["Only 2 signals succeeded; confidence capped at 68."],
            signals_ok=2,
            signals_total=2,
            llm_provider="fake",
            llm_model="fake-v1",
            latency_ms=10,
        )

    return _judge, calls


@pytest.mark.asyncio
async def test_pipeline_end_to_end_dedup_and_rerun_idempotency(test_settings: Settings) -> None:
    ws = FakeWorksheet(
        [
            ["Company Name", "Website", "Notes", "Force Refresh"],
            ["Alpha AI", "https://alpha.ai", "Frontier lab", ""],
            ["Alpha Duplicate", "https://www.alpha.ai/", "Duplicate row", ""],
            ["Beta Data", "https://beta-data.io", "Clinical corpus", ""],
        ]
    )
    sheets = GoogleSheetsClient(test_settings, worksheet=ws)
    judge_fn, judge_calls = _make_fake_judge()

    async def enrich_fn(ctx: CompanyContext, s: Settings):
        return _fake_signals(ctx, s)

    # First run processes Alpha AI & Beta Data, flags row 3 DUPLICATE
    res1 = await run_pipeline(
        test_settings,
        trigger_type="test",
        sheets_client=sheets,
        enrich_fn=enrich_fn,
        judge_fn=judge_fn,
    )
    assert res1["status"] == "completed"
    assert res1["companies_seen"] == 3
    assert res1["companies_processed"] == 2
    assert res1["companies_succeeded"] == 2
    assert res1["duplicates_detected"] == 1
    assert res1["sheet_rows_updated"] == 3
    assert ws.grid[1][4] == "DONE"
    assert ws.grid[2][4] == "DUPLICATE"
    assert ws.grid[3][4] == "DONE"

    with session_scope() as session:
        assert len(session.execute(select(Company)).scalars().all()) == 2
        assert len(session.execute(select(Signal)).scalars().all()) == 4
        assert len(session.execute(select(Verdict)).scalars().all()) == 2

    # Second run with unchanged Sheet must NOT duplicate or re-call LLM!
    res2 = await run_pipeline(
        test_settings,
        trigger_type="scheduler",
        sheets_client=sheets,
        enrich_fn=enrich_fn,
        judge_fn=judge_fn,
    )
    assert res2["companies_processed"] == 0
    assert len(judge_calls) == 2  # unchanged!

    # Adding a new row picks it up without restart!
    ws.grid.append(["Gamma Models", "https://gamma.ai", "New row", ""])
    res3 = await run_pipeline(
        test_settings,
        trigger_type="scheduler",
        sheets_client=sheets,
        enrich_fn=enrich_fn,
        judge_fn=judge_fn,
    )
    assert res3["companies_processed"] == 1
    assert res3["companies_succeeded"] == 1
    assert ws.grid[4][4] == "DONE"
    with session_scope() as session:
        assert len(session.execute(select(Company)).scalars().all()) == 3


@pytest.mark.asyncio
async def test_pipeline_survives_partial_failure_and_retries(test_settings: Settings) -> None:
    ws = FakeWorksheet(
        [
            ["Company Name", "Website", "Notes"],
            ["FailCo", "https://fail.example", "Will hit 429"],
            ["GoodCo", "https://good.example", "Should still succeed"],
        ]
    )
    sheets = GoogleSheetsClient(test_settings, worksheet=ws)
    judge_fail, _ = _make_fake_judge(fail_names={"FailCo"})

    async def enrich_fn(ctx: CompanyContext, s: Settings):
        return _fake_signals(ctx, s)

    res1 = await run_pipeline(
        test_settings,
        trigger_type="test",
        sheets_client=sheets,
        enrich_fn=enrich_fn,
        judge_fn=judge_fail,
    )
    assert res1["status"] == "partial_failure"
    assert res1["companies_succeeded"] == 1
    assert res1["companies_failed"] == 1
    assert ws.grid[1][3] == "ERROR"
    assert ws.grid[2][3] == "DONE"

    # Retry succeeds for FailCo only!
    judge_ok, calls_retry = _make_fake_judge()
    res2 = await run_pipeline(
        test_settings,
        trigger_type="test",
        sheets_client=sheets,
        enrich_fn=enrich_fn,
        judge_fn=judge_ok,
    )
    assert res2["status"] == "completed"
    assert calls_retry == ["FailCo"]
    assert ws.grid[1][3] == "DONE"


@pytest.mark.asyncio
async def test_pipeline_lock_blocks_overlap_and_reclaims_stale_lease(test_settings: Settings) -> None:
    acquired, _ = acquire_pipeline_lock("worker-a", run_id="run-a", ttl_minutes=15)
    assert acquired is True

    with pytest.raises(RunAlreadyInProgressError):
        await run_pipeline(test_settings, trigger_type="manual_api")

    # Expire lease artificially and verify reclamation works
    release_pipeline_lock("worker-a")
    acquired_again, _ = acquire_pipeline_lock("worker-b", run_id="run-b", ttl_minutes=0)
    assert acquired_again is True
    acquired_reclaimed, _ = acquire_pipeline_lock("worker-c", run_id="run-c", ttl_minutes=15)
    assert acquired_reclaimed is True
    release_pipeline_lock("worker-c")
