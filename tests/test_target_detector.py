"""perception：混合怪框识别（注意力机制/过滤/模板续命）与测谎弹窗探针验证。"""

from __future__ import annotations

import numpy as np
import pytest

from core.contracts import DetectionBox, FramePacket
from perception.target_detector import (
    DetectorConfig,
    HybridTargetDetector,
    LieBannerProbe,
    TemplateTargetDetector,
)


def _frame(image: np.ndarray, seq: int = 1, black: bool = False) -> FramePacket:
    height, width = image.shape[:2]
    return FramePacket(seq, 100.0, image, int(width), int(height), black)


# ---------------- 遮蔽与过滤 ----------------

def test_detector_masks_ignore_rects_and_filters_labels_and_confidence():
    seen: list[bool] = []

    def infer(image: np.ndarray) -> list[DetectionBox]:
        seen.append(bool(np.count_nonzero(image[0:30, 0:30]) == 0))
        return [
            DetectionBox("monster", 40, 40, 60, 60, 0.90, "fake"),
            DetectionBox("dead", 70, 70, 90, 90, 0.95, "fake"),
            DetectionBox("pet", 5, 60, 25, 80, 0.90, "fake"),
            DetectionBox("player", 60, 10, 70, 20, 0.90, "fake"),
            DetectionBox("monster", 40, 60, 60, 80, 0.30, "fake"),
        ]

    config = DetectorConfig(
        ignore_rects=((0, 0, 30, 30),),
        alive_labels=frozenset({"monster"}),
        attention_enabled=False,
    )
    detector = HybridTargetDetector(config=config, infer_fn=infer)
    image = np.full((100, 160, 3), 128, dtype=np.uint8)

    result = detector(_frame(image))

    assert seen == [True], "ignore_rects 区域必须在推理前被全黑遮蔽"
    assert [box.label for box in result] == ["monster"]
    assert result[0].confidence == pytest.approx(0.90)
    assert (result[0].x1, result[0].y1, result[0].x2, result[0].y2) == (40, 40, 60, 60)


# ---------------- 视觉注意力 ----------------

def test_detector_fovea_crops_roi_and_maps_back_to_full_frame():
    shapes: list[tuple[int, ...]] = []

    def infer(image: np.ndarray) -> list[DetectionBox]:
        shapes.append(image.shape)
        height, width = image.shape[:2]
        return [
            DetectionBox(
                "monster",
                width // 2 - 10,
                height // 2 - 10,
                width // 2 + 10,
                height // 2 + 10,
                0.9,
                "fake",
            )
        ]

    config = DetectorConfig(
        fovea_size=(200, 160), full_scan_interval=5, saccade_cooldown_frames=3
    )
    detector = HybridTargetDetector(config=config, infer_fn=infer)
    image = np.full((600, 800, 3), 128, dtype=np.uint8)

    first = detector(_frame(image, seq=1))
    assert shapes[0] == (600, 800, 3), "首次无焦点必须做余光全屏扫描"
    assert ((first[0].x1 + first[0].x2) / 2, (first[0].y1 + first[0].y2) / 2) == (400, 300)

    second = detector(_frame(image, seq=2))
    assert shapes[1] == (160, 200, 3), "有稳定焦点时必须只送中央凹局部 ROI"
    assert (second[0].x1, second[0].y1, second[0].x2, second[0].y2) == (390, 290, 410, 310)

    detector(_frame(image, seq=3))
    detector(_frame(image, seq=4))
    assert shapes[1] == shapes[2] == shapes[3] == (160, 200, 3)

    detector(_frame(image, seq=5))
    assert shapes[4] == (600, 800, 3), "到达 full_scan_interval 必须回到全屏扫描"


def test_detector_focus_loss_forces_full_scan():
    rng = np.random.default_rng(11)
    patch = rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
    shapes: list[tuple[int, ...]] = []
    calls = {"count": 0}

    def infer(image: np.ndarray) -> list[DetectionBox]:
        shapes.append(image.shape)
        calls["count"] += 1
        if calls["count"] == 1:
            return [DetectionBox("monster", 390, 290, 410, 310, 0.9, "fake")]
        return []

    config = DetectorConfig(
        fovea_size=(200, 160), full_scan_interval=100, max_track_hold=1
    )
    detector = HybridTargetDetector(config=config, infer_fn=infer)

    textured = np.full((600, 800, 3), 128, dtype=np.uint8)
    textured[290:310, 390:410] = patch
    blank = np.full((600, 800, 3), 30, dtype=np.uint8)

    detector(_frame(textured, seq=1))
    detector(_frame(blank, seq=2))  # 中央凹帧漏检，且模板局部匹配失败 → 清空焦点
    detector(_frame(blank, seq=3))

    assert shapes[1] == (160, 200, 3)
    assert shapes[-1] == (600, 800, 3), "焦点清空后必须自动回到全屏扫描"


# ---------------- 模板局部续命 ----------------

def test_detector_template_tracking_follows_shift_and_stops_after_hold():
    rng = np.random.default_rng(7)
    patch = rng.integers(0, 255, (24, 24, 3), dtype=np.uint8)
    positions = [(40, 40), (50, 40), (60, 40), (70, 40)]
    calls = {"count": 0}

    def make_image(x: int, y: int) -> np.ndarray:
        image = np.full((200, 200, 3), 30, dtype=np.uint8)
        image[y : y + patch.shape[0], x : x + patch.shape[1]] = patch
        return image

    def infer(image: np.ndarray) -> list[DetectionBox]:
        calls["count"] += 1
        if calls["count"] == 1:
            return [DetectionBox("monster", 40, 40, 64, 64, 0.9, "fake")]
        return []

    detector = HybridTargetDetector(
        config=DetectorConfig(attention_enabled=False, max_track_hold=2), infer_fn=infer
    )

    detector(_frame(make_image(*positions[0]), seq=1))

    tracked_2 = detector(_frame(make_image(*positions[1]), seq=2))
    assert len(tracked_2) == 1
    assert (tracked_2[0].x1, tracked_2[0].y1) == (50, 40), "模板跟踪必须跟随目标平移"
    assert tracked_2[0].source == "template_track"

    tracked_3 = detector(_frame(make_image(*positions[2]), seq=3))
    assert len(tracked_3) == 1
    assert (tracked_3[0].x1, tracked_3[0].y1) == (60, 40)

    expired = detector(_frame(make_image(*positions[3]), seq=4))
    assert expired == (), "超过 max_track_hold 必须显式停止输出"


# ---------------- 测谎弹窗探针 ----------------

def test_lie_banner_probe_matches_template_and_rejects_invalid_frames():
    rng = np.random.default_rng(3)
    template = rng.integers(0, 255, (20, 60, 3), dtype=np.uint8)
    image = np.full((200, 300, 3), 20, dtype=np.uint8)
    image[80:100, 100:160] = template
    frame = _frame(image)

    probe = LieBannerProbe(template=template, threshold=0.85)

    assert probe(frame, 0.0) is True
    assert probe(None, 0.0) is False

    black_frame = _frame(np.zeros_like(image), seq=2, black=True)
    assert probe(black_frame, 0.0) is False

    assert LieBannerProbe()(frame, 0.0) is False, "未配置模板时探针必须恒为 False"

    narrowed = LieBannerProbe(template=template, roi=(0, 0, 80, 80), threshold=0.85)
    assert narrowed(frame, 0.0) is False, "ROI 不含弹窗时必须判为未出现"


# ---------------- 无模型模板降级识别 ----------------

def test_template_detector_matches_multiple_templates_and_dedups():
    rng = np.random.default_rng(21)
    slime = rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
    mushroom = rng.integers(0, 255, (24, 24, 3), dtype=np.uint8)
    image = np.full((200, 320, 3), 30, dtype=np.uint8)
    image[40:60, 50:70] = slime
    image[40:64, 150:174] = mushroom
    image[120:140, 80:100] = slime

    detector = TemplateTargetDetector(
        templates={"slime": slime, "mushroom": mushroom}, threshold=0.9
    )

    assert detector.has_templates is True
    boxes = detector(image)

    assert len(boxes) == 3, f"应去重为 3 个目标，实际 {[(b.label, b.x1, b.y1) for b in boxes]}"
    assert [box.label for box in boxes].count("slime") == 2
    assert [box.label for box in boxes].count("mushroom") == 1
    assert all(box.source == "template" for box in boxes)


def test_template_detector_without_templates_returns_empty(tmp_path):
    detector = TemplateTargetDetector(template_dir=tmp_path / "missing")

    assert detector.has_templates is False
    assert detector(np.zeros((20, 20, 3), dtype=np.uint8)) == []


def test_hybrid_detector_accepts_template_detector_as_infer_fn():
    rng = np.random.default_rng(33)
    slime = rng.integers(0, 255, (18, 18, 3), dtype=np.uint8)
    image = np.full((120, 160, 3), 30, dtype=np.uint8)
    image[50:68, 70:88] = slime

    hybrid = HybridTargetDetector(
        config=DetectorConfig(attention_enabled=False, conf_threshold=0.9),
        infer_fn=TemplateTargetDetector(templates={"slime": slime}, threshold=0.9),
    )

    boxes = hybrid(_frame(image))

    assert len(boxes) == 1
    assert boxes[0].label == "slime"
    assert (boxes[0].x1, boxes[0].y1) == (70, 50)
