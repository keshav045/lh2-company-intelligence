"""FastAPI application entrypoint with lifespan init, scheduler, and dashboard."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router as api_router
from app.config import get_settings
from app.db import init_db
from app.logging_config import configure_logging
from app.pipeline.orchestrator import RunAlreadyInProgressError
from app.pipeline.scheduler import PipelineScheduler

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"


def create_app(*, enable_scheduler: bool | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        init_db(settings)
        scheduler = PipelineScheduler(settings)
        if enable_scheduler is False:
            scheduler.settings = settings.model_copy(update={"scheduler_enabled": False})
        app.state.scheduler = scheduler
        scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()

    app = FastAPI(
        title=settings.app_name,
        description=(
            "Autonomous company-intelligence pipeline for LH2 AI Labs Founder's Office: "
            "Google Sheets -> Playwright + multi-signal enrichment -> PostgreSQL -> "
            "Grounded LLM judge -> authenticated Sheet write-back."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    @app.exception_handler(RunAlreadyInProgressError)
    async def lock_conflict(request: Request, exc: RunAlreadyInProgressError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    app.include_router(api_router)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_dashboard() -> FileResponse:
        return FileResponse(str(TEMPLATES_DIR / "index.html"))

    return app


app = create_app()
