"""Retry helpers with exponential backoff and jitter."""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx

T = TypeVar("T")

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class TransientHTTPError(RuntimeError):
    """Raised on retryable HTTP status codes."""

    def __init__(self, status_code: int, message: str = "") -> None:
        self.status_code = status_code
        super().__init__(message or f"HTTP {status_code}")


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    retries: int = 2,
    base_delay: float = 0.6,
    max_delay: float = 6.0,
    retry_on: tuple[type[BaseException], ...] = (
        TransientHTTPError,
        httpx.ConnectTimeout,
        httpx.ReadTimeout,
        httpx.RemoteProtocolError,
    ),
) -> T:
    """Execute an async callable with bounded exponential backoff."""
    attempt = 0
    while True:
        try:
            return await fn()
        except retry_on:
            if attempt >= retries:
                raise
            delay = min(max_delay, base_delay * (2**attempt)) + random.uniform(0.05, 0.35)
            await asyncio.sleep(delay)
            attempt += 1
