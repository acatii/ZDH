"""感知层验证：白框定位/描边剥离/遮挡复用、黄点鉴伪追踪、血蓝条、物理融合。"""

from __future__ import annotations

import math

import cv2
import numpy as np
import pytest

from core.contracts import FramePacket
from perception.bars import read_bar_ratio
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import MinimapScrollTracker, WhiteFrameDetector, YellowDotTracker

BACKGROUND = 40
CANVAS = 70
WHITE = 255
TITLE = 240
STRIPE_LIGHT = 150
FRAME_BOX = (40, 30, 340, 230)  # x1, y1, x2, y2（开区间）
RED_HSV = ((0, 120, 120), (10, 255, 255))
YELLOW_BGR = (0, 220, 255)
DECOYS = ((90, 20), (20, 95), (95, 95))


def _frame(image: np.ndarray, seq: int = 1) -> FramePacket:
    height, width = image.shape[:2]
    return FramePacket(
        frame_seq=seq, captured_at=0.0, image=image, width=width, height=height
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


def test_minimap_observation_only_snaps_beyond_tolerance():
    locator = KinematicsFusionLocator(minimap_pixel_span=6.0, minimap_snap_pixels=2.0)
    locator.reanchor(0.0, 0.0)

    locator.update(0.02, set(), None, (3.0, 0.0))  # 容差 12，不纠偏
    assert locator.world_x == pytest.approx(0.0)

    locator.update(0.02, set(), None, (40.0, 0.0))  # 超容差，拉齐
    assert locator.world_x == pytest.approx(40.0)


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
