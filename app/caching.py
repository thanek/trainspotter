from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Generic, TypeVar

T = TypeVar("T")


class AsyncCache(Generic[T]):
    def __init__(self, load: Callable[[], Awaitable[T]], ttl_s: float, retry_s: float, serve_stale: bool = False):
        self._load = load
        self._ttl_s = ttl_s
        self._retry_s = retry_s
        self._serve_stale = serve_stale
        self._value: T | None = None
        self._error: Exception | None = None
        self._expires_at = 0.0
        self._loading: asyncio.Task[None] | None = None

    async def get(self) -> T:
        if time.monotonic() >= self._expires_at:
            if self._loading is None:
                self._loading = asyncio.create_task(self._reload())
            await asyncio.shield(self._loading)
        if self._error is not None and not (self._serve_stale and self._value is not None):
            raise self._error
        return self._value

    async def _reload(self) -> None:
        try:
            self._value = await self._load()
            self._error = None
            self._expires_at = time.monotonic() + self._ttl_s
        except Exception as e:  # noqa: BLE001 – raised by get()
            self._error = e
            self._expires_at = time.monotonic() + self._retry_s
        finally:
            self._loading = None
