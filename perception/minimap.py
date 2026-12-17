"""小地图感知：白框定位 + 描边剥离 + 黄点模板追踪。

本模块只产出几何观测（DetectionBox），严禁出现任何寻路、打怪或按键决策。
定位失败一律显式返回 None，绝不返回猜测坐标。
"""

from __future__ import annotations

import logging
import math

import cv2
import numpy as np

from core.contracts import DetectionBox, FramePacket

logger = logging.getLogger(__name__)

# ================= 白框定位常量（写死） =================
WHITE_MIN_VALUE = 245
WHITE_MAX_SAT = 30
WHITE_SEARCH_RATIO = 0.5
WHITE_MIN_H_RUN = 80
WHITE_MIN_V_RUN = 60
WHITE_LINE_MERGE_GAP = 4
TOUCH_EDGE_RATIO = 0.97
SOLID_RUN_RATIO = 0.80
WHITE_MIN_SIDE = 40
WHITE_MAX_SIDE = 600
WHITE_MAX_ASPECT = 1.8
WHITE_MIN_EDGE_FRACTION = 0.90
WHITE_DARK_GRAY_MAX = 110
WHITE_MIN_DARK_FRACTION = 0.35
MIN_ROW_DARK = 0.25
MAX_GAP_ROWS = 3
MIN_BAND_RATIO = 0.18
PEEL_LIGHT_MEAN = 200.0
PEEL_SUSTAIN = 2
CONTENT_INSET_X_RATIO = 5 / 134
CONTENT_INSET_Y_RATIO = 1 / 87
WHITE_FAST_PATH_PAD = 8

# ================= 黄点追踪常量 =================
DOT_HSV_LOWER = (20, 120, 170)
DOT_HSV_UPPER = (38, 255, 255)
DOT_MIN_AREA = 4
DOT_MAX_AREA = 400
DOT_MIN_SOLIDITY = 0.5
#: 玩家黄点近似方形（6x6）；地图里的黄色树叶等装饰常呈 5x3 细长条，收紧长宽比先排除
DOT_MAX_ASPECT = 1.5
DOT_SEARCH_RADIUS = 20
DOT_MATCH_SCORE = 0.92
DOT_TEMPLATE_PAD = 2
DOT_CONFIRM_FRAMES = 2
DOT_RELOCK_MISSES = 3
DOT_DISTANCE_PENALTY = 0.20

# ================= 滚动小地图配准常量 =================
SCROLL_MIN_CONFIDENCE = 0.65
SCROLL_LOCAL_RADIUS = 24
SCROLL_DOT_SAT_MIN = 110
SCROLL_DOT_VALUE_MIN = 150
SCROLL_DOT_BLUR_KSIZE = 5
SCROLL_MIN_TEMPLATE_STD = 3.0


def suppress_highlight_dots(image: np.ndarray) -> np.ndarray:
    """用局部背景中值覆盖高饱和度高亮小点（黄/红/蓝角色点），避免干扰地形配准。"""
    if image.ndim != 3 or image.size == 0:
        return image
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = (hsv[:, :, 1] >= SCROLL_DOT_SAT_MIN) & (hsv[:, :, 2] >= SCROLL_DOT_VALUE_MIN)
    if not bool(mask.any()):
        return image
    background = cv2.medianBlur(image, SCROLL_DOT_BLUR_KSIZE)
    filled = image.copy()
    filled[mask] = background[mask]
    return filled


class MinimapScrollTracker:
    """滚动小地图背景配准：在完整地图图上定位当前视口左上角 (scroll_x, scroll_y)。"""

    def __init__(
        self,
        full_map_image: np.ndarray,
        min_confidence: float = SCROLL_MIN_CONFIDENCE,
        local_radius: int = SCROLL_LOCAL_RADIUS,
    ) -> None:
        image = np.asarray(full_map_image)
        if image.ndim != 3 or image.size == 0:
            raise ValueError("完整小地图必须是非空彩色图")
        if not 0.0 < min_confidence <= 1.0:
            raise ValueError(f"配准置信度阈值必须落在 (0, 1]：{min_confidence}")
        if local_radius < 0:
            raise ValueError(f"局部搜索半径不得为负：{local_radius}")
        self._full = image
        self._full_suppressed = suppress_highlight_dots(image)
        self._min_confidence = float(min_confidence)
        self._local_radius = int(local_radius)
        self._last_scroll: tuple[int, int] | None = None

    @property
    def full_size(self) -> tuple[int, int]:
        """完整小地图尺寸 (w, h)。"""
        height, width = self._full.shape[:2]
        return (width, height)

    def reset(self) -> None:
        self._last_scroll = None

    def locate(self, viewport: np.ndarray) -> tuple[int, int] | None:
        view = np.asarray(viewport)
        if view.ndim != 3 or view.size == 0:
            return None
        full_h, full_w = self._full.shape[:2]
        view_h, view_w = view.shape[:2]
        if view_h > full_h or view_w > full_w:
            return None

        template = suppress_highlight_dots(view)
        # 纯色/近乎纯色的视口没有任何地形信息，直接判失败，避免误配到任意位置
        if float(cv2.cvtColor(template, cv2.COLOR_BGR2GRAY).std()) < SCROLL_MIN_TEMPLATE_STD:
            self._last_scroll = None
            return None
        if self._last_scroll is not None:
            local = self._match_local(template)
            if local is not None:
                self._last_scroll = local
                return local

        full = self._match_region(self._full_suppressed, template, (0, 0))
        if full is None:
            self._last_scroll = None
            return None
        self._last_scroll = full
        return full

    def _match_local(self, template: np.ndarray) -> tuple[int, int] | None:
        assert self._last_scroll is not None
        last_x, last_y = self._last_scroll
        full_h, full_w = self._full.shape[:2]
        view_h, view_w = template.shape[:2]
        radius = self._local_radius
        rx1 = max(0, last_x - radius)
        ry1 = max(0, last_y - radius)
        rx2 = min(full_w, last_x + view_w + radius)
        ry2 = min(full_h, last_y + view_h + radius)
        crop = self._full_suppressed[ry1:ry2, rx1:rx2]
        if crop.shape[0] < view_h or crop.shape[1] < view_w:
            return None
        return self._match_region(crop, template, (rx1, ry1))

    def _match_region(
        self, region: np.ndarray, template: np.ndarray, offset: tuple[int, int]
    ) -> tuple[int, int] | None:
        if region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
            return None
        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(result)
        if float(max_val) < self._min_confidence:
            return None
        ox, oy = offset
        return (int(max_loc[0]) + ox, int(max_loc[1]) + oy)


def _longest_run(flags: np.ndarray) -> int:
    """布尔序列中最长连续 True 的长度。"""
    best = 0
    current = 0
    for value in flags:
        if value:
            current += 1
            best = max(best, current)
        else:
            current = 0
    return best


def _box_center(box: tuple[int, int, int, int]) -> tuple[float, float]:
    x1, y1, x2, y2 = box
    return (x1 + x2) / 2.0, (y1 + y2) / 2.0


def _box_area(box: tuple[int, int, int, int]) -> int:
    x1, y1, x2, y2 = box
    return max(0, x2 - x1) * max(0, y2 - y1)


class WhiteFrameDetector:
    """在固定搜索区内定位小地图白框，剥离浅色描边后给出内容区。

    search_roi 为 (x, y, w, h)，未传时默认左上 WHITE_SEARCH_RATIO 象限。
    已锁框时先用白框外扩小邻域做快路径验证，命中即复用，避免全区域形态学。
    """

    def __init__(self, search_roi: tuple[int, int, int, int] | None = None) -> None:
        if search_roi is not None and (search_roi[2] <= 0 or search_roi[3] <= 0):
            raise ValueError(f"小地图搜索区宽高必须为正：{search_roi}")
        self._search_roi = search_roi
        self._last_frame_box: tuple[int, int, int, int] | None = None
        self._last_box: tuple[int, int, int, int] | None = None

    def reset(self) -> None:
        self._last_frame_box = None
        self._last_box = None

    def detect(self, frame: FramePacket) -> DetectionBox | None:
        if frame.is_black or frame.image.size == 0:
            logger.warning("白框定位跳过：全黑帧 seq=%s", frame.frame_seq)
            return None

        image = frame.image
        height, width = image.shape[:2]

        fast = self._fast_path(image, width, height)
        if fast is not None:
            return fast

        rx, ry, roi_w, roi_h = self._search_rect(width, height)
        roi = image[ry:ry + roi_h, rx:rx + roi_w]
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        white_mask = (
            (hsv[:, :, 2] >= WHITE_MIN_VALUE) & (hsv[:, :, 1] <= WHITE_MAX_SAT)
        ).astype(np.uint8)

        found = self._find_frame_box(white_mask, gray, roi_w, roi_h)
        if found is None:
            return self._reuse_last(white_mask, gray, (rx, ry))

        box, edge_fraction = found
        content = self._content_rect(gray, box)
        if content is None:
            logger.warning("白框已定位但内容区抽取失败，box=%s", box)
            return self._reuse_last(white_mask, gray, (rx, ry))

        self._last_frame_box = (box[0] + rx, box[1] + ry, box[2] + rx, box[3] + ry)
        self._last_box = (content[0] + rx, content[1] + ry, content[2] + rx, content[3] + ry)
        x1, y1, x2, y2 = self._last_box
        return DetectionBox(
            label="minimap_frame",
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            confidence=float(edge_fraction),
            source="white_frame",
        )

    def _search_rect(self, width: int, height: int) -> tuple[int, int, int, int]:
        """解析固定搜索区，越界时裁剪到画面范围内。"""
        if self._search_roi is None:
            return (0, 0, max(1, int(width * WHITE_SEARCH_RATIO)), max(1, int(height * WHITE_SEARCH_RATIO)))
        x, y, w, h = self._search_roi
        x = min(max(0, int(x)), max(0, width - 1))
        y = min(max(0, int(y)), max(0, height - 1))
        w = min(max(1, int(w)), width - x)
        h = min(max(1, int(h)), height - y)
        return (x, y, w, h)

    def _fast_path(self, image: np.ndarray, width: int, height: int) -> DetectionBox | None:
        """已锁框快路径：只裁白框外扩小邻域验证四边白度与深色画布带。"""
        if self._last_frame_box is None or self._last_box is None:
            return None
        fx1, fy1, fx2, fy2 = self._last_frame_box
        pad = WHITE_FAST_PATH_PAD
        rx1 = max(0, fx1 - pad)
        ry1 = max(0, fy1 - pad)
        rx2 = min(width, fx2 + pad)
        ry2 = min(height, fy2 + pad)
        patch = image[ry1:ry2, rx1:rx2]
        if patch.size == 0:
            return None

        gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        white_mask = (
            (hsv[:, :, 2] >= WHITE_MIN_VALUE) & (hsv[:, :, 1] <= WHITE_MAX_SAT)
        ).astype(np.uint8)
        local = (fx1 - rx1, fy1 - ry1, fx2 - rx1, fy2 - ry1)

        edge_fraction = self._edge_fraction(white_mask, local)
        dark_fraction = self._dark_fraction(gray, local)
        if edge_fraction < WHITE_MIN_EDGE_FRACTION or dark_fraction < WHITE_MIN_DARK_FRACTION:
            return None

        logger.debug("白框快路径命中（edge=%.2f dark=%.2f）", edge_fraction, dark_fraction)
        x1, y1, x2, y2 = self._last_box
        return DetectionBox(
            label="minimap_frame",
            x1=x1,
            y1=y1,
            x2=x2,
            y2=y2,
            confidence=float(min(edge_fraction, dark_fraction)),
            source="white_frame_reuse",
        )

    # ---------------- 框线搜索 ----------------

    def _find_frame_box(
        self,
        white_mask: np.ndarray,
        gray: np.ndarray,
        roi_w: int,
        roi_h: int,
    ) -> tuple[tuple[int, int, int, int], float] | None:
        if cv2.countNonZero(white_mask) == 0:
            return None

        h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (WHITE_MIN_H_RUN, 1))
        v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, WHITE_MIN_V_RUN))
        horizontal = cv2.morphologyEx(white_mask, cv2.MORPH_OPEN, h_kernel)
        vertical = cv2.morphologyEx(white_mask, cv2.MORPH_OPEN, v_kernel)

        segments = self._component_boxes(horizontal, WHITE_MIN_H_RUN, 1)
        segments += self._component_boxes(vertical, 1, WHITE_MIN_V_RUN)
        if not segments:
            return None

        merged = self._merge_boxes(segments, WHITE_LINE_MERGE_GAP)
        best: tuple[tuple[int, int, int, int], float] | None = None
        for box in merged:
            validated = self._validate_candidate(box, white_mask, gray, roi_w, roi_h)
            if validated is None:
                continue
            if best is None or _box_area(validated[0]) > _box_area(best[0]):
                best = validated
        return best

    @staticmethod
    def _component_boxes(mask: np.ndarray, min_w: int, min_h: int) -> list[tuple[int, int, int, int]]:
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        boxes: list[tuple[int, int, int, int]] = []
        for index in range(1, count):
            x, y, w, h, _area = stats[index]
            if w >= min_w and h >= min_h:
                boxes.append((int(x), int(y), int(x + w), int(y + h)))
        return boxes

    def _merge_boxes(
        self, boxes: list[tuple[int, int, int, int]], gap: int
    ) -> list[tuple[int, int, int, int]]:
        pending = list(boxes)
        merged: list[tuple[int, int, int, int]] = []
        while pending:
            current = pending.pop()
            changed = True
            while changed:
                changed = False
                for other in list(pending):
                    if self._gap_close(current, other, gap):
                        current = (
                            min(current[0], other[0]),
                            min(current[1], other[1]),
                            max(current[2], other[2]),
                            max(current[3], other[3]),
                        )
                        pending.remove(other)
                        changed = True
            merged.append(current)
        return merged

    @staticmethod
    def _gap_close(
        first: tuple[int, int, int, int], second: tuple[int, int, int, int], gap: int
    ) -> bool:
        ax1, ay1, ax2, ay2 = first
        bx1, by1, bx2, by2 = second
        if ax1 > bx2 + gap or bx1 > ax2 + gap:
            return False
        if ay1 > by2 + gap or by1 > ay2 + gap:
            return False
        return True

    @staticmethod
    def _snap_box(
        box: tuple[int, int, int, int], white_mask: np.ndarray, tolerance: int = 2
    ) -> tuple[int, int, int, int]:
        """把合并框的四边吸附到最白的行/列（形态学开预算会带来 1~2px 偏移）。"""
        x1, y1, x2, y2 = box
        height, width = white_mask.shape[:2]
        xa, xb = max(0, x1), min(width, max(x1 + 1, x2))
        ya, yb = max(0, y1), min(height, max(y1 + 1, y2))

        def best_row(target: int) -> int:
            best = target
            best_score = -1.0
            for row in range(max(0, target - tolerance), min(height, target + tolerance + 1)):
                score = float(white_mask[row, xa:xb].mean())
                if score > best_score:
                    best_score, best = score, row
            return best

        def best_col(target: int) -> int:
            best = target
            best_score = -1.0
            for col in range(max(0, target - tolerance), min(width, target + tolerance + 1)):
                score = float(white_mask[ya:yb, col].mean())
                if score > best_score:
                    best_score, best = score, col
            return best

        top = best_row(y1)
        bottom = best_row(min(height - 1, y2 - 1)) + 1
        left = best_col(x1)
        right = best_col(min(width - 1, x2 - 1)) + 1
        return (left, top, right, bottom)

    def _validate_candidate(
        self,
        box: tuple[int, int, int, int],
        white_mask: np.ndarray,
        gray: np.ndarray,
        quadrant_w: int,
        quadrant_h: int,
    ) -> tuple[tuple[int, int, int, int], float] | None:
        box = self._snap_box(box, white_mask)
        x1, y1, x2, y2 = box
        side_w = x2 - x1
        side_h = y2 - y1

        # 触边剔除：被搜索象限裁断的线、横跨近整幅画面的线都不是小地图边框
        if x1 <= 0 or y1 <= 0 or x2 >= quadrant_w - 1 or y2 >= quadrant_h - 1:
            return None
        if side_w >= quadrant_w * TOUCH_EDGE_RATIO or side_h >= quadrant_h * TOUCH_EDGE_RATIO:
            return None

        if side_w < WHITE_MIN_SIDE or side_h < WHITE_MIN_SIDE:
            return None
        if side_w > WHITE_MAX_SIDE or side_h > WHITE_MAX_SIDE:
            return None
        if max(side_w, side_h) / float(min(side_w, side_h)) > WHITE_MAX_ASPECT:
            return None

        # 四边白占比 + 实线占比（box 的 x2/y2 为开区间，故取 x2-1 / y2-1）
        sides = (
            white_mask[y1, x1:x2],
            white_mask[y2 - 1, x1:x2],
            white_mask[y1:y2, x1],
            white_mask[y1:y2, x2 - 1],
        )
        fractions = [float(side.mean()) for side in sides if side.size > 0]
        if len(fractions) < 4:
            return None
        edge_fraction = min(fractions)
        if edge_fraction < WHITE_MIN_EDGE_FRACTION:
            return None
        for side in sides:
            if _longest_run(side) < SOLID_RUN_RATIO * side.size:
                return None

        # 深色画布带验证
        inner = gray[y1 + 1:y2 - 1, x1 + 1:x2 - 1]
        if inner.size == 0:
            return None
        dark = inner <= WHITE_DARK_GRAY_MAX
        if float(dark.mean()) < WHITE_MIN_DARK_FRACTION:
            return None
        band = self._largest_band(dark.mean(axis=1))
        if band is None:
            return None
        if (band[1] - band[0] + 1) / float(side_h) < MIN_BAND_RATIO:
            return None

        return box, edge_fraction

    @staticmethod
    def _largest_band(row_dark: np.ndarray) -> tuple[int, int] | None:
        best: tuple[int, int] | None = None
        start: int | None = None
        last_true = -1
        for index, value in enumerate(row_dark):
            if value >= MIN_ROW_DARK:
                if start is None:
                    start = index
                last_true = index
            elif start is not None and index - last_true > MAX_GAP_ROWS:
                if best is None or last_true - start > best[1] - best[0]:
                    best = (start, last_true)
                start = None
        if start is not None and (best is None or last_true - start > best[1] - best[0]):
            best = (start, last_true)
        return best

    # ---------------- 内容区抽取 ----------------

    def _content_rect(
        self, gray: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int] | None:
        peeled = self._peel(gray, box)
        px1, py1, px2, py2 = peeled
        width = px2 - px1
        height = py2 - py1
        if width <= 2 or height <= 2:
            return None

        # WingsMS 等带标题栏的小地图面板：画布只占面板下部的一条深色横带，
        # 按整体比例内缩会把标题栏算进内容区，必须先定位深色画布带。
        band_rect = self._dark_band_rect(gray, peeled)
        if band_rect is not None:
            band_height = band_rect[3] - band_rect[1]
            if band_height <= height * 0.75:
                return band_rect

        # 次选：按小地图比例内缩（无标题栏的经典小地图）
        inset_x = int(round(width * CONTENT_INSET_X_RATIO))
        inset_y = int(round(height * CONTENT_INSET_Y_RATIO))
        inset = (px1 + inset_x, py1 + inset_y, px2 - inset_x, py2 - inset_y)
        if self._dark_enough(gray, inset):
            return inset

        if band_rect is not None:
            return band_rect

        # 末选：最大暗连通域
        return self._largest_dark_component(gray, peeled)

    def _peel(
        self, gray: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int]:
        """仅当外层均值 >= PEEL_LIGHT_MEAN 时剥离浅色描边：先上下，后左右。"""
        x1, y1, x2, y2 = box
        if self._ring_mean(gray, box) < PEEL_LIGHT_MEAN:
            return box

        while y2 - y1 > 4 and gray[y1:y1 + PEEL_SUSTAIN, x1:x2].mean() >= PEEL_LIGHT_MEAN:
            y1 += PEEL_SUSTAIN
        while y2 - y1 > 4 and gray[y2 - PEEL_SUSTAIN:y2, x1:x2].mean() >= PEEL_LIGHT_MEAN:
            y2 -= PEEL_SUSTAIN
        while x2 - x1 > 4 and gray[y1:y2, x1:x1 + PEEL_SUSTAIN].mean() >= PEEL_LIGHT_MEAN:
            x1 += PEEL_SUSTAIN
        while x2 - x1 > 4 and gray[y1:y2, x2 - PEEL_SUSTAIN:x2].mean() >= PEEL_LIGHT_MEAN:
            x2 -= PEEL_SUSTAIN
        return (x1, y1, x2, y2)

    @staticmethod
    def _ring_mean(gray: np.ndarray, box: tuple[int, int, int, int]) -> float:
        x1, y1, x2, y2 = box
        ring = np.concatenate(
            (
                gray[y1, x1:x2].ravel(),
                gray[y2 - 1, x1:x2].ravel(),
                gray[y1:y2, x1].ravel(),
                gray[y1:y2, x2 - 1].ravel(),
            )
        )
        if ring.size == 0:
            return 0.0
        return float(ring.mean())

    @staticmethod
    def _dark_enough(gray: np.ndarray, box: tuple[int, int, int, int]) -> bool:
        x1, y1, x2, y2 = box
        region = gray[y1:y2, x1:x2]
        if region.size == 0:
            return False
        return float((region <= WHITE_DARK_GRAY_MAX).mean()) >= WHITE_MIN_DARK_FRACTION

    def _dark_band_rect(
        self, gray: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int] | None:
        x1, y1, x2, y2 = box
        inner = gray[y1 + 1:y2 - 1, x1 + 1:x2 - 1]
        if inner.size == 0:
            return None
        dark = inner <= WHITE_DARK_GRAY_MAX
        band = self._largest_band(dark.mean(axis=1))
        if band is None:
            return None
        band_height = band[1] - band[0] + 1
        if band_height / float(y2 - y1) < MIN_BAND_RATIO:
            return None
        # 再按列裁到画布真实左右边界，排除面板白边/标题栏左右留白
        cols = self._largest_band(dark[band[0]:band[1] + 1].mean(axis=0))
        if cols is None:
            return None
        col_width = cols[1] - cols[0] + 1
        if col_width / float(x2 - x1) < MIN_BAND_RATIO:
            return None
        rect = (
            x1 + 1 + cols[0],
            y1 + 1 + band[0],
            x1 + 1 + cols[1] + 1,
            y1 + 1 + band[1] + 1,
        )
        return rect if self._dark_enough(gray, rect) else None

    def _largest_dark_component(
        self, gray: np.ndarray, box: tuple[int, int, int, int]
    ) -> tuple[int, int, int, int] | None:
        x1, y1, x2, y2 = box
        region = gray[y1:y2, x1:x2]
        if region.size == 0:
            return None
        mask = (region <= WHITE_DARK_GRAY_MAX).astype(np.uint8)
        if cv2.countNonZero(mask) < 16:
            return None
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        best: tuple[int, int, int, int, int] | None = None
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if area < 16:
                continue
            if best is None or area > best[4]:
                best = (int(x), int(y), int(w), int(h), int(area))
        if best is None:
            return None
        return (x1 + best[0], y1 + best[1], x1 + best[0] + best[2], y1 + best[1] + best[3])

    # ---------------- 失效与复用 ----------------

    def _reuse_last(
        self,
        white_mask: np.ndarray,
        gray: np.ndarray,
        offset: tuple[int, int] = (0, 0),
    ) -> DetectionBox | None:
        if self._last_frame_box is None or self._last_box is None:
            return None
        ox, oy = offset
        fx1, fy1, fx2, fy2 = self._last_frame_box
        frame_box = (fx1 - ox, fy1 - oy, fx2 - ox, fy2 - oy)
        mask_h, mask_w = white_mask.shape[:2]
        if frame_box[0] < 0 or frame_box[1] < 0 or frame_box[2] > mask_w or frame_box[3] > mask_h:
            self._last_frame_box = None
            self._last_box = None
            logger.warning("上一帧白框已不在当前搜索区内，已显式置失效")
            return None
        edge_fraction = self._edge_fraction(white_mask, frame_box)
        dark_fraction = self._dark_fraction(gray, frame_box)
        if edge_fraction >= WHITE_MIN_EDGE_FRACTION and dark_fraction >= WHITE_MIN_DARK_FRACTION:
            logger.debug(
                "白框本帧未检出，复用上一帧内容区（edge=%.2f dark=%.2f）", edge_fraction, dark_fraction
            )
            x1, y1, x2, y2 = self._last_box
            return DetectionBox(
                label="minimap_frame",
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
                confidence=float(min(edge_fraction, dark_fraction)),
                source="white_frame_reuse",
            )
        self._last_frame_box = None
        self._last_box = None
        logger.warning(
            "白框彻底丢失（edge=%.2f dark=%.2f），已显式置失效", edge_fraction, dark_fraction
        )
        return None

    @staticmethod
    def _edge_fraction(white_mask: np.ndarray, box: tuple[int, int, int, int]) -> float:
        x1, y1, x2, y2 = box
        sides = (
            white_mask[y1, x1:x2],
            white_mask[y2 - 1, x1:x2],
            white_mask[y1:y2, x1],
            white_mask[y1:y2, x2 - 1],
        )
        fractions = [float(side.mean()) for side in sides if side.size > 0]
        return min(fractions) if fractions else 0.0

    @staticmethod
    def _dark_fraction(gray: np.ndarray, box: tuple[int, int, int, int]) -> float:
        x1, y1, x2, y2 = box
        region = gray[y1:y2, x1:x2]
        if region.size == 0:
            return 0.0
        return float((region <= WHITE_DARK_GRAY_MAX).mean())


class YellowDotTracker:
    """黄点追踪：时间维度鉴伪（多黄色装饰物干扰）+ 模板匹配 + 不逐帧更新模板。"""

    def __init__(
        self,
        min_score: float = DOT_MATCH_SCORE,
        search_radius: int = DOT_SEARCH_RADIUS,
        relock_misses: int = DOT_RELOCK_MISSES,
        confirm_frames: int = DOT_CONFIRM_FRAMES,
        distance_penalty: float = DOT_DISTANCE_PENALTY,
    ) -> None:
        if not 0.0 < min_score <= 1.0:
            raise ValueError("min_score 必须落在 (0, 1]")
        if search_radius <= 0 or confirm_frames <= 0 or relock_misses <= 0:
            raise ValueError("搜索半径与确认/重锚帧数必须为正")
        self._min_score = min_score
        self._search_radius = search_radius
        self._relock_misses = relock_misses
        self._confirm_frames = confirm_frames
        self._distance_penalty = distance_penalty

        self._template: np.ndarray | None = None
        self._template_mask: np.ndarray | None = None
        self._center: tuple[float, float] | None = None
        self._miss_count = 0
        self._pending: list[tuple[tuple[int, int, int, int], tuple[float, float], int]] | None = None

    def reset(self) -> None:
        """重锚前调用：清空模板与所有历史，下一帧重新鉴伪锁定。"""
        self._template = None
        self._template_mask = None
        self._center = None
        self._miss_count = 0
        self._pending = None

    def update(self, frame: FramePacket, roi: tuple[int, int, int, int] | None = None) -> DetectionBox | None:
        """返回本帧黄点框；无可靠观测时返回 None（不做位置猜测）。"""
        if frame.is_black or frame.image.size == 0:
            self._miss_count += 1
            logger.warning("黄点追踪跳过：全黑帧 seq=%s", frame.frame_seq)
            return None

        image = frame.image
        offset_x = 0
        offset_y = 0
        if roi is not None:
            image = image[roi[1]:roi[1] + roi[3], roi[0]:roi[0] + roi[2]]
            offset_x, offset_y = int(roi[0]), int(roi[1])
            if image.size == 0:
                logger.warning("黄点追踪 ROI 无效：%s", roi)
                return None

        candidates = self._find_candidates(image)

        if self._template is None:
            locked = None
            if self._center is not None:
                locked = self._fallback_by_radius(candidates)
            if locked is None:
                locked = self._lock_candidate(candidates)
            if locked is None:
                return None
            self._cache_template(image, locked)
            return self._to_box(locked, offset_x, offset_y, 1.0, "minimap_dot_lock")

        matched = self._match_template(image)
        if matched is not None:
            box, score = matched
            self._miss_count = 0
            self._center = _box_center(box)
            return self._to_box(box, offset_x, offset_y, score, "minimap_dot")

        self._miss_count += 1
        if self._miss_count >= self._relock_misses:
            relocked = self._relock(candidates)
            if relocked is not None:
                self._cache_template(image, relocked)
                self._miss_count = 0
                logger.info("黄点连续低分，已通过质检重新缓存模板")
                return self._to_box(relocked, offset_x, offset_y, 1.0, "minimap_dot_relock")
        logger.debug("黄点匹配失败：连续 miss=%d", self._miss_count)
        return None

    # ---------------- 候选提取 ----------------

    @staticmethod
    def _find_candidates(image: np.ndarray) -> list[tuple[tuple[int, int, int, int], float, int]]:
        hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(
            hsv, np.array(DOT_HSV_LOWER, np.uint8), np.array(DOT_HSV_UPPER, np.uint8)
        )
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((2, 2), np.uint8))
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)

        candidates: list[tuple[tuple[int, int, int, int], float, int]] = []
        for index in range(1, count):
            x, y, w, h, area = stats[index]
            if area < DOT_MIN_AREA or area > DOT_MAX_AREA:
                continue
            if w <= 0 or h <= 0:
                continue
            solidity = float(area) / float(w * h)
            if solidity < DOT_MIN_SOLIDITY:
                continue
            if max(w, h) / float(min(w, h)) > DOT_MAX_ASPECT:
                continue
            candidates.append(((int(x), int(y), int(x + w), int(y + h)), solidity, int(area)))
        return candidates

    # ---------------- 首锁 / 重锚 ----------------

    def _lock_candidate(
        self, candidates: list[tuple[tuple[int, int, int, int], float, int]]
    ) -> tuple[int, int, int, int] | None:
        if not candidates:
            return None
        if len(candidates) == 1:
            self._pending = None
            return candidates[0][0]

        # 多候选：逐候选维护"连续出现 + 发生位移"计数，只有持续运动的那个才允许锁定
        current = [(box, _box_center(box)) for box, _solidity, _area in candidates]
        updated: list[tuple[tuple[int, int, int, int], tuple[float, float], int]] = []
        for box, center in current:
            count = 1
            moving = False
            for _pending_box, pending_center, pending_count in self._pending or []:
                distance = math.hypot(center[0] - pending_center[0], center[1] - pending_center[1])
                if 1.0 <= distance <= self._search_radius:
                    count = pending_count + 1
                    moving = True
                    break
            updated.append((box, center, count))
            if moving and count >= self._confirm_frames:
                self._pending = None
                return box

        self._pending = updated
        logger.debug("黄点多候选（%d 个），挂起鉴伪等待运动确认", len(candidates))
        return None

    def _fallback_by_radius(
        self, candidates: list[tuple[tuple[int, int, int, int], float, int]]
    ) -> tuple[int, int, int, int] | None:
        """无模板时退回 20px 距离门控。"""
        if self._center is None:
            return None
        best: tuple[float, tuple[int, int, int, int]] | None = None
        for box, _solidity, _area in candidates:
            center = _box_center(box)
            distance = math.hypot(center[0] - self._center[0], center[1] - self._center[1])
            if distance > self._search_radius:
                continue
            if best is None or distance < best[0]:
                best = (distance, box)
        return best[1] if best is not None else None

    def _relock(
        self, candidates: list[tuple[tuple[int, int, int, int], float, int]]
    ) -> tuple[int, int, int, int] | None:
        """连续低分后才允许重缓存，且新候选必须通过面积/方正度/实心度准入。"""
        if self._center is None:
            return None
        best: tuple[float, tuple[int, int, int, int]] | None = None
        for box, solidity, area in candidates:
            if solidity < DOT_MIN_SOLIDITY or not DOT_MIN_AREA <= area <= DOT_MAX_AREA:
                continue
            center = _box_center(box)
            distance = math.hypot(center[0] - self._center[0], center[1] - self._center[1])
            if distance > self._search_radius * 2:
                continue
            if best is None or distance < best[0]:
                best = (distance, box)
        return best[1] if best is not None else None

    # ---------------- 模板缓存与匹配 ----------------

    def _cache_template(self, image: np.ndarray, box: tuple[int, int, int, int]) -> None:
        x1, y1, x2, y2 = box
        height, width = image.shape[:2]
        tx1 = max(0, int(x1) - DOT_TEMPLATE_PAD)
        ty1 = max(0, int(y1) - DOT_TEMPLATE_PAD)
        tx2 = min(width, int(x2) + DOT_TEMPLATE_PAD)
        ty2 = min(height, int(y2) + DOT_TEMPLATE_PAD)
        if tx2 - tx1 < 2 or ty2 - ty1 < 2:
            return

        patch = image[ty1:ty2, tx1:tx2].copy()
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(
            hsv, np.array(DOT_HSV_LOWER, np.uint8), np.array(DOT_HSV_UPPER, np.uint8)
        )
        if cv2.countNonZero(mask) == 0:
            mask = np.full(patch.shape[:2], 255, np.uint8)

        self._template = patch
        self._template_mask = mask
        self._center = _box_center(box)

    def _match_template(self, image: np.ndarray) -> tuple[tuple[int, int, int, int], float] | None:
        if self._template is None or self._template_mask is None or self._center is None:
            return None
        template_h, template_w = self._template.shape[:2]
        center_x, center_y = self._center
        radius = self._search_radius

        x_start = int(max(0, center_x - radius - template_w / 2.0))
        y_start = int(max(0, center_y - radius - template_h / 2.0))
        x_end = int(min(image.shape[1], center_x + radius + template_w / 2.0 + 2))
        y_end = int(min(image.shape[0], center_y + radius + template_h / 2.0 + 2))
        region = image[y_start:y_end, x_start:x_end]
        if region.shape[0] < template_h or region.shape[1] < template_w:
            return None

        result = cv2.matchTemplate(
            region, self._template, cv2.TM_CCORR_NORMED, mask=self._template_mask
        )
        ys, xs = np.where(result >= self._min_score)
        if len(xs) == 0:
            return None

        best: tuple[tuple[int, int, int, int], float, float] | None = None
        for xx, yy in zip(xs.tolist(), ys.tolist()):
            score = float(result[yy, xx])
            box = (
                x_start + int(xx),
                y_start + int(yy),
                x_start + int(xx) + template_w,
                y_start + int(yy) + template_h,
            )
            center = _box_center(box)
            distance = math.hypot(center[0] - center_x, center[1] - center_y)
            if distance > radius:
                continue
            adjusted = score - distance / float(radius) * self._distance_penalty
            if best is None or adjusted > best[2]:
                best = (box, score, adjusted)
        if best is None:
            return None
        return best[0], best[1]

    @staticmethod
    def _to_box(
        box: tuple[int, int, int, int],
        offset_x: int,
        offset_y: int,
        score: float,
        source: str,
    ) -> DetectionBox:
        x1, y1, x2, y2 = box
        return DetectionBox(
            label="yellow_dot",
            x1=x1 + offset_x,
            y1=y1 + offset_y,
            x2=x2 + offset_x,
            y2=y2 + offset_y,
            confidence=float(score),
            source=source,
        )
