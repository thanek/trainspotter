from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, NamedTuple

from . import wkd
from .compute import compute
from .config import settings
from .estimator import Estimate, StopPoint, build_detour_timeline, build_timeline, estimate, stop_progress
from .geo import BBox, Polyline
from .gps import SOURCES, GpsFix, GpsSource
from .gps.matching import Candidate, match_fixes
from .realtime import PLK_SOURCE_ID, LiveFeed, LiveTrip, LiveView, parse_feed
from .search import SearchQuery, expand_slash_numbers
from .service_day import TZ, gtfs_service_day_start
from .static_db import NotReady, StaticData

log = logging.getLogger(__name__)

SCHEDULE_SOURCE_ID = "gtfs-schedule"
NEARBY_PREFILTER_PAD_DEG = 0.05

static = StaticData(settings.db_path)
LIVE_FEEDS = (
    LiveFeed(PLK_SOURCE_ID, settings.live_feed_url, parse_feed),
    LiveFeed(wkd.SOURCE_ID, settings.wkd_live_feed_url,
             lambda raw: wkd.parse_trip_updates(raw, static.stop_times_by_trip_id), settings.wkd_live_feed_timeout_s),
)
_gps_status: dict[str, dict] = {}


def iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, TZ).isoformat(timespec="seconds") if ts is not None else None


def make_train_id(service_date: str, trip_id: str) -> str:
    return f"{service_date}:{trip_id}"


def parse_train_id(train_id: str) -> tuple[str, date, str]:
    service_date, trip_id = train_id.split(":", 1)
    return service_date, date(int(service_date[:4]), int(service_date[4:6]), int(service_date[6:8])), trip_id


def _today_and_yesterday(now: float) -> list[date]:
    today = datetime.fromtimestamp(now, TZ).date()
    return [today, today - timedelta(days=1)]


def _dashed(service_date: str) -> str:
    return f"{service_date[:4]}-{service_date[4:6]}-{service_date[6:]}"


def _point_feature(lat: float, lon: float, props: dict) -> dict:
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
            "properties": props}


def _estimated_properties(run: _Run, tl: list[StopPoint], est: Estimate) -> dict:
    trip = run.trip
    return {
        "trainId": run.train_id,
        "tripId": trip["trip_id"],
        "serviceDate": _dashed(run.service_date),
        "number": trip["number"],
        "name": trip["name"],
        "carrier": trip["agency_name"],
        "carrierId": trip["agency_id"],
        "category": trip["category"] or trip["route_short_name"],
        "origin": tl[0].name,
        "destination": trip["headsign"] or tl[-1].name,
        "delayMinutes": round(est.delay_s / 60) if est.delay_s is not None else None,
        "bearing": round(est.bearing) if est.bearing is not None else None,
        "speedKmh": None,
        "status": est.status,
        "position": {
            "accuracy": "estimated",
            "source": SCHEDULE_SOURCE_ID if run.live is None else run.live.source_id,
            "observedAt": iso(est.observed_at),
            "estimate": {
                "method": est.method,
                "fromStop": tl[est.from_idx].name,
                "toStop": tl[est.to_idx].name,
                "progress": round(est.progress, 3),
                "basedOn": est.based_on,
            },
        },
    }


def _apply_fix(feature: dict, fix: GpsFix) -> None:
    feature["geometry"]["coordinates"] = [round(fix.lon, 6), round(fix.lat, 6)]
    p = feature["properties"]
    p["position"] = {"accuracy": "gps", "source": fix.source, "observedAt": iso(fix.observed_at), "estimate": None}
    p["status"] = fix.status
    p["speedKmh"] = fix.speed_kmh
    if fix.bearing is not None:
        p["bearing"] = round(fix.bearing)


def _train_feature(run: _Run, tl: list[StopPoint], est: Estimate, fix: GpsFix | None) -> dict:
    feature = _point_feature(est.lat, est.lon, _estimated_properties(run, tl, est))
    if fix is not None:
        _apply_fix(feature, fix)
    return feature


@dataclass(slots=True)
class _Run:
    trip: sqlite3.Row
    service_date: str
    service_day_start: float
    live: LiveTrip | None

    @property
    def train_id(self) -> str:
        return make_train_id(self.service_date, self.trip["trip_id"])

    @property
    def on_detour(self) -> bool:
        return self.live is not None and self.live.detour


def _timeline(con: sqlite3.Connection, run: _Run, stops_by_trip: dict) -> list[StopPoint]:
    if run.on_detour:
        lookup = static.stops_by_id(con, [s.stop_id for s in run.live.stops if s.stop_id])
        return build_detour_timeline(run.live, lookup)
    return build_timeline(stops_by_trip.get(run.trip["trip_idx"], []), run.service_day_start, run.live)


def _estimate(run: _Run, tl: list[StopPoint], now: float, shape: Polyline | None = None) -> Estimate | None:
    return estimate(tl, now, run.live is not None, shape,
                    confirms_passages=run.live is not None and run.live.confirms_passages)


def _shape_for(con: sqlite3.Connection, run: _Run) -> Polyline | None:
    return None if run.on_detour else static.shape(con, run.trip["shape_id"])


def _runs_in(con: sqlite3.Connection, bbox: BBox, now: float, snapshot: LiveView | None,
             include_bus: bool) -> list[_Run]:
    runs: dict[str, _Run] = {}
    for d in _today_and_yesterday(now):
        day_start = gtfs_service_day_start(d)
        service_date = d.strftime("%Y%m%d")
        for trip in static.trips_possibly_running_in(con, bbox, service_date, now - day_start, include_bus):
            live_trip = snapshot.match(trip["trip_id"], service_date, trip["agency_id"], trip["number"]) \
                if snapshot else None
            run = _Run(trip, service_date, day_start, live_trip)
            if not (live_trip and live_trip.cancelled):
                runs.setdefault(run.train_id, run)
    return list(runs.values())


def locate_trains(bbox: BBox, now: float, snapshot: LiveView | None, gps: dict[str, GpsFix], overview: bool,
                  include_bus: bool) -> list[dict]:
    nearby = bbox.padded(NEARBY_PREFILTER_PAD_DEG)
    features = []
    with static.connect() as con:
        runs = _runs_in(con, bbox, now, snapshot, include_bus)
        stops_by_trip = static.stop_times_for(con, {r.trip["trip_idx"] for r in runs})
        for run in runs:
            tl = _timeline(con, run, stops_by_trip)
            rough = _estimate(run, tl, now)
            if rough is None:
                continue
            fix = gps.get(run.train_id)
            if fix is None and not nearby.contains(rough.lat, rough.lon):
                continue
            shape = None if overview else _shape_for(con, run)
            est = _estimate(run, tl, now, shape) if shape else rough
            shown = fix or est
            if bbox.contains(shown.lat, shown.lon):
                features.append(_train_feature(run, tl, est, fix))
    return features


class GpsReading(NamedTuple):
    by_train: dict[str, GpsFix]
    pending: bool = False


async def _fetch_from(src: GpsSource) -> tuple[list[GpsFix], bool]:
    try:
        fixes, pending = await src.fetch_within(settings.gps_wait_s)
        if not pending:
            _gps_status[src.source_id] = {
                "status": "ok", "updatedAt": max((f.observed_at for f in fixes), default=None), "detail": None,
            }
        return fixes, pending
    except Exception as e:  # noqa: BLE001 – fall back to estimate
        log.warning("Źródło GPS %s: %s", src.source_id, e)
        previous = _gps_status.get(src.source_id, {})
        _gps_status[src.source_id] = {"status": "error", "updatedAt": previous.get("updatedAt"),
                                      "detail": type(e).__name__}
        return [], False


async def _fresh_fixes(now: float, bbox: BBox | None, agency_id: str | None) -> tuple[list[GpsFix], bool]:
    if abs(time.time() - now) > settings.gps_fix_max_age_s:
        return [], False
    covering = [s for s in SOURCES
                if (bbox is None or s.coverage.intersects(bbox)) and agency_id in (None, s.agency_id)]
    results = await asyncio.gather(*(_fetch_from(s) for s in covering))
    fixes = [fix for found, _ in results for fix in found if now - fix.observed_at <= settings.gps_fix_max_age_s]
    return fixes, any(pending for _, pending in results)


def _train_numbers(run: _Run) -> frozenset[str]:
    announced = [run.trip["number"], *(run.live.numbers if run.live else [])]
    return frozenset(n for number in announced for n in expand_slash_numbers(number))


def _match_gps(fixes: list[GpsFix], now: float, snapshot: LiveView | None) -> dict[str, GpsFix]:
    agencies = {fix.agency_id for fix in fixes}
    candidates = []
    with static.connect() as con:
        runs = [r for r in _matching_runs(con, _today_and_yesterday(now), snapshot,
                                          lambda trip: trip["agency_id"] in agencies)
                if not (r.live and r.live.cancelled)]
        stops_by_trip = static.stop_times_for(con, {r.trip["trip_idx"] for r in runs})
        for run in runs:
            tl = _timeline(con, run, stops_by_trip)
            est = _estimate(run, tl, now)
            if est is not None:
                candidates.append(Candidate(run.train_id, run.trip["agency_id"], _train_numbers(run),
                                            tl[0].name, tl[-1].name, est.lat, est.lon, _shape_for(con, run)))
    return match_fixes(candidates, fixes)


async def read_gps(now: float, snapshot: LiveView | None, bbox: BBox | None = None,
                   agency_id: str | None = None) -> GpsReading:
    fixes, pending = await _fresh_fixes(now, bbox, agency_id)
    by_train = await compute(_match_gps, fixes, now, snapshot) if fixes else {}
    return GpsReading(by_train, pending)


async def gps_by_train(now: float, snapshot: LiveView | None, agency_id: str | None = None) -> dict[str, GpsFix]:
    return (await read_gps(now, snapshot, agency_id=agency_id)).by_train


def _schedule_status() -> dict:
    meta = static.meta()
    if static.importing:
        status = "importing"
    elif static.last_error:
        status = "error"
    else:
        status = "ok" if static.ready else "missing"
    version = meta.get("feed_version")
    return {
        "id": SCHEDULE_SOURCE_ID, "kind": "schedule", "status": status,
        "updatedAt": iso(float(meta["imported_at"])) if meta.get("imported_at") else None,
        "detail": static.last_error or (f"feed_version: {version}" if version else None),
    }


def sources_status() -> list[dict]:
    now = time.time()
    statuses = [_schedule_status()]
    for feed in LIVE_FEEDS:
        statuses.append({"id": feed.source_id, "kind": "live", "status": feed.status(now),
                         "updatedAt": iso(feed.snapshot.feed_ts) if feed.snapshot else None,
                         "detail": feed.last_error})
    for s in SOURCES:
        g = _gps_status.get(s.source_id, {})
        statuses.append({"id": s.source_id, "kind": "gps", "status": g.get("status", "idle"),
                         "updatedAt": iso(g.get("updatedAt")), "detail": g.get("detail")})
    return statuses


async def _usable_snapshot(now: float) -> LiveView | None:
    snapshots = await asyncio.gather(*(feed.get() for feed in LIVE_FEEDS))
    usable = tuple(s for feed, s in zip(LIVE_FEEDS, snapshots) if feed.usable(s, now))
    return LiveView(usable) if usable else None


def _require_static() -> None:
    static.ensure_fresh()
    if not static.usable:
        raise NotReady()


async def trains_in_bbox(bbox: BBox, now: float | None = None, include_bus: bool = False) -> dict:
    _require_static()
    now = now or time.time()
    overview = bbox.diag_km > settings.overview_mode_min_diag_km

    snapshot = await _usable_snapshot(now)
    gps = GpsReading({}) if overview else await read_gps(now, snapshot, bbox)
    features = await compute(locate_trains, bbox, now, snapshot, gps.by_train, overview, include_bus)

    return {
        "type": "FeatureCollection",
        "generatedAt": iso(now),
        "mode": "overview" if overview else "detailed",
        "gpsPending": gps.pending,
        "truncated": len(features) > settings.max_features,
        "sources": sources_status(),
        "features": features[: settings.max_features],
    }


def _delay_minutes(actual: float, scheduled: float | None) -> int | None:
    return round((actual - scheduled) / 60) if scheduled is not None else None


def _time_basis(stop: StopPoint, has_live: bool) -> str:
    if stop.confirmed:
        return "confirmed"
    return "forecast" if has_live else "schedule"


def _station_ids(con: sqlite3.Connection, tl: list[StopPoint]) -> dict[str, str]:
    rows = static.stops_by_id(con, [s.stop_id for s in tl])
    return {stop_id: r["parent_station"] or stop_id for stop_id, r in rows.items()}


def _stop_view(s: StopPoint, progress: str, has_live: bool, station_id: str | None) -> dict:
    return {
        "stopId": s.stop_id, "stationId": station_id, "name": s.name, "coordinates": [s.lon, s.lat],
        "scheduledArrival": iso(s.scheduled_arr), "scheduledDeparture": iso(s.scheduled_dep),
        "arrival": iso(s.arr), "departure": iso(s.dep), "confirmed": s.confirmed,
        "arrivalDelayMinutes": _delay_minutes(s.arr, s.scheduled_arr),
        "departureDelayMinutes": _delay_minutes(s.dep, s.scheduled_dep),
        "timeBasis": _time_basis(s, has_live),
        "platform": s.platform, "track": s.track,
        "progress": progress,
    }


def _detail(train_id: str, now: float, snapshot: LiveView | None, gps: dict[str, GpsFix]) -> dict | None:
    service_date, d, trip_id = parse_train_id(train_id)
    with static.connect() as con:
        trip = static.trip(con, trip_id)
        if trip is None or not static.runs_on(con, trip["service_id"], service_date):
            return None
        live_trip = snapshot.match(trip_id, service_date, trip["agency_id"], trip["number"]) if snapshot else None
        run = _Run(trip, service_date, gtfs_service_day_start(d), live_trip)
        tl = _timeline(con, run, static.stop_times_for(con, [trip["trip_idx"]]))
        shape = _shape_for(con, run)
        cancelled = bool(live_trip and live_trip.cancelled)
        est = None if cancelled else _estimate(run, tl, now, shape)
        route = shape.coordinates() if shape is not None else [[round(s.lon, 6), round(s.lat, 6)] for s in tl]
        state = _run_state(tl, est, now, cancelled)
        progress = stop_progress(len(tl), est, finished=state == "finished")
        station_ids = _station_ids(con, tl)
        return {
            "trainId": train_id,
            "cancelled": cancelled,
            "detour": run.on_detour,
            "current": _train_feature(run, tl, est, gps.get(train_id)) if est else None,
            "summary": _search_result(run, tl, est, state, gps.get(train_id)) if len(tl) >= 2 else None,
            "stops": [_stop_view(s, p, live_trip is not None, station_ids.get(s.stop_id))
                      for s, p in zip(tl, progress)],
            "route": {"type": "LineString", "coordinates": route},
        }


def _agency_of(train_id: str) -> str | None:
    _, _, trip_id = parse_train_id(train_id)
    with static.connect() as con:
        trip = static.trip(con, trip_id)
        return trip["agency_id"] if trip else None


async def train_detail(train_id: str, now: float | None = None) -> dict | None:
    _require_static()
    now = now or time.time()
    try:
        agency_id = await compute(_agency_of, train_id)
    except ValueError:
        return None
    if agency_id is None:
        return None
    snapshot = await _usable_snapshot(now)
    return await compute(_detail, train_id, now, snapshot, await gps_by_train(now, snapshot, agency_id))


SEARCH_RESULT_LIMIT = 30
SEARCH_STATE_ORDER = {"running": 0, "not_started": 1, "finished": 2, "cancelled": 3}


def _matching_runs(con: sqlite3.Connection, dates: list[date], snapshot: LiveView | None,
                   predicate: Callable[[sqlite3.Row], bool]) -> list[_Run]:
    runs = []
    for d in dates:
        service_date = d.strftime("%Y%m%d")
        day_start = gtfs_service_day_start(d)
        for trip in static.trains_on(con, service_date):
            if predicate(trip):
                live_trip = snapshot.match(trip["trip_id"], service_date, trip["agency_id"], trip["number"]) \
                    if snapshot else None
                runs.append(_Run(trip, service_date, day_start, live_trip))
    return runs


def _run_state(tl: list[StopPoint], est: Estimate | None, now: float, cancelled: bool) -> str:
    if cancelled:
        return "cancelled"
    if est is not None:
        return "running"
    return "not_started" if now < tl[0].dep else "finished"


def _search_result(run: _Run, tl: list[StopPoint], est: Estimate | None, state: str,
                   fix: GpsFix | None) -> dict:
    trip = run.trip
    return {
        "trainId": run.train_id,
        "serviceDate": _dashed(run.service_date),
        "number": trip["number"],
        "name": trip["name"],
        "carrier": trip["agency_name"],
        "carrierId": trip["agency_id"],
        "category": trip["category"] or trip["route_short_name"],
        "origin": tl[0].name,
        "destination": trip["headsign"] or tl[-1].name,
        "departure": iso(tl[0].dep),
        "arrival": iso(tl[-1].arr),
        "state": state,
        "train": _train_feature(run, tl, est, fix) if est else None,
    }


def _evaluate(con: sqlite3.Connection, runs: list[_Run], now: float,
              gps: dict[str, GpsFix]) -> list[tuple[_Run, dict]]:
    stops_by_trip = static.stop_times_for(con, {r.trip["trip_idx"] for r in runs})
    evaluated = []
    for run in runs:
        tl = _timeline(con, run, stops_by_trip)
        if len(tl) < 2:
            continue
        cancelled = bool(run.live and run.live.cancelled)
        est = None if cancelled else _estimate(run, tl, now, _shape_for(con, run))
        state = _run_state(tl, est, now, cancelled)
        evaluated.append((run, _search_result(run, tl, est, state, gps.get(run.train_id))))
    return evaluated


def _by_relevance(result: dict) -> tuple:
    return SEARCH_STATE_ORDER[result["state"]], result["departure"]


STATION_RESULT_LIMIT = 10


def _station_info(station: sqlite3.Row) -> dict:
    return {
        "stationId": station["station_id"],
        "name": station["name"],
        "coordinates": [round(station["lon"], 6), round(station["lat"], 6)],
        "tripCount": station["trip_count"],
    }


def _station_result(station: sqlite3.Row, query: SearchQuery) -> dict:
    return {**_station_info(station), "exactMatch": query.is_exact_name(station["name"])}


def _station(station_id: str) -> dict | None:
    with static.connect() as con:
        station = static.station(con, station_id) if static.schema_is_current() else None
        return _station_info(station) if station else None


def _nearest_track(lat: float, lon: float) -> dict | None:
    if not static.schema_is_current():
        raise NotReady()
    with static.connect() as con:
        track = static.nearest_track(con, lat, lon)
    if track is None:
        return None
    return {"distanceKm": round(track.distance_km, 3), "coordinates": [round(track.lon, 6), round(track.lat, 6)]}


async def nearest_track(lat: float, lon: float) -> dict | None:
    _require_static()
    return await compute(_nearest_track, lat, lon)


def _coverage() -> dict | None:
    if not static.schema_is_current():
        raise NotReady()
    with static.connect() as con:
        extent = static.track_extent(con)
    if extent is None:
        return None
    return {"bbox": [round(x, 4) for x in (extent.min_lon, extent.min_lat, extent.max_lon, extent.max_lat)]}


async def coverage() -> dict | None:
    _require_static()
    return await compute(_coverage)


STATION_BOARD_LIMIT = 8
STATION_BOARD_LOOKAHEAD_S = 4 * 3600


def _is_call_at(stop: StopPoint, stop_id: str, scheduled_dep: float) -> bool:
    detour_stop_without_schedule = stop.scheduled_dep is None
    return stop.stop_id == stop_id and (detour_stop_without_schedule or stop.scheduled_dep == scheduled_dep)


def _call_index(tl: list[StopPoint], stop_id: str, scheduled_dep: float) -> int | None:
    return next((i for i, stop in enumerate(tl) if _is_call_at(stop, stop_id, scheduled_dep)), None)


def _board_entry(run: _Run, static_stops: list, tl: list[StopPoint], idx: int | None,
                 scheduled_dep: float, status: str) -> dict:
    trip = run.trip
    call = tl[idx] if idx is not None else None
    arrival = idx is not None and idx == len(tl) - 1
    scheduled = (call.scheduled_arr if arrival else call.scheduled_dep) if call else scheduled_dep
    actual = (call.arr if arrival else call.dep) if call and status != "cancelled" else None
    return {
        "trainId": run.train_id,
        "number": trip["number"],
        "name": trip["name"],
        "category": trip["category"] or trip["route_short_name"],
        "carrier": trip["agency_name"],
        "carrierId": trip["agency_id"],
        "origin": static_stops[0].name if static_stops else None,
        "destination": trip["headsign"] or (static_stops[-1].name if static_stops else None),
        "kind": "arrival" if arrival else "departure",
        "scheduledTime": iso(scheduled if scheduled is not None else scheduled_dep),
        "time": iso(actual),
        "delayMinutes": _delay_minutes(actual, scheduled) if actual is not None else None,
        "timeBasis": _time_basis(call, run.live is not None) if call else "schedule",
        "platform": call.platform if call else None,
        "track": call.track if call else None,
        "status": status,
    }


def _station_board(station_id: str, now: float, snapshot: LiveView | None, limit: int) -> dict | None:
    with static.connect() as con:
        if static.station(con, station_id) is None:
            return None
        today = datetime.fromtimestamp(now, TZ).date()
        calls = []
        for d in (today - timedelta(days=1), today, today + timedelta(days=1)):
            day_start = gtfs_service_day_start(d)
            service_date = d.strftime("%Y%m%d")
            rows = static.calls_at_station(con, station_id, service_date,
                                           now - day_start - settings.max_assumed_delay_s,
                                           now - day_start + STATION_BOARD_LOOKAHEAD_S)
            for row in rows:
                live_trip = snapshot.match(row["trip_id"], service_date, row["agency_id"], row["number"]) \
                    if snapshot else None
                calls.append((_Run(row, service_date, day_start, live_trip), row["call_stop_id"],
                              day_start + row["call_dep_s"]))
        stops_by_trip = static.stop_times_for(con, {run.trip["trip_idx"] for run, _, _ in calls})
        entries = []
        for run, stop_id, scheduled_dep in calls:
            static_stops = stops_by_trip.get(run.trip["trip_idx"], [])
            if run.live is not None and run.live.cancelled:
                if now <= scheduled_dep <= now + STATION_BOARD_LOOKAHEAD_S:
                    entries.append(_board_entry(run, static_stops, [], None, scheduled_dep, "cancelled"))
                continue
            tl = _timeline(con, run, stops_by_trip)
            if len(tl) < 2:
                continue
            idx = _call_index(tl, stop_id, scheduled_dep)
            if idx is None:
                if run.live is not None and not run.on_detour and now <= scheduled_dep:
                    entries.append(_board_entry(run, static_stops, tl, None, scheduled_dep, "cancelled"))
                continue
            est = _estimate(run, tl, now)
            state = _run_state(tl, est, now, cancelled=False)
            progress = stop_progress(len(tl), est, finished=state == "finished")[idx]
            terminated_here = idx == len(tl) - 1 and progress == "current"
            if progress == "passed" or terminated_here or tl[idx].arr > now + STATION_BOARD_LOOKAHEAD_S:
                continue
            entries.append(_board_entry(run, static_stops, tl, idx, scheduled_dep,
                                        "at_station" if progress == "current" else "upcoming"))
    entries.sort(key=lambda e: (e["time"] or e["scheduledTime"], e["trainId"]))
    return {"stationId": station_id, "generatedAt": iso(now), "departures": entries[:limit]}


async def station_board(station_id: str, limit: int = STATION_BOARD_LIMIT,
                        now: float | None = None) -> dict | None:
    _require_static()
    now = now or time.time()
    return await compute(_station_board, station_id, now, await _usable_snapshot(now), limit)


async def station_detail(station_id: str) -> dict | None:
    _require_static()
    return await compute(_station, station_id)


def _search_stations(con: sqlite3.Connection, query: SearchQuery) -> list[dict]:
    if not static.schema_is_current():
        return []
    matching = [s for s in static.stations(con) if query.matches_name(s["name"])]
    matching.sort(key=lambda s: (*query.name_rank(s["name"]), -s["trip_count"]))
    return [_station_result(s, query) for s in matching[:STATION_RESULT_LIMIT]]


def _search_trains(con: sqlite3.Connection, query: SearchQuery, now: float,
                   snapshot: LiveView | None, gps: dict[str, GpsFix]) -> list[dict]:
    today = datetime.fromtimestamp(now, TZ).strftime("%Y%m%d")

    def matches(trip: sqlite3.Row) -> bool:
        return query.matches_train(trip["name"], trip["number"], trip["category"], trip["agency_id"])

    runs = _matching_runs(con, _today_and_yesterday(now), snapshot, matches)
    results = [r for run, r in _evaluate(con, runs, now, gps) if r["state"] == "running" or run.service_date == today]
    return sorted(results, key=_by_relevance)[:SEARCH_RESULT_LIMIT]


def _search(query: SearchQuery, now: float, snapshot: LiveView | None, gps: dict[str, GpsFix]) -> dict:
    with static.connect() as con:
        return {"stations": _search_stations(con, query), "results": _search_trains(con, query, now, snapshot, gps)}


def _follow(carrier_id: str, number: str, service_day: date | None, now: float,
            snapshot: LiveView | None, gps: dict[str, GpsFix]) -> dict | None:
    def is_followed_train(trip: sqlite3.Row) -> bool:
        return trip["agency_id"] == carrier_id and number in expand_slash_numbers(trip["number"])

    dates = [service_day] if service_day else _today_and_yesterday(now)
    with static.connect() as con:
        runs = _matching_runs(con, dates, snapshot, is_followed_train)
        results = [r for _, r in _evaluate(con, runs, now, gps)]
    return min(results, key=_by_relevance, default=None)


async def follow_train(carrier_id: str, number: str, service_day: date | None = None,
                       now: float | None = None) -> dict | None:
    _require_static()
    now = now or time.time()
    snapshot = await _usable_snapshot(now)
    return await compute(_follow, carrier_id, number, service_day, now, snapshot,
                         await gps_by_train(now, snapshot, carrier_id))


async def search(raw_query: str, now: float | None = None) -> dict:
    _require_static()
    now = now or time.time()
    query = SearchQuery.parse(raw_query)
    if not query.tokens:
        return {"stations": [], "results": []}
    snapshot = await _usable_snapshot(now)
    return await compute(_search, query, now, snapshot, await gps_by_train(now, snapshot))
