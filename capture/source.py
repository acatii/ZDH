"""采集层：只负责把画面变成 FramePacket，不做任何识别或决策。

两条实现：本地录像回放（离线标定/回放测试）与 Mock 源（单元测试）。
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from collections.abc import Sequence

import cv2
import numpy as np

from core.contracts import FramePacket

BLACK_FRAME_MEAN_MAX = 8.0
BLACK_FRAME_STD_MAX = 6.0
BLACK_SAMPLE_STRIDE = 8


def is_black_image(image: np.ndarray) -> bool:
    """全黑帧判定：隔行隔列抽样后看均值与标准差，避免 1080p 全量浮点分配。

    大图按固定步长抽样（小尺寸测试图保持全量判定以保证单测精确）。
    """
    if image.size == 0:
        return True
    height, width = image.shape[:2]
    stride = BLACK_SAMPLE_STRIDE if height >= 64 and width >= 64 else 1
    sampled = image[::stride, ::stride]
    gray = sampled if sampled.ndim == 2 else sampled.mean(axis=2)
    return float(gray.mean()) <= BLACK_FRAME_MEAN_MAX and float(gray.std()) <= BLACK_FRAME_STD_MAX


class FrameSource(ABC):
    """采集源抽象：上层只认 read_frame / close。"""

    @abstractmethod
    def read_frame(self) -> FramePacket | None:
        """读取一帧；源已耗尽或读失败时返回 None。"""

    @abstractmethod
    def close(self) -> None:
        """释放底层资源。"""


class VideoFileSource(FrameSource):
    """本地录像回放源（如 083003 / 085230 / 125914 录制文件）。"""

    def __init__(self, path: str, loop: bool = False) -> None:
        self._path = path
        self._loop = loop
        self._frame_seq = 0
        self._capture = cv2.VideoCapture(path)
        if not self._capture.isOpened():
            raise RuntimeError(f"无法打开录像文件：{path}")

    def read_frame(self) -> FramePacket | None:
        ok, image = self._capture.read()
        if not ok and self._loop:
            self._capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, image = self._capture.read()
        if not ok:
            return None
        self._frame_seq += 1
        height, width = image.shape[:2]
        return FramePacket(
            frame_seq=self._frame_seq,
            captured_at=time.monotonic(),
            image=image,
            width=width,
            height=height,
            is_black=is_black_image(image),
        )

    def close(self) -> None:
        self._capture.release()


class MockFrameSource(FrameSource):
    """按预设帧序列吐出 FramePacket，供单元测试与沙盒仿真使用。"""

    def __init__(self, frames: Sequence[np.ndarray], loop: bool = False) -> None:
        if len(frames) == 0:
            raise ValueError("帧序列不得为空")
        self._frames = [np.asarray(frame) for frame in frames]
        self._loop = loop
        self._index = 0
        self._frame_seq = 0
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def read_frame(self) -> FramePacket | None:
        if self._closed:
            return None
        if self._index >= len(self._frames):
            if not self._loop:
                return None
            self._index = 0
        image = self._frames[self._index]
        self._index += 1
        self._frame_seq += 1
        height, width = image.shape[:2]
        return FramePacket(
            frame_seq=self._frame_seq,
            captured_at=time.monotonic(),
            image=image,
            width=width,
            height=height,
            is_black=is_black_image(image),
        )

    def close(self) -> None:
        self._closed = True


def crop_roi(frame: FramePacket, x: int, y: int, w: int, h: int) -> np.ndarray:
    """按矩形裁剪画面，自动做边界夹取；完全越界时返回空数组（调用方须显式处理）。"""
    image = frame.image
    height, width = image.shape[:2]
    x1 = max(0, int(x))
    y1 = max(0, int(y))
    x2 = min(width, int(x) + max(0, int(w)))
    y2 = min(height, int(y) + max(0, int(h)))
    if x2 <= x1 or y2 <= y1:
        return image[0:0, 0:0]
    return image[y1:y2, x1:x2]
