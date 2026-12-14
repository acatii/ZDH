"""血蓝条读取：只产出比例数据，不做任何决策。

失败一律返回 None（不猜值），由上层按失效处理。
"""

from __future__ import annotations

import cv2
import numpy as np

from capture.source import crop_roi
from core.contracts import FramePacket

BAR_MIN_COLUMN_FILL = 0.30
BAR_BLACK_MEAN_MAX = 8.0


def read_bar_ratio(
    frame: FramePacket,
    roi: tuple[int, int, int, int],
    target_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]],
) -> float | None:
    """按水平列统计目标色占比，返回 [0.0, 1.0]；ROI 无效或全黑遮挡返回 None。"""
    region = crop_roi(frame, roi[0], roi[1], roi[2], roi[3])
    if region.size == 0:
        return None
    if frame.is_black or float(region.mean()) <= BAR_BLACK_MEAN_MAX:
        return None

    lower, upper = target_hsv_range
    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array(lower, np.uint8), np.array(upper, np.uint8)) > 0
    if mask.shape[0] == 0:
        return None

    column_fill = mask.mean(axis=0)
    ratio = float((column_fill >= BAR_MIN_COLUMN_FILL).mean())
    return max(0.0, min(1.0, ratio))
