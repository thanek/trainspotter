from __future__ import annotations

import contextlib
import csv
import io
import logging
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from array import array
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple

import httpx

from .config import settings
from .feeds import STATIC_FEEDS, StaticFeed
from .geo import BBox, Polyline, haversine_km, nearest_point_on_segment

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE agencies(agency_id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE routes(route_id TEXT PRIMARY KEY, agency_id TEXT, short_name TEXT, long_name TEXT, route_type INTEGER);
CREATE TABLE stops(stop_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, parent_station TEXT);
CREATE TABLE stations(station_id TEXT PRIMARY KEY, name TEXT, lat REAL, lon REAL, trip_count INTEGER);
CREATE TABLE trips(
  trip_idx INTEGER PRIMARY KEY, trip_id TEXT UNIQUE, route_id TEXT, service_id TEXT, shape_id TEXT,
  short_name TEXT, headsign TEXT, category TEXT, number TEXT, name TEXT, first_s INTEGER, last_s INTEGER);
CREATE TABLE service_dates(date TEXT, service_id TEXT, PRIMARY KEY(date, service_id)) WITHOUT ROWID;
CREATE TABLE stop_times(
  trip_idx INTEGER, seq INTEGER, stop_id TEXT, arr_s INTEGER, dep_s INTEGER, dist REAL,
  platform TEXT, track TEXT,
  PRIMARY KEY(trip_idx, seq)) WITHOUT ROWID;
CREATE TABLE shapes(shape_id TEXT PRIMARY KEY, data BLOB);
CREATE VIRTUAL TABLE trip_rtree USING rtree(trip_idx, min_lon, max_lon, min_lat, max_lat);
CREATE VIRTUAL TABLE track_rtree USING rtree(
  segment_id, min_lon, max_lon, min_lat, max_lat, +lat_a REAL, +lon_a REAL, +lat_b REAL, +lon_b REAL);
"""

SCHEMA_VERSION = "6"

STATIONS_FROM_RAIL_STOP_TIMES = """
INSERT INTO stations
SELECT served.station_id, s.name, s.lat, s.lon, COUNT(DISTINCT served.trip_idx)
FROM (
  SELECT COALESCE(NULLIF(p.parent_station, ''), p.stop_id) AS station_id, st.trip_idx
  FROM stop_times st
  JOIN stops p ON p.stop_id = st.stop_id
  JOIN trips t ON t.trip_idx = st.trip_idx
  JOIN routes r ON r.route_id = t.route_id
  WHERE r.route_type != ?
) served
JOIN stops s ON s.stop_id = served.station_id
GROUP BY served.station_id
"""

TRIP_SELECT = """
SELECT t.*, r.agency_id, r.route_type, r.short_name AS route_short_name, a.name AS agency_name
FROM trips t
JOIN routes r ON r.route_id = t.route_id
LEFT JOIN agencies a ON a.agency_id = r.agency_id
"""

BUS_ROUTE_TYPE = 3
BUS_STOP_PLATFORM = "BUS"
SHAPE_OVERHANG_PAD_DEG = 0.02
SQL_IN_CHUNK = 500
IMPORT_RETRY_S = 300
FIRST_IMPORT_RETRY_S = 30
SHAPE_CACHE_LIMIT = 2000
TRACK_COORD_DECIMALS = 5
TRACK_SEARCH_RADII_KM = (3, 12, 50, 100)


class NotReady(Exception):
    pass


class NearestTrack(NamedTuple):
    distance_km: float
    lat: float
    lon: float


class StaticStop(NamedTuple):
    seq: int
    stop_id: str
    name: str
    lat: float
    lon: float
    arr_s: int
    dep_s: int
    dist: float | None
    platform: str | None = None
    track: str | None = None


@dataclass(slots=True)
class _TripExtent:
    first_departure_s: float = math.inf
    last_arrival_s: float = -math.inf
    min_lon: float = 180.0
    max_lon: float = -180.0
    min_lat: float = 90.0
    max_lat: float = -90.0

    def include_time(self, arr_s: int, dep_s: int) -> None:
        self.first_departure_s = min(self.first_departure_s, dep_s)
        self.last_arrival_s = max(self.last_arrival_s, arr_s)

    def include_point(self, lat: float, lon: float) -> None:
        self.min_lon, self.max_lon = min(self.min_lon, lon), max(self.max_lon, lon)
        self.min_lat, self.max_lat = min(self.min_lat, lat), max(self.max_lat, lat)

    @property
    def has_area(self) -> bool:
        return self.min_lon <= self.max_lon


def parse_gtfs_time(raw: str) -> int:
    h, m, s = raw.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _parse_gtfs_date(raw: str) -> date:
    return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))


def _rows(zf: zipfile.ZipFile, name: str) -> Iterator[dict[str, str]]:
    if name not in zf.namelist():
        return
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig", newline=""))


def _platform_and_track(row: dict[str, str]) -> tuple[str | None, str | None]:
    if row.get("platform") == BUS_STOP_PLATFORM:
        return None, None
    return row.get("platform") or None, row.get("track") or None


def _expand_calendar(zf: zipfile.ZipFile) -> set[tuple[str, str]]:
    weekday_columns = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
    dates: set[tuple[str, str]] = set()
    for r in _rows(zf, "calendar.txt"):
        runs_on_weekday = [r[c] == "1" for c in weekday_columns]
        day, end = _parse_gtfs_date(r["start_date"]), _parse_gtfs_date(r["end_date"])
        while day <= end:
            if runs_on_weekday[day.weekday()]:
                dates.add((day.strftime("%Y%m%d"), r["service_id"]))
            day += timedelta(days=1)
    for r in _rows(zf, "calendar_dates.txt"):
        key = (r["date"], r["service_id"])
        if r["exception_type"] == "1":
            dates.add(key)
        else:
            dates.discard(key)
    return dates


def _with_computed_distances(points: list[tuple[int, float, float, float | None]]):
    total_km, prev, out = 0.0, None, []
    for seq, lat, lon, _ in points:
        if prev:
            total_km += haversine_km(prev[0], prev[1], lat, lon)
        out.append((seq, lat, lon, total_km))
        prev = (lat, lon)
    return out


def _import_reference_tables(con: sqlite3.Connection, zf: zipfile.ZipFile,
                             feed: StaticFeed) -> dict[str, tuple[float, float]]:
    con.executemany(
        "INSERT INTO agencies VALUES(?,?)",
        ((feed.scoped_agency_id(r["agency_id"]), r["agency_name"]) for r in _rows(zf, "agency.txt")),
    )
    con.executemany(
        "INSERT INTO routes VALUES(?,?,?,?,?)",
        (
            (feed.scoped_id(r["route_id"]), feed.scoped_agency_id(r.get("agency_id")), r.get("route_short_name"),
             r.get("route_long_name"), int(r["route_type"]))
            for r in _rows(zf, "routes.txt")
        ),
    )
    coords: dict[str, tuple[float, float]] = {}
    for r in _rows(zf, "stops.txt"):
        if r.get("stop_lat"):
            stop_id = feed.scoped_id(r["stop_id"])
            coords[stop_id] = (float(r["stop_lat"]), float(r["stop_lon"]))
            con.execute("INSERT INTO stops VALUES(?,?,?,?,?)",
                        (stop_id, r["stop_name"], *coords[stop_id], feed.scoped_id(r.get("parent_station"))))
    con.executemany("INSERT INTO service_dates VALUES(?,?)",
                    sorted((day, feed.scoped_id(service_id)) for day, service_id in _expand_calendar(zf)))
    return coords


def _import_trips(con: sqlite3.Connection, zf: zipfile.ZipFile, feed: StaticFeed) -> dict[str, int]:
    trip_idx: dict[str, int] = {}
    rows = []
    first_idx = con.execute("SELECT COALESCE(MAX(trip_idx) + 1, 0) FROM trips").fetchone()[0]
    for i, r in enumerate(_rows(zf, "trips.txt"), first_idx):
        trip_idx[r["trip_id"]] = i
        rows.append((
            i, feed.scoped_id(r["trip_id"]), feed.scoped_id(r["route_id"]), feed.scoped_id(r["service_id"]),
            feed.scoped_id(r.get("shape_id")),
            r.get("trip_short_name") or None, r.get("trip_headsign") or None,
            r.get("plk_category_code") or None, r.get("plk_train_number") or r.get("trip_short_name") or None,
            r.get("plk_train_name") or None,
        ))
    con.executemany("INSERT INTO trips VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL)", rows)
    return trip_idx


def _import_stop_times(con: sqlite3.Connection, zf: zipfile.ZipFile, feed: StaticFeed, trip_idx: dict[str, int],
                       coords: dict[str, tuple[float, float]]) -> None:
    extents: dict[int, _TripExtent] = {}

    def rows():
        for r in _rows(zf, "stop_times.txt"):
            ti = trip_idx.get(r["trip_id"])
            arr_raw = r.get("arrival_time") or r.get("departure_time")
            dep_raw = r.get("departure_time") or r.get("arrival_time")
            if ti is None or not arr_raw:
                continue
            arr, dep = parse_gtfs_time(arr_raw), parse_gtfs_time(dep_raw)
            extent = extents.setdefault(ti, _TripExtent())
            extent.include_time(arr, dep)
            stop_id = feed.scoped_id(r["stop_id"])
            if stop_id in coords:
                extent.include_point(*coords[stop_id])
            dist = r.get("shape_dist_traveled")
            yield (ti, int(r["stop_sequence"]), stop_id, arr, dep, float(dist) if dist else None,
                   *_platform_and_track(r))

    con.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?,?,?,?)", rows())
    con.executemany(
        "UPDATE trips SET first_s=?, last_s=? WHERE trip_idx=?",
        ((int(e.first_departure_s), int(e.last_arrival_s), ti) for ti, e in extents.items()),
    )
    pad = SHAPE_OVERHANG_PAD_DEG
    con.executemany(
        "INSERT INTO trip_rtree VALUES(?,?,?,?,?)",
        (
            (ti, e.min_lon - pad, e.max_lon + pad, e.min_lat - pad, e.max_lat + pad)
            for ti, e in extents.items()
            if e.has_area
        ),
    )


def _import_shapes(con: sqlite3.Connection, zf: zipfile.ZipFile, feed: StaticFeed) -> None:
    shapes: dict[str, list[tuple[int, float, float, float | None]]] = {}
    for r in _rows(zf, "shapes.txt"):
        dist = r.get("shape_dist_traveled")
        shapes.setdefault(feed.scoped_id(r["shape_id"]), []).append((
            int(r["shape_pt_sequence"]), float(r["shape_pt_lat"]), float(r["shape_pt_lon"]),
            float(dist) if dist else None,
        ))

    def rows():
        for shape_id, points in shapes.items():
            points.sort()
            if any(p[3] is None for p in points):
                points = _with_computed_distances(points)
            packed = array("d")
            for _, lat, lon, km in points:
                packed.extend((lat, lon, km))
            yield shape_id, packed.tobytes()

    con.executemany("INSERT INTO shapes VALUES(?,?)", rows())


def _stop_distances(line: Polyline, stops: Iterable[tuple[float, float]]) -> list[float]:
    distances: list[float] = []
    for lat, lon in stops:
        distances.append(line.km_nearest_to(lat, lon, distances[-1] if distances else 0.0))
    return distances


def _fill_missing_stop_distances(con: sqlite3.Connection) -> None:
    calls_by_trip: dict[tuple[int, str], list[tuple[int, str, float, float]]] = {}
    for trip_idx, shape_id, *call in con.execute(
        """
        SELECT t.trip_idx, t.shape_id, st.seq, st.stop_id, s.lat, s.lon
        FROM trips t JOIN stop_times st ON st.trip_idx = t.trip_idx JOIN stops s ON s.stop_id = st.stop_id
        WHERE t.shape_id IN (SELECT shape_id FROM shapes)
          AND NOT EXISTS (SELECT 1 FROM stop_times k WHERE k.trip_idx = t.trip_idx AND k.dist IS NOT NULL)
        ORDER BY t.trip_idx, st.seq
        """
    ):
        calls_by_trip.setdefault((trip_idx, shape_id), []).append(tuple(call))
    distances_by_pattern: dict[tuple, list[float]] = {}
    for (trip_idx, shape_id), calls in calls_by_trip.items():
        pattern = (shape_id, *(stop_id for _, stop_id, _, _ in calls))
        if pattern not in distances_by_pattern:
            blob = con.execute("SELECT data FROM shapes WHERE shape_id = ?", (shape_id,)).fetchone()[0]
            distances_by_pattern[pattern] = _stop_distances(
                Polyline.from_blob(blob), ((lat, lon) for _, _, lat, lon in calls))
        con.executemany("UPDATE stop_times SET dist = ? WHERE trip_idx = ? AND seq = ?",
                        ((km, trip_idx, call[0]) for km, call in zip(distances_by_pattern[pattern], calls)))


def _import_track_segments(con: sqlite3.Connection) -> None:
    segments: set[tuple[tuple[float, float], tuple[float, float]]] = set()
    rail_shapes = con.execute(
        """
        SELECT data FROM shapes WHERE shape_id IN (
          SELECT t.shape_id FROM trips t JOIN routes r ON r.route_id = t.route_id WHERE r.route_type != ?)
        """,
        (BUS_ROUTE_TYPE,),
    )
    for (blob,) in rail_shapes:
        line = Polyline.from_blob(blob)
        points = [(round(lat, TRACK_COORD_DECIMALS), round(lon, TRACK_COORD_DECIMALS))
                  for lat, lon in zip(line.lats, line.lons)]
        segments.update((min(a, b), max(a, b)) for a, b in zip(points, points[1:]) if a != b)
    con.executemany(
        "INSERT INTO track_rtree VALUES(?,?,?,?,?,?,?,?,?)",
        (
            (i, min(a[1], b[1]), max(a[1], b[1]), min(a[0], b[0]), max(a[0], b[0]), *a, *b)
            for i, (a, b) in enumerate(segments)
        ),
    )


def _import_feed(con: sqlite3.Connection, feed: StaticFeed, zip_path: Path) -> str | None:
    with zipfile.ZipFile(zip_path) as zf:
        coords = _import_reference_tables(con, zf, feed)
        trip_idx = _import_trips(con, zf, feed)
        _import_stop_times(con, zf, feed, trip_idx, coords)
        _import_shapes(con, zf, feed)
        return next((r.get("feed_version") for r in _rows(zf, "feed_info.txt")), None)


def build_database(archives: dict[StaticFeed, Path], db_path: Path) -> None:
    started = time.monotonic()
    building = db_path.with_suffix(".building")
    building.unlink(missing_ok=True)
    con = sqlite3.connect(building)
    try:
        con.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        versions = {feed.name: _import_feed(con, feed, zip_path) for feed, zip_path in archives.items()}
        con.execute("CREATE INDEX stop_times_by_stop ON stop_times(stop_id, dep_s)")
        _fill_missing_stop_distances(con)
        _import_track_segments(con)
        con.execute(STATIONS_FROM_RAIL_STOP_TIMES, (BUS_ROUTE_TYPE,))
        feed_version = ", ".join(f"{name}={version or '?'}" for name, version in versions.items())
        con.executemany(
            "INSERT INTO meta VALUES(?,?)",
            [("feed_version", feed_version), ("imported_at", str(time.time())),
             ("schema_version", SCHEMA_VERSION)],
        )
        con.commit()
    finally:
        con.close()
    os.replace(building, db_path)
    log.info("Zaimportowano rozkład do %s w %.1f s", db_path, time.monotonic() - started)


def download(url: str, dest: Path) -> None:
    partial = dest.with_suffix(".part")
    with httpx.stream("GET", url, follow_redirects=True, timeout=120,
                      headers={"User-Agent": settings.user_agent}) as r:
        r.raise_for_status()
        with open(partial, "wb") as f:
            for chunk in r.iter_bytes(1 << 20):
                f.write(chunk)
    with zipfile.ZipFile(partial):
        os.replace(partial, dest)


def download_feeds(feeds: Iterable[StaticFeed], directory: Path) -> dict[StaticFeed, Path]:
    archives: dict[StaticFeed, Path] = {}
    for feed in feeds:
        archive = directory / feed.archive_name
        try:
            log.info("Pobieram rozkład z %s", feed.url)
            download(feed.url, archive)
        except Exception as e:  # noqa: BLE001 – optional feed must not block the required one
            if feed.required:
                raise
            log.warning("Nie udało się pobrać rozkładu %s: %s", feed.name, e)
        if archive.exists():
            archives[feed] = archive
    return archives


def build_with_optional_feeds(archives: dict[StaticFeed, Path], db_path: Path) -> None:
    try:
        build_database(archives, db_path)
    except Exception:
        required = {feed: path for feed, path in archives.items() if feed.required}
        if required == archives:
            raise
        log.exception("Import z dodatkowymi rozkładami nie powiódł się, pomijam je")
        build_database(required, db_path)


def import_timetable(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    build_with_optional_feeds(download_feeds(STATIC_FEEDS, db_path.parent), db_path)


def _in_chunks(items: Iterable, size: int = SQL_IN_CHUNK) -> Iterator[list]:
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _placeholders(chunk: list) -> str:
    return ",".join("?" * len(chunk))


class StaticData:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self._import_lock = threading.Lock()
        self._importing = False
        self._import_process: subprocess.Popen[str] | None = None
        self._next_import_at = 0.0
        self._closed = False
        self.last_error: str | None = None
        self._shape_cache: dict[str, Polyline | None] = {}
        self._shape_cache_db_mtime: float | None = None
        self._meta_cache: dict[str, str] = {}
        self._meta_cache_db_mtime: float | None = None

    @property
    def ready(self) -> bool:
        return self.db_path.exists()

    @property
    def importing(self) -> bool:
        return self._importing

    def age_s(self) -> float | None:
        return time.time() - self.db_path.stat().st_mtime if self.ready else None

    def schema_is_current(self) -> bool:
        return self.meta().get("schema_version") == SCHEMA_VERSION

    @property
    def usable(self) -> bool:
        return self.ready and self.schema_is_current()

    def ensure_fresh(self) -> None:
        age = self.age_s()
        if age is not None and age < settings.static_max_age_s and self.schema_is_current():
            return
        with self._import_lock:
            if self._importing or self._closed or time.monotonic() < self._next_import_at:
                return
            self._importing = True
        threading.Thread(target=self._import_in_subprocess, name="gtfs-import", daemon=True).start()

    def _import_in_subprocess(self) -> None:
        try:
            with self._import_lock:
                if self._closed:
                    return
                self._import_process = subprocess.Popen(
                    [sys.executable, "-m", "app.import_timetable", str(self.db_path.resolve())],
                    cwd=Path(__file__).resolve().parent.parent, stdout=subprocess.PIPE, text=True)
            output, _ = self._import_process.communicate()
            failed = self._import_process.returncode != 0
            self.last_error = (output.strip() or "Import przerwany") if failed else None
        except Exception as e:  # noqa: BLE001 – reported via /sources; old DB stays
            log.exception("Nie udało się uruchomić importu rozkładu")
            self.last_error = f"{type(e).__name__}: {e}"
        finally:
            if self.last_error:
                retry_s = IMPORT_RETRY_S if self.usable else FIRST_IMPORT_RETRY_S
                self._next_import_at = time.monotonic() + retry_s
            self._importing = False

    def close(self) -> None:
        with self._import_lock:
            self._closed = True
            process = self._import_process
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait()

    def _drop_shape_cache_if_db_replaced(self) -> None:
        mtime = self.db_path.stat().st_mtime
        if mtime != self._shape_cache_db_mtime:
            self._shape_cache.clear()
            self._shape_cache_db_mtime = mtime

    @contextlib.contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if not self.ready:
            raise NotReady()
        con = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            self._drop_shape_cache_if_db_replaced()
            yield con
        finally:
            con.close()

    def meta(self) -> dict[str, str]:
        if not self.ready:
            return {}
        mtime = self.db_path.stat().st_mtime
        if self._meta_cache_db_mtime != mtime:
            with self.connect() as con:
                self._meta_cache = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM meta")}
            self._meta_cache_db_mtime = mtime
        return self._meta_cache

    @staticmethod
    def trips_possibly_running_in(con: sqlite3.Connection, bbox: BBox, service_date: str, now_s: float,
                                  include_bus: bool) -> list[sqlite3.Row]:
        return con.execute(
            TRIP_SELECT + """
            JOIN trip_rtree rt ON rt.trip_idx = t.trip_idx
            JOIN service_dates sd ON sd.date = :d AND sd.service_id = t.service_id
            WHERE rt.min_lon <= :max_lon AND rt.max_lon >= :min_lon
              AND rt.min_lat <= :max_lat AND rt.max_lat >= :min_lat
              AND t.first_s <= :now_s AND t.last_s + :max_delay >= :now_s
              AND (:include_bus OR r.route_type != :bus)
            """,
            {
                "d": service_date, "now_s": now_s, "max_delay": settings.max_assumed_delay_s,
                "include_bus": include_bus, "bus": BUS_ROUTE_TYPE,
                "min_lon": bbox.min_lon, "max_lon": bbox.max_lon, "min_lat": bbox.min_lat, "max_lat": bbox.max_lat,
            },
        ).fetchall()

    @staticmethod
    def trip(con: sqlite3.Connection, trip_id: str) -> sqlite3.Row | None:
        return con.execute(TRIP_SELECT + " WHERE t.trip_id = ?", (trip_id,)).fetchone()

    @staticmethod
    def trains_on(con: sqlite3.Connection, service_date: str) -> list[sqlite3.Row]:
        return con.execute(
            TRIP_SELECT + """
            JOIN service_dates sd ON sd.date = ? AND sd.service_id = t.service_id
            WHERE r.route_type != ?
            """,
            (service_date, BUS_ROUTE_TYPE),
        ).fetchall()

    @staticmethod
    def calls_at_station(con: sqlite3.Connection, station_id: str, service_date: str,
                         departure_from_s: float, departure_to_s: float) -> list[sqlite3.Row]:
        return con.execute(
            """
            SELECT t.*, r.agency_id, r.route_type, r.short_name AS route_short_name, a.name AS agency_name,
                   st.stop_id AS call_stop_id, st.dep_s AS call_dep_s
            FROM stops s
            JOIN stop_times st ON st.stop_id = s.stop_id
            JOIN trips t ON t.trip_idx = st.trip_idx
            JOIN routes r ON r.route_id = t.route_id
            LEFT JOIN agencies a ON a.agency_id = r.agency_id
            JOIN service_dates sd ON sd.date = :d AND sd.service_id = t.service_id
            WHERE (s.stop_id = :station OR s.parent_station = :station)
              AND st.dep_s BETWEEN :departure_from_s AND :departure_to_s
              AND r.route_type != :bus
            """,
            {"station": station_id, "d": service_date, "bus": BUS_ROUTE_TYPE,
             "departure_from_s": departure_from_s, "departure_to_s": departure_to_s},
        ).fetchall()

    @staticmethod
    def stations(con: sqlite3.Connection) -> list[sqlite3.Row]:
        return con.execute("SELECT * FROM stations").fetchall()

    @staticmethod
    def station(con: sqlite3.Connection, station_id: str) -> sqlite3.Row | None:
        return con.execute("SELECT * FROM stations WHERE station_id = ?", (station_id,)).fetchone()

    @staticmethod
    def nearest_track(con: sqlite3.Connection, lat: float, lon: float) -> NearestTrack | None:
        for radius_km in TRACK_SEARCH_RADII_KM:
            box = BBox.around(lat, lon, radius_km)
            segments = con.execute(
                """
                SELECT lat_a, lon_a, lat_b, lon_b FROM track_rtree
                WHERE min_lon <= ? AND max_lon >= ? AND min_lat <= ? AND max_lat >= ?
                """,
                (box.max_lon, box.min_lon, box.max_lat, box.min_lat),
            )
            points = (nearest_point_on_segment(lat, lon, (s[0], s[1]), (s[2], s[3])) for s in segments)
            nearest = min((NearestTrack(haversine_km(lat, lon, *p), *p) for p in points), default=None)
            if nearest and nearest.distance_km <= radius_km:
                return nearest
        return None

    @staticmethod
    def track_extent(con: sqlite3.Connection) -> BBox | None:
        extent = con.execute(
            "SELECT MIN(min_lon), MIN(min_lat), MAX(max_lon), MAX(max_lat) FROM track_rtree"
        ).fetchone()
        return None if extent[0] is None else BBox(*extent)

    @staticmethod
    def runs_on(con: sqlite3.Connection, service_id: str, service_date: str) -> bool:
        return con.execute(
            "SELECT 1 FROM service_dates WHERE date=? AND service_id=?", (service_date, service_id)
        ).fetchone() is not None

    @staticmethod
    def stop_times_for(con: sqlite3.Connection, trip_idxs: Iterable[int]) -> dict[int, list[StaticStop]]:
        out: dict[int, list[StaticStop]] = {}
        for chunk in _in_chunks(trip_idxs):
            rows = con.execute(
                f"""
                SELECT st.trip_idx, st.seq, st.stop_id, s.name, s.lat, s.lon, st.arr_s, st.dep_s, st.dist,
                       st.platform, st.track
                FROM stop_times st JOIN stops s ON s.stop_id = st.stop_id
                WHERE st.trip_idx IN ({_placeholders(chunk)})
                ORDER BY st.trip_idx, st.seq
                """,
                chunk,
            )
            for trip_idx, *stop in rows:
                out.setdefault(trip_idx, []).append(StaticStop(*stop))
        return out

    def stop_times_by_trip_id(self, trip_ids: Iterable[str]) -> dict[str, list[StaticStop]]:
        with self.connect() as con:
            trip_id_by_idx = {
                trip_idx: trip_id
                for chunk in _in_chunks(trip_ids)
                for trip_idx, trip_id in con.execute(
                    f"SELECT trip_idx, trip_id FROM trips WHERE trip_id IN ({_placeholders(chunk)})", chunk)
            }
            return {trip_id_by_idx[idx]: stops for idx, stops in self.stop_times_for(con, trip_id_by_idx).items()}

    @staticmethod
    def stops_by_id(con: sqlite3.Connection, stop_ids: Iterable[str]) -> dict[str, sqlite3.Row]:
        out: dict[str, sqlite3.Row] = {}
        for chunk in _in_chunks(set(stop_ids)):
            for r in con.execute(f"SELECT * FROM stops WHERE stop_id IN ({_placeholders(chunk)})", chunk):
                out[r["stop_id"]] = r
        return out

    def shape(self, con: sqlite3.Connection, shape_id: str | None) -> Polyline | None:
        if not shape_id:
            return None
        if shape_id not in self._shape_cache:
            if len(self._shape_cache) > SHAPE_CACHE_LIMIT:
                self._shape_cache.clear()
            row = con.execute("SELECT data FROM shapes WHERE shape_id=?", (shape_id,)).fetchone()
            self._shape_cache[shape_id] = Polyline.from_blob(row[0]) if row else None
        return self._shape_cache[shape_id]
