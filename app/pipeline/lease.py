"""Maintain a run's database lease through long awaits and blocking worksheet calls."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from threading import Event
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from app.db import LeaseLostError, refresh_pipeline_lock, session_scope
from app.sheets.client import guard_sheet_writes

T = TypeVar("T")


class RunLease:
    def __init__(self, owner: str, run_id: str, ttl_minutes: int) -> None:
        self.owner = owner
        self.run_id = run_id
        self.ttl_minutes = ttl_minutes
        self.interval = ttl_minutes * 60 / 3
        self.lost = Event()

    def renew(self, session: Session | None = None) -> None:
        if self.lost.is_set():
            raise LeaseLostError("Worker no longer owns the pipeline lease.")
        try:
            owned = refresh_pipeline_lock(
                self.owner, run_id=self.run_id, ttl_minutes=self.ttl_minutes, session=session
            )
        except Exception as exc:
            self.lost.set()
            raise LeaseLostError("Could not verify the pipeline lease.") from exc
        if not owned:
            self.lost.set()
            raise LeaseLostError("Pipeline lease expired or changed owners.")

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        # UPDATE holds the lock row until commit. No separate check-then-write gap.
        # Never keep this transaction open across a network call.
        with session_scope() as session:
            started = time.monotonic()
            self.renew(session)
            yield session
            session.flush()
            if time.monotonic() - started >= self.interval:
                # Roll back a stalled bulk import if it outlived the lease.
                self.renew(session)

    async def _monitor(self, task: asyncio.Task[T]) -> T:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=self.interval)
            if not done:
                self.renew()
        return task.result()

    async def run(self, work: Coroutine[Any, Any, T]) -> T:
        """Stop local enrichment or judgment promptly if a heartbeat fails."""
        task = asyncio.create_task(work)
        try:
            return await self._monitor(task)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def sheet_io(self, fn: Callable[..., T], *args: Any) -> T:
        """Drain blocking calls before releasing ownership, even on cancellation."""
        self.renew()
        stopping = Event()

        def before_write() -> None:
            if stopping.is_set():
                raise LeaseLostError("Worksheet operation interrupted.")
            self.renew()

        def call() -> T:
            with guard_sheet_writes(before_write):
                return fn(*args)

        task = asyncio.create_task(asyncio.to_thread(call))
        try:
            return await self._monitor(task)
        finally:
            # Cancelling to_thread does not stop its worker. Keep renewing while
            # an in-flight request finishes and prevent further retries/chunks.
            stopping.set()
            while not task.done():
                try:
                    done, _ = await asyncio.wait({task}, timeout=self.interval)
                    if not done and not self.lost.is_set():
                        self.renew()
                except (asyncio.CancelledError, LeaseLostError):
                    # Repeated cancellation cannot terminate the underlying
                    # thread. The original error propagates once it drains.
                    continue
            if not task.cancelled():
                task.exception()  # consume a late exception after cancellation
            self.renew()
