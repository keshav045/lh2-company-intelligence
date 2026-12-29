"""SQLAlchemy 2.0 database models for companies, signals, verdicts, runs, and locks."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Company(Base):
    """Canonical company entity synced from Google Sheets or on-demand API."""

    __tablename__ = "companies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    canonical_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    website_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    source: Mapped[str] = mapped_column(String(32), nullable=False, default="sheet")
    sheet_row_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_hash: Mapped[str | None] = mapped_column(String(32), nullable=True)

    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending", index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False
    )
    last_enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    signals: Mapped[list[Signal]] = relationship(
        back_populates="company", cascade="all, delete-orphan", passive_deletes=True
    )
    verdicts: Mapped[list[Verdict]] = relationship(
        back_populates="company", cascade="all, delete-orphan", passive_deletes=True
    )


class PipelineRun(Base):
    """Audit record for every pipeline execution."""

    __tablename__ = "pipeline_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running", index=True)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    companies_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_processed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_skipped: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_succeeded: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duplicates_detected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sheet_rows_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    signals: Mapped[list[Signal]] = relationship(back_populates="run")
    verdicts: Mapped[list[Verdict]] = relationship(back_populates="run")


class Signal(Base):
    """Independent raw enrichment signal captured for a company during a run."""

    __tablename__ = "signals"
    __table_args__ = (
        UniqueConstraint("company_id", "run_id", "signal_key", name="uq_signal_company_run_key"),
        Index("ix_signals_company_fetched", "company_id", "fetched_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("pipeline_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )

    signal_ref: Mapped[str] = mapped_column(String(16), nullable=False)  # e.g., SIG-1
    signal_key: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g., playwright_site
    engine: Mapped[str] = mapped_column(String(64), nullable=False)  # e.g., playwright_chromium
    status: Mapped[str] = mapped_column(String(32), nullable=False)  # ok|empty|blocked|rate_limited|error|skipped
    source_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    elapsed_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    company: Mapped[Company] = relationship(back_populates="signals")
    run: Mapped[PipelineRun] = relationship(back_populates="signals")


class Verdict(Base):
    """Structured, grounded LLM verdict produced from a run's collected signals."""

    __tablename__ = "verdicts"
    __table_args__ = (
        Index("ix_verdicts_company_latest", "company_id", "is_latest"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("pipeline_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    is_latest: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    fit_call: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    fit_track: Mapped[str] = mapped_column(String(32), nullable=False, default="NONE")
    confidence: Mapped[int] = mapped_column(Integer, nullable=False)
    raw_confidence: Mapped[int] = mapped_column(Integer, nullable=False)

    reasoning: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    follow_up_question: Mapped[str] = mapped_column(Text, nullable=False)

    grounding_status: Mapped[str] = mapped_column(String(32), nullable=False, default="verified")
    grounding_issues_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)

    signals_ok: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    signals_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    llm_provider: Mapped[str] = mapped_column(String(64), nullable=False)
    llm_model: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False, default="v1")
    raw_llm_output: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    synced_to_sheet_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    company: Mapped[Company] = relationship(back_populates="verdicts")
    run: Mapped[PipelineRun] = relationship(back_populates="verdicts")


class SystemLock(Base):
    """Lease-based lock preventing overlapping pipeline runs across workers or cron."""

    __tablename__ = "system_locks"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
