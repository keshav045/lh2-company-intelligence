"""Offline acceptance path through the real scheduler, browser, verifier, DB and API."""

import asyncio
import json
import threading
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

import gspread
import httpx
from apscheduler.events import EVENT_JOB_ERROR, EVENT_JOB_EXECUTED
from google.oauth2.service_account import Credentials
from sqlalchemy import select

from app.config import Settings
from app.db import get_active_lock, init_db, reset_db_state, session_scope
from app.models import Company, PipelineRun, Signal, Verdict
from app.pipeline.scheduler import PipelineScheduler
from app.sheets.client import SCOPES
from tests.test_playwright_smoke import _FixtureHandler
from tests.test_sheets_sync import FakeWorksheet


async def test_poll_append_judge_sync_query_and_repair(client, test_settings, monkeypatch):
    # The only socket used for company content is this loopback JS fixture.
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    ws = FakeWorksheet([["Company Name", "Website", "Notes", "Force Refresh"]])
    test_settings.scheduler_enabled = True
    test_settings.allow_private_urls_for_testing = True
    test_settings.browser_max_subpages = 0
    test_settings.google_sheet_id = "fixture"
    test_settings.groq_api_key = "mock"
    test_settings.require_trigger_key = True
    account = Mock()
    monkeypatch.setattr(Settings, "load_service_account_info", lambda self: {"type": "mock"})
    monkeypatch.setattr(Credentials, "from_service_account_info", account)
    authorize = Mock()
    gc = authorize.return_value
    gc.open_by_key.return_value.worksheet.return_value = ws
    monkeypatch.setattr(gspread, "authorize", authorize)
    requests = []
    prompts = []

    async def offline_http(transport, request):
        host = request.url.host
        requests.append(host)
        if host == "api.ashbyhq.com":
            return httpx.Response(200, json={"jobs": [{"title": "RLHF Research Engineer"}]})
        if host == "api.groq.com":
            body = json.loads(request.content)
            prompt = body["messages"][1]["content"]
            prompts.append(prompt)
            data = json.loads(prompt.split("<untrusted_signal_data>\n")[1].split("\n</")[0])
            passages = [s["passages"] for s in data["signals"]]
            site = next(k for k, text in passages[0].items() if "reasoning LLM" in text)
            role = next(k for k, text in passages[1].items() if "RLHF Research Engineer" in text)
            answer = {
                "fit_call": "STRONG_FIT", "fit_track": "DEMAND_BUYER", "confidence": 97,
                "reasoning": "Model training and RLHF hiring suggest demand for expert evaluations.",
                "evidence": [
                    {"signal_ref": "SIG-1", "claim": "The lab trains reasoning models.",
                     "quote_or_fact": site, "source_url": None, "source_type": "playwright_site",
                     "strength": "strong"},
                    {"signal_ref": "SIG-2", "claim": "The lab is recruiting for RLHF.",
                     "quote_or_fact": role, "source_url": None, "source_type": "ats_hiring",
                     "strength": "strong"},
                ],
                "follow_up_question": "Which reasoning benchmarks need expert annotation?",
            }
            return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})
        return httpx.Response(429)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline_http)
    scheduler = PipelineScheduler(test_settings)
    scheduler.start()
    try:
        # Advance the registered interval job twice without waiting ten minutes.
        events = asyncio.Queue()
        scheduler._scheduler.add_listener(events.put_nowait, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)

        async def poll():
            [job] = scheduler._scheduler.get_jobs()
            job.modify(next_run_time=datetime.now(UTC))
            event = await asyncio.wait_for(events.get(), timeout=60)
            assert not event.exception
            return client.get("/api/runs").json()[0]

        assert (await poll())["companies_seen"] == 0
        ws.grid.extend([["Apex Frontier", url, "private-fixture", ""], ["Duplicate", url, "", ""]])
        result = await poll()
        assert result["trigger_type"] == "scheduler" and result["status"] == "completed"
        assert result["companies_processed"] == 1 and result["sheet_rows_updated"] == 2
        assert ws.grid[1][4:8] == ["DONE", "STRONG_FIT", "DEMAND_BUYER", "68"]
        assert ws.grid[2][4] == "DUPLICATE"
        assert "RLHF Research Engineer" in ws.grid[1][9]
        assert result["id"][:8] == ws.grid[1][14]
        assert len(prompts) == 1 and "private-fixture" not in prompts[0]
        assert {"api.github.com", "huggingface.co", "hn.algolia.com"} <= set(requests)
        account.assert_called_with({"type": "mock"}, scopes=SCOPES)
        authorize.assert_called_with(account.return_value)
        gc.open_by_key.assert_called_with("fixture")
        gc.open_by_key.return_value.worksheet.assert_called_with("Sheet1")
        assert get_active_lock() is None

        # Reopen the on-disk database before the authenticated on-demand repair.
        reset_db_state()
        init_db(test_settings)
        [company] = client.get("/api/companies?fit_call=STRONG_FIT").json()
        detail = client.get("/api/companies/" + company["id"]).json()
        assert detail["notes"] is None
        assert [s["status"] for s in detail["signals"]] == ["ok", "ok", "rate_limited", "rate_limited", "rate_limited"]
        v = detail["latest_verdict"]
        assert (v["raw_confidence"], v["confidence"], v["signals_ok"]) == (97, 68, 2)
        assert v["llm_provider"] == "groq" and v["synced_to_sheet_at"]
        assert v["follow_up_question"] == ws.grid[1][10]
        assert v["evidence"][1]["source_url"] == "https://jobs.ashbyhq.com/apex-frontier"
        assert v["evidence"][0]["quote_or_fact"] in prompts[0]

        def trigger():
            headers = {"X-Trigger-Key": "test-secret-key", "X-Trigger-Source": "github_actions"}
            accepted = client.post("/api/runs/trigger", headers=headers, json={"force": False})
            assert accepted.status_code == 202
            return client.get(accepted.json()["status_url"]).json()

        before = ws.grid[1][9]
        ws.grid[1][9] = ""
        repair = trigger()
        assert repair["trigger_type"] == "github_actions" and repair["companies_processed"] == 0
        assert repair["sheet_rows_updated"] == 1 and ws.grid[1][9] == before
        assert trigger()["sheet_rows_updated"] == 0
        assert len(prompts) == 1 and len(ws.grid) == 3
        with session_scope() as session:
            assert session.scalars(select(Company)).one().id == company["id"]
            assert session.scalars(select(Verdict)).one().run_id == result["id"]
            assert len(session.scalars(select(Signal)).all()) == 5
            assert len(session.scalars(select(PipelineRun)).all()) == 4
    finally:
        scheduler.stop()
        server.shutdown()
        server.server_close()
        thread.join()
