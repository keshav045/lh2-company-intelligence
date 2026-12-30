"""Time-controlled lease races against the real SQLite lock and worksheet adapter."""

import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import db
from app.db import (
    LeaseLostError,
    acquire_pipeline_lock,
    get_active_lock,
    release_pipeline_lock,
    session_scope,
)
from app.models import Company, PipelineRun, Signal, Verdict
from app.pipeline import lease
from app.pipeline.orchestrator import (
    RunAlreadyInProgressError,
    analyze_single_company,
    run_pipeline,
    run_uploaded_companies,
)
from app.sheets import client as sheets
from app.sheets.client import GoogleSheetsClient
from tests.test_pipeline_orchestrator import _fake_signals, _make_fake_judge
from tests.test_sheets_sync import FakeWorksheet


@pytest.fixture
def clock(monkeypatch, test_settings):
    test_settings.stale_lock_minutes = 2
    test_settings.company_timeout_seconds = 240

    class Clock:
        instant = datetime.now(UTC)

        @classmethod
        def now(cls, tz):
            return cls.instant

        @classmethod
        def advance(cls, seconds):
            cls.instant += timedelta(seconds=seconds)

    monkeypatch.setattr(db, "datetime", Clock)
    return Clock


@pytest.fixture
def batch(test_settings):
    ws = FakeWorksheet([["Name", "Website", "Notes", "Force Refresh"], ["A", "a.example", "", "TRUE"]])
    source = GoogleSheetsClient(test_settings, worksheet=ws)
    judge, calls = _make_fake_judge()

    async def enrich(ctx, settings):
        return _fake_signals(ctx, settings)

    async def run(**overrides):
        kwargs = {"sheets_client": source, "enrich_fn": enrich, "judge_fn": judge}
        return await run_pipeline(test_settings, **{**kwargs, **overrides})

    return ws, run, calls


@pytest.fixture
def quick_heartbeat(monkeypatch):
    original = lease.RunLease.__init__

    def fast(self, *args):
        original(self, *args)
        assert self.interval == 40  # production heartbeat for a two-minute lease
        self.interval = 0.025

    monkeypatch.setattr(lease.RunLease, "__init__", fast)


@pytest.mark.parametrize("phase", ["read", "enrich", "judge", "write"])
async def test_slow_step_outlives_original_lease_without_overlap(
    phase, clock, quick_heartbeat, batch, monkeypatch
):
    ws, run, calls = batch
    entered, release = Event(), Event()
    kwargs = {}

    if phase in {"read", "write"}:
        method = "get_all_values" if phase == "read" else "batch_update"
        normal = getattr(ws, method)

        def slow(*args, **kw):
            entered.set()
            assert release.wait(10)
            return normal(*args, **kw)

        monkeypatch.setattr(ws, method, slow)
    else:
        async def slow(*args):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            if phase == "enrich":
                return _fake_signals(*args)
            judge, _ = _make_fake_judge()
            return await judge(*args)

        kwargs[phase + "_fn"] = slow

    worker = asyncio.create_task(run(**kwargs))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        owner = get_active_lock().owner_id
        for _ in range(4):
            clock.advance(45)
            # Allow a real heartbeat to commit at each simulated time.
            async with asyncio.timeout(3):
                while True:
                    row = get_active_lock()
                    assert row and row.owner_id == owner
                    if row.expires_at.replace(tzinfo=UTC) == clock.instant + timedelta(minutes=2):
                        break
                    await asyncio.sleep(0.01)
        with pytest.raises(RunAlreadyInProgressError):
            await run()
    finally:
        release.set()
        result = await worker
    assert result["status"] == "completed" and result["sheet_rows_updated"] == 1
    assert (await run())["companies_processed"] == 0
    assert len(calls) == (0 if phase == "judge" else 1)
    assert get_active_lock() is None


async def test_takeover_during_judge_cannot_overwrite_successor(clock, batch):
    ws, run, calls = batch

    async def stale_judge(*args):
        clock.advance(121)
        assert (await run(run_id="successor"))["status"] == "completed"
        judge, _ = _make_fake_judge()
        return await judge(*args)

    with pytest.raises(LeaseLostError):
        await run(run_id="old", judge_fn=stale_judge)
    with session_scope() as session:
        assert session.get(PipelineRun, "old").status == "failed"
        assert session.get(PipelineRun, "successor").status == "completed"
        assert session.scalars(select(Company)).one().status == "done"
        verdict = session.scalars(select(Verdict)).one()
        assert verdict.is_latest and verdict.run_id == "successor" and verdict.synced_to_sheet_at
    assert len(ws.batch_calls) == 1
    assert (await run())["companies_processed"] == 0 and calls == ["A"]


async def test_heartbeat_loss_cancels_slow_enrichment(clock, quick_heartbeat, batch):
    ws, run, calls = batch
    cancelled = Event()

    async def stale(*args):
        clock.advance(121)
        assert acquire_pipeline_lock("new", run_id="winner")[0]
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    with pytest.raises(LeaseLostError):
        await asyncio.wait_for(run(enrich_fn=stale), timeout=3)
    assert cancelled.is_set() and not calls and not ws.batch_calls
    assert get_active_lock().owner_id == "new"
    with session_scope() as session:
        assert not session.scalars(select(Signal)).all()
        assert session.scalars(select(PipelineRun)).one().status == "failed"
    release_pipeline_lock("new")
    assert (await run())["companies_processed"] == 1 and calls == ["A"]


@pytest.mark.parametrize("operation", ["headers", "retry", "after_write"])
async def test_lost_lease_prevents_further_sheet_mutations_and_false_sync(
    operation, clock, batch, monkeypatch
):
    ws, run, calls = batch
    normal = ws.batch_update

    def takeover():
        clock.advance(121)
        assert acquire_pipeline_lock("new", run_id="winner")[0]

    def read_before_expiry():
        takeover()
        return [list(row) for row in ws.grid]

    attempts = []

    def write(*args, **kwargs):
        attempts.append(1)
        if operation == "retry":
            raise RuntimeError("503")
        normal(*args, **kwargs)
        takeover()

    with monkeypatch.context() as patch:
        if operation == "headers":
            patch.setattr(ws, "get_all_values", read_before_expiry)
        else:
            patch.setattr(ws, "batch_update", write)
            patch.setattr(sheets, "time", SimpleNamespace(sleep=lambda _: takeover()))
        with pytest.raises(LeaseLostError):
            await run()
    assert get_active_lock().owner_id == "new"
    if operation == "headers":
        assert len(ws.grid[0]) == 4 and not calls
    else:
        assert attempts == [1]
        with session_scope() as session:
            assert session.scalars(select(Verdict)).one().synced_to_sheet_at is None
            assert session.scalars(select(Company)).one().last_synced_at is None
    release_pipeline_lock("new")
    recovered = await run()
    assert recovered["companies_processed"] == int(operation == "headers")
    assert recovered["sheet_rows_updated"] == int(operation != "after_write")
    assert len(ws.batch_calls) == 1
    with session_scope() as session:
        assert session.scalars(select(Verdict)).one().synced_to_sheet_at
    assert calls == ["A"] and ws.grid[1][4] == "DONE" and ws.grid[1][3] == ""
    assert (await run())["sheet_rows_updated"] == 0


async def test_cancel_waits_for_inflight_sheet_write(clock, quick_heartbeat, batch, monkeypatch):
    ws, run, calls = batch
    started, release = Event(), Event()
    normal = ws.batch_update

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(10)
        normal(*args, **kwargs)

    monkeypatch.setattr(ws, "batch_update", slow)
    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0.04)
        task.cancel()
        await asyncio.sleep(0.04)
        assert not task.done()
        with pytest.raises(RunAlreadyInProgressError):
            await run()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert get_active_lock() is None
    assert (await run())["companies_processed"] == 0
    assert calls == ["A"]


@pytest.mark.parametrize("mode", ["single", "upload"])
async def test_other_entry_points_stop_before_judgment_on_takeover(mode, clock, test_settings):
    judge, calls = _make_fake_judge()

    async def lose_lease(ctx, settings):
        clock.advance(121)
        assert acquire_pipeline_lock("other", run_id="replacement")[0]
        return _fake_signals(ctx, settings)

    if mode == "upload":
        with session_scope() as session:
            session.add(Company(id="upload", name="A", canonical_key="domain:a.example", source="upload"))
        work = run_uploaded_companies(test_settings, ["upload"], enrich_fn=lose_lease, judge_fn=judge)
    else:
        work = analyze_single_company(
            test_settings, name="A", website_url="a.example", enrich_fn=lose_lease, judge_fn=judge
        )

    with pytest.raises(LeaseLostError):
        await work
    assert not calls and get_active_lock().owner_id == "other"
    with session_scope() as session:
        assert session.scalars(select(PipelineRun)).one().status == "failed"
        assert not session.scalars(select(Signal)).all()
        assert not session.scalars(select(Verdict)).all()
    release_pipeline_lock("other")
