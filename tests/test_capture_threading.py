"""抓屏优化：BGR 转换正确性、后台抓屏线程的覆盖式取帧语义。

覆盖：BGRA→BGR 转换（不再走 4.5ms 的切片拷贝）、灰图补通道、
线程只保留最新帧、同一帧不重复返回、窗口丢失清槽位、close 停线程并关底层源。
"""

from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from capture.source import FrameSource
from capture.threaded_source import ThreadedFrameSource
from capture.window_source import to_bgr
from core.contracts import FramePacket


def _packet(seq: int, value: int = 0) -> FramePacket:
    image = np.full((8, 8, 3), value, dtype=np.uint8)
    return FramePacket(seq, time.monotonic(), image, 8, 8, False)


def test_to_bgr_converts_bgra_and_drops_alpha():
    bgra = np.zeros((4, 5, 4), dtype=np.uint8)
    bgra[:, :, 0] = 10  # B
    bgra[:, :, 1] = 20  # G
    bgra[:, :, 2] = 30  # R
    bgra[:, :, 3] = 255  # A

    bgr = to_bgr(bgra)

    assert bgr.shape == (4, 5, 3)
    assert tuple(bgr[0, 0]) == (10, 20, 30)


def test_to_bgr_keeps_three_channel_and_expands_gray():
    rgb_like = np.full((3, 3, 3), 7, dtype=np.uint8)
    assert to_bgr(rgb_like).shape == (3, 3, 3)

    gray = np.full((3, 3), 9, dtype=np.uint8)
    assert to_bgr(gray).shape == (3, 3, 3)


def test_to_bgr_returns_independent_memory():
    """转换结果必须与后端缓冲解耦，否则下一帧抓取会把上一帧内容改掉。"""
    bgra = np.zeros((4, 4, 4), dtype=np.uint8)
    bgr = to_bgr(bgra)

    bgra[:] = 255

    assert int(bgr.max()) == 0


class _SequencedSource(FrameSource):
    """可控出帧的假源：便于验证覆盖语义与线程退出。"""

    def __init__(self, delay_sec: float = 0.0) -> None:
        self._seq = 0
        self._delay_sec = delay_sec
        self._lock = threading.Lock()
        self._closed = False
        self.reads = 0
        self.close_calls = 0
        self.emit_none = False

    def read_frame(self) -> FramePacket | None:
        if self._delay_sec:
            time.sleep(self._delay_sec)
        with self._lock:
            self.reads += 1
            if self.emit_none:
                return None
            self._seq += 1
            return _packet(self._seq, self._seq % 256)

    def close(self) -> None:
        self.close_calls += 1
        self._closed = True


def test_threaded_source_returns_fresh_frames_only():
    source = _SequencedSource(delay_sec=0.001)
    threaded = ThreadedFrameSource(source, idle_poll_sec=0.001)
    try:
        first = threaded.read_frame()
        second = threaded.read_frame()

        assert first is not None and second is not None
        assert second.frame_seq > first.frame_seq, "连续读取必须拿到新帧，不能重复同一帧"
    finally:
        threaded.close()


def test_threaded_source_close_stops_thread_and_closes_source():
    source = _SequencedSource(delay_sec=0.001)
    threaded = ThreadedFrameSource(source, join_timeout_sec=1.0)

    threaded.read_frame()
    threaded.close()
    reads_after_close = source.reads
    time.sleep(0.05)

    assert source.close_calls == 1, "必须关闭底层抓屏源"
    assert source.reads == reads_after_close, "关闭后不得继续抓屏"
    assert threaded.read_frame() is None, "关闭后不再产出帧"


def test_threaded_source_invalidates_slot_when_window_lost():
    source = _SequencedSource()
    threaded = ThreadedFrameSource(source, idle_poll_sec=0.001)
    try:
        assert threaded.read_frame() is not None
        source.emit_none = True
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and threaded.read_frame() is not None:
            time.sleep(0.005)

        assert threaded.read_frame() is None, "窗口丢失后不得继续返回旧帧假装在采集"
    finally:
        threaded.close()


def test_threaded_source_rejects_non_positive_poll():
    with pytest.raises(ValueError):
        ThreadedFrameSource(_SequencedSource(), idle_poll_sec=0.0)


def test_threaded_source_survives_backend_exception():
    class _Exploding(FrameSource):
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        def read_frame(self) -> FramePacket | None:
            self.calls += 1
            if self.calls >= 2:
                raise OSError("模拟抓屏崩溃")
            return _packet(self.calls)

        def close(self) -> None:
            self.closed = True

    source = _Exploding()
    threaded = ThreadedFrameSource(source, idle_poll_sec=0.001)
    try:
        assert threaded.read_frame() is not None
        time.sleep(0.05)
        assert threaded.read_frame() is None, "抓屏崩溃后线程退出，主循环读到 None 走保护路径"
    finally:
        threaded.close()
