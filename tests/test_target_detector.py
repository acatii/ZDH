"""perception：混合怪框识别（注意力机制/过滤/模板续命）与测谎弹窗探针验证。"""

from __future__ import annotations

import threading
import time

import cv2
import numpy as np
import pytest

from core.contracts import DetectionBox, FramePacket
from perception.target_detector import (
    AsyncTargetDetector,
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
        fovea_size=(200, 160), full_scan_interval=3, max_track_hold=1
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


# ---------------- 多目标标记追踪 ----------------

def test_detector_tracks_multiple_targets_marks_new_spawns_and_ages_independently():
    """一次识别即标记追踪：新怪新增标记、旧怪各自续命、各自按 max_track_hold 过期。"""
    rng = np.random.default_rng(21)
    patch_a = rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
    patch_b = rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
    patch_c = rng.integers(0, 255, (20, 20, 3), dtype=np.uint8)
    calls = {"count": 0}

    def make_image(a_pos, b_pos, c_pos=None):
        image = np.full((240, 240, 3), 25, dtype=np.uint8)
        for patch, (x, y) in ((patch_a, a_pos), (patch_b, b_pos)):
            image[y : y + 20, x : x + 20] = patch
        if c_pos is not None:
            x, y = c_pos
            image[y : y + 20, x : x + 20] = patch_c
        return image

    def infer(_image: np.ndarray) -> list[DetectionBox]:
        calls["count"] += 1
        if calls["count"] == 1:
            return [
                DetectionBox("monster", 20, 20, 40, 40, 0.9, "fake"),
                DetectionBox("monster", 150, 150, 170, 170, 0.9, "fake"),
            ]
        if calls["count"] == 2:
            # 只认出平移了 26px 的 A（IoU 已归零，只能靠中心距离判同一只），B 被特效挡住
            return [DetectionBox("monster", 46, 20, 66, 40, 0.9, "fake")]
        if calls["count"] == 3:
            # 刷新出一只全新的 C（离两条轨迹都远），A 照旧，B 仍被挡
            return [
                DetectionBox("monster", 46, 20, 66, 40, 0.9, "fake"),
                DetectionBox("monster", 100, 30, 120, 50, 0.9, "fake"),
            ]
        return []

    detector = HybridTargetDetector(
        config=DetectorConfig(attention_enabled=False, max_track_hold=2), infer_fn=infer
    )

    first = detector(_frame(make_image((20, 20), (150, 150)), seq=1))
    assert len(first) == 2, "首次识别到的两只怪都要被标记"

    second = detector(_frame(make_image((46, 20), (150, 150)), seq=2))
    assert len(second) == 2, "B 本帧漏检但仍在续命窗口内，必须继续输出，不能被 A 挤掉"
    positions = {(box.x1, box.y1) for box in second}
    assert (46, 20) in positions, "平移后的 A 必须按同一只怪更新，不能重复标记成两只"
    assert (150, 150) in positions, "未被识别的旧目标必须靠各自的模板续命跟到原位"

    third = detector(_frame(make_image((46, 20), (150, 150), (100, 30)), seq=3))
    assert len(third) == 3, "刷新出来的新怪必须新增标记，而不是顶掉已有目标"

    fourth = detector(_frame(make_image((46, 20), (150, 150), (100, 30)), seq=4))
    positions = {(box.x1, box.y1) for box in fourth}
    assert len(fourth) == 2, "B 已连续 3 帧续不上，必须显式过期；A/C 才进入续命窗口"
    assert (150, 150) not in positions, "过期的目标不得继续输出"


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


# ---------------- 绿底精灵模板（从游戏素材导出） ----------------

def _green_sprite(width: int = 24, height: int = 20, seed: int = 7) -> np.ndarray:
    """构造绿底精灵：纯绿边框 + 中间一块彩色"怪物身体"。"""
    rng = np.random.default_rng(seed)
    sprite = np.zeros((height, width, 3), dtype=np.uint8)
    sprite[:, :] = (0, 255, 0)  # 纯绿 #00FF00
    sprite[4 : height - 4, 4 : width - 4] = rng.integers(
        60, 200, (height - 8, width - 8, 3), dtype=np.uint8
    )
    return sprite


def test_template_dir_scans_subfolders_and_labels_by_folder(tmp_path):
    folder = tmp_path / "100101"
    folder.mkdir()
    cv2.imwrite(str(folder / "100101_1.png"), _green_sprite())
    cv2.imwrite(str(tmp_path / "plain.png"), np.full((10, 10, 3), 200, np.uint8))

    detector = TemplateTargetDetector(template_dir=tmp_path)

    assert detector.labels == ("100101/100101_1", "plain"), (
        "子文件夹里的模板必须被扫描到，并用「文件夹/文件名」作为标签"
    )


def test_green_screen_template_matches_when_frame_has_no_green_background(tmp_path):
    """绿底精灵去绿后应能匹配到普通游戏背景上的怪物，而不是要求画面里也有绿底。"""
    sprite = _green_sprite()
    cv2.imwrite(str(tmp_path / "green.png"), sprite)
    detector = TemplateTargetDetector(template_dir=tmp_path)

    rng = np.random.default_rng(5)
    frame = rng.integers(80, 140, (160, 190, 3), dtype=np.uint8)
    height, width = sprite.shape[:2]
    frame[74 : 74 + height - 8, 94 : 94 + width - 8] = sprite[4:-4, 4:-4]  # 只贴怪物身体

    boxes = detector(frame)

    assert len(boxes) == 1, f"应命中 1 个目标，实际 {[(b.label, b.x1, b.y1) for b in boxes]}"
    assert (boxes[0].x1, boxes[0].y1) == (94, 74), "命中位置必须对准怪物身体左上角"


# ---------------- 后台异步识别（主循环不等待） ----------------


def _wait_for(result_fn, timeout_sec: float = 2.0):
    """轮询等待后台线程发布结果，超时则返回最后一次结果。"""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        boxes = result_fn()
        if boxes:
            return boxes
        time.sleep(0.01)
    return result_fn()


def test_async_detector_never_blocks_and_publishes_latest_result():
    """识别线程耗时远超帧间隔时，调用方必须立刻返回，并在后台算完后拿到结果。"""
    release = threading.Event()

    def slow_infer(image: np.ndarray) -> tuple[DetectionBox, ...]:
        release.wait(1.0)  # 模拟模板匹配的百毫秒级耗时
        return (DetectionBox("monster", 10, 20, 40, 50, 0.9, "fake"),)

    async_detector = AsyncTargetDetector(slow_infer)
    image = np.zeros((60, 80, 3), dtype=np.uint8)
    try:
        started = time.monotonic()
        first = async_detector(_frame(image))
        elapsed = time.monotonic() - started

        assert first == (), "后台还没算出结果时，主循环必须立刻返回空而不是阻塞"
        assert elapsed < 0.2, f"主循环被识别阻塞了 {elapsed:.2f}s"

        release.set()
        boxes = _wait_for(lambda: async_detector(_frame(image)))
        assert [box.label for box in boxes] == ["monster"]
    finally:
        async_detector.close()


def test_async_detector_overwrites_pending_frames_instead_of_queueing():
    """容量为 1 的最新帧槽：投递多帧时后台只处理最新帧，不积压历史帧。"""
    processed: list[int] = []

    def infer(frame: FramePacket) -> tuple[DetectionBox, ...]:
        processed.append(int(frame.image[0, 0, 0]))
        time.sleep(0.05)
        return ()

    async_detector = AsyncTargetDetector(infer)
    try:
        async_detector(_frame(np.full((8, 8, 3), 1, np.uint8)))  # 先在后台跑一帧
        time.sleep(0.01)
        for seq in range(2, 22):  # 连续投递 20 帧
            async_detector(_frame(np.full((8, 8, 3), seq, np.uint8)))
        time.sleep(0.2)
        assert len(processed) < 20, "历史帧必须被覆盖丢弃，而不是逐帧积压"
        assert max(processed) > 10, "后台线程必须处理到最新帧"
    finally:
        async_detector.close()


def test_async_detector_drops_expired_result():
    """结果超过保鲜期必须按「无目标」处理，避免拿过期框打空气。"""
    async_detector = AsyncTargetDetector(
        lambda image: (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),),
        result_ttl_sec=0.05,
    )
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    try:
        boxes = _wait_for(lambda: async_detector(_frame(image)))
        assert len(boxes) == 1
        time.sleep(0.2)  # 期间不再投递新帧，也不刷新结果
        assert async_detector(_frame(image)) == ()
    finally:
        async_detector.close()


def test_async_detector_extends_ttl_when_scan_is_slower_than_window(caplog):
    """扫描耗时超过保鲜窗时，必须按实测耗时放宽，否则结果刚产出就被丢弃。"""
    import logging as _logging

    async_detector = AsyncTargetDetector(
        lambda image: (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),),
        result_ttl_sec=0.05,
    )
    try:
        # 白盒设置：模拟一次 0.40s 的扫描，结果已存在 0.30s（超过 0.05s 窗，但在 1.5×0.40 内）
        async_detector._last_compute_sec = 0.40
        async_detector._result = (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),)
        async_detector._result_at = time.monotonic() - 0.30

        with caplog.at_level(_logging.WARNING, logger="perception.target_detector"):
            boxes = async_detector(_frame(np.zeros((16, 16, 3), dtype=np.uint8)))

        assert len(boxes) == 1, "放宽后的有效期必须覆盖一次扫描耗时，结果不能被丢弃"
        assert async_detector.effective_ttl_sec == pytest.approx(0.60, abs=1e-6)
        assert any("超过保鲜窗" in rec.getMessage() for rec in caplog.records), "必须显式告知放宽原因"
    finally:
        async_detector.close()


def test_async_detector_still_drops_results_older_than_extended_window():
    """放宽后仍要有上限：明显超过 1.5 倍扫描耗时的结果必须继续按无目标处理。"""
    async_detector = AsyncTargetDetector(
        lambda image: (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),),
        result_ttl_sec=0.05,
    )
    try:
        async_detector._last_compute_sec = 0.10
        async_detector._result = (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),)
        async_detector._result_at = time.monotonic() - 0.60

        assert async_detector(_frame(np.zeros((16, 16, 3), dtype=np.uint8))) == ()
    finally:
        async_detector.close()


def test_async_detector_records_compute_duration():
    """后台线程必须记录单次扫描耗时，供上层判断信息新鲜度上限。"""
    release = threading.Event()

    def slow_infer(image: np.ndarray) -> tuple[DetectionBox, ...]:
        release.wait(0.5)
        return (DetectionBox("monster", 0, 0, 10, 10, 0.9, "fake"),)

    async_detector = AsyncTargetDetector(slow_infer)
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    try:
        async_detector(_frame(image))
        time.sleep(0.12)
        release.set()
        deadline = time.monotonic() + 1.0
        while async_detector.last_compute_sec < 0.1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert async_detector.last_compute_sec >= 0.1, "必须记录真实扫描耗时"
    finally:
        async_detector.close()


def test_async_detector_reports_worker_failure_instead_of_returning_stale_boxes():
    """后台识别抛异常时必须显式失效并清空结果，绝不返回旧框。"""

    def boom(image: np.ndarray) -> tuple[DetectionBox, ...]:
        raise RuntimeError("模板损坏")

    async_detector = AsyncTargetDetector(boom)
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    try:
        deadline = time.monotonic() + 2.0
        while async_detector.error is None and time.monotonic() < deadline:
            async_detector(_frame(image))
            time.sleep(0.01)
        assert async_detector.error is not None, "后台异常必须被记录，不能静默吞掉"
        assert "模板损坏" in async_detector.error
        assert async_detector(_frame(image)) == ()
    finally:
        async_detector.close()

