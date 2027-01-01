import zipfile

import pytest

from app import service
from app.estimator import build_detour_timeline, build_timeline
from app.feeds import POLISH_TRAINS
from app.realtime import LiveStop, LiveTrip
from app.service import _board_entry, _Run, _stop_view
from app.static_db import NotReady, StaticData, StaticStop, build_database

FILES = {
    "agency.txt": "agency_id,agency_name\nPR,PolRegio\n",
    "routes.txt": "agency_id,route_id,route_short_name,route_type\nPR,R,R,2\n",
    "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\na,Alpha,52.0,16.0\nb,Bravo,52.0,16.1\n"
                 "c,Charlie,52.0,16.2\nd,Delta,52.0,16.3\n",
    "trips.txt": "route_id,service_id,trip_id\nR,S,1\n",
    "stop_times.txt": "trip_id,stop_sequence,stop_id,arrival_time,departure_time,platform,track\n"
                      "1,0,a,10:00:00,10:00:00,1a,502\n1,1,b,10:10:00,10:10:00,2,\n"
                      "1,2,c,10:20:00,10:20:00,,\n1,3,d,10:30:00,10:30:00,BUS,\n",
}
TRIP = {"trip_id": "1", "number": "5", "name": None, "category": "R", "route_short_name": "R",
        "agency_name": "PolRegio", "agency_id": "PR", "headsign": None}
STOPS = [StaticStop(0, "a", "Alpha", 52.0, 16.0, 0, 0, 0.0, "1", "2"),
         StaticStop(1, "b", "Bravo", 52.0, 16.1, 600, 600, 10.0)]


def test_platform_and_track_are_imported(tmp_path):
    archive = tmp_path / "feed.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name, content in FILES.items():
            zf.writestr(name, content)
    static = StaticData(tmp_path / "gtfs.sqlite")
    build_database({POLISH_TRAINS: archive}, static.db_path)
    stops = static.stop_times_by_trip_id(["1"])["1"]
    assert [(s.platform, s.track) for s in stops] == [("1a", "502"), ("2", None), (None, None), (None, None)]


def test_stop_view_and_board_expose_platform():
    tl = build_timeline(STOPS, 0.0, None)
    views = [_stop_view(s, "upcoming", False, None) for s in tl]
    assert [(v["platform"], v["track"]) for v in views] == [("1", "2"), (None, None)]
    entry = _board_entry(_Run(TRIP, "20270101", 0.0, None), STOPS, tl, 0, 0.0, "upcoming")
    assert (entry["platform"], entry["track"]) == ("1", "2")


def test_cancelled_call_has_no_platform():
    entry = _board_entry(_Run(TRIP, "20270101", 0.0, None), STOPS, [], None, 0.0, "cancelled")
    assert (entry["platform"], entry["track"]) == (None, None)


def test_detour_has_no_platforms():
    live = LiveTrip("1", "20270101", "PR", [], False, True, [LiveStop(0, None, 60.0, False, False, "a")])
    stop = {"stop_id": "a", "name": "Alpha", "lat": 52.0, "lon": 16.0}
    (point,) = build_detour_timeline(live, {"a": stop})
    assert (point.platform, point.track) == (None, None)


def test_database_with_an_outdated_schema_is_not_served(monkeypatch):
    class Outdated:
        ready = True

        def ensure_fresh(self):
            pass

        def schema_is_current(self):
            return False

    monkeypatch.setattr(service, "static", Outdated())
    with pytest.raises(NotReady):
        service._require_static()
