from __future__ import annotations

import asyncio
import logging
from typing import Iterable

from .gps import GpsSource
from .realtime import LiveFeed
from .static_db import StaticData

log = logging.getLogger(__name__)

TICK_S = 5


async def refresh_due(static: StaticData, feeds: Iterable[LiveFeed], gps_sources: Iterable[GpsSource]) -> None:
    static.ensure_fresh()
    if not static.usable:
        return
    results = await asyncio.gather(*(feed.keep_fresh() for feed in feeds),
                                   *(source.prepare() for source in gps_sources), return_exceptions=True)
    for error in results:
        if isinstance(error, Exception):
            log.debug("Odświeżanie w tle: %r", error)


async def keep_fresh(static: StaticData, feeds: Iterable[LiveFeed], gps_sources: Iterable[GpsSource]) -> None:
    while True:
        try:
            await refresh_due(static, feeds, gps_sources)
        except Exception:  # noqa: BLE001 – the loop must survive any failure
            log.exception("Odświeżanie w tle nie powiodło się")
        await asyncio.sleep(TICK_S)
