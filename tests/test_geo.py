import pytest

from app.geo import BBox, Polyline, bearing_deg


def test_bbox_parse_rejects_inverted_coordinates():
    with pytest.raises(ValueError):
        BBox.parse("17,52,16,53")


def test_bearing_east_is_90():
    assert bearing_deg(0, 0, 0, 1) == pytest.approx(90)


def test_polyline_clamps_beyond_end():
    line = Polyline([0.0, 0.0], [0.0, 1.0], [0.0, 10.0])
    assert line.point_at_km(50)[:2] == (0.0, 1.0)


def test_polyline_distance_is_measured_to_segments_not_vertices():
    line = Polyline([52.0, 52.0], [16.0, 17.0], [0.0, 68.0])
    assert line.distance_km(52.1, 16.5) == pytest.approx(11.12, abs=0.05)
