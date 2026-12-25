"""感知层验证：白框定位/描边剥离/遮挡复用、黄点鉴伪追踪、血蓝条、物理融合。"""

from __future__ import annotations

import math

import cv2
import numpy as np
import pytest

from core.contracts import FramePacket
from perception.bars import read_bar_ratio
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import (
    DOT_HOLD_MAX_FRAMES,
    DOT_HOLD_SOURCE,
    DOT_REBOX_SOURCE,
    SCROLL_MATCH_MODE_COLOR,
    SCROLL_MATCH_MODE_TERRAIN,
    MinimapScrollTracker,
    WhiteFrameDetector,
    YellowDotTracker,
    suppress_highlight_dots,
)

BACKGROUND = 40
CANVAS = 70
WHITE = 255
TITLE = 240
STRIPE_LIGHT = 150
FRAME_BOX = (40, 30, 340, 230)  # x1, y1, x2, y2（开区间）
RED_HSV = ((0, 120, 120), (10, 255, 255))
YELLOW_BGR = (0, 220, 255)
DECOYS = ((90, 20), (20, 95), (95, 95))


def _frame(image: np.ndarray, seq: int = 1, captured_at: float = 0.0) -> FramePacket:
    height, width = image.shape[:2]
    return FramePacket(
        frame_seq=seq, captured_at=captured_at, image=image, width=width, height=height
    )


def _minimap_scene(border: int = 3, title_rows: int = 0) -> np.ndarray:
    """合成一张左上角带白色小地图边框的画面。"""
    x1, y1, x2, y2 = FRAME_BOX
    image = np.full((600, 800, 3), BACKGROUND, np.uint8)
    image[y1:y2, x1:x2] = CANVAS
    image[y1:y2, x1:x1 + border] = WHITE
    image[y1:y2, x2 - border:x2] = WHITE
    image[y1:y1 + border, x1:x2] = WHITE
    image[y2 - border:y2, x1:x2] = WHITE
    if title_rows:
        image[y1 + border:y1 + border + title_rows, x1 + border:x2 - border] = TITLE
    return image


def _dot_scene(center: tuple[int, int], size: int = 120) -> np.ndarray:
    """小地图 ROI：多个静态黄色装饰物 + 一个移动黄点。"""
    image = np.full((size, size, 3), 30, np.uint8)
    for decoy in DECOYS:
        cv2.circle(image, decoy, 3, YELLOW_BGR, -1)
    cv2.circle(image, center, 3, YELLOW_BGR, -1)
    return image


# ---------------- 白框定位 ----------------

def test_white_frame_detected_and_inset_into_content():
    detector = WhiteFrameDetector()

    box = detector.detect(_frame(_minimap_scene()))

    assert box is not None
    assert box.label == "minimap_frame"
    assert box.source == "white_frame"
    assert box.confidence >= 0.9
    x1, y1, x2, y2 = FRAME_BOX
    assert x1 < box.x1 < box.x2 < x2
    assert y1 < box.y1 < box.y2 < y2


def test_light_stroke_is_peeled_before_content():
    detector = WhiteFrameDetector()

    box = detector.detect(_frame(_minimap_scene(border=5)))

    assert box is not None
    assert box.y1 >= FRAME_BOX[1] + 5
    assert box.x1 >= FRAME_BOX[0] + 5


def test_white_frame_with_header_extracts_canvas_band():
    # 模拟 WingsMS 带标题栏的小地图面板：标题栏浅色，地图画布只是面板下部的深色横带
    image = np.full((600, 800, 3), BACKGROUND, np.uint8)
    image[15:178, 10:234] = 180
    image[15, 10:234] = WHITE
    image[177, 10:234] = WHITE
    image[15:178, 10] = WHITE
    image[15:178, 233] = WHITE
    image[86:165, 15:229] = CANVAS

    box = WhiteFrameDetector().detect(_frame(image))

    assert box is not None
    assert (box.x1, box.y1, box.x2, box.y2) == (15, 86, 229, 165)
    assert (box.x2 - box.x1, box.y2 - box.y1) == (214, 79)


def test_transient_occlusion_reuses_previous_box():
    detector = WhiteFrameDetector()
    clean = detector.detect(_frame(_minimap_scene()))
    assert clean is not None

    # 打断深色画布带（4 行亮 / 4 行暗），使本帧框线校验失败但四边仍完好
    striped = _minimap_scene()
    x1, y1, x2, y2 = FRAME_BOX
    region = striped[y1 + 3:y2 - 3, x1 + 3:x2 - 3]
    region[0::8, :] = STRIPE_LIGHT
    region[1::8, :] = STRIPE_LIGHT
    region[2::8, :] = STRIPE_LIGHT
    region[3::8, :] = STRIPE_LIGHT

    reused = detector.detect(_frame(striped))

    assert reused is not None
    assert reused.source == "white_frame_reuse"
    assert (reused.x1, reused.y1, reused.x2, reused.y2) == (clean.x1, clean.y1, clean.x2, clean.y2)


def test_total_occlusion_returns_none():
    detector = WhiteFrameDetector()
    occluded = _minimap_scene()
    assert detector.detect(_frame(occluded)) is not None

    x1, y1, x2, y2 = FRAME_BOX
    occluded[max(0, y1 - 2):y2 + 2, max(0, x1 - 2):x2 + 2] = 60

    assert detector.detect(_frame(occluded)) is None


def test_white_frame_search_roi_limits_area_and_hits_fast_path():
    scene = _minimap_scene()

    # ROI 完全避开白框（画面右下）→ 不得误检
    missing = WhiteFrameDetector(search_roi=(400, 300, 300, 250))
    assert missing.detect(_frame(scene)) is None

    # ROI 覆盖白框 → 正常检出，且输出为原图坐标
    covering = WhiteFrameDetector(search_roi=(30, 20, 330, 230))
    box = covering.detect(_frame(scene))
    assert box is not None
    assert box.source == "white_frame"
    x1, y1, x2, y2 = FRAME_BOX
    assert x1 < box.x1 < box.x2 < x2
    assert y1 < box.y1 < box.y2 < y2

    # 连续帧走已锁框快路径，坐标稳定
    reused = covering.detect(_frame(scene, seq=2))
    assert reused is not None
    assert reused.source == "white_frame_reuse"
    assert (reused.x1, reused.y1, reused.x2, reused.y2) == (box.x1, box.y1, box.x2, box.y2)


def test_black_frame_returns_none():
    detector = WhiteFrameDetector()
    black = np.zeros((600, 800, 3), np.uint8)
    frame = FramePacket(
        frame_seq=1, captured_at=0.0, image=black, width=800, height=600, is_black=True
    )

    assert detector.detect(frame) is None


# ---------------- 黄点追踪 ----------------

def test_yellow_dot_tracker_follows_moving_dot_not_decoys():
    tracker = YellowDotTracker()
    pairs: list[tuple[tuple[int, int], tuple[float, float]]] = []

    for step in range(9):
        truth = (20 + step * 5, 30)
        box = tracker.update(_frame(_dot_scene(truth)))
        if box is not None:
            pairs.append((truth, ((box.x1 + box.x2) / 2.0, (box.y1 + box.y2) / 2.0)))

    assert len(pairs) >= 6, f"锁定后应持续跟踪，实际只有 {len(pairs)} 帧"
    for truth, center in pairs:
        assert math.hypot(center[0] - truth[0], center[1] - truth[1]) <= 3.0
        for decoy in DECOYS:
            assert math.hypot(center[0] - decoy[0], center[1] - decoy[1]) > 10.0


def test_yellow_dot_tracker_ignores_elongated_yellow_decoy():
    image = np.full((60, 120, 3), 30, np.uint8)
    cv2.circle(image, (20, 30), 3, YELLOW_BGR, -1)
    cv2.rectangle(image, (90, 20), (94, 22), YELLOW_BGR, -1)  # 5x3 细长黄色装饰

    box = YellowDotTracker().update(_frame(image))

    assert box is not None
    assert (box.x1 + box.x2) / 2.0 == pytest.approx(20, abs=3.0)
    assert (box.y1 + box.y2) / 2.0 == pytest.approx(30, abs=3.0)


def test_yellow_dot_tracker_relocks_globally_after_teleport():
    tracker = YellowDotTracker()
    home = np.full((60, 140, 3), 30, np.uint8)
    cv2.circle(home, (20, 30), 3, YELLOW_BGR, -1)
    far = np.full((60, 140, 3), 30, np.uint8)
    cv2.circle(far, (110, 30), 3, YELLOW_BGR, -1)

    first = tracker.update(_frame(home))
    assert first is not None
    # 传送后旧位置附近没有黄点：连续丢失后应能在全局候选里重新锁定新位置
    result = None
    for _ in range(3):
        result = tracker.update(_frame(far))
    assert result is not None
    assert (result.x1 + result.x2) / 2.0 == pytest.approx(110, abs=3.0)


def test_yellow_dot_tracker_reset_requires_reconfirmation():
    tracker = YellowDotTracker()
    tracker.update(_frame(_dot_scene((20, 30))))

    tracker.reset()

    assert tracker.update(_frame(_dot_scene((25, 30)))) is None


def test_yellow_dot_tracker_returns_none_on_black_frame():
    tracker = YellowDotTracker()
    black = np.zeros((120, 120, 3), np.uint8)
    frame = FramePacket(
        frame_seq=1, captured_at=0.0, image=black, width=120, height=120, is_black=True
    )

    assert tracker.update(frame) is None


def _lock_tracker(
    tracker: YellowDotTracker,
    centers: tuple[tuple[int, int], ...],
    captured_at: float = 0.0,
) -> DetectionBox:
    """把追踪器推到"已锁定"状态：多候选需要连续两帧同候选位移才确认。"""
    box = None
    for index, center in enumerate(centers):
        box = tracker.update(_frame(_dot_scene(center), seq=index + 1, captured_at=captured_at))
    assert box is not None, "连续帧未完成锁定，测试前置条件不成立"
    return box


def test_yellow_dot_tracker_holds_last_position_then_expires():
    tracker = YellowDotTracker()
    _lock_tracker(tracker, ((20, 30), (25, 30)))
    blank = np.full((120, 120, 3), 30, np.uint8)

    held = tracker.update(_frame(blank, seq=3))

    assert held is not None, "宽限期内必须给出陈旧观测，否则会立刻误判盲区急停"
    assert held.source == DOT_HOLD_SOURCE
    assert (held.x1 + held.x2) / 2.0 == pytest.approx(25, abs=2.0)
    assert (held.y1 + held.y2) / 2.0 == pytest.approx(30, abs=2.0)

    # 宽限到帧数上限后必须显式失效，绝不无限期拿旧位置假装角色还在原处
    expired = [tracker.update(_frame(blank, seq=4 + index)) for index in range(DOT_HOLD_MAX_FRAMES)]
    assert expired[0] is not None
    assert expired[-1] is None


def test_yellow_dot_tracker_hold_expires_by_timestamp():
    tracker = YellowDotTracker()
    _lock_tracker(tracker, ((20, 30), (25, 30)), captured_at=100.0)
    blank = np.full((120, 120, 3), 30, np.uint8)

    held = tracker.update(_frame(blank, seq=3, captured_at=100.2))
    assert held is not None and held.source == DOT_HOLD_SOURCE
    assert 0.0 < held.confidence < 1.0, "陈旧框的新鲜度必须随丢失时长衰减"

    expired = tracker.update(_frame(blank, seq=4, captured_at=100.6))
    assert expired is None, "超过 DOT_HOLD_SEC 必须显式失效"


def test_yellow_dot_tracker_reset_drops_hold_state():
    tracker = YellowDotTracker()
    _lock_tracker(tracker, ((20, 30), (25, 30)))
    tracker.reset()

    assert tracker.update(_frame(np.full((120, 120, 3), 30, np.uint8), seq=9)) is None


def test_yellow_dot_tracker_reuses_last_roi_when_frame_box_misdetected():
    tracker = YellowDotTracker()
    good_roi = (0, 0, 120, 120)
    first = tracker.update(_frame(_dot_scene((20, 30)), seq=1), roi=good_roi)
    assert first is None, "多候选首帧应挂起鉴伪"
    locked = tracker.update(_frame(_dot_scene((25, 30)), seq=2), roi=good_roi)
    assert locked is not None and locked.source == "minimap_dot_lock"

    # 外框误判：新内容区偏移到完全不含黄色像素的区域，但黄点其实仍在旧内容区里
    rescued = tracker.update(_frame(_dot_scene((25, 30)), seq=3), roi=(40, 0, 40, 40))

    assert rescued is not None, "外框误判时必须用上一次成功内容区重试，不能让角色假丢"
    assert rescued.source == DOT_REBOX_SOURCE
    assert (rescued.x1 + rescued.x2) / 2.0 == pytest.approx(25, abs=2.0)
    assert (rescued.y1 + rescued.y2) / 2.0 == pytest.approx(30, abs=2.0)


def test_yellow_dot_tracker_rejects_decoration_moving_with_background():
    """地图上的黄色装饰随背景一起滚，真角色点在屏幕上不随背景平移 → 必须剔除装饰。"""
    rng = np.random.default_rng(3)
    canvas = rng.integers(0, 120, (160, 220, 3), dtype=np.uint8)
    cv2.circle(canvas, (80, 80), 3, YELLOW_BGR, -1)  # 画布固定的装饰物
    dot_screen = (100, 40)  # 角色黄点固定在屏幕位置（等价于角色跟着背景跑）
    background = (-4, 0)  # 视口每帧右移 4px → 背景在屏幕上左移 4px

    tracker = YellowDotTracker()
    boxes = []
    for step in range(6):
        view = canvas[40:100, 40 + step * 4 : 160 + step * 4].copy()
        cv2.circle(view, dot_screen, 3, YELLOW_BGR, -1)
        boxes.append(tracker.update(_frame(view, seq=step + 1), bg_delta=background))

    for box in boxes[2:]:
        assert box is not None, "剔除装饰物后必须稳定锁定真角色点"
        assert (box.x1 + box.x2) / 2.0 == pytest.approx(dot_screen[0], abs=2.0)
        assert (box.y1 + box.y2) / 2.0 == pytest.approx(dot_screen[1], abs=2.0)


def test_yellow_dot_tracker_solves_real_displacement_and_visual_stillness():
    plain = np.full((60, 120, 3), 30, np.uint8)
    cv2.circle(plain, (20, 30), 3, YELLOW_BGR, -1)
    tracker = YellowDotTracker()

    tracker.update(_frame(plain, seq=1), bg_delta=(-4, 0))
    assert tracker.last_real_delta is None, "首帧没有上一帧可比，不得给位移结论"
    assert tracker.last_visual_still is None

    # 黄点在屏幕上不动、背景左移 4px → 角色真实位移 +4px（向右走）
    tracker.update(_frame(plain, seq=2), bg_delta=(-4, 0))
    assert tracker.last_real_delta == pytest.approx((4.0, 0.0), abs=1.0)
    assert tracker.last_visual_still is False

    # 黄点不动且背景不滚 → 视觉静止（撞墙的必要视觉前提，只给信号不做判定）
    tracker.update(_frame(plain, seq=3), bg_delta=(0, 0))
    assert tracker.last_real_delta == pytest.approx((0.0, 0.0), abs=1.0)
    assert tracker.last_visual_still is True

    # 背景位移未知 → 一律不下结论，绝不猜
    tracker.update(_frame(plain, seq=4), bg_delta=None)
    assert tracker.last_real_delta is None
    assert tracker.last_visual_still is None


# ---------------- 血蓝条 ----------------

def test_bar_ratio_measures_filled_columns():
    image = np.full((80, 200, 3), 20, np.uint8)
    image[10:30, 20:60] = (0, 0, 255)

    ratio = read_bar_ratio(_frame(image), (0, 10, 200, 20), RED_HSV)

    assert ratio == pytest.approx(0.2, abs=0.02)


def test_bar_ratio_returns_zero_when_color_absent():
    image = np.full((80, 200, 3), 60, np.uint8)

    assert read_bar_ratio(_frame(image), (0, 10, 200, 20), RED_HSV) == 0.0


def test_bar_ratio_returns_none_for_invalid_or_dark_roi():
    image = np.full((80, 200, 3), 20, np.uint8)
    frame = _frame(image)
    assert read_bar_ratio(frame, (500, 500, 10, 10), RED_HSV) is None

    black = np.zeros((80, 200, 3), np.uint8)
    assert read_bar_ratio(_frame(black), (0, 10, 200, 20), RED_HSV) is None


# ---------------- 物理融合 ----------------

def test_blind_interval_keeps_integrating_position():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(0.0, 0.0)

    positions = []
    for _ in range(25):  # 25 * 0.02 = 0.5s 完全遮挡
        locator.update(0.02, {"right"}, None, None)
        positions.append(locator.world_x)

    assert locator.is_blind is True
    assert locator.blind_duration == pytest.approx(0.5, abs=1e-9)
    assert all(later > earlier for earlier, later in zip(positions, positions[1:]))
    assert positions[-1] > 10.0


def test_exact_observation_converges_and_clears_blind():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0, exact_gain=0.85)
    locator.reanchor(0.0, 0.0)
    for _ in range(10):
        locator.update(0.02, {"right"}, None, None)
    assert locator.is_blind is True

    errors = []
    for _ in range(5):
        locator.update(0.02, set(), (50.0, 0.0), None)
        errors.append(abs(locator.world_x - 50.0))

    assert locator.is_blind is False
    assert locator.blind_duration == 0.0
    assert errors == sorted(errors, reverse=True)
    assert errors[-1] < 1.0


def test_preview_position_extrapolates_without_mutating_state():
    """延迟补偿：外推位置必须按当前速度前瞻，但不得改写真实位置/速度/空闲计时。"""
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(100.0, 50.0)
    for _ in range(10):
        locator.update(0.02, {"right"}, (100.0, 50.0), None)

    before = (locator.world_x, locator.world_y, locator.vx, locator.vy, locator._idle_sec)
    ahead = locator.preview_position(0.05, {"right"})
    after = (locator.world_x, locator.world_y, locator.vx, locator.vy, locator._idle_sec)

    assert before == after, "外推只读，禁止污染真实状态"
    assert ahead[0] > locator.world_x, "按住右键时前瞻位置必须更靠右"
    assert ahead[1] == pytest.approx(locator.world_y), "未按纵轴键时纵轴不得漂移"


def test_preview_position_zero_dt_is_current_position():
    locator = KinematicsFusionLocator()
    locator.reanchor(12.0, -4.0)

    assert locator.preview_position(0.0, {"right"}) == (12.0, -4.0)


def test_preview_position_rejects_negative_dt():
    locator = KinematicsFusionLocator()

    with pytest.raises(ValueError):
        locator.preview_position(-0.01, set())


def test_idle_window_zeroes_velocity():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(0.0, 0.0)
    for _ in range(10):
        locator.update(0.02, {"right"}, None, None)
    assert locator.vx > 0.0

    for _ in range(8):  # 0.16s > 0.15s 空闲窗口
        locator.update(0.02, set(), None, None)

    assert locator.vx == 0.0
    assert locator.vy == 0.0


def test_holding_up_damps_residual_horizontal_velocity():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(0.0, 0.0)
    for _ in range(10):
        locator.update(0.05, {"right"}, None, None)
    assert locator.vx > 0.0
    start_x = locator.world_x

    for _ in range(6):
        locator.update(0.05, {"up"}, None, None)

    assert locator.vy < 0.0, "按上应产生向上速度"
    assert abs(locator.vx) < 5.0, "只按上时水平速度必须衰减"
    assert locator.world_x - start_x < 10.0


def test_minimap_observation_softly_corrects_within_tolerance():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    locator.update(0.02, set(), None, (3.0, 0.0))  # 容差 12 → 软纠偏
    assert 0.0 < locator.world_x < 3.0
    x_after_soft = locator.world_x

    locator.update(0.02, set(), None, (8.0, 0.0))  # 中等残差 → 继续温和跟随
    assert x_after_soft < locator.world_x < 8.0

    locator.update(0.02, set(), None, (11.0, 0.0))  # 仍在容差内
    assert locator.world_x < 11.0


def test_minimap_constant_large_jump_is_rejected_like_ui_clamp():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    # 恒定重复的大跳变（黄点被视口钳制）没有轨迹位移，不得被确认为真值
    for _ in range(6):
        locator.update(0.02, set(), None, (0.0, 125.0))
        assert abs(locator.world_y) < 20.0
    assert locator.reanchor_count == 0


def test_minimap_large_jump_with_platform_evidence_reanchors():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    # 上层判定观测落在合法平台上 = 独立证据，允许直接重锚（换图/传送/落地）
    for _ in range(3):
        locator.update(0.02, set(), None, (0.0, 125.0), minimap_force_reanchor=True)

    assert locator.world_y == pytest.approx(125.0)
    assert locator.reanchor_count == 1


def test_minimap_monotonic_jump_reanchors_without_external_evidence():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    # 真实快速移动：连续单调位移可自证，允许重锚
    for y in (125.0, 132.0, 139.0):
        locator.update(0.02, set(), None, (0.0, y))

    assert locator.world_y == pytest.approx(139.0)
    assert locator.reanchor_count == 1


def test_minimap_y_clamped_keeps_predicted_vertical_position():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 500.0)

    # 纵轴被钳制：y 观测偏 -125，但横轴仍应正常纠偏，纵轴保持预测
    for _ in range(5):
        locator.update(0.02, set(), None, (10.0, 375.0), minimap_y_valid=False)

    assert locator.world_y == pytest.approx(500.0, abs=1.0)
    assert locator.world_x > 0.0
    assert locator.reanchor_count == 0


def test_bump_epoch_discards_cross_basis_consistency():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    for _ in range(2):
        locator.update(0.02, set(), None, (0.0, 125.0))
    locator.bump_epoch()
    # 换代后只累计到 2 帧，不足以重锚
    locator.update(0.02, set(), None, (0.0, 125.0))
    assert locator.reanchor_count == 0
    assert locator.observation_epoch == 1


def test_minimap_inconsistent_large_jumps_never_reanchor():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    for offset in (120.0, 260.0, 90.0, 400.0):
        locator.update(0.02, set(), None, (0.0, offset))
        assert abs(locator.world_y) < 20.0
    assert locator.reanchor_count == 0


def test_dt_is_clamped_and_negative_dt_rejected():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(0.0, 0.0)

    locator.update(10.0, {"right"}, None, None)
    assert 0.0 < locator.world_x <= 0.25 * 100.0

    with pytest.raises(ValueError):
        locator.update(-0.01, set(), None, None)


def test_reanchor_resets_velocity_and_blind_state():
    locator = KinematicsFusionLocator(walk_speed=100.0, accel=800.0)
    locator.reanchor(0.0, 0.0)
    for _ in range(10):
        locator.update(0.02, {"right"}, None, None)

    locator.reanchor(123.0, 456.0)

    assert locator.position == (123.0, 456.0)
    assert (locator.vx, locator.vy) == (0.0, 0.0)
    assert locator.is_blind is False
    assert locator.blind_duration == 0.0


# ---------------- 滚动小地图配准 ----------------

def test_yellow_dot_ignores_tiny_decoration_and_locks_square_dot_immediately():
    image = np.full((60, 120, 3), 30, np.uint8)
    cv2.rectangle(image, (90, 20), (91, 22), YELLOW_BGR, -1)  # 2x3 极小装饰高光
    cv2.circle(image, (30, 30), 3, YELLOW_BGR, -1)  # 约 6x6 玩家黄点

    box = YellowDotTracker().update(_frame(image))

    assert box is not None
    assert (box.x1 + box.x2) / 2.0 == pytest.approx(30, abs=2.0)
    assert (box.y1 + box.y2) / 2.0 == pytest.approx(30, abs=2.0)


def test_load_scroll_tracker_composites_rgba_minimap_onto_dark_background(tmp_path):
    from run_bot import _load_scroll_tracker

    rng = np.random.default_rng(11)
    full_bgr = rng.integers(0, 255, (120, 180, 3), dtype=np.uint8)
    alpha = np.full((120, 180, 1), 255, np.uint8)
    alpha[:, :60] = 0  # 左半透明，模拟带 alpha 的解包小地图
    rgba = np.dstack([full_bgr, alpha[:, :, 0]])
    background = np.array([46.0, 56.0, 36.0], np.float32)
    ratio = alpha.astype(np.float32) / 255.0
    composited = (
        full_bgr.astype(np.float32) * ratio + background * (1.0 - ratio)
    ).astype(np.uint8)
    image_path = tmp_path / "mini.png"
    assert cv2.imwrite(str(image_path), rgba)
    map_path = tmp_path / "map.json"
    map_path.write_text("{}", encoding="utf-8")

    tracker = _load_scroll_tracker({"minimap_image": "mini.png"}, map_path)
    assert tracker is not None
    assert tracker.full_size == (180, 120)
    viewport = composited[40:100, 30:110].copy()  # 透明区占一半以上
    assert tracker.locate(viewport) == (30, 40)


def test_scroll_tracker_locates_viewport_and_ignores_dots():
    rng = np.random.default_rng(7)
    full = rng.integers(0, 255, (200, 220, 3), dtype=np.uint8)
    view = full[90:150, 70:130].copy()
    cv2.circle(view, (30, 30), 4, YELLOW_BGR, -1)
    cv2.circle(view, (10, 40), 4, (0, 0, 255), -1)

    tracker = MinimapScrollTracker(full)
    assert tracker.full_size == (220, 200)
    assert tracker.locate(view) == (70, 90)

    # 局部快路径：轻微滚动后仍能精确命中
    nudged = full[92:152, 72:132].copy()
    assert tracker.locate(nudged) == (72, 92)

    # 完全无关的画面 → 明确返回 None 并清空缓存
    tracker.reset()
    noise = rng.integers(0, 255, (60, 60, 3), dtype=np.uint8)
    assert tracker.locate(noise) is None

    # 视口比大图还大 → None
    assert tracker.locate(np.zeros((240, 240, 3), np.uint8)) is None


def test_scroll_tracker_reports_displacement_only_between_consecutive_matches():
    rng = np.random.default_rng(11)
    full = rng.integers(0, 255, (200, 220, 3), dtype=np.uint8)
    tracker = MinimapScrollTracker(full)

    assert tracker.locate(full[90:150, 70:130].copy()) == (70, 90)
    assert tracker.displacement is None, "首帧只能当基线，不得凭空给位移"

    # 视口右移 4px、下移 2px → 背景在屏幕上左移 4px、上移 2px（符号写死不可反）
    assert tracker.locate(full[92:152, 74:134].copy()) == (74, 92)
    assert tracker.displacement == (-4, -2)
    assert tracker.last_match_score is not None and tracker.last_match_score > 0.9

    # 配准失败帧必须整帧丢弃并断基线：绝不把跨失败帧的位移合并累加
    assert tracker.locate(np.zeros((60, 60, 3), np.uint8)) is None
    assert tracker.displacement is None, "失败帧不得留下任何位移"

    # 失败帧之后的第一个成功帧只能重新当基线，位移必须为 None
    assert tracker.locate(full[95:155, 78:138].copy()) == (78, 95)
    assert tracker.displacement is None


def _terrain_layer(height: int = 322, width: int = 179, seed: int = 5) -> np.ndarray:
    """地形层：高饱和地形线条（绳索/木台）与图标点，两层小地图都会画。"""
    layer = np.zeros((height, width, 3), np.uint8)
    rng = np.random.default_rng(seed)
    for y in range(12, height - 12, 24):
        x0 = int(rng.integers(0, width // 2))
        cv2.line(layer, (x0, y), (min(width - 1, x0 + 90), y), (40, 140, 40), 4)
        cv2.line(layer, (x0, y + 2), (min(width - 1, x0 + 60), y + 8), (30, 70, 120), 3)
        cv2.circle(layer, (int(rng.integers(10, width - 10)), y + 14), 3, (150, 140, 20), -1)
    return layer


def _bg_texture(shape: tuple[int, int], seed: int, base: tuple[int, int, int], amp: float) -> np.ndarray:
    rng = np.random.default_rng(seed)
    noise = cv2.GaussianBlur(rng.normal(0.0, 1.0, shape), (0, 0), 4.0)
    noise = noise / (np.abs(noise).max() + 1e-6)
    out = np.asarray(base, np.float32)[None, None, :] + noise[:, :, None] * amp
    return np.clip(out, 0, 255).astype(np.uint8)


def _paint(layer: np.ndarray, background: np.ndarray) -> np.ndarray:
    """把地形层叠加到背景上：地形像素以地形色为准，其余保留背景。"""
    out = background.copy()
    mask = layer.any(axis=2)
    out[mask] = layer[mask]
    return out


def test_scroll_tracker_falls_back_to_terrain_mask_when_artwork_region_is_fogged():
    """解包美术图的透明区被合成为深色底，游戏同位置画的是明亮背景美术。

    这种帧彩色模板相关只有 0.41（实测），会让「滚动配准」整帧失败并把整轮长跑
    踢进失位急停；但两层的**地形轮廓**一致，因此颜色失败时必须用地形掩膜再配一次。
    """
    layer = _terrain_layer()
    height, width = layer.shape[:2]
    artwork = _paint(layer, _bg_texture((height, width), seed=21, base=(10, 18, 12), amp=18.0))

    scroll_y = 40
    view_h, view_w = 112, 179
    bright = _bg_texture((view_h, view_w), seed=77, base=(78, 92, 80), amp=52.0)
    view = _paint(layer[scroll_y : scroll_y + view_h, :view_w], bright)

    # 前提校验：纯彩色匹配确实配不上（否则这条回退路径没被覆盖）
    color = cv2.matchTemplate(
        MinimapScrollTracker(artwork)._full_suppressed,  # noqa: SLF001
        suppress_highlight_dots(view),
        cv2.TM_CCOEFF_NORMED,
    )
    color = np.nan_to_num(color, nan=-1.0, posinf=-1.0, neginf=-1.0)
    assert float(color.max()) < 0.65, "样本必须让彩色匹配失败，否则测不到回退分支"

    tracker = MinimapScrollTracker(artwork)
    assert tracker.locate(view) == (0, scroll_y)
    assert tracker.last_match_mode == SCROLL_MATCH_MODE_TERRAIN
    assert tracker.last_match_score is not None and tracker.last_match_score > 0.6


def test_scroll_tracker_prefers_color_match_and_reports_mode():
    rng = np.random.default_rng(7)
    full = rng.integers(0, 255, (200, 220, 3), dtype=np.uint8)
    tracker = MinimapScrollTracker(full)

    assert tracker.locate(full[90:150, 70:130].copy()) == (70, 90)
    assert tracker.last_match_mode == SCROLL_MATCH_MODE_COLOR


def test_scroll_tracker_terrain_fallback_still_rejects_garbage():
    """无地形结构的画面（加载黑屏/纯噪声）不得被回退通道"配"到任意位置。"""
    artwork = _paint(
        _terrain_layer(),
        _bg_texture((322, 179), seed=21, base=(10, 18, 12), amp=18.0),
    )
    tracker = MinimapScrollTracker(artwork)
    rng = np.random.default_rng(3)
    garbage = rng.integers(0, 255, (112, 179, 3), dtype=np.uint8)
    assert tracker.locate(garbage) is None
    assert tracker.last_match_mode is None
    assert tracker.displacement is None


def test_scroll_tracker_accepts_unique_best_below_absolute_threshold():
    """绝对置信度阈值在「美术图透明区」帧上必然配不上，但最优峰唯一时必须采信。

    真机实测地图顶部区域彩色只有 0.53、地形只有 0.55，两通道都低于阈值 → 连续 10s
    失位 → P0 急停掐掉整轮巡跑；而这些帧的最优峰裕度都在 0.37 以上（次峰 < 0.16）。
    """
    rng = np.random.default_rng(4)
    full = rng.integers(0, 255, (200, 220, 3), dtype=np.uint8)
    view = full[60:120, 40:100].copy()
    haze_rng = np.random.default_rng(9)
    view[haze_rng.random((60, 60)) < 0.2] = (150, 160, 150)

    tracker = MinimapScrollTracker(full)
    assert tracker.locate(view) == (40, 60)


def test_scroll_tracker_unambiguous_rule_requires_score_and_margin():
    """放宽阈值只放行「分数够用 + 峰唯一」的帧：双峰并列、分数过低都必须拒绝。"""
    rule = MinimapScrollTracker._is_unambiguous  # noqa: SLF001

    assert rule(((0, 0), 0.52, 0.40)) is True, "分不高但峰唯一（真机顶部区域实测形态）应采信"
    assert rule(((0, 0), 0.52, 0.03)) is False, "双峰并列（重复纹理）不得瞎配"
    assert rule(((0, 0), 0.30, 0.50)) is False, "分数低于放宽下限不得采信"


def test_scroll_tracker_rejects_ambiguous_repeated_pattern():
    """重复纹理（多个等价峰）即使放宽阈值也要判失败，绝不能锁到任意一个位置。"""
    rng = np.random.default_rng(4)
    tile = rng.integers(0, 255, (40, 40, 3), dtype=np.uint8)
    repeated = np.tile(tile, (5, 5, 1))[:200, :200]
    view = repeated[60:100, 60:100].copy()
    haze_rng = np.random.default_rng(9)
    view[haze_rng.random((40, 40)) < 0.5] = (150, 160, 150)

    tracker = MinimapScrollTracker(repeated)
    assert tracker.locate(view) is None


def test_template_detector_allowed_groups_keeps_map_mobs_and_player(tmp_path):
    from perception.target_detector import TemplateTargetDetector

    def write_template(folder: str, name: str) -> None:
        directory = tmp_path / folder
        directory.mkdir(parents=True, exist_ok=True)
        sprite = np.zeros((20, 20, 3), np.uint8)
        sprite[:, :] = (0, 255, 0)
        sprite[5:15, 5:15] = (30, 60, 200)
        cv2.imwrite(str(directory / f"{name}.png"), sprite)

    write_template("100101", "100101_1")
    write_template("120100", "120100_1")
    write_template("player", "player_1")

    detector = TemplateTargetDetector(
        template_dir=tmp_path,
        max_per_folder=99,
        allowed_groups=("100101",),
    )

    assert "100101/100101_1" in detector.labels
    assert "player/player_1" in detector.labels, "玩家锚点模板不受地图怪物过滤影响"
    assert not any(label.startswith("120100/") for label in detector.labels)

    monster_only = TemplateTargetDetector(
        template_dir=tmp_path,
        max_per_folder=99,
        allowed_groups=("100101",),
        include_player=False,
    )
    assert not any(label.startswith("player/") for label in monster_only.labels)

    player_only = TemplateTargetDetector(
        template_dir=tmp_path,
        max_per_folder=99,
        only_groups=("player",),
    )
    assert tuple(player_only.labels) and all(
        label.startswith("player/") for label in player_only.labels
    )


def test_format_minimap_probe_reports_view_canvas_and_world():
    from runtime.runner import format_minimap_probe

    line = format_minimap_probe(
        (14, 80, 193, 192), (0, 209), (67.0, 73.0), (-208.4, -101.3)
    )
    assert "view=(179x112)" in line
    assert "scroll=(0,209)" in line
    assert "dot_local=(67.0,73.0)" in line
    assert "canvas=(67.0,282.0)" in line
    assert "raw_world=(-208.4,-101.3)" in line
