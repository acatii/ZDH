"""采集层验证：帧序列顺序、黑帧判定、边界裁剪、录像读取。"""

from __future__ import annotations

import time

import cv2
import numpy as np
import pytest

from capture.source import (
    FrameSource,
    MockFrameSource,
    VideoFileSource,
    crop_roi,
    is_black_image,
)
from core.contracts import FramePacket


def _frame(image: np.ndarray, is_black: bool = False) -> FramePacket:
    height, width = image.shape[:2]
    return FramePacket(
        frame_seq=1, captured_at=0.0, image=image, width=width, height=height, is_black=is_black
    )


def test_mock_source_yields_packets_in_order():
    frames = [np.full((8, 6, 3), 100, np.uint8), np.full((8, 6, 3), 120, np.uint8)]
    source = MockFrameSource(frames)

    first = source.read_frame()
    second = source.read_frame()

    assert first is not None and second is not None
    assert (first.frame_seq, second.frame_seq) == (1, 2)
    assert (first.width, first.height) == (6, 8)
    assert second.captured_at > 0.0
    assert source.read_frame() is None

    source.close()
    assert source.closed is True
    assert source.read_frame() is None


def test_mock_source_loop_restarts_sequence():
    source = MockFrameSource([np.zeros((4, 4, 3), np.uint8)], loop=True)
    assert source.read_frame().frame_seq == 1
    assert source.read_frame().frame_seq == 2


def test_mock_source_rejects_empty_sequence():
    with pytest.raises(ValueError):
        MockFrameSource([])


def test_black_frame_detection():
    assert is_black_image(np.zeros((10, 10, 3), np.uint8)) is True
    assert is_black_image(np.full((10, 10, 3), 200, np.uint8)) is False

    mostly_dark = np.zeros((10, 10, 3), np.uint8)
    mostly_dark[0, 0] = 255
    assert is_black_image(mostly_dark) is False


def test_black_detection_sampled_1080p_is_fast():
    black = np.zeros((1080, 1920, 3), np.uint8)
    textured = np.full((1080, 1920, 3), 90, np.uint8)
    textured[::7, ::7] = 30

    started = time.perf_counter()
    assert is_black_image(black) is True
    assert (time.perf_counter() - started) * 1000.0 < 5.0

    started = time.perf_counter()
    assert is_black_image(textured) is False
    assert (time.perf_counter() - started) * 1000.0 < 5.0


def test_crop_roi_clamps_out_of_bounds():
    frame = _frame(np.zeros((20, 30, 3), np.uint8))

    assert crop_roi(frame, 25, 15, 20, 20).shape == (5, 5, 3)
    assert crop_roi(frame, -5, -5, 10, 10).shape == (5, 5, 3)
    assert crop_roi(frame, 100, 100, 10, 10).size == 0
    assert crop_roi(frame, 0, 0, 0, 10).size == 0


def test_video_file_source_reads_frames(tmp_path):
    path = tmp_path / "clip.avi"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"MJPG"), 20.0, (32, 24))
    assert writer.isOpened()
    try:
        for value in (50, 120):
            writer.write(np.full((24, 32, 3), value, np.uint8))
    finally:
        writer.release()

    source = VideoFileSource(str(path))
    try:
        first = source.read_frame()
        assert first is not None
        assert (first.width, first.height, first.frame_seq) == (32, 24, 1)
    finally:
        source.close()


def test_video_file_source_missing_file_raises():
    with pytest.raises(RuntimeError):
        VideoFileSource("not_exists_123456.avi")


def test_frame_source_is_abstract():
    with pytest.raises(TypeError):
        FrameSource()  # type: ignore[abstract]
