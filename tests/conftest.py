"""Shared pytest fixtures providing isolated SQLite database and FastAPI TestClient."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.routes import reset_rate_limiters
from app.config import Settings, get_settings, reset_settings_cache
from app.db import init_db, reset_db_state

# Apply before test collection or the ASGI module's global app can load a
# developer's .env (including a remote browser endpoint and real accounts).
Settings.model_config["env_file"] = None
for key in list(os.environ):
    if key.lower() in Settings.model_fields:
        del os.environ[key]


@pytest.fixture()
def test_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Settings, None, None]:
    db_file = tmp_path / "test_lh2.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("LOCAL_DEMO_CSV", "false")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "")
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "")
    monkeypatch.setenv("TRIGGER_API_KEY", "test-secret-key")
    monkeypatch.setenv("REQUIRE_TRIGGER_KEY", "false")
    monkeypatch.setenv("MANUAL_TRIGGER_COOLDOWN_SECONDS", "60")
    monkeypatch.setenv("ANALYZE_RATE_LIMIT_PER_HOUR", "2")

    reset_settings_cache()
    reset_db_state()
    reset_rate_limiters()

    settings = get_settings()
    init_db(settings)
    yield settings

    reset_db_state()
    reset_settings_cache()
    reset_rate_limiters()


@pytest.fixture()
def client(test_settings: Settings) -> Generator[TestClient, None, None]:
    from app.api.main import create_app

    app = create_app(enable_scheduler=False)
    with TestClient(app) as tc:
        yield tc
