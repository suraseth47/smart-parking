"""ทดสอบตรรกะตรวจจับความเร็ว (worker/speed.py)"""
import pytest

from worker.speed import (
    Track,
    add_ground_samples,
    ground_homography,
    summarize,
    to_ground,
    track_direction,
    track_speed_kmh,
    update_tracks,
    validate_config,
)

SQUARE = [[0.2, 0.2], [0.8, 0.2], [0.8, 0.8], [0.2, 0.8]]


def test_homography_maps_corners_to_metres():
    h = ground_homography(SQUARE, 1000, 1000, width_m=7.0, length_m=20.0)
    assert to_ground(h, 200, 200) == pytest.approx((0, 0), abs=1e-6)
    assert to_ground(h, 800, 800) == pytest.approx((7, 20), abs=1e-6)
    assert to_ground(h, 500, 500) == pytest.approx((3.5, 10), abs=1e-6)


def test_speed_36_kmh_for_10m_per_second():
    samples = [(t / 4, 3.0, 2.5 * t) for t in range(5)]  # 10 เมตรใน 1 วินาที
    assert track_speed_kmh(samples) == pytest.approx(36.0, abs=0.1)


def test_speed_robust_to_jitter():
    jitter = [0.3, -0.2, 0.25, -0.3, 0.1, 0.0]
    samples = [(t * 0.125, 3.0, 2.5 * t + jitter[t]) for t in range(6)]  # 20 m/s
    assert track_speed_kmh(samples) == pytest.approx(72.0, abs=8)


def test_parked_or_short_track_has_no_speed():
    assert track_speed_kmh([(0, 1, 1), (0.5, 1.05, 1.0), (1.0, 1.0, 1.1)]) is None  # ไม่ขยับ
    assert track_speed_kmh([(0, 0, 0), (0.1, 0, 5)]) is None  # น้อยกว่า 3 ภาพ


def test_unrealistic_speed_rejected():
    assert track_speed_kmh([(0, 0, 0), (0.05, 0, 10), (0.1, 0, 20)]) is None  # 720 km/h


def test_direction():
    assert track_direction([(0, 0, 1), (1, 0, 9)]) == "in"
    assert track_direction([(0, 0, 9), (1, 0, 1)]) == "out"


def test_tracker_keeps_same_vehicle_and_splits_new():
    tracks, done, nid = update_tracks([], [("car", (100, 100, 200, 180))], 0.0, 1)
    tracks, done, nid = update_tracks(tracks, [("car", (110, 120, 210, 200)), ("motorcycle", (600, 100, 640, 180))], 0.125, nid)
    assert [t.id for t in tracks] == [1, 2]
    assert tracks[0].box == (110, 120, 210, 200)
    # หายไปเกิน 1 วินาที → จบ track
    tracks, done, nid = update_tracks(tracks, [], 2.0, nid)
    assert tracks == [] and {t.id for t in done} == {1, 2}


def test_track_kind_majority():
    tr = Track(id=1, box=(0, 0, 1, 1), last_t=0, kinds={"car": 3, "truck": 1})
    assert tr.kind == "car"


def test_end_to_end_speed_through_quad():
    """รถวิ่งตรงลงล่างผ่านกรอบ 20 เมตร ใน 2 วินาที → 36 km/h"""
    w = hgt = 1000
    h = ground_homography(SQUARE, w, hgt, 7.0, 20.0)
    quad = [(x * w, y * hgt) for x, y in SQUARE]
    tracks, nid = [], 1
    for i in range(17):
        t = i * 0.125
        y_bottom = 200 + 600 * (t / 2.0)
        tracks, _, nid = update_tracks(tracks, [("car", (450, y_bottom - 60, 550, y_bottom))], t, nid)
        add_ground_samples(tracks, t, h, quad)
    assert len(tracks) == 1
    assert track_speed_kmh(tracks[0].samples) == pytest.approx(36.0, abs=0.5)


def test_validate_config_ok_and_errors():
    cfg = validate_config({"points": SQUARE, "width_m": 7, "length_m": 20, "limit_kmh": 50})
    assert cfg["limit_kmh"] == 50 and cfg["fps"] == 8
    with pytest.raises(ValueError, match="4 จุด"):
        validate_config({"points": SQUARE[:3]})
    with pytest.raises(ValueError, match="ไขว้"):
        validate_config({"points": [[0.2, 0.2], [0.8, 0.8], [0.8, 0.2], [0.2, 0.8]]})
    with pytest.raises(ValueError, match="ความกว้าง"):
        validate_config({"points": SQUARE, "width_m": 0})


def test_summarize():
    ev = [{"kind": "car", "speed_kmh": s} for s in (40, 50, 60, 70)] + [{"kind": "motorcycle", "speed_kmh": 80}]
    s = summarize(ev, limit_kmh=60)
    assert s["count"] == 5 and s["avg_kmh"] == 60.0 and s["max_kmh"] == 80
    assert s["over_limit"] == 2 and s["by_kind"]["motorcycle"] == 1
    assert summarize([], 60)["avg_kmh"] is None
