from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import httpx

from .compute import compute
from .config import settings

log = logging.getLogger(__name__)
PLK_SOURCE_ID = "plk-opendata-mkuran"
IN_USE_WINDOW_S = 60
FIRST_SNAPSHOT_WAIT_S = 5
_FRACTIONAL_SECONDS = re.compile(r"\.\d+")


def parse_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    return datetime.fromisoformat(_FRACTIONAL_SECONDS.sub("", raw, count=1)).timestamp()


@dataclass(slots=True)
class LiveStop:
    seq: int
    arr: float | None
    dep: float | None
    confirmed: bool
    cancelled: bool
    stop_id: str | None = None


@dataclass(slots=True)
class LiveTrip:
    trip_id: str
    service_date: str
    agency_id: str | None
    numbers: list[str]
    cancelled: bool
    detour: bool
    stops: list[LiveStop]
    by_seq: dict[int, LiveStop] = field(default_factory=dict)
    source_id: str = PLK_SOURCE_ID
    confirms_passages: bool = True


@dataclass(slots=True)
class LiveSnapshot:
    feed_ts: float | None
    by_trip: dict[tuple[str, str], LiveTrip]
    by_number: dict[tuple[str | None, str, str], LiveTrip]

    def match(self, trip_id: str, service_date: str, agency_id: str | None, number: str | None) -> LiveTrip | None:
        hit = self.by_trip.get((trip_id, service_date))
        if hit is None and number:
            # trip_id is unstable upstream; feed author recommends number fallback.
            hit = self.by_number.get((agency_id, number, service_date))
        return hit


@dataclass(frozen=True, slots=True)
class LiveView:
    snapshots: tuple[LiveSnapshot, ...]

    def match(self, trip_id: str, service_date: str, agency_id: str | None, number: str | None) -> LiveTrip | None:
        hits = (s.match(trip_id, service_date, agency_id, number) for s in self.snapshots)
        return next((hit for hit in hits if hit is not None), None)


def _parse_stop(raw: dict) -> LiveStop:
    return LiveStop(
        seq=raw["stop_sequence"],
        arr=parse_ts(raw.get("arrival")),
        dep=parse_ts(raw.get("departure")),
        confirmed=bool(raw.get("confirmed")),
        cancelled=bool(raw.get("cancelled")),
        stop_id=raw.get("stop_id"),
    )


def _parse_trip(raw: dict) -> LiveTrip:
    stops = [_parse_stop(st) for st in raw.get("stop_times") or []]
    return LiveTrip(
        trip_id=raw["trip_id"],
        service_date=raw["start_date"].replace("-", ""),
        agency_id=raw.get("agency_id"),
        numbers=raw.get("numbers") or [],
        cancelled=bool(raw.get("cancelled")),
        detour=bool(raw.get("detour")),
        stops=stops,
        by_seq={s.seq: s for s in stops},
    )


def parse_feed(raw: bytes) -> LiveSnapshot:
    data = json.loads(raw)
    by_trip: dict[tuple[str, str], LiveTrip] = {}
    by_number: dict[tuple[str | None, str, str], LiveTrip] = {}
    for trip in map(_parse_trip, data.get("trip_updates") or []):
        by_trip[(trip.trip_id, trip.service_date)] = trip
        for number in trip.numbers:
            by_number.setdefault((trip.agency_id, number, trip.service_date), trip)
    return LiveSnapshot(parse_ts(data.get("timestamp")), by_trip, by_number)


class LiveFeed:
    def __init__(self, source_id: str, url: str, parse: Callable[[bytes], LiveSnapshot], timeout_s: float = 30):
        self.source_id = source_id
        self.url = url
        self._parse = parse
        self._timeout_s = timeout_s
        self._client: httpx.AsyncClient | None = None
        self._refreshing: asyncio.Task[None] | None = None
        self._last_used_at = 0.0
        self.snapshot: LiveSnapshot | None = None
        self._etag: str | None = None
        self._last_attempt_at = 0.0
        self.last_error: str | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers={"User-Agent": settings.user_agent}, follow_redirects=True, timeout=self._timeout_s
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def _download(self) -> None:
        headers = {"If-None-Match": self._etag} if self._etag and self.snapshot else {}
        r = await self._http().get(self.url, headers=headers)
        if r.status_code == httpx.codes.NOT_MODIFIED:
            return
        r.raise_for_status()
        self.snapshot = await compute(self._parse, r.content)
        self._etag = r.headers.get("etag")

    async def _refresh(self) -> None:
        try:
            await self._download()
            self.last_error = None
        except Exception as e:  # noqa: BLE001 – keep last snapshot
            log.warning("Nie udało się pobrać danych live %s: %s", self.source_id, e)
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            # Also on failure: TTL doubles as backoff.
            self._last_attempt_at = time.time()
            self._refreshing = None

    def _refresh_if_older_than(self, max_age_s: float) -> asyncio.Task[None] | None:
        if self._refreshing is None and time.time() - self._last_attempt_at >= max_age_s:
            self._refreshing = asyncio.create_task(self._refresh())
        return self._refreshing

    async def keep_fresh(self) -> None:
        in_use = time.time() - self._last_used_at < IN_USE_WINDOW_S
        refreshing = self._refresh_if_older_than(
            settings.live_feed_cache_ttl_s if in_use else settings.live_feed_idle_refresh_s)
        if refreshing is not None:
            await asyncio.shield(refreshing)

    async def get(self) -> LiveSnapshot | None:
        self._last_used_at = time.time()
        refreshing = self._refresh_if_older_than(settings.live_feed_cache_ttl_s)
        if refreshing is not None and not self.usable(self.snapshot, time.time()):
            await asyncio.wait({refreshing}, timeout=FIRST_SNAPSHOT_WAIT_S)
        return self.snapshot

    def usable(self, snapshot: LiveSnapshot | None, now: float) -> bool:
        return bool(snapshot and snapshot.feed_ts and now - snapshot.feed_ts <= settings.live_feed_max_age_s)

    def status(self, now: float) -> str:
        if self.snapshot is None:
            return "error" if self.last_error else "idle"
        if not self.usable(self.snapshot, now):
            return "stale"
        return "error" if self.last_error else "ok"
