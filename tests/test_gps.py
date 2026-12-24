import asyncio
import io
import zipfile

import pytest
from google.transit import gtfs_realtime_pb2

from app.caching import AsyncCache
from app.geo import Polyline
from app.gps.base import GpsFix, TripHint
from app.gps.gtfs_rt import hints_from_block_id, hints_from_route_ends, parse_positions
from app.gps.matching import Candidate, match_fixes


def timetable(name, content):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(name, content)
    return buffer.getvalue()


def feed(trip_id="T1", route_id="", timestamp=1000, **position):
    message = gtfs_realtime_pb2.FeedMessage()
    message.header.gtfs_realtime_version = "2.0"
    vehicle = message.entity.add(id="v1").vehicle
    vehicle.trip.trip_id, vehicle.trip.route_id = trip_id, route_id
    vehicle.position.latitude, vehicle.position.longitude = 51.0, 17.0
    for field, value in position.items():
        setattr(vehicle.position, field, value)
    vehicle.timestamp = timestamp
    return message


BLOCK_TIMETABLE = timetable("trips.txt", "trip_id,block_id\nT1,60728/9\n")
ROUTE_TIMETABLE = timetable("routes.txt", "route_id,route_long_name\n20_55,Łódź Widzew - Kutno\n")


def fix(lat=52.0, lon=16.5, agency="KD", **hint):
    return GpsFix("gps", agency, lat, lon, 1000.0, TripHint(**hint))


def candidate(train_id="A", lon=16.5, number="123", agency="KD", route=None):
    return Candidate(train_id, agency, frozenset({number}), "Alpha", "Bravo", 52.0, lon, route)


def test_block_id_gives_both_train_numbers():
    parsed = parse_positions(feed().SerializeToString(), "gps-kd", "KD", hints_from_block_id(BLOCK_TIMETABLE))
    assert parsed[0].hint.numbers == {"60728", "60729"}


def test_vehicle_without_known_trip_is_skipped():
    raw = feed(trip_id="").SerializeToString()
    assert parse_positions(raw, "gps-kd", "KD", hints_from_block_id(BLOCK_TIMETABLE)) == []


def test_route_ends_are_known_also_for_the_reverse_or_partly_unknown_route():
    lookup = hints_from_route_ends(ROUTE_TIMETABLE)
    trip = gtfs_realtime_pb2.TripDescriptor
    assert lookup(trip(route_id="55_20")) == TripHint(origin="Kutno", destination="Łódź Widzew")
    assert lookup(trip(route_id="20_999")) == TripHint(origin="Łódź Widzew")


def test_zero_bearing_and_speed_mean_unknown():
    raw = feed(bearing=0.0, speed=0.0).SerializeToString()
    parsed = parse_positions(raw, "gps-kd", "KD", hints_from_block_id(BLOCK_TIMETABLE))[0]
    assert (parsed.bearing, parsed.speed_kmh, parsed.status) == (None, None, "unknown")


def test_stopped_vehicle_is_at_stop():
    message = feed()
    message.entity[0].vehicle.current_status = gtfs_realtime_pb2.VehiclePosition.STOPPED_AT
    parsed = parse_positions(message.SerializeToString(), "gps-kd", "KD", hints_from_block_id(BLOCK_TIMETABLE))
    assert parsed[0].status == "at_stop"


def test_number_match_beats_a_closer_train():
    gps = fix(numbers=frozenset({"123"}))
    assert match_fixes([candidate("near", number="999"), candidate("right", lon=17.5)], [gps]) == {"right": gps}


def test_same_number_of_another_carrier_does_not_match():
    assert match_fixes([candidate(agency="KML")], [fix(numbers=frozenset({"123"}))]) == {}


def test_route_ends_match_pairs_each_vehicle_with_the_nearest_train():
    west, east = fix(lon=16.52, origin="Alpha"), fix(lon=16.78, origin="Alpha")
    matched = match_fixes([candidate("west", lon=16.5), candidate("east", lon=16.8)], [east, west])
    assert matched == {"west": west, "east": east}


def test_route_ends_match_needs_a_nearby_estimate():
    assert match_fixes([candidate(lon=17.5)], [fix(origin="Alpha")]) == {}


def test_vehicle_far_from_the_route_is_rejected():
    route = Polyline([52.0, 52.0], [16.0, 17.0], [0.0, 68.0])
    gps = fix(lat=52.1, numbers=frozenset({"123"}))
    assert match_fixes([candidate(route=route)], [gps]) == {}


def test_cache_shares_one_load_between_concurrent_callers():
    loads = []

    async def load():
        loads.append(1)
        await asyncio.sleep(0)
        return "value"

    async def scenario():
        cache = AsyncCache(load, ttl_s=60, retry_s=60)
        return await asyncio.gather(cache.get(), cache.get())

    assert asyncio.run(scenario()) == ["value", "value"]
    assert len(loads) == 1


@pytest.mark.parametrize("serve_stale", [True, False])
def test_cache_after_failed_reload(serve_stale):
    results = iter(["value"])

    async def load():
        return next(results, None) or 1 / 0

    async def scenario():
        cache = AsyncCache(load, ttl_s=0, retry_s=60, serve_stale=serve_stale)
        await cache.get()
        return await cache.get()

    if serve_stale:
        assert asyncio.run(scenario()) == "value"
    else:
        with pytest.raises(ZeroDivisionError):
            asyncio.run(scenario())
