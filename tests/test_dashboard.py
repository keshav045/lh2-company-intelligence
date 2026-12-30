"""Run the real dashboard Javascript against the FastAPI test application."""

from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from app.sheets.client import GoogleSheetsClient
from tests.test_api import _seed_company


def test_dashboard_navigation_and_mobile_layout(client, test_settings, monkeypatch):
    _seed_company()
    errors = []

    def local_only(route):
        url = urlsplit(route.request.url)
        if url.hostname != "dashboard.test":
            route.abort()
            return
        response = client.get(url.path + ("?" + url.query if url.query else ""))
        route.fulfill(status=response.status_code, content_type=response.headers["content-type"], body=response.content)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1366, "height": 850})
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", local_only)
            page.goto("http://dashboard.test/")
            expect(page.locator("#health-badge")).to_have_text("LLM setup needed")
            # Configuration alone doesn't prove that the service account can read the file.
            test_settings.groq_api_key = "fixture"
            test_settings.google_service_account_json = '{"type":"service_account"}'
            test_settings.google_sheet_id = "test"
            monkeypatch.setattr(GoogleSheetsClient, "check_connection", lambda _self: (False, "Access denied"))
            page.locator("#refresh-btn").click()
            expect(page.locator("#health-badge")).to_have_text("Sheet access failed")
            expect(page.locator("#run-pipeline-btn")).to_be_disabled()
            monkeypatch.setattr(GoogleSheetsClient, "check_connection", lambda _self: (True, "ok"))
            page.locator("#refresh-btn").click()
            expect(page.locator("#health-badge")).to_have_text("Sheet connected")
            expect(page.locator("#run-pipeline-btn")).to_be_enabled()
            expect(page.locator("#companies-tbody")).to_contain_text("Hugging Face")
            expect(page.locator("#analyze-modal")).to_be_hidden()
            page.locator("#open-analyze").click()
            expect(page.locator("#analyze-name")).to_be_focused()
            expect(page.locator("#analyze-notes")).to_be_hidden()
            page.locator("#upload-mode").click()
            expect(page.locator("#upload-file")).to_be_visible()
            expect(page.locator("#analyze-name")).to_be_hidden()
            page.keyboard.press("Escape")
            expect(page.locator("#analyze-modal")).to_be_hidden()
            expect(page.locator("#sheet-link")).to_be_hidden()
            expect(page.locator('a[href="/docs"]')).to_have_count(0)
            page.get_by_role("button", name="Inspect").click()
            expect(page.locator("#drawer-body")).to_contain_text("Active AI hub")
            expect(page.locator("#drawer-body")).to_contain_text("Attribution is checked; review model interpretations against the sources.")
            expect(page.locator("#drawer-body .audit")).not_to_have_attribute("open", "")
            page.keyboard.press("Escape")
            expect(page.locator("#detail-drawer")).to_be_hidden()
            page.get_by_role("tab", name="Pipeline Runs").click()
            expect(page.locator("#runs-tbody")).to_contain_text("completed")
            page.get_by_role("tab", name="Fit Rubric").click()
            expect(page.locator("#rubric-content")).to_contain_text("Strong Fit")
            page.get_by_role("tab", name="Companies").click()
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.locator("#search-input").fill("does not exist")
            expect(page.locator("#companies-tbody")).to_contain_text("No companies")
            test_settings.require_trigger_key = True
            page.locator("#refresh-btn").click()
            expect(page.locator("#editor-actions")).to_be_hidden()
            assert not errors
        finally:
            browser.close()
