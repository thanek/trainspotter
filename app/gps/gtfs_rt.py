from __future__ import annotations

import asyncio
import csv
import io
import zipfile
from typing import Callable, Iterator

import httpx
from google.transit import gtfs_realtime_pb2

from ..caching import AsyncCache
from ..compute import compute
from ..config import settings
from ..geo import BBox
from ..search import expand_slash_numbers
from .base import GpsFix, GpsSource, TripHint

HintLookup = Callable[[gtfs_realtime_pb2.TripDescriptor], TripHint]

TIMETABLE_TTL_S = 6 * 3600
TIMETABLE_RETRY_S = 5 * 60
ROUTE_ENDS_SEPARATOR = " - "
KMH_PER_MPS = 3.6


def _rows(raw_zip: bytes, name: str) -> Iterator[dict[str, str]]:
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf, zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def hints_from_block_id(raw_zip: bytes) -> HintLookup:
    hints = {r["trip_id"]: TripHint(numbers=frozenset(expand_slash_numbers(r["block_id"])))
             for r in _rows(raw_zip, "trips.txt")}
    return lambda trip: hints.get(trip.trip_id, TripHint())


def hints_from_route_ends(raw_zip: bytes) -> HintLookup:
    station_names: dict[str, str] = {}
    for r in _rows(raw_zip, "routes.txt"):
        codes = r["route_id"].split("_")
        names = r["route_long_name"].split(ROUTE_ENDS_SEPARATOR)
        if len(codes) == len(names) == 2:
            station_names.update(zip(codes, names))

    def lookup(trip: gtfs_realtime_pb2.TripDescriptor) -> TripHint:
        origin, _, destination = trip.route_id.partition("_")
        return TripHint(origin=station_names.get(origin), destination=station_names.get(destination))

    return lookup


def _status(vehicle: gtfs_realtime_pb2.VehiclePosition) -> str:
    if not vehicle.HasField("current_status"):
        return "unknown"
    return "at_stop" if vehicle.current_status == vehicle.STOPPED_AT else "moving"


def parse_positions(raw: bytes, source_id: str, agency_id: str, hint_for: HintLookup) -> list[GpsFix]:
    feed = gtfs_realtime_pb2.FeedMessage.FromString(raw)
    fixes = []
    for entity in feed.entity:
        vehicle = entity.vehicle
        if not vehicle.HasField("position") or not vehicle.timestamp:
            continue
        hint = hint_for(vehicle.trip)
        if hint.is_empty:
            continue
        position = vehicle.position
        fixes.append(GpsFix(
            source=source_id, agency_id=agency_id, lat=position.latitude, lon=position.longitude,
            observed_at=vehicle.timestamp, hint=hint, status=_status(vehicle),
            bearing=position.bearing or None, speed_kmh=position.speed * KMH_PER_MPS or None,
        ))
    return fixes


class GtfsRtSource(GpsSource):
    def __init__(self, source_id: str, agency_id: str, coverage: BBox, positions_url: str, timetable_url: str,
                 read_hints: Callable[[bytes], HintLookup]):
        self.source_id = source_id
        self.agency_id = agency_id
        self.coverage = coverage
        self._positions_url = positions_url
        self._timetable_url = timetable_url
        self._read_hints = read_hints
        self._client: httpx.AsyncClient | None = None
        self._positions = AsyncCache(self._load_positions, settings.gps_cache_ttl_s, settings.gps_cache_ttl_s)
        self._hints = AsyncCache(self._download_hints, TIMETABLE_TTL_S, TIMETABLE_RETRY_S, serve_stale=True)

    async def _download(self, url: str) -> bytes:
        if self._client is None:
            self._client = httpx.AsyncClient(headers={"User-Agent": settings.user_agent}, follow_redirects=True,
                                             timeout=30)
        response = await self._client.get(url)
        response.raise_for_status()
        return response.content

    async def _download_hints(self) -> HintLookup:
        return await compute(self._read_hints, await self._download(self._timetable_url))

    async def _download_positions(self) -> list[GpsFix]:
        hint_for, raw = await asyncio.gather(self._hints.get(), self._download(self._positions_url))
        return parse_positions(raw, self.source_id, self.agency_id, hint_for)

    async def _load_positions(self) -> list[GpsFix]:
        return await asyncio.wait_for(self._download_positions(), settings.gps_timeout_s)

    async def fetch_within(self, wait_s: float) -> tuple[list[GpsFix], bool]:
        fixes, pending = await self._positions.get_within(wait_s)
        return fixes or [], pending

    async def prepare(self) -> None:
        await self._hints.get()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()


SOURCES: list[GpsSource] = [
    GtfsRtSource("gps-kd", "KD", BBox(13.0, 49.8, 18.5, 52.6),
                 settings.kd_positions_url, settings.kd_timetable_url, hints_from_block_id),
    GtfsRtSource("gps-lka", "LKA", BBox(16.5, 50.4, 21.5, 53.0),
                 settings.lka_positions_url, settings.lka_timetable_url, hints_from_route_ends),
    GtfsRtSource("gps-kml", "KML", BBox(18.5, 49.0, 22.0, 50.8),
                 settings.kml_positions_url, settings.kml_timetable_url, hints_from_block_id),
]
