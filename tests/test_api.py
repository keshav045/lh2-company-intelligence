"""FastAPI endpoint tests: dashboard, health, querying, locking, auth, and rate limiting."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import acquire_pipeline_lock, release_pipeline_lock, session_scope
from app.models import Company, PipelineRun, Signal, Verdict


def _seed_company() -> str:
    with session_scope() as session:
        run = PipelineRun(id="run-seed-1", trigger_type="test", status="completed", companies_seen=1, companies_processed=1, companies_succeeded=1)
        session.add(run)
        company = Company(
            id="comp-seed-1",
            canonical_key="domain:huggingface.co",
            name="Hugging Face",
            website_url="https://huggingface.co",
            domain="huggingface.co",
            source="sheet",
            sheet_row_number=2,
            status="done",
        )
        session.add(company)
        session.flush()
        session.add(
            Signal(
                company_id=company.id,
                run_id=run.id,
                signal_ref="SIG-1",
                signal_key="playwright_site",
                engine="playwright_chromium",
                status="ok",
                source_url="https://huggingface.co",
                summary="Rendered homepage",
                data_json={"title": "Hugging Face"},
                elapsed_ms=850,
            )
        )
        session.add(
            Verdict(
                company_id=company.id,
                run_id=run.id,
                is_latest=True,
                fit_call="STRONG_FIT",
                fit_track="BOTH",
                confidence=86,
                raw_confidence=86,
                reasoning="Clear open model and dataset ecosystem.",
                evidence_json=[{"signal_ref": "SIG-1", "claim": "Active AI hub", "source_url": "https://huggingface.co"}],
                follow_up_question="Where do you see eval bottlenecks for enterprise datasets?",
                grounding_status="verified",
                grounding_issues_json=[],
                signals_ok=4,
                signals_total=5,
                llm_provider="gemini",
                llm_model="gemini-2.5-flash",
                latency_ms=420,
            )
        )
        return company.id


def test_dashboard_health_stats_and_rubric(client: TestClient) -> None:
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "LH2 AI Labs" in r_home.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    body = r_health.json()
    assert body["status"] == "ok"
    assert body["database"]["ok"] is True

    r_rubric = client.get("/api/rubric")
    assert r_rubric.status_code == 200
    assert any(v["key"] == "STRONG_FIT" for v in r_rubric.json()["verdicts"])

    _seed_company()
    r_stats = client.get("/api/stats")
    assert r_stats.status_code == 200
    assert r_stats.json()["fit_counts"]["STRONG_FIT"] == 1
    assert r_stats.json()["avg_confidence"] == 86.0


def test_query_and_filter_companies_and_detail(client: TestClient) -> None:
    cid = _seed_company()

    r_all = client.get("/api/companies")
    assert r_all.status_code == 200
    assert len(r_all.json()) == 1

    assert len(client.get("/api/companies?fit_call=STRONG_FIT").json()) == 1
    assert len(client.get("/api/companies?fit_call=WEAK_FIT").json()) == 0
    assert len(client.get("/api/companies?q=dataset").json()) == 1

    r_detail = client.get(f"/api/companies/{cid}")
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["latest_verdict"]["fit_call"] == "STRONG_FIT"
    assert len(detail["signals"]) == 1
    assert detail["signals"][0]["engine"] == "playwright_chromium"

    assert client.get("/api/companies/does-not-exist").status_code == 404


def test_trigger_cooldown_lock_and_api_key(client: TestClient, test_settings: Settings) -> None:
    # Active lock returns 409
    acquire_pipeline_lock("holder", run_id="active-123", ttl_minutes=15)
    try:
        r_conflict = client.post("/api/runs/trigger")
        assert r_conflict.status_code == 409
        assert "active-123" in r_conflict.json()["detail"]
    finally:
        release_pipeline_lock("holder")

    # First unauthenticated manual trigger succeeds
    r_ok = client.post("/api/runs/trigger", json={"force": False})
    assert r_ok.status_code == 202
    run_id = r_ok.json()["run_id"]
    assert client.get(f"/api/runs/{run_id}").status_code == 200

    # Immediate second unauthenticated trigger hits cooldown (429)
    r_cool = client.post("/api/runs/trigger", json={"force": False})
    assert r_cool.status_code == 429

    # Valid X-Trigger-Key bypasses cooldown
    r_auth = client.post(
        "/api/runs/trigger",
        headers={"X-Trigger-Key": "test-secret-key", "X-Trigger-Source": "github_actions"},
        json={"force": False},
    )
    assert r_auth.status_code == 202
    assert r_auth.json()["trigger_type"] == "github_actions"


def test_old_verdict_stays_in_history_after_failed_update(client: TestClient) -> None:
    cid = _seed_company()
    with session_scope() as session:
        session.get(Company, cid).status = "error"
    assert client.get("/api/stats").json()["judged_companies"] == 0
    assert not client.get("/api/companies?fit_call=STRONG_FIT").json()
    detail = client.get(f"/api/companies/{cid}").json()
    assert detail["latest_verdict"] is None
    assert len(detail["verdict_history"]) == 1


def test_sheets_status_when_unconfigured(client: TestClient) -> None:
    r = client.get("/api/sheets/status")
    assert r.status_code == 200
    assert r.json()["configured"] is False
    assert r.json()["connected"] is False
