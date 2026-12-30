"""Pydantic v2 schemas for LLM structured verdicts and FastAPI responses."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.utils.normalize import normalize_url

FitCall = Literal["STRONG_FIT", "MODERATE_FIT", "WEAK_FIT", "INSUFFICIENT_DATA"]
FitTrack = Literal["DEMAND_BUYER", "DATA_PARTNER", "BOTH", "NONE"]
EvidenceStrength = Literal["strong", "moderate", "weak"]
GroundingStatus = Literal["verified", "adjusted", "insufficient"]


class EvidenceItem(BaseModel):
    """Single claim grounded to a collected enrichment signal."""

    claim: str = Field(..., min_length=5, max_length=400)
    signal_ref: str = Field(..., description="Signal identifier such as SIG-1")
    source_type: str = Field(default="unknown", max_length=64)
    source_url: str | None = Field(default=None, max_length=1024)
    quote_or_fact: str = Field(..., min_length=3, max_length=400)
    strength: EvidenceStrength = "moderate"

    @field_validator("signal_ref", mode="before")
    @classmethod
    def normalize_signal_ref(cls, value: str) -> str:
        return str(value or "").strip().upper()


class LLMVerdictDraft(BaseModel):
    """Strict structured output requested from the LLM judge."""

    fit_call: FitCall
    fit_track: FitTrack = "NONE"
    confidence: int = Field(..., ge=0, le=100)
    reasoning: str = Field(..., min_length=20, max_length=1600)
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=8)
    follow_up_question: str = Field(..., min_length=10, max_length=400)


class VerifiedVerdict(BaseModel):
    """Final verdict after deterministic grounding verification and confidence capping."""

    fit_call: FitCall
    fit_track: FitTrack
    confidence: int = Field(..., ge=0, le=100)
    raw_confidence: int = Field(..., ge=0, le=100)
    reasoning: str
    evidence: list[EvidenceItem]
    follow_up_question: str
    grounding_status: GroundingStatus
    grounding_issues: list[str] = Field(default_factory=list)
    signals_ok: int
    signals_total: int
    llm_provider: str
    llm_model: str
    prompt_version: str = "v1"
    latency_ms: int = 0
    raw_llm_output: str | None = None


class CompanySubmission(BaseModel):
    """Public worksheet input. Only the two visible fields are accepted."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    website_url: str = Field(min_length=1, max_length=500)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if value.startswith(("=", "+", "-", "@")) or not value.isprintable() or not any(c.isalnum() for c in value):
            raise ValueError("Enter a company name in plain text.")
        return value

    @field_validator("website_url")
    @classmethod
    def validate_website(cls, value: str) -> str:
        url = normalize_url(value)
        parts = urlsplit(url or "")
        host = parts.hostname or ""
        if (
            not url or len(url) > 500 or parts.port is not None
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host)
        ):
            raise ValueError("Enter a public website such as example.com.")
        return url


class AnalyzeCompanyRequest(BaseModel):
    """On-demand single-company analysis request."""

    name: str = Field(..., min_length=1, max_length=200)
    website_url: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)
    force: bool = False

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a company name.")
        return value.strip()

    @field_validator("website_url")
    @classmethod
    def validate_website(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        normalized = normalize_url(value)
        if not normalized:
            raise ValueError("Enter a valid website or leave the website blank.")
        return normalized


class TriggerRunRequest(BaseModel):
    """Optional options for triggering a pipeline run."""

    force: bool = False
    retry_failed: bool = True


class SignalOut(BaseModel):
    id: str
    signal_ref: str
    signal_key: str
    engine: str
    status: str
    source_url: str | None
    summary: str
    data_json: dict[str, Any]
    error_message: str | None
    elapsed_ms: int
    fetched_at: datetime


class VerdictOut(BaseModel):
    id: str
    run_id: str
    fit_call: str
    fit_track: str
    confidence: int
    raw_confidence: int
    reasoning: str
    evidence: list[dict[str, Any]]
    follow_up_question: str
    grounding_status: str
    grounding_issues: list[str]
    signals_ok: int
    signals_total: int
    llm_provider: str
    llm_model: str
    prompt_version: str
    latency_ms: int
    synced_to_sheet_at: datetime | None
    created_at: datetime


class CompanySummaryOut(BaseModel):
    id: str
    canonical_key: str
    name: str
    website_url: str | None
    domain: str | None
    notes: str | None
    source: str
    sheet_row_number: int | None
    status: str
    last_error: str | None
    last_enriched_at: datetime | None
    last_synced_at: datetime | None
    updated_at: datetime
    latest_verdict: VerdictOut | None = None


class CompanyDetailOut(CompanySummaryOut):
    signals: list[SignalOut] = Field(default_factory=list)
    verdict_history: list[VerdictOut] = Field(default_factory=list)


class RunOut(BaseModel):
    id: str
    trigger_type: str
    status: str
    started_at: datetime
    finished_at: datetime | None
    companies_seen: int
    companies_processed: int
    companies_skipped: int
    companies_succeeded: int
    companies_failed: int
    duplicates_detected: int
    sheet_rows_updated: int
    error_summary: str | None
    metadata_json: dict[str, Any]
