"""Regression coverage for leases, Sheets retry semantics and public mutations."""

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from gspread.http_client import HTTPClient
from gspread.worksheet import Worksheet
from sqlalchemy import select

from app import cli
from app.api import routes
from app.db import (
    acquire_pipeline_lock,
    get_active_lock,
    refresh_pipeline_lock,
    release_pipeline_lock,
    session_scope,
)
from app.judge.rubric import PROMPT_VERSION
from app.models import Company, PipelineRun, Verdict
from app.pipeline import orchestrator
from app.sheets import client as sheets
from tests.test_pipeline_orchestrator import _fake_signals, _make_fake_judge
from tests.test_sheets_sync import FakeWorksheet


async def enrich(ctx, settings):
    return _fake_signals(ctx, settings)


def test_gspread_qualifies_each_range_only_once_on_retry(test_settings, monkeypatch):
    # Use the installed Worksheet implementation. It mutates every range in place.
    http = Mock(spec=HTTPClient)
    http.values_batch_update.side_effect = [RuntimeError("503"), {"totalUpdatedRows": 1}]
    ws = Worksheet(Mock(), {"title": "Leads"}, spreadsheet_id="mock", client=http)
    monkeypatch.setattr(ws, "get_all_values", lambda: [["Name", *sheets.OUTPUT_COLUMNS], ["A"]])
    monkeypatch.setattr(sheets, "time", SimpleNamespace(sleep=lambda delay: None))
    source = sheets.GoogleSheetsClient(test_settings, worksheet=ws)
    assert source.write_updates([sheets.SheetWriteBack(2, "DONE", reasoning="=literal()")]) == 1
    assert http.values_batch_update.call_count == 2
    for call in http.values_batch_update.call_args_list:
        body = call.kwargs["body"]
        assert body["valueInputOption"] == "RAW"
        assert body["data"][0]["range"] == "'Leads'!B2"
        assert body["data"][4]["values"] == [["=literal()"]]


async def test_retry_rechecks_rows_and_marks_only_successful_writes(test_settings, monkeypatch):
    ws = FakeWorksheet([["Name", "Website"], ["A", "a.example"], ["B", "b.example"]])
    source = sheets.GoogleSheetsClient(test_settings, worksheet=ws)
    save = ws.batch_update
    judge, calls = _make_fake_judge()

    def interrupt(*args, **kwargs):
        ws.grid[1] = ["Replacement", "new.example"]
        ws.batch_update = save
        raise RuntimeError("503")

    monkeypatch.setattr(sheets, "time", SimpleNamespace(sleep=lambda delay: None))
    ws.batch_update = interrupt

    async def run():
        return await orchestrator.run_pipeline(
            test_settings, sheets_client=source, enrich_fn=enrich, judge_fn=judge
        )

    first = await run()
    assert first["status"] == "partial_failure" and first["sheet_rows_updated"] == 1
    assert ws.grid[1] == ["Replacement", "new.example"]
    assert ws.grid[2][2] == "DONE"
    with session_scope() as session:
        rows = session.execute(select(Company.name, Verdict.synced_to_sheet_at).join(Verdict)).all()
        assert {name: bool(at) for name, at in rows} == {"A": False, "B": True}
    assert (await run())["companies_processed"] == 1
    assert sorted(calls) == ["A", "B", "Replacement"]


async def test_partial_chunk_failure_and_diagnostic_repair(test_settings):
    test_settings.max_companies_per_run = 20
    ws = FakeWorksheet([["Name", "Website", "Force Refresh"]]
                       + [[str(i), f"row{i}.example", "TRUE"] for i in range(16)])
    source = sheets.GoogleSheetsClient(test_settings, worksheet=ws)
    save = ws.batch_update
    judge, calls = _make_fake_judge()

    def fail_second(data, **kw):
        assert len(data) % 13 == 0
        if ws.batch_calls:
            raise RuntimeError("sensitive-response-marker")
        save(data, **kw)

    async def run():
        return await orchestrator.run_pipeline(
            test_settings, sheets_client=source, enrich_fn=enrich, judge_fn=judge
        )

    with patch.object(ws, "batch_update", fail_second):
        result = await run()
    assert result["status"] == "partial_failure" and result["sheet_rows_updated"] == 15
    assert "sensitive-response-marker" not in result["error_summary"]
    retry = await run()
    assert retry["sheet_rows_updated"] == 1 and retry["companies_processed"] == 0
    assert len(calls) == 16 and all(row[2] == "" for row in ws.grid[1:])
    ws.grid.append(["Dupe", "row1.example"])
    await run()
    ws.grid[-1][ws.grid[0].index("Evidence")] = "stale"
    assert (await run())["sheet_rows_updated"] == 1
    assert ws.grid[-1][ws.grid[0].index("Evidence")] == ""
    assert (await run())["sheet_rows_updated"] == 0


def test_lease_expiry_fails_old_run_without_replacing_new_owner(test_settings):
    with session_scope() as session:
        session.add(PipelineRun(id="old", trigger_type="scheduler", status="running"))
    assert acquire_pipeline_lock("first", run_id="old", ttl_minutes=0)[0]
    assert acquire_pipeline_lock("second", run_id="next")[0]
    assert not refresh_pipeline_lock("first", run_id="old")
    release_pipeline_lock("first")
    assert get_active_lock().owner_id == "second"
    with session_scope() as session:
        run = session.get(PipelineRun, "old")
        assert run.status == "failed" and run.finished_at is not None
    release_pipeline_lock("second")


async def test_cancelled_run_releases_lease_and_resumes(test_settings):
    ws = FakeWorksheet([["Name", "Website"], ["A", "a.example"]])
    source = sheets.GoogleSheetsClient(test_settings, worksheet=ws)

    async def cancelled(ctx, settings):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await orchestrator.run_pipeline(test_settings, sheets_client=source, enrich_fn=cancelled)
    assert get_active_lock() is None
    with session_scope() as session:
        assert session.scalars(select(PipelineRun)).one().status == "failed"
    judge, _ = _make_fake_judge()
    result = await orchestrator.run_pipeline(
        test_settings, sheets_client=source, enrich_fn=enrich, judge_fn=judge
    )
    assert result["companies_processed"] == 1 and ws.grid[1][2] == "DONE"


def test_force_auth_precedes_cooldown_and_queued_job_owns_lock(client, monkeypatch):
    recorded = []

    async def run(settings, **kwargs):
        lock = get_active_lock()
        recorded.append((lock.owner_id, lock.run_id, kwargs["reserved_owner"]))

    monkeypatch.setattr(routes, "run_pipeline", run)
    assert client.post("/api/runs/trigger", json={"force": True}).status_code == 401
    reply = client.post("/api/runs/trigger", json={})
    assert reply.status_code == 202
    owner, rid, reserved = recorded[0]
    assert owner == reserved and rid == reply.json()["run_id"]
    assert get_active_lock() is None


def test_upload_cannot_race_scheduler_or_replace_sheet_inputs(client, monkeypatch):
    data = {"file": ("batch.csv", b"Name,Website\nOther,sample.example\n")}
    parse = routes.parse_uploaded_spreadsheet

    def race(*args):
        acquire_pipeline_lock("scheduler", run_id="active")
        return parse(*args)

    with patch.object(routes, "parse_uploaded_spreadsheet", race):
        assert client.post("/api/companies/upload", files=data).status_code == 409
    release_pipeline_lock("scheduler")
    assert client.get("/api/companies").json() == []
    with session_scope() as session:
        session.add(Company(canonical_key="domain:sample.example", name="Original", sheet_row_number=2))
    result = client.post("/api/companies/upload", files=data)
    assert result.json()["invalid"] == 1
    assert client.get("/api/companies").json()[0]["name"] == "Original"
    assert get_active_lock() is None


def test_on_demand_cache_and_explicit_refresh(client, monkeypatch):
    judge, calls = _make_fake_judge()

    async def decide(*args):
        return (await judge(*args)).model_copy(update={"prompt_version": PROMPT_VERSION})

    async def analyze(*args, **kw):
        return await orchestrator.analyze_single_company(*args, enrich_fn=enrich, judge_fn=decide, **kw)

    monkeypatch.setattr(routes, "analyze_single_company", analyze)
    payload = {"name": "Lab", "website_url": "lab.example"}
    headers = {"X-Trigger-Key": "test-secret-key"}
    first = client.post("/api/companies/analyze", json=payload, headers=headers).json()
    second = client.post("/api/companies/analyze", json=payload, headers=headers).json()
    assert first["run_id"] == second["run_id"] and calls == ["Lab"]
    cid = first["company"]["id"]
    refresh = client.post(f"/api/companies/{cid}/refresh", headers=headers).json()
    assert refresh["run_id"] != first["run_id"] and calls == ["Lab", "Lab"]
    assert len(refresh["company"]["verdict_history"]) == 2
    assert len(client.get("/api/companies").json()) == 1


def test_cli_status_and_repeat_run(test_settings, monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    test_settings.local_demo_csv = True
    data = tmp_path / "data"
    data.mkdir()
    path = data / "demo_companies.csv"
    path.write_text("Company,Website\nLocal,local.example\n", encoding="utf-8")
    judge, calls = _make_fake_judge()

    async def run(*args, **kw):
        return await orchestrator.run_pipeline(*args, enrich_fn=enrich, judge_fn=judge, **kw)

    monkeypatch.setattr(cli, "run_pipeline", run)

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", ["app.cli", *args])
        assert cli.main() == 0
        return json.loads(capsys.readouterr().out)

    status = invoke("status")
    assert status["source"] == "local_csv" and status["db_ok"] and not status["sheets_ok"]
    first = invoke("run")
    assert first["status"] == "completed" and first["sheet_rows_updated"] == 1
    assert invoke("run", "--no-retry-failed")["companies_processed"] == 0
    assert calls == ["Local"]
