"""后台视觉线程语义：覆盖式最新帧、按帧身份配对、异常即失效、重置钩子归属线程。

覆盖：计算结果必须来自后台线程、中途投递的旧帧被覆盖丢弃、线程异常后
latest() 恒为 None（绝不回旧值）、close 可重复调用且不再受理新帧、
request_reset 在后台线程内、下一帧计算前执行。
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from core.contracts import DetectionBox, FramePacket
from perception.vision_worker import LatestVisionWorker, VisionResult


def _frame(seq: int, captured_at: float | None = None) -> FramePacket:
    image = np.zeros((8, 8, 3), dtype=np.uint8)
    return FramePacket(
        seq,
        time.monotonic() if captured_at is None else captured_at,
        image,
        8,
        8,
        False,
    )


def _result(seq: int) -> VisionResult:
    return VisionResult(
        frame_seq=seq,
        captured_at=float(seq) * 0.01,
        computed_at=time.monotonic(),
        frame_box=DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test"),
        dot=DetectionBox("dot", 2, 2, 4, 4, 1.0, "test"),
        stage_ms=(("mm_frame", 0.5),),
    )


def _wait_until(predicate, timeout_sec: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_worker_computes_off_main_thread():
    threads: list[str] = []

    def compute(frame: FramePacket) -> VisionResult:
        threads.append(threading.current_thread().name)
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, name="vision-test", idle_poll_sec=0.001)
    try:
        worker.submit(_frame(1))
        assert _wait_until(lambda: worker.latest() is not None)
        result = worker.latest()

        assert result is not None and result.frame_seq == 1
        assert threads == ["vision-test"], "视觉计算必须跑在后台线程，不能回落主线程"
        assert worker.compute_count == 1
        assert result.stage_ms_dict == {"mm_frame": 0.5}
    finally:
        worker.close()


def test_worker_keeps_only_latest_pending_frame():
    """后台算得慢时，中途投递的帧必须被覆盖丢弃，只算首帧与最新帧。"""
    entered = threading.Event()
    release = threading.Event()
    seen: list[int] = []

    def compute(frame: FramePacket) -> VisionResult:
        seen.append(frame.frame_seq)
        if len(seen) == 1:
            entered.set()
            release.wait(timeout=2.0)
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, idle_poll_sec=0.001)
    try:
        worker.submit(_frame(1))
        assert entered.wait(timeout=2.0), "后台线程未开始计算"
        for seq in (2, 3, 4, 5):
            worker.submit(_frame(seq))
        release.set()

        assert _wait_until(
            lambda: worker.latest() is not None and worker.latest().frame_seq == 5
        ), "必须消费到最新的第 5 帧"
        assert seen == [1, 5], f"中途帧应被覆盖丢弃，实际计算序列={seen}"
    finally:
        worker.close()


def test_worker_duplicate_frame_not_recomputed():
    calls: list[int] = []

    def compute(frame: FramePacket) -> VisionResult:
        calls.append(frame.frame_seq)
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, idle_poll_sec=0.001)
    try:
        frame = _frame(7)
        worker.submit(frame)
        assert _wait_until(lambda: worker.compute_count == 1)
        worker.submit(frame)
        time.sleep(0.05)

        assert calls == [7], "同一帧重复投递不得重复计算（避免空转烧 CPU）"
    finally:
        worker.close()


def test_worker_failure_marks_degraded_and_never_returns_old_result(caplog):
    calls: list[int] = []

    def compute(frame: FramePacket) -> VisionResult:
        calls.append(frame.frame_seq)
        if frame.frame_seq >= 2:
            raise RuntimeError("模拟视觉崩溃")
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, idle_poll_sec=0.001)
    try:
        worker.submit(_frame(1))
        assert _wait_until(lambda: worker.latest() is not None)
        worker.submit(_frame(2))

        assert _wait_until(lambda: worker.error is not None), "线程异常必须显式置失效"
        assert "模拟视觉崩溃" in (worker.error or "")
        assert worker.is_degraded is True
        assert worker.latest() is None, "失效后绝不返回上一帧旧结果伪装还有观测"

        worker.submit(_frame(3))
        time.sleep(0.05)
        assert calls == [1, 2], "失效后不得再受理新帧"
    finally:
        worker.close()


def test_worker_reset_hook_runs_on_worker_thread_before_next_compute():
    order: list[tuple[str, str, int | None]] = []

    def hook() -> None:
        order.append(("reset", threading.current_thread().name, None))

    def compute(frame: FramePacket) -> VisionResult:
        order.append(("compute", threading.current_thread().name, frame.frame_seq))
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(
        compute, reset_hook=hook, name="vision-test", idle_poll_sec=0.001
    )
    try:
        worker.submit(_frame(1))
        assert _wait_until(lambda: worker.latest() is not None)
        worker.request_reset()
        worker.submit(_frame(2))
        assert _wait_until(
            lambda: worker.latest() is not None and worker.latest().frame_seq == 2
        )

        kinds = [item[0] for item in order]
        assert kinds == ["compute", "reset", "compute"], "重置必须在下一帧计算前执行"
        assert all(item[1] == "vision-test" for item in order), "追踪器状态只能由视觉线程改动"
    finally:
        worker.close()


def test_worker_reset_hook_failure_degrades_worker():
    def hook() -> None:
        raise ValueError("模拟重置失败")

    worker = LatestVisionWorker(
        lambda frame: _result(frame.frame_seq), reset_hook=hook, idle_poll_sec=0.001
    )
    try:
        worker.request_reset()
        assert _wait_until(lambda: worker.error is not None)
        assert "模拟重置失败" in (worker.error or "")
        assert worker.latest() is None
    finally:
        worker.close()


def test_worker_close_is_idempotent_and_stops_accepting_frames():
    calls: list[int] = []

    def compute(frame: FramePacket) -> VisionResult:
        calls.append(frame.frame_seq)
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, idle_poll_sec=0.001)
    worker.submit(_frame(1))
    assert _wait_until(lambda: worker.latest() is not None)

    worker.close()
    worker.close()
    worker.submit(_frame(2))
    time.sleep(0.05)

    assert calls == [1], "关闭后不得继续受理或计算新帧"
    assert worker.latest() is None


def test_worker_wait_first_returns_none_when_result_never_ready():
    release = threading.Event()

    def compute(frame: FramePacket) -> VisionResult:
        release.wait(timeout=2.0)
        return _result(frame.frame_seq)

    worker = LatestVisionWorker(compute, idle_poll_sec=0.001)
    try:
        worker.submit(_frame(1))
        started = time.monotonic()
        assert worker.wait_first(0.03) is None
        assert time.monotonic() - started < 0.5, "等待首帧必须有上限，不能卡住主循环"
    finally:
        release.set()
        worker.close()


def test_worker_rejects_non_positive_intervals():
    with pytest.raises(ValueError):
        LatestVisionWorker(lambda frame: _result(frame.frame_seq), idle_poll_sec=0.0)
    with pytest.raises(ValueError):
        LatestVisionWorker(lambda frame: _result(frame.frame_seq), join_timeout_sec=0.0)
