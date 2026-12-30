"""Single-company public submissions and downloadable workbooks."""

from io import BytesIO
from urllib.parse import urlsplit

import pytest
from openpyxl import load_workbook
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import select

from app.api import routes
from app.db import session_scope
from app.models import Company, Verdict
from app.pipeline import orchestrator
from app.sheets.client import GoogleSheetsClient
from app.utils.url_safety import UnsafeURLError
from tests.test_api import _seed_company
from tests.test_pipeline_orchestrator import _fake_signals, _make_fake_judge
from tests.test_sheets_sync import FakeWorksheet

SUBMIT = "/api/companies/submit"
INPUT = {"name": "Alpha AI", "website_url": "alpha.ai"}


class AppendWorksheet(FakeWorksheet):
    def append_row(self, values, **options):
        assert options["value_input_option"] == "RAW"
        assert options["insert_data_option"] == "INSERT_ROWS"
        self.grid.append(list(values))


@pytest.fixture()
def dashboard(test_settings, monkeypatch):
    test_settings.require_trigger_key = True
    test_settings.google_sheet_id = "fixture"
    test_settings.google_service_account_json = '{"type":"service_account"}'
    test_settings.groq_api_key = "fixture"
    ws = AppendWorksheet([["Website URL", "Notes", "Company Name"], ["other.ai", "Private", "Other"]])
    monkeypatch.setattr(GoogleSheetsClient, "_get_worksheet", lambda self: ws)
    monkeypatch.setattr(routes, "validate_public_url", lambda url: url)
    judge, calls = _make_fake_judge()

    async def enrich(ctx, settings):
        return _fake_signals(ctx, settings)

    async def run(settings, **kwargs):
        return await orchestrator.run_pipeline(settings, enrich_fn=enrich, judge_fn=judge, **kwargs)

    monkeypatch.setattr(routes, "run_pipeline", run)
    return ws, calls


def test_submit_is_targeted_rate_limited_and_reuses_existing_domain(client, dashboard):
    ws, calls = dashboard
    first = client.post(SUBMIT, json=INPUT)
    assert first.status_code == 202
    assert first.json()["canonical_key"] == "domain:alpha.ai"
    run = client.get(first.json()["status_url"]).json()
    assert run["companies_seen"] == run["companies_succeeded"] == run["sheet_rows_updated"] == 1
    assert ws.grid[1] == ["other.ai", "Private", "Other"]
    assert ws.grid[2][:5] == ["https://alpha.ai", "", "Alpha AI", "DONE", "STRONG_FIT"]
    assert client.get("/api/companies").json()[0]["latest_verdict"]["synced_to_sheet_at"]
    response = client.post(SUBMIT, json={"name": "Replace name", "website_url": "https://www.alpha.ai/path"})
    run = client.get(response.json()["status_url"]).json()
    assert run["companies_processed"] == run["sheet_rows_updated"] == 0
    assert calls == ["Alpha AI"] and len(ws.grid) == 3 and ws.grid[2][2] == "Alpha AI"
    limited = client.post(SUBMIT, json=INPUT)
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    assert client.post("/api/runs/trigger", json={}).status_code == 401
    assert client.post("/api/companies/analyze", json=INPUT).status_code == 401


def test_submission_guards(client, dashboard, test_settings, monkeypatch):
    ws, calls = dashboard
    for change in [
        {"name": "=Bad()"}, {"name": " \n "}, {"website_url": ""}, {"website_url": "http://127.0.0.1"},
        {"website_url": "http://localhost"}, {"website_url": "user:pass@site.com"},
        {"website_url": "http://site.com:8000"}, {"force": True}, {"notes": "extra"},
    ]:
        assert client.post(SUBMIT, json=INPUT | change).status_code == 422

    def private_address(_url):
        raise UnsafeURLError("internal address")

    monkeypatch.setattr(routes, "validate_public_url", private_address)
    response = client.post(SUBMIT, json=INPUT)
    assert response.status_code == 422 and "internal address" not in response.text
    test_settings.dashboard_submissions_enabled = False
    assert client.post(SUBMIT, json=INPUT).status_code == 403
    assert not client.get("/api/health").json()["dashboard_submissions_enabled"]
    assert not calls and len(ws.grid) == 2


def test_append_uncertain_outcome_and_delayed_sync(client, dashboard, monkeypatch):
    ws, calls = dashboard
    append = ws.append_row

    def timeout(*args, **kwargs):
        append(*args, **kwargs)
        raise TimeoutError("Response lost")

    def denied(*args, **kwargs):
        raise PermissionError("Denied")

    monkeypatch.setattr(ws, "append_row", timeout)
    with monkeypatch.context() as patch:
        patch.setattr(ws, "batch_update", denied)
        run = client.post(SUBMIT, json=INPUT).json()
        assert client.get(run["status_url"]).json()["status"] == "partial_failure"
        assert not client.get("/api/companies").json()[0]["latest_verdict"]["synced_to_sheet_at"]
    run = client.post(SUBMIT, json=INPUT).json()
    assert client.get(run["status_url"]).json()["sheet_rows_updated"] == 1
    assert len(ws.grid) == 3 and calls == ["Alpha AI"]


def test_export_scoped_and_literal(client, dashboard):
    cid = _seed_company()
    client.post(SUBMIT, json=INPUT)
    with session_scope() as db:
        c = db.get(Company, cid)
        c.notes = c.last_error = "private-marker"
        v = db.scalar(select(Verdict).where(Verdict.company_id == cid))
        v.reasoning = "=1+1"
        v.evidence_json = [{"claim": "=2+2", "quote_or_fact": "fact\x01", "source_url": c.website_url}]

    response = client.get("/api/export.xlsx")
    assert response.status_code == 200 and "attachment" in response.headers["content-disposition"]
    workbook = load_workbook(BytesIO(response.content))
    assert workbook.sheetnames == ["Companies", "Evidence"]
    assert workbook.active.max_row == 3
    for sheet in workbook:
        assert all(cell.data_type != "f" and cell.value != "private-marker" for row in sheet for cell in row)
    selected = client.get("/api/export.xlsx", params={"company_id": cid})
    single = load_workbook(BytesIO(selected.content))
    assert single.active.max_row == single["Evidence"].max_row == 2
    assert single.active["G2"].value == "=1+1" and single["Evidence"]["D2"].value == "=2+2"
    assert single["Evidence"]["E2"].value == "fact"
    assert single.active["F2"].value == 0.86 and single.active["F2"].number_format == "0%"
    assert client.get("/api/export.xlsx?company_id=missing").status_code == 404
    filtered = client.get("/api/export.xlsx?q=ALPHA&fit_call=STRONG_FIT&fit_track=DEMAND_BUYER")
    assert load_workbook(BytesIO(filtered.content)).active.max_row == 2


def test_public_dashboard_workflow(client, dashboard):
    errors = []

    def local_only(route):
        request = route.request
        url = urlsplit(request.url)
        if url.hostname != "dashboard.test":
            route.abort()
            return
        response = client.request(
            request.method, url.path + ("?" + url.query if url.query else ""),
            content=request.post_data_buffer, headers={"content-type": "application/json"},
        )
        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1366, "height": 850})
            page.route("**/*", local_only)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto("http://dashboard.test/")
            expect(page.locator("#submit-company")).to_be_enabled()
            expect(page.locator("#editor-actions")).to_be_hidden()
            page.locator("#company-name").fill("Alpha AI")
            page.locator("#company-website").fill("alpha.ai")
            page.locator("#submit-company").click()
            expect(page.locator("#drawer-name")).to_have_text("Alpha AI", timeout=10000)
            expect(page.locator("#drawer-body")).to_contain_text("Strong fit")
            expect(page.locator("#drawer-body")).to_contain_text("Saved to Google Sheets")
            expect(page.locator("#drawer-rerun-btn")).to_be_hidden()
            with page.expect_download() as download:
                page.get_by_text("Download Excel").click()
            assert load_workbook(BytesIO(download.value.path().read_bytes())).active["A2"].value == "Alpha AI"
            page.keyboard.press("Escape")
            expect(page.locator("#submission-status")).to_contain_text("65% confidence")
            expect(page.locator("#export-results")).to_be_visible()
            for width in (1366, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 844})
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                assert page.locator("#export-results").bounding_box()["x"] > 0
            assert not errors
        finally:
            browser.close()
