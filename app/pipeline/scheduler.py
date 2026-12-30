"""Background APScheduler polling loop picking up new Sheet rows without a restart."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.config import Settings
from app.pipeline.orchestrator import RunAlreadyInProgressError, run_pipeline

logger = logging.getLogger(__name__)

_JOB_ID = "sheet_poll_pipeline"


class PipelineScheduler:
    """Manages periodic background pipeline execution safely inside FastAPI lifespan."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._scheduler: AsyncIOScheduler | None = None

    async def _tick(self) -> None:
        if not (self.settings.sheets_configured or self.settings.demo_csv_enabled):
            return
        try:
            await run_pipeline(self.settings, trigger_type="scheduler", force=False, retry_failed=True)
        except RunAlreadyInProgressError as exc:
            logger.info("Scheduled tick skipped because run %s is already active.", exc.active_run_id)
        except Exception as exc:
            logger.warning("Scheduled pipeline tick failed (%s)", type(exc).__name__)

    def start(self) -> None:
        if not self.settings.scheduler_enabled:
            logger.info("Internal scheduler disabled via SCHEDULER_ENABLED=false.")
            return
        if self._scheduler is not None:
            return
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._scheduler.add_job(
            self._tick,
            trigger="interval",
            minutes=self.settings.scheduler_interval_minutes,
            id=_JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            **({"next_run_time": datetime.now(UTC)} if self.settings.scheduler_run_on_start else {}),
        )
        self._scheduler.start()
        logger.info(
            "Internal scheduler started (polling every %d min).",
            self.settings.scheduler_interval_minutes,
        )

    def stop(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
            logger.info("Internal scheduler stopped.")

    def status(self) -> dict[str, Any]:
        next_run = None
        if self._scheduler is not None:
            job = self._scheduler.get_job(_JOB_ID)
            if job is not None and job.next_run_time is not None:
                next_run = job.next_run_time.isoformat()
        return {
            "enabled": self.settings.scheduler_enabled,
            "interval_minutes": self.settings.scheduler_interval_minutes,
            "running": self._scheduler is not None and self._scheduler.running,
            "next_run_at": next_run,
        }
