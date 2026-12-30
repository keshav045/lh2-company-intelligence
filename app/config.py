"""Typed application configuration loaded from environment variables."""

from __future__ import annotations

import base64
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings with safe free-tier defaults."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        hide_input_in_errors=True,
        extra="ignore",
    )

    # App
    fit_profile: Literal["lh2", "b2b", "software"] = "lh2"
    app_env: str = "development"
    app_name: str = "LH2 Company Intelligence Agent"
    log_level: str = "INFO"
    port: int = 8000
    app_base_url: str = "http://localhost:8000"

    # Database
    database_url: str = "sqlite:///./data/lh2_intel.db"

    # Google Sheets
    local_demo_csv: bool = False
    expose_sheet_url: bool = False
    google_sheet_id: str = ""
    google_sheet_worksheet: str = "Sheet1"
    google_service_account_json: str = ""
    google_service_account_file: str = ""

    # LLM Judge providers
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_fallback_model: str = ""

    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-20b"

    groq_fallback_model: str = "openai/gpt-oss-120b"

    openai_compat_base_url: str = ""
    openai_compat_api_key: str = ""
    openai_compat_model: str = ""

    # Optional enrichment keys
    github_token: str = ""
    http_user_agent: str = "LH2-CompanyIntelAgent/1.0 (+https://lh2.ai; public-pages-only)"

    # Browser automation
    browser_mode: str = "local"  # local | disabled
    browser_ws_endpoint: str = ""
    browser_timeout_ms: int = Field(default=20000, ge=3000, le=60000)
    browser_max_subpages: int = Field(default=2, ge=0, le=4)
    browser_low_memory_mode: bool = True

    # Pipeline & scheduler
    scheduler_enabled: bool = True
    scheduler_run_on_start: bool = False
    scheduler_interval_minutes: int = Field(default=10, ge=1, le=1440)
    max_companies_per_run: int = Field(default=15, ge=1, le=100)
    signal_timeout_seconds: int = Field(default=25, ge=5, le=90)
    company_timeout_seconds: int = Field(default=75, ge=15, le=240)
    stale_lock_minutes: int = Field(default=15, ge=2, le=120)
    manual_trigger_cooldown_seconds: int = Field(default=60, ge=0, le=3600)
    analyze_rate_limit_per_hour: int = Field(default=10, ge=1, le=200)
    dashboard_submissions_enabled: bool = True

    # Security
    trigger_api_key: str = ""
    require_trigger_key: bool = False

    # Internal: allow localhost targets ONLY in automated unit tests
    allow_private_urls_for_testing: bool = False

    @field_validator("allow_private_urls_for_testing")
    @classmethod
    def restrict_local_browsing(cls, value: bool, info) -> bool:
        if value and info.data.get("app_env") != "test":
            raise ValueError("Private browser URLs are restricted to APP_ENV=test.")
        return value

    @field_validator("google_sheet_id", mode="before")
    @classmethod
    def normalize_sheet_id(cls, value: str) -> str:
        raw = (value or "").strip()
        match = re.match(r"https://docs[.]google[.]com/spreadsheets/d/([a-zA-Z0-9_-]+)", raw)
        return match.group(1) if match else raw

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Normalize postgres:// URLs from PaaS providers to SQLAlchemy psycopg v3 URLs."""
        if not value:
            return "sqlite:///./data/lh2_intel.db"
        v = str(value).strip()
        if v.startswith("postgres://"):
            return "postgresql+psycopg://" + v[len("postgres://") :]
        if v.startswith("postgresql://") and "+psycopg" not in v and "+asyncpg" not in v:
            return "postgresql+psycopg://" + v[len("postgresql://") :]
        return v

    @property
    def db_dialect(self) -> str:
        if self.database_url.startswith("postgresql"):
            return "postgresql"
        if self.database_url.startswith("sqlite"):
            return "sqlite"
        return self.database_url.split(":", 1)[0]

    @property
    def demo_csv_enabled(self) -> bool:
        # Partial or invalid Google configuration should surface a setup error.
        return self.local_demo_csv and not any((
            self.google_sheet_id.strip(), self.google_service_account_json.strip(),
            self.google_service_account_file.strip(),
        ))

    @property
    def google_sheet_url(self) -> str | None:
        if not self.expose_sheet_url or not self.google_sheet_id.strip():
            return None
        return f"https://docs.google.com/spreadsheets/d/{self.google_sheet_id.strip()}/edit"

    @property
    def sheets_configured(self) -> bool:
        try:
            return bool(self.google_sheet_id.strip() and self.load_service_account_info())
        except (ValueError, OSError):
            return False

    @property
    def llm_providers_configured(self) -> list[str]:
        providers: list[str] = []
        if self.gemini_api_key.strip():
            providers.append(f"gemini:{self.gemini_model}")
        if self.groq_api_key.strip():
            providers.append(f"groq:{self.groq_model}")
        if (
            self.openai_compat_base_url.strip()
            and self.openai_compat_api_key.strip()
            and self.openai_compat_model.strip()
        ):
            providers.append(f"openai_compat:{self.openai_compat_model}")
        return providers

    def load_service_account_info(self) -> dict[str, Any] | None:
        """Parse Google service account JSON from env string (raw or base64) or file path."""
        raw = self.google_service_account_json.strip()
        if raw:
            if raw.startswith("{"):
                data = json.loads(raw)
                return data if isinstance(data, dict) else None
            # Attempt base64 decode for PaaS env vars that strip newlines/quotes
            try:
                decoded = base64.b64decode(raw).decode("utf-8")
                data = json.loads(decoded)
                return data if isinstance(data, dict) else None
            except Exception:
                return None

        file_path = self.google_service_account_file.strip()
        if file_path:
            path = Path(file_path)
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
        return None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings singleton."""
    return Settings()


def reset_settings_cache() -> None:
    """Clear settings cache (useful in tests)."""
    get_settings.cache_clear()
