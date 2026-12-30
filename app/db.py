"""Database engine management, initialization, and lease-based run locking."""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, create_engine, delete, event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.models import Base, PipelineRun, SystemLock

logger = logging.getLogger(__name__)

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None

PIPELINE_LOCK_NAME = "company_intel_pipeline"


def _ensure_sqlite_dir(database_url: str) -> None:
    if database_url.startswith("sqlite:///"):
        raw_path = database_url[len("sqlite:///") :]
        if raw_path and raw_path != ":memory:":
            Path(raw_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)


def create_db_engine(settings: Settings | None = None) -> Engine:
    cfg = settings or get_settings()
    _ensure_sqlite_dir(cfg.database_url)

    if cfg.database_url.startswith("sqlite"):
        eng = create_engine(
            cfg.database_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            future=True,
        )

        @event.listens_for(eng, "connect")
        def _set_sqlite_pragmas(dbapi_conn, _connection_record) -> None:  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()

        return eng

    return create_engine(
        cfg.database_url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_recycle=300,
        future=True,
    )


def init_db(settings: Settings | None = None) -> Engine:
    """Initialize global engine, session factory, and create tables idempotently."""
    global _engine, _session_factory
    if _engine is None:
        _engine = create_db_engine(settings)
        _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    Base.metadata.create_all(bind=_engine)
    return _engine


def reset_db_state() -> None:
    """Dispose cached engine (used in test isolation)."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def get_session_factory() -> sessionmaker[Session]:
    if _session_factory is None:
        init_db()
    assert _session_factory is not None
    return _session_factory


@contextmanager
def session_scope() -> Generator[Session, None, None]:
    """Transactional session context manager."""
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_db_health() -> tuple[bool, str]:
    """Run a lightweight SELECT 1 connectivity check."""
    try:
        with session_scope() as session:
            session.execute(text("SELECT 1"))
        return True, "ok"
    except Exception as exc:
        logger.warning("Database health check failed (%s)", type(exc).__name__)
        return False, "Database connection failed."


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def acquire_pipeline_lock(
    owner_id: str,
    *,
    run_id: str | None = None,
    ttl_minutes: int = 15,
    lock_name: str = PIPELINE_LOCK_NAME,
) -> tuple[bool, str | None]:
    """Acquire a lease-based lock safely across processes/threads.

    Automatically reclaims expired locks left behind by crashed containers.
    Returns (acquired, existing_run_id).
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=ttl_minutes)

    try:
        with session_scope() as session:
            existing = session.get(SystemLock, lock_name)
            if existing is not None:
                if _as_utc(existing.expires_at) > now:
                    return False, existing.run_id
                # Reclaim stale lease
                logger.warning(
                    "Reclaiming expired pipeline lock %s (previous owner=%s, run_id=%s)",
                    lock_name,
                    existing.owner_id,
                    existing.run_id,
                )
                result = session.execute(
                    delete(SystemLock).where(
                        SystemLock.name == lock_name,
                        SystemLock.owner_id == existing.owner_id,
                        SystemLock.expires_at <= now,
                    ).execution_options(synchronize_session=False)
                )
                if result.rowcount != 1:
                    return False, existing.run_id
                if existing.run_id:
                    session.execute(
                        update(PipelineRun)
                        .where(PipelineRun.id == existing.run_id, PipelineRun.status.in_(["queued", "running"]))
                        .values(status="failed", finished_at=now, error_summary="Worker lease expired.")
                    )
                session.expunge(existing)

            session.add(
                SystemLock(
                    name=lock_name,
                    owner_id=owner_id,
                    run_id=run_id,
                    locked_at=now,
                    expires_at=expires_at,
                )
            )
            session.flush()
            return True, run_id
    except IntegrityError:
        with session_scope() as session:
            existing = session.execute(
                select(SystemLock).where(SystemLock.name == lock_name)
            ).scalar_one_or_none()
            return False, (existing.run_id if existing else None)


class LeaseLostError(RuntimeError):
    """The current worker must stop before writing further results."""


def refresh_pipeline_lock(
    owner_id: str,
    *,
    run_id: str | None = None,
    ttl_minutes: int = 15,
    lock_name: str = PIPELINE_LOCK_NAME,
    session: Session | None = None,
) -> bool:
    """Renew only a live lease. In a writer transaction this also fences its commit."""
    if session is None:
        with session_scope() as db:
            return refresh_pipeline_lock(
                owner_id, run_id=run_id, ttl_minutes=ttl_minutes, lock_name=lock_name, session=db
            )

    now = datetime.now(UTC)
    conditions = [
        SystemLock.name == lock_name,
        SystemLock.owner_id == owner_id,
        SystemLock.expires_at > now,
    ]
    if run_id is not None:
        conditions.append(SystemLock.run_id == run_id)
    result = session.execute(
        update(SystemLock).where(*conditions).values(expires_at=now + timedelta(minutes=ttl_minutes))
    )
    return result.rowcount == 1


def release_pipeline_lock(owner_id: str, lock_name: str = PIPELINE_LOCK_NAME) -> None:
    """Release lock only if owned by the caller."""
    with session_scope() as session:
        session.execute(
            delete(SystemLock).where(
                SystemLock.name == lock_name,
                SystemLock.owner_id == owner_id,
            )
        )


def get_active_lock(lock_name: str = PIPELINE_LOCK_NAME) -> SystemLock | None:
    """Return current non-expired lock row if one exists."""
    now = datetime.now(UTC)
    with session_scope() as session:
        lock = session.get(SystemLock, lock_name)
        if lock and _as_utc(lock.expires_at) > now:
            session.expunge(lock)
            return lock
        return None
