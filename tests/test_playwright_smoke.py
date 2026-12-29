"""Real Playwright headless Chromium smoke test against a local JS-rendered SPA fixture."""

from __future__ import annotations

import functools
import http.server
import socketserver
import threading

import pytest

from app.config import Settings
from app.enrichers.base import CompanyContext
from app.enrichers.playwright_site import enrich_playwright_site

_INDEX_HTML = """<!DOCTYPE html>
<html>
<head><title>Loading...</title><meta name="description" content="Frontier post-training lab" /></head>
<body>
  <div id="root"></div>
  <script>
    setTimeout(() => {
      document.title = "Apex Frontier AI";
      document.getElementById("root").innerHTML = `
        <h1>Post-training RL environments and benchmarks for frontier models</h1>
        <p>We train reasoning LLM systems with domain expert annotation and clinical datasets.</p>
        <nav>
          <a href="/research">Research</a>
          <a href="https://github.com/apex-frontier">GitHub</a>
          <a href="https://huggingface.co/apex-frontier">Hugging Face</a>
          <a href="https://jobs.ashbyhq.com/apex-frontier">Careers</a>
        </nav>
      `;
    }, 50);
  </script>
</body>
</html>"""

_RESEARCH_HTML = """<!DOCTYPE html>
<html>
<head><title>Research — Apex Frontier AI</title></head>
<body>
  <h1>Evaluation Benchmarks & SFT Data Pipelines</h1>
  <p>Our research team publishes verifiable RL environments, eval harnesses, and de-identified corpora.</p>
</body>
</html>"""

_CAPTCHA_HTML = """<!DOCTYPE html>
<html>
<head><title>Just a moment...</title></head>
<body><div>Checking your browser before accessing the site.</div></body>
</html>"""


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/research":
            body = _RESEARCH_HTML
        elif self.path == "/blocked":
            body = _CAPTCHA_HTML
        else:
            body = _INDEX_HTML
        encoded = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


@pytest.mark.asyncio
async def test_playwright_renders_js_spa_and_respects_captcha(test_settings: Settings) -> None:
    server = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(_FixtureHandler))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        local_settings = test_settings.model_copy(
            update={"allow_private_urls_for_testing": True, "browser_max_subpages": 1}
        )
        ctx = CompanyContext("c1", "Apex Frontier AI", f"http://127.0.0.1:{port}/", "127.0.0.1")
        sig = await enrich_playwright_site(ctx, local_settings)

        assert sig.engine == "playwright_chromium"
        assert sig.status == "ok", f"Playwright failed: {sig.error_message}"
        assert sig.data["title"] == "Apex Frontier AI"
        assert sig.data["pages_visited"] >= 1
        assert "rl environment" in sig.data["ai_builder_cues"]
        assert "domain expert" in sig.data["data_partner_cues"]
        assert "apex-frontier" in ctx.discovered_github_orgs
        assert "apex-frontier" in ctx.discovered_hf_orgs
        assert any("ashbyhq.com/apex-frontier" in link for link in ctx.discovered_ats_links)

        blocked_ctx = CompanyContext("c2", "Blocked Co", f"http://127.0.0.1:{port}/blocked", "127.0.0.1")
        blocked_sig = await enrich_playwright_site(blocked_ctx, local_settings)
        assert blocked_sig.status == "blocked"
        assert blocked_sig.error_message
    finally:
        server.shutdown()
        server.server_close()
