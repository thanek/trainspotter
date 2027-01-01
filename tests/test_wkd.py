import sqlite3
import zipfile
from datetime import date

import httpx
import pytest
from google.transit import gtfs_realtime_pb2

from app import static_db
from app.estimator import build_timeline, estimate
from app.feeds import POLISH_TRAINS, WKD
from app.geo import Polyline
from app.realtime import LiveSnapshot, LiveTrip, LiveView
from app.service_day import gtfs_service_day_start
from app.static_db import StaticData, StaticStop, build_database, build_with_optional_feeds, download_feeds
from app.wkd import parse_trip_updates

MINUTE = 60
HOUR = 3600
DAY = date(2027, 1, 1)
DAY_START = gtfs_service_day_start(DAY)


def feed_files(agency_id, name):
    return {
        "agency.txt": f"agency_id,agency_name\n{agency_id},{name}\n",
        "routes.txt": "agency_id,route_id,route_short_name,route_long_name,route_type\n"
                      f"{agency_id},A,{name},{name},2\n",
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\n"
                     "a,Alpha,52.0,16.0\nb,Bravo,52.1,16.05\nc,Charlie,52.0,16.1\n",
        "calendar_dates.txt": "date,service_id,exception_type\n20270101,S,1\n",
        "trips.txt": "route_id,service_id,trip_id,trip_headsign,trip_short_name,shape_id\nA,S,1,Charlie,1000,0\n",
        "stop_times.txt": "trip_id,stop_sequence,stop_id,arrival_time,departure_time\n"
                          "1,0,a,10:00:00,10:00:00\n1,1,b,10:10:00,10:10:00\n1,2,c,10:20:00,10:20:00\n",
        "shapes.txt": "shape_id,shape_pt_sequence,shape_pt_lat,shape_pt_lon\n"
                      "0,0,52.0,16.0\n0,1,52.1,16.05\n0,2,52.0,16.1\n",
        "feed_info.txt": "feed_version\nv1\n",
    }


def write_zip(path, files):
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


@pytest.fixture
def archives(tmp_path):
    return {
        POLISH_TRAINS: write_zip(tmp_path / "polish_trains.zip", feed_files("PR", "PolRegio")),
        WKD: write_zip(tmp_path / "wkd.zip", feed_files("0", "WKD")),
    }


def test_feeds_with_identical_ids_are_imported_side_by_side(tmp_path, archives):
    static = StaticData(tmp_path / "gtfs.sqlite")
    build_database(archives, static.db_path)
    with static.connect() as con:
        trains = {t["trip_id"]: t for t in static.trains_on(con, "20270101")}
        assert trains.keys() == {"1", "WKD_1"}
        assert (trains["WKD_1"]["agency_id"], trains["WKD_1"]["number"]) == ("WKD", "1000")
        assert {s["station_id"] for s in static.stations(con)} == {"a", "b", "c", "WKD_a", "WKD_b", "WKD_c"}
        assert [s.stop_id for s in static.stop_times_by_trip_id(["WKD_1"])["WKD_1"]] == ["WKD_a", "WKD_b", "WKD_c"]


def test_missing_stop_distances_are_measured_along_the_shape(tmp_path, archives):
    static = StaticData(tmp_path / "gtfs.sqlite")
    build_database(archives, static.db_path)
    with static.connect() as con:
        shape = static.shape(con, "WKD_0")
    stops = static.stop_times_by_trip_id(["WKD_1"])["WKD_1"]
    assert [s.dist for s in stops] == pytest.approx(list(shape.cumulative_km))


def test_nearest_km_never_goes_back_on_an_out_and_back_line():
    line = Polyline([52.0, 52.1, 52.0], [16.0, 16.0, 16.0], [0.0, 10.0, 20.0])
    assert line.km_nearest_to(52.05, 16.0) == pytest.approx(5.0, abs=0.01)
    assert line.km_nearest_to(52.05, 16.0, from_km=10.0) == pytest.approx(15.0, abs=0.01)


def test_broken_optional_feed_does_not_block_the_required_one(tmp_path, archives):
    write_zip(archives[WKD], {**feed_files("0", "WKD"), "stop_times.txt": "trip_id,arrival_time\n1,broken\n"})
    db_path = tmp_path / "gtfs.sqlite"
    build_with_optional_feeds(archives, db_path)
    with sqlite3.connect(db_path) as con:
        assert con.execute("SELECT trip_id FROM trips").fetchall() == [("1",)]


def test_failed_optional_download_falls_back_to_the_previous_archive(tmp_path, archives, monkeypatch):
    def download(url, dest):
        if url == WKD.url:
            raise httpx.ConnectError("down")

    monkeypatch.setattr(static_db, "download", download)
    assert download_feeds((POLISH_TRAINS, WKD), tmp_path) == archives
    archives[WKD].unlink()
    assert download_feeds((POLISH_TRAINS, WKD), tmp_path).keys() == {POLISH_TRAINS}


def schedule(start_s):
    return [StaticStop(i, f"WKD_{stop_id}", stop_id, 52.0, 16.0 + i / 10, start_s + i * 10 * MINUTE,
                       start_s + i * 10 * MINUTE, None) for i, stop_id in enumerate("abcd")]


def parse(stops, updates, feed_ts, cancelled=False):
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(feed_ts)
    update = feed.entity.add(id="1").trip_update
    update.trip.trip_id = "1"
    if cancelled:
        update.trip.schedule_relationship = gtfs_realtime_pb2.TripDescriptor.CANCELED
    for stop_id, departure in updates:
        update.stop_time_update.add(stop_id=stop_id).departure.time = int(departure)
    snapshot = parse_trip_updates(feed.SerializeToString(), lambda _: {"WKD_1": stops})
    (trip,) = snapshot.by_trip.values()
    return trip


def test_after_midnight_trip_belongs_to_the_previous_service_day():
    departure = DAY_START + 25 * HOUR
    assert parse(schedule(25 * HOUR), [("a", departure)], departure - MINUTE).service_date == "20270101"


def test_trip_just_after_midnight_belongs_to_the_same_day():
    departure = DAY_START + 10 * MINUTE
    assert parse(schedule(10 * MINUTE), [("a", departure)], departure - 15 * MINUTE).service_date == "20270101"


def test_delay_is_restored_on_omitted_passed_stops():
    stops = schedule(10 * HOUR)
    start = DAY_START + 10 * HOUR
    live = parse(stops, [("c", start + 28 * MINUTE)], start + 23 * MINUTE)
    tl = build_timeline(stops, DAY_START, live)
    assert [s.dep - start for s in tl] == [8 * MINUTE, 18 * MINUTE, 28 * MINUTE, 38 * MINUTE]
    est = estimate(tl, start + 23 * MINUTE, True, confirms_passages=live.confirms_passages)
    assert (est.from_idx, est.to_idx, est.progress) == (1, 2, pytest.approx(0.5))
    assert est.delay_s == 8 * MINUTE


def test_omitted_stop_was_passed_no_later_than_the_feed_was_published():
    stops = schedule(10 * HOUR)
    start = DAY_START + 10 * HOUR
    feed_ts = start + 12 * MINUTE
    live = parse(stops, [("c", start + 35 * MINUTE)], feed_ts)
    assert live.by_seq[1].dep == feed_ts


def test_far_forecast_does_not_delay_a_trip_that_has_not_started():
    stops = schedule(10 * HOUR)
    start = DAY_START + 10 * HOUR
    live = parse(stops, [("d", start + 35 * MINUTE)], start - HOUR)
    tl = build_timeline(stops, DAY_START, live)
    assert [s.dep - start for s in tl] == [0, 10 * MINUTE, 20 * MINUTE, 35 * MINUTE]


def test_cancelled_trip_without_stops_gets_the_nearest_service_day():
    live = parse(schedule(10 * HOUR), [], DAY_START + 9 * HOUR, cancelled=True)
    assert (live.cancelled, live.service_date) == (True, "20270101")


def test_train_is_never_held_when_the_feed_does_not_confirm_passages():
    stops = schedule(10 * HOUR)
    start = DAY_START + 10 * HOUR
    live = parse(stops, [(s, start + i * 10 * MINUTE) for i, s in enumerate("abcd")], start)
    tl = build_timeline(stops, DAY_START, live)
    est = estimate(tl, start + 15 * MINUTE, True, confirms_passages=False)
    assert (est.status, est.from_idx, est.based_on) == ("moving", 1, "forecast")
    assert estimate(tl, start + 31 * MINUTE, True, confirms_passages=False) is None


def test_live_view_matches_trips_from_every_feed():
    plk = LiveTrip("1", "20270101", "PR", ["5"], False, False, [])
    wkd = LiveTrip("WKD_1", "20270101", "WKD", [], False, False, [])
    view = LiveView((LiveSnapshot(1.0, {}, {("PR", "5", "20270101"): plk}),
                     LiveSnapshot(1.0, {("WKD_1", "20270101"): wkd}, {})))
    assert view.match("renamed", "20270101", "PR", "5") is plk
    assert view.match("WKD_1", "20270101", "WKD", "1000") is wkd
    assert view.match("WKD_2", "20270101", "WKD", "1001") is None
