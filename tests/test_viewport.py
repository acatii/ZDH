"""VR 视野窗口、滚动范围与黄点丢失回退定位的单元测试。"""

from __future__ import annotations

import numpy as np
import pytest

from perception.minimap import MinimapScrollTracker
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.viewport import (
    estimate_player_from_vr_scroll,
    scroll_search_bounds,
    visible_world_rect,
)


def _profile_101000000() -> CalibrationProfile:
    return CalibrationProfile(
        map_id="101000000",
        content_width=179,
        content_height=322,
        origin_x=-1283.0,
        origin_y=-4654.0,
        scale_x=2871.0 / 179.0,
        scale_y=5146.0 / 322.0,
        bounds=(-1283.0, -4654.0, 1588.0, 492.0),
    )


def test_rect_pixel_to_world_uses_raw_map_coords_without_marker_offset():
    profile = CalibrationProfile(
        map_id="m",
        content_width=100,
        content_height=100,
        origin_x=10.0,
        origin_y=20.0,
        scale_x=2.0,
        scale_y=3.0,
        marker_offset_x=7.0,
        marker_offset_y=46.0,
    )
    calibrator = MinimapCalibrator(profile)
    assert calibrator.rect_pixel_to_world(10, 20, 30, 40) == pytest.approx(
        (30.0, 80.0, 90.0, 200.0)
    )
    with pytest.raises(ValueError):
        calibrator.rect_pixel_to_world(90, 80, 20, 20)


def test_visible_world_rect_from_scroll_and_view_size():
    profile = _profile_101000000()
    rect = visible_world_rect(profile, (0, 100), (179, 112))
    assert rect == pytest.approx(
        (
            -1283.0,
            -4654.0 + 100 * profile.scale_y,
            1588.0,
            -4654.0 + 212 * profile.scale_y,
        )
    )
    with pytest.raises(ValueError):
        visible_world_rect(profile, (10, 300), (179, 112))


def test_scroll_search_bounds_are_constrained_by_vr():
    profile = _profile_101000000()
    vr = (-1214.0, -4568.0, 1519.0, 406.0)
    bounds = scroll_search_bounds(profile, vr, (179, 112), margin_px=8.0)
    assert bounds is not None
    x_min, y_min, x_max, y_max = bounds
    # 地图宽度小于等于小地图视口宽度：水平固定居中，不能横向乱滚
    assert (x_min, x_max) == (0, 0)
    # 垂直滚动范围受 VR 上下界约束，并保留整像素留白容差
    assert y_min == 0
    assert 200 <= y_max <= 210

    with pytest.raises(ValueError):
        scroll_search_bounds(profile, (0.0, 0.0, -1.0, 10.0), (179, 112))


def test_estimate_player_from_vr_scroll_interior_is_determined():
    visible = (60.0, 80.0, 160.0, 180.0)
    vr = (10.0, 10.0, 190.0, 190.0)
    fallback = estimate_player_from_vr_scroll(visible, vr, (0.0, 0.0))
    assert fallback.determined_x and fallback.determined_y
    assert not fallback.camera_clamped_x and not fallback.camera_clamped_y
    assert (fallback.x, fallback.y) == pytest.approx((110.0, 130.0))
    assert fallback.uncertainty_x > 0 and fallback.uncertainty_y > 0


def test_estimate_player_from_vr_scroll_clamped_axis_is_not_determined():
    # 镜头顶在 VR 左边界：角色可能位于可见窗口左半区任意位置
    visible = (10.0, 80.0, 110.0, 180.0)
    vr = (10.0, 10.0, 190.0, 190.0)
    fallback = estimate_player_from_vr_scroll(visible, vr, (30.0, 130.0))
    assert fallback.camera_clamped_x is True
    assert fallback.determined_x is False
    assert fallback.x == pytest.approx(30.0)
    assert fallback.uncertainty_x == pytest.approx(50.0)
    assert fallback.determined_y is True


def test_estimate_player_fixed_camera_axis_does_not_claim_localization():
    # 可见宽度覆盖整个 VR：镜头水平固定居中，仅靠镜头无法反推角色 x
    visible = (0.0, 80.0, 200.0, 180.0)
    vr = (10.0, 10.0, 190.0, 190.0)
    fallback = estimate_player_from_vr_scroll(visible, vr, (30.0, 130.0))
    assert fallback.determined_x is False
    assert fallback.x == pytest.approx(30.0)
    assert fallback.uncertainty_x == pytest.approx(200.0)
    assert fallback.determined_y is True


def test_scroll_tracker_honors_vr_search_bounds():
    rng = np.random.default_rng(21)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    tracker = MinimapScrollTracker(full)
    viewport = full[60:100, 80:130]
    assert tracker.locate(viewport) == (80, 60)
    assert tracker.locate(viewport, search_bounds=(0, 0, 40, 40)) is None
    assert tracker.locate(viewport, search_bounds=(60, 40, 100, 80)) == (80, 60)
