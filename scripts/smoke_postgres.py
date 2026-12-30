"""Run via stdin inside the CI app container against an empty, disposable PostgreSQL DB."""

import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import inspect, select

from app.config import Settings
from app.db import create_db_engine, get_active_lock, init_db, reset_db_state, session_scope
from app.enrichers.base import SignalResult
from app.models import Company, PipelineRun, Signal, Verdict
from app.pipeline.orchestrator import run_pipeline
from app.sheets.client import GoogleSheetsClient
from app.sheets.csv_demo import DemoWorksheet


async def synthetic_signals(ctx, settings):
    return [SignalResult("SIG-1", "playwright_site", "fixture", "blocked", ctx.website_url, "Login wall")]


async def main():
    settings = Settings(_env_file=None, database_url=os.environ["TEST_POSTGRES_URL"])
    if settings.db_dialect != "postgresql":
        raise RuntimeError("Expected an isolated PostgreSQL test database.")
    engine = create_db_engine(settings)
    try:
        if inspect(engine).get_table_names():
            raise RuntimeError("Refusing to run the smoke test on a nonempty database.")
    finally:
        engine.dispose()

    init_db(settings)
    with TemporaryDirectory() as directory:
        path = Path(directory) / "fixture.csv"
        path.write_text("Name,Website\nExample,lab.example\nDuplicate,www.lab.example\n", encoding="utf8")
        sheet = GoogleSheetsClient(settings, worksheet=DemoWorksheet(path))

        async def run():
            return await run_pipeline(
                settings, trigger_type="ci", sheets_client=sheet, enrich_fn=synthetic_signals
            )

        first = await run()
        assert first["status"] == "completed" and first["companies_processed"] == 1, first
        assert first["duplicates_detected"] == 1 and first["sheet_rows_updated"] == 2
        reset_db_state()
        init_db(settings)
        repeat = await run()
        assert repeat["status"] == "completed" and repeat["companies_processed"] == 0, repeat
        assert repeat["sheet_rows_updated"] == 0 and get_active_lock() is None
        assert [r.existing_status for r in sheet.read_company_rows()] == ["DONE", "DUPLICATE"]
        with session_scope() as session:
            assert session.scalars(select(Company)).one().last_synced_at
            assert session.scalars(select(Signal)).one().status == "blocked"
            verdict = session.scalars(select(Verdict)).one()
            assert verdict.fit_call == "INSUFFICIENT_DATA" and verdict.synced_to_sheet_at
            assert len(session.scalars(select(PipelineRun)).all()) == 2
        print("PostgreSQL smoke passed. Two runs, one company, one signal, one synced verdict.")
    reset_db_state()


if __name__ == "__main__":
    asyncio.run(main())
