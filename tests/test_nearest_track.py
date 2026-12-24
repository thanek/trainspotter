import sqlite3

import pytest

from app.geo import BBox, nearest_point_on_segment
from app.static_db import SCHEMA, StaticData


@pytest.fixture
def con():
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    yield con
    con.close()


def add_segment(con, segment_id, a, b):
    con.execute("INSERT INTO track_rtree VALUES(?,?,?,?,?,?,?,?,?)",
                (segment_id, min(a[1], b[1]), max(a[1], b[1]), min(a[0], b[0]), max(a[0], b[0]), *a, *b))


def test_nearest_point_falls_between_segment_ends():
    assert nearest_point_on_segment(52.1, 16.5, (52.0, 16.0), (52.0, 17.0)) == pytest.approx((52.0, 16.5))


def test_nearest_point_is_clamped_to_segment_end():
    assert nearest_point_on_segment(52.0, 18.0, (52.0, 16.0), (52.0, 17.0)) == pytest.approx((52.0, 17.0))


def test_nearest_track_picks_the_closer_segment(con):
    add_segment(con, 1, (52.0, 16.0), (52.0, 17.0))
    add_segment(con, 2, (52.3, 16.0), (52.3, 17.0))
    track = StaticData.nearest_track(con, 52.1, 16.5)
    assert track.lat == pytest.approx(52.0)
    assert track.distance_km == pytest.approx(11.12, abs=0.05)


def test_nearest_track_is_none_when_nothing_is_within_range(con):
    add_segment(con, 1, (52.0, 16.0), (52.0, 17.0))
    assert StaticData.nearest_track(con, 45.0, 16.5) is None


def test_track_extent_covers_all_segments(con):
    add_segment(con, 1, (52.0, 16.0), (52.5, 17.0))
    add_segment(con, 2, (48.25, 11.5), (50.0, 16.0))
    assert StaticData.track_extent(con) == BBox(11.5, 48.25, 17.0, 52.5)


def test_track_extent_is_none_without_tracks(con):
    assert StaticData.track_extent(con) is None
