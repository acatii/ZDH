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
from core.log_throttle import LogThrottle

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
#: 玩家黄点约 6x6；2x3 这类极小黄色像素点是小地图装饰高光，不参与玩家点锁定
DOT_MIN_SIDE = 4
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
#: 黄点短暂丢失的宽限：期间保持上一位置并显式标记"陈旧"，超限立刻失效交给上层保护。
#: 上限必须远小于"角色真丢"的容忍度，否则等于拿旧位置假装角色还在原处。
DOT_HOLD_SEC = 0.4
#: 宽限帧数上限：时间戳缺失（合成帧/离线回放）时的兜底，约合 60fps 下 0.4s
DOT_HOLD_MAX_FRAMES = 24
#: 宽限期内的黄点框来源标记：上层据此识别"陈旧观测"，绝不当作新观测
DOT_HOLD_SOURCE = "minimap_dot_hold"
#: 换框重试命中的来源标记（上一次成功内容区在本帧仍能匹配）
DOT_REBOX_SOURCE = "minimap_dot_rebox"

# ================= 滚动小地图配准常量 =================
SCROLL_MIN_CONFIDENCE = 0.65
SCROLL_DOT_SAT_MIN = 110
SCROLL_DOT_VALUE_MIN = 150
SCROLL_DOT_BLUR_KSIZE = 5
SCROLL_MIN_TEMPLATE_STD = 3.0
#: 配准分支标记：彩色模板命中 / 地形掩膜回退命中
SCROLL_MATCH_MODE_COLOR = "color"
SCROLL_MATCH_MODE_TERRAIN = "terrain"
#: 地形掩膜回退的最低置信度。解包美术图的透明区会被合成为深色底，而游戏小地图在
#: 同一位置画的是明亮背景美术，此时彩色模板相关只有 0.41（实测）→ 整帧判失败 →
#: 连续 10s 失位会把整轮长跑踢停。两层真正一致的只有地形轮廓（绳索/木台/图标），
#: 地形掩膜匹配实测 0.74，次峰仅 0.22，因此颜色失败时再用地形掩膜配一次。
SCROLL_MIN_TERRAIN_CONFIDENCE = 0.60
#: 「唯一最优」兜底：地图顶部等区域美术图大面积透明，彩色/地形两通道都只能配到
#: 0.45~0.55（实测 0.527/0.552），低于绝对阈值会让连续 10s 配准失败并触发 P0 急停。
#: 这些帧的最优峰裕度都在 0.35 以上（次峰 < 0.16），因此允许在「绝对分不高但峰唯一」
#: 时采信；重复纹理这类多峰画面裕度为 0，仍判失败。
SCROLL_MIN_UNAMBIGUOUS_CONFIDENCE = 0.45
SCROLL_MIN_PEAK_MARGIN = 0.15
SCROLL_PEAK_SUPPRESS_PX = 12
TERRAIN_SAT_MIN = 90
TERRAIN_VAL_MIN = 60
TERRAIN_CLOSE_KSIZE = 3

# ================= 背景位移（独立位移源）常量 =================
#: 背景位移至少有这么多像素才允许用它做"随背景滚动"判定（背景不滚则无从判别）
DOT_DECOR_BG_MIN_PX = 1.0
#: 候选位移与背景位移之差落在该容差内，视为"跟着背景一起滚"（地图装饰物）
DOT_DECOR_DX_TOL = 1.5
#: 连续多少帧随动才判为装饰物：单帧抖动绝不判，避免把真角色点踢掉
DOT_DECOR_STREAK_FRAMES = 2
#: 跨帧候选匹配半径（像素）：算单帧候选位移、判随动时都按它找上一帧最近邻
DOT_CAND_MATCH_RADIUS = 30.0
#: "视觉静止"的噪声阈值（像素）：黄点不动且背景不滚才成立
VISUAL_STILL_NOISE_PX = 0.5


def terrain_mask(image: np.ndarray) -> np.ndarray:
    """提取地形轮廓掩膜：高饱和的地形像素（绳索/木台/传送门图标）→ 255。

    彩色模板匹配依赖"两张图的非地形区域也长得一样"；解包美术图的透明区被合成为
    深色底、游戏小地图同位置画的是明亮背景美术，于是彩色相关会掉到 0.41。地形轮廓
    是两层唯一稳定一致的证据，用作彩色失败后的回退模板。
    """
    if image.ndim != 3 or image.size == 0:
        return np.zeros(image.shape[:2], np.uint8)
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = (
        (hsv[:, :, 1] > TERRAIN_SAT_MIN) & (hsv[:, :, 2] > TERRAIN_VAL_MIN)
    ).astype(np.uint8) * 255
    kernel = np.ones((TERRAIN_CLOSE_KSIZE, TERRAIN_CLOSE_KSIZE), np.uint8)
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)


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
    """滚动小地图背景配准：在完整地图图上定位当前视口左上角 (scroll_x, scroll_y)。

    同时充当**独立位移源**：连续两帧都配准成功时给出背景平移量 `displacement`，
    它等于视口在地图上的移动量，也就是镜头的移动量。镜头未夹在地图边界时
    "背景平移 = −角色位移"，因此它可以在黄点不可用时提供与黄点无关的位移证据。

    零静默失败：配准失败的帧整帧丢弃，`displacement` 立刻置 None 且基线重置，
    绝不把跨失败帧的位移累加起来（那会把一段真实位移悄悄吞掉或重复计入）。
    """

    def __init__(
        self,
        full_map_image: np.ndarray,
        min_confidence: float = SCROLL_MIN_CONFIDENCE,
        min_terrain_confidence: float = SCROLL_MIN_TERRAIN_CONFIDENCE,
    ) -> None:
        image = np.asarray(full_map_image)
        if image.ndim != 3 or image.size == 0:
            raise ValueError("完整小地图必须是非空彩色图")
        if not 0.0 < min_confidence <= 1.0:
            raise ValueError(f"配准置信度阈值必须落在 (0, 1]：{min_confidence}")
        if not 0.0 < min_terrain_confidence <= 1.0:
            raise ValueError(f"地形配准阈值必须落在 (0, 1]：{min_terrain_confidence}")
        self._full = image
        self._full_suppressed = suppress_highlight_dots(image)
        self._full_terrain = terrain_mask(self._full_suppressed)
        self._min_confidence = float(min_confidence)
        self._min_terrain_confidence = float(min_terrain_confidence)
        self._last_scroll: tuple[int, int] | None = None
        #: 上一帧"被采纳"的视口位置：只有相邻两帧都成功才算位移
        self._prev_scroll: tuple[int, int] | None = None
        self._displacement: tuple[int, int] | None = None
        self._last_score: float | None = None
        self._last_mode: str | None = None
        #: 最近一次模板匹配的候选 (位置, 分数, 次峰裕度)：供「唯一最优」兜底判定
        self._last_candidate: tuple[tuple[int, int], float, float] | None = None

    @property
    def full_size(self) -> tuple[int, int]:
        """完整小地图尺寸 (w, h)。"""
        height, width = self._full.shape[:2]
        return (width, height)

    @property
    def displacement(self) -> tuple[int, int] | None:
        """上一帧的背景平移量（像素，右下为正）；无可比基线时返回 None。

        符号口径："视口右移 → 地图内容在屏幕上左移"，因此它等于 `−Δscroll`，
        与角色真实位移满足 `真实位移 = Δ黄点 − Δ背景`。
        调用时机约定：本帧调用 `locate()` **之前**读取，得到的是上一帧的结果，
        与"不能用当前帧位移做本帧判定"的时序铁律一致。
        """
        return self._displacement

    @property
    def last_match_score(self) -> float | None:
        """最近一次配准的模板匹配得分；本帧失败时为低于阈值的那次得分。"""
        return self._last_score

    @property
    def last_match_mode(self) -> str | None:
        """最近一次配准走的分支：`color` / `terrain`；本帧失败时为 None。"""
        return self._last_mode

    def reset(self) -> None:
        self._last_scroll = None
        self._prev_scroll = None
        self._displacement = None
        self._last_score = None
        self._last_mode = None
        self._last_candidate = None

    def _reject(self, score: float | None = None) -> None:
        """整帧丢弃：清缓存、断基线、绝不让位移跨失败帧累加。"""
        self._last_scroll = None
        self._prev_scroll = None
        self._displacement = None
        self._last_score = score
        self._last_mode = None

    def _accept(self, found: tuple[int, int], score: float, mode: str) -> tuple[int, int]:
        """采纳本帧配准：只有相邻两帧都成功才更新位移，否则本帧只做新基线。

        位移按**背景在屏幕上的平移量**给出：视口右移（scroll 变大）时地图内容在
        屏幕上左移，故取 `上一位置 − 当前位置`，与"真实位移 = Δ黄点 − Δ背景"同一口径。
        """
        previous = self._prev_scroll
        self._displacement = (
            None if previous is None else (previous[0] - found[0], previous[1] - found[1])
        )
        self._prev_scroll = found
        self._last_scroll = found
        self._last_score = float(score)
        self._last_mode = mode
        return found

    def locate(
        self,
        viewport: np.ndarray,
        search_bounds: tuple[int, int, int, int] | None = None,
    ) -> tuple[int, int] | None:
        """定位视口左上角。

        search_bounds=(sx_min, sy_min, sx_max, sy_max) 时只在该范围内搜索；
        通常由 VR 镜头边界换算得到，避免把视口锁到 VR 之外或错误留白区域。
        """
        view = np.asarray(viewport)
        if view.ndim != 3 or view.size == 0:
            self._reject()
            return None
        full_h, full_w = self._full.shape[:2]
        view_h, view_w = view.shape[:2]
        if view_h > full_h or view_w > full_w:
            self._reject()
            return None

        template = suppress_highlight_dots(view)
        # 纯色/近乎纯色的视口没有任何地形信息，直接判失败，避免误配到任意位置
        if float(cv2.cvtColor(template, cv2.COLOR_BGR2GRAY).std()) < SCROLL_MIN_TEMPLATE_STD:
            self._reject()
            return None
        # 小地图随镜头快速滚动（下落/大跳）时局部窗口可能滞后甚至配错，
        # 全图仅 179x322，直接每帧范围匹配取最优，避免错误局部极值锁死。
        max_x = full_w - view_w
        max_y = full_h - view_h
        if search_bounds is not None:
            bx_min, by_min, bx_max, by_max = (int(v) for v in search_bounds)
            x_min = min(max(0, bx_min), max_x)
            y_min = min(max(0, by_min), max_y)
            x_max = min(max(0, bx_max), max_x)
            y_max = min(max(0, by_max), max_y)
            if x_min > x_max or y_min > y_max:
                self._reject()
                return None
            region = self._full_suppressed[y_min : y_max + view_h, x_min : x_max + view_w]
            offset = (x_min, y_min)
        else:
            region = self._full_suppressed
            offset = (0, 0)
        found = self._match_region(region, template, offset)
        if found is not None:
            return self._accept(found[0], found[1], SCROLL_MATCH_MODE_COLOR)
        color_candidate = self._last_candidate
        # 彩色失败 → 地形掩膜回退（雾化/透明区里两层的非地形部分完全不同）
        terrain_region = self._full_terrain[
            offset[1] : offset[1] + region.shape[0], offset[0] : offset[0] + region.shape[1]
        ]
        terrain_found = self._match_terrain(terrain_region, terrain_mask(template), offset)
        if terrain_found is not None:
            return self._accept(terrain_found[0], terrain_found[1], SCROLL_MATCH_MODE_TERRAIN)
        terrain_candidate = self._last_candidate
        # 两通道都低于绝对阈值：只要最优峰足够唯一就采信分数更高的那个（地图顶部等
        # 大面积透明区只能配到 0.45~0.55，不放宽会连续失位并触发 P0 急停）
        best = max(
            (c for c in (color_candidate, terrain_candidate) if c is not None),
            key=lambda c: c[1],
            default=None,
        )
        if best is not None and self._is_unambiguous(best):
            mode = (
                SCROLL_MATCH_MODE_COLOR
                if best is color_candidate
                else SCROLL_MATCH_MODE_TERRAIN
            )
            self._last_score = float(best[1])
            return self._accept(best[0], best[1], mode)
        self._reject(self._last_score)
        return None

    @staticmethod
    def _is_unambiguous(candidate: tuple[tuple[int, int], float, float]) -> bool:
        """绝对分不高但最优峰显著唯一时可采信：重复纹理（裕度≈0）一律拒绝。"""
        _position, score, margin = candidate
        return bool(
            score >= SCROLL_MIN_UNAMBIGUOUS_CONFIDENCE and margin >= SCROLL_MIN_PEAK_MARGIN
        )

    def _match_region(
        self,
        region: np.ndarray,
        template: np.ndarray,
        offset: tuple[int, int],
        min_confidence: float | None = None,
    ) -> tuple[tuple[int, int], float] | None:
        if region.shape[0] < template.shape[0] or region.shape[1] < template.shape[1]:
            self._last_candidate = None
            return None
        result = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
        result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
        _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(result)
        self._last_score = float(max_val)
        ox, oy = offset
        position = (int(max_loc[0]) + ox, int(max_loc[1]) + oy)
        # 次峰裕度：把最优峰周围一小块压掉后再取最大值，用于判「唯一最优」
        margin = 0.0
        cx, cy = int(max_loc[0]), int(max_loc[1])
        column = result.copy()
        column[
            max(0, cy - SCROLL_PEAK_SUPPRESS_PX) : cy + SCROLL_PEAK_SUPPRESS_PX + 1,
            max(0, cx - SCROLL_PEAK_SUPPRESS_PX) : cx + SCROLL_PEAK_SUPPRESS_PX + 1,
        ] = -1.0
        runner_up = float(column.max()) if column.size else -1.0
        margin = float(max_val) - runner_up
        self._last_candidate = (position, float(max_val), margin)
        # 低置信度整帧丢弃：低于阈值时不返回任何位置，也绝不更新位移基线
        threshold = self._min_confidence if min_confidence is None else float(min_confidence)
        if float(max_val) < threshold:
            return None
        return (position, float(max_val))

    def _match_terrain(
        self, region: np.ndarray, template: np.ndarray, offset: tuple[int, int]
    ) -> tuple[tuple[int, int], float] | None:
        """地形掩膜匹配（彩色失败后的回退通道），阈值独立且更保守。"""
        return self._match_region(
            region, template, offset, min_confidence=self._min_terrain_confidence
        )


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


def _nearest_index(
    point: tuple[float, float],
    points: list[tuple[float, float]] | tuple[tuple[float, float], ...],
    radius: float,
) -> int | None:
    """在 points 中找离 point 最近且距离 <= radius 的索引；不在半径内返回 None。"""
    best: int | None = None
    best_distance = float(radius)
    px, py = point
    for index, (qx, qy) in enumerate(points):
        distance = math.hypot(qx - px, qy - py)
        if distance <= radius and (best is None or distance < best_distance - 1e-9):
            best = index
            best_distance = distance
    return best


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
        # 全黑加载帧/内容区抽取失败会按帧重复，逐帧打印会刷爆日志并拖慢主循环
        self._log = LogThrottle()

    def reset(self) -> None:
        self._last_frame_box = None
        self._last_box = None

    def detect(self, frame: FramePacket) -> DetectionBox | None:
        if frame.is_black or frame.image.size == 0:
            self._log.log(
                logger, logging.WARNING, "black_frame", "白框定位跳过：全黑帧 seq=%s", frame.frame_seq
            )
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
            self._log.log(
                logger,
                logging.WARNING,
                "content_rect",
                "白框已定位但内容区抽取失败，box=%s",
                box,
            )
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
    """黄点追踪：时间维度鉴伪（多黄色装饰物干扰）+ 模板匹配 + 不逐帧更新模板。

    可选接入背景位移（`update(bg_delta=...)`，来自 `MinimapScrollTracker.displacement`）：
    它是一份**独立于黄点**的位移证据，用于
    1. 剔除"跟着背景一起滚"的黄色装饰物（真角色点在背景滚动时不会随背景平移）；
    2. 解算角色真实位移 = Δ黄点屏幕位移 − Δ背景平移，并给出"视觉静止"信号。
    以上只产出数据，不做任何决策；背景位移缺失时一律不下结论（None）。
    """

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
        # 最近一次"确有观测"的证据：宽限计时、换框重试都以它为准
        self._last_seen_at: float | None = None
        self._last_good_roi: tuple[int, int, int, int] | None = None
        #: 上一位置换算到整帧坐标，供宽限期直接输出（避免与 ROI 原点混淆）
        self._center_frame: tuple[float, float] | None = None
        self._hold_frames = 0
        self._hold_expired_logged = False
        # 背景位移（独立位移源）：上一帧被采纳的平移量 + 跨帧候选配对基线
        self._prev_bg_delta: tuple[int, int] | None = None
        self._prev_cands: list[tuple[float, float]] | None = None
        self._prev_cand_streak: dict[int, int] = {}
        self._curr_cand_streak: dict[int, int] = {}
        # 运动证据（只透传给上层，绝不在此做撞墙/停顿等决策）
        self._prev_dot_frame: tuple[float, float] | None = None
        self._last_real_delta: tuple[float, float] | None = None
        self._last_visual_still: bool | None = None
        # 全黑加载帧与无效 ROI 会连续出现几十帧，必须节流
        self._log = LogThrottle()

    @property
    def last_real_delta(self) -> tuple[float, float] | None:
        """角色真实位移 = Δ黄点 − Δ背景（像素，右下为正）；证据不足时为 None。"""
        return self._last_real_delta

    @property
    def last_visual_still(self) -> bool | None:
        """视觉静止：黄点不动 **且** 背景不滚；任一证据缺失时为 None（不下结论）。"""
        return self._last_visual_still

    @property
    def last_bg_delta(self) -> tuple[int, int] | None:
        """上一帧被采纳的背景平移量（像素）。"""
        return self._prev_bg_delta

    def reset(self) -> None:
        """重锚前调用：清空模板与所有历史，下一帧重新鉴伪锁定。"""
        self._template = None
        self._template_mask = None
        self._center = None
        self._miss_count = 0
        self._pending = None
        self._last_seen_at = None
        self._last_good_roi = None
        self._center_frame = None
        self._hold_frames = 0
        self._hold_expired_logged = False
        self._prev_bg_delta = None
        self._prev_cands = None
        self._prev_cand_streak = {}
        self._curr_cand_streak = {}
        self._prev_dot_frame = None
        self._last_real_delta = None
        self._last_visual_still = None

    def update(
        self,
        frame: FramePacket,
        roi: tuple[int, int, int, int] | None = None,
        bg_delta: tuple[int, int] | None = None,
    ) -> DetectionBox | None:
        """返回本帧黄点框；无可靠观测时返回 None（不做位置猜测）。

        `bg_delta` 是**上一帧**被采纳的背景平移量（独立位移源）：只用于剔除随背景
        滚动的装饰物与解算真实位移，绝不参与位置猜测。

        丢失分级（绝不静默续接旧位置）：
        1. 当前内容区未命中 → 用上一次成功内容区在本帧重试一次（`DOT_REBOX_SOURCE`），
           区分"外框误判"与"角色真丢"；
        2. 仍无观测且丢失时长 ≤ DOT_HOLD_SEC 且 ≤ DOT_HOLD_MAX_FRAMES 帧 →
           输出 `DOT_HOLD_SOURCE` 的陈旧框，由上层显式降级；
        3. 超限立刻返回 None，让上层走盲区/急停保护。
        """
        if frame.is_black or frame.image.size == 0:
            self._miss_count += 1
            self._hold_frames += 1
            self._break_cand_chain()
            self._log.log(
                logger, logging.WARNING, "black_frame", "黄点追踪跳过：全黑帧 seq=%s", frame.frame_seq
            )
            return None

        image = frame.image
        offset_x = 0
        offset_y = 0
        if roi is not None:
            image = image[roi[1]:roi[1] + roi[3], roi[0]:roi[0] + roi[2]]
            offset_x, offset_y = int(roi[0]), int(roi[1])
            if image.size == 0:
                self._hold_frames += 1
                self._break_cand_chain()
                self._log.log(
                    logger, logging.WARNING, "invalid_roi", "黄点追踪 ROI 无效：%s", roi
                )
                return None

        candidates = self._find_candidates(image)
        decoys = self._classify_decoys(candidates, offset_x, offset_y, roi)
        self._prev_bg_delta = bg_delta
        if decoys and self._drop_decoy_lock(candidates, decoys, offset_x, offset_y, roi):
            logger.warning(
                "当前锁定的黄点被判为「随背景滚动」的装饰物（bg_delta=%s），"
                "立即清空锁定并从非装饰候选中重锚",
                bg_delta,
            )
        pool = [item for index, item in enumerate(candidates) if index not in decoys]
        if not pool:
            pool = candidates

        if self._template is None:
            locked = None
            if self._center is not None:
                locked = self._fallback_by_radius(pool)
            if locked is None:
                locked = self._lock_candidate(pool)
            if locked is None:
                return self._hold(frame)
            self._cache_template(image, locked)
            self._mark_seen(frame, roi)
            self._update_motion(bg_delta)
            return self._to_box(locked, offset_x, offset_y, 1.0, "minimap_dot_lock")

        matched = self._match_template(image)
        if matched is not None:
            box, score = matched
            self._miss_count = 0
            self._center = _box_center(box)
            self._mark_seen(frame, roi)
            self._update_motion(bg_delta)
            return self._to_box(box, offset_x, offset_y, score, "minimap_dot")

        reboxed = self._retry_last_roi(frame, roi, bg_delta)
        if reboxed is not None:
            return reboxed

        self._miss_count += 1
        if self._miss_count >= self._relock_misses:
            relocked = self._relock(pool)
            if relocked is not None:
                self._cache_template(image, relocked)
                self._miss_count = 0
                self._mark_seen(frame, roi)
                self._update_motion(bg_delta)
                logger.info("黄点连续低分，已通过质检重新缓存模板")
                return self._to_box(relocked, offset_x, offset_y, 1.0, "minimap_dot_relock")
        logger.debug("黄点匹配失败：连续 miss=%d", self._miss_count)
        return self._hold(frame)

    # ---------------- 背景位移：装饰物剔除 / 真实位移解算 ----------------

    def _break_cand_chain(self) -> None:
        """打断跨帧候选配对链：丢帧后不得拿更早的候选当上一帧用。"""
        self._prev_cands = None
        self._prev_cand_streak = {}
        self._curr_cand_streak = {}

    def _classify_decoys(
        self,
        candidates: list[tuple[tuple[int, int, int, int], float, int]],
        offset_x: int,
        offset_y: int,
        roi: tuple[int, int, int, int] | None,
    ) -> set[int]:
        """返回本帧"跟着背景一起滚"的候选索引（地图装饰物）。

        判据缺一不可（与参考实现一致）：
        1. 上一帧被采纳的背景位移足够大（背景没滚就无从判别，宁可判不了也不误杀）；
        2. 候选的跨帧位移与背景位移之差 <= DOT_DECOR_DX_TOL；
        3. 连续 DOT_DECOR_STREAK_FRAMES 帧满足 1+2（单帧抖动不算）。
        贴 ROI 边缘的候选（视口钳制 / 角色贴边）不参与判定，避免把被压边的真角色点踢掉。
        """
        frame_cands = [
            ((box[0] + box[2]) / 2.0 + offset_x, (box[1] + box[3]) / 2.0 + offset_y)
            for box, _solidity, _area in candidates
        ]
        self._curr_cand_streak = {}
        decoys: set[int] = set()
        previous = self._prev_cands
        bg_delta = self._prev_bg_delta
        if previous is not None and bg_delta is not None and max(
            abs(bg_delta[0]), abs(bg_delta[1])
        ) >= DOT_DECOR_BG_MIN_PX:
            for index, center in enumerate(frame_cands):
                if self._near_roi_edge(center, roi):
                    continue
                matched_index = _nearest_index(center, previous, DOT_CAND_MATCH_RADIUS)
                if matched_index is None:
                    continue
                cand_dx = center[0] - previous[matched_index][0]
                cand_dy = center[1] - previous[matched_index][1]
                moved_with_bg = (
                    abs(cand_dx - bg_delta[0]) <= DOT_DECOR_DX_TOL
                    and abs(cand_dy - bg_delta[1]) <= DOT_DECOR_DX_TOL
                )
                streak = (
                    self._prev_cand_streak.get(matched_index, 0) + 1 if moved_with_bg else 0
                )
                self._curr_cand_streak[index] = streak
                if streak >= DOT_DECOR_STREAK_FRAMES:
                    decoys.add(index)
        self._prev_cands = frame_cands
        self._prev_cand_streak = dict(self._curr_cand_streak)
        return decoys

    @staticmethod
    def _near_roi_edge(
        center: tuple[float, float], roi: tuple[int, int, int, int] | None
    ) -> bool:
        """候选是否贴内容区边缘（此时"原地不动"可能是被视口钳制，不能判装饰）。"""
        if roi is None:
            return False
        margin = DOT_CAND_MATCH_RADIUS / 2.0
        x, y, w, h = roi
        return bool(
            center[0] - x <= margin
            or (x + w) - center[0] <= margin
            or center[1] - y <= margin
            or (y + h) - center[1] <= margin
        )

    def _drop_decoy_lock(
        self,
        candidates: list[tuple[tuple[int, int, int, int], float, int]],
        decoys: set[int],
        offset_x: int,
        offset_y: int,
        roi: tuple[int, int, int, int] | None,
    ) -> bool:
        """若当前锁定点被判为装饰物则立即清空锁定，返回是否清空。

        必须"立即"清：等到失联 3 帧才清，补偿器会把这几十像素的假位移当真。
        """
        center = self._center_frame
        if center is None or self._near_roi_edge(center, roi):
            return False
        hit = False
        for index in decoys:
            box = candidates[index][0]
            decoy_center = (
                (box[0] + box[2]) / 2.0 + offset_x,
                (box[1] + box[3]) / 2.0 + offset_y,
            )
            if _nearest_index(center, [decoy_center], DOT_CAND_MATCH_RADIUS) is not None:
                hit = True
                break
        if not hit:
            return False
        self._template = None
        self._template_mask = None
        self._center = None
        self._center_frame = None
        self._pending = None
        self._miss_count = 0
        self._prev_dot_frame = None
        return True

    def _update_motion(self, bg_delta: tuple[int, int] | None) -> None:
        """用"Δ黄点 − Δ背景"解算真实位移与视觉静止；证据不足时显式置 None。"""
        center = self._center_frame
        previous = self._prev_dot_frame
        if center is not None and previous is not None:
            dot_dx = center[0] - previous[0]
            dot_dy = center[1] - previous[1]
            if bg_delta is None:
                self._last_real_delta = None
                self._last_visual_still = None
            else:
                self._last_real_delta = (dot_dx - bg_delta[0], dot_dy - bg_delta[1])
                # 撞墙判定的视觉前提：黄点不动 **且** 背景不滚，缺一不可；
                # 这里只给信号，是否认定撞墙由上层结合按键意图决定。
                self._last_visual_still = bool(
                    max(abs(dot_dx), abs(dot_dy)) <= VISUAL_STILL_NOISE_PX
                    and max(abs(bg_delta[0]), abs(bg_delta[1])) < DOT_DECOR_BG_MIN_PX
                )
        self._prev_dot_frame = center

    # ---------------- 丢失分级：换框重试 / 短时宽限 ----------------

    def _mark_seen(self, frame: FramePacket, roi: tuple[int, int, int, int] | None) -> None:
        """记录"本帧确有观测"：宽限计时、可重试内容区、陈旧标记都以此刷新。"""
        self._last_seen_at = float(frame.captured_at) if frame.captured_at > 0.0 else None
        self._last_good_roi = roi
        center = self._center
        self._center_frame = (
            None
            if center is None
            else (center[0] + (roi[0] if roi else 0), center[1] + (roi[1] if roi else 0))
        )
        self._hold_frames = 0
        self._hold_expired_logged = False

    def _retry_last_roi(
        self,
        frame: FramePacket,
        roi: tuple[int, int, int, int] | None,
        bg_delta: tuple[int, int] | None = None,
    ) -> DetectionBox | None:
        """外框疑似误判：用上一次成功内容区在本帧重试一次模板匹配。

        只做匹配并刷新模板中心，不新建模板、不推进重锚计数，
        避免一次换框抖动改掉整套鉴伪状态。
        """
        alt = self._last_good_roi
        if alt is None or roi == alt or self._template is None:
            return None
        x, y, w, h = (int(value) for value in alt)
        patch = frame.image[y:y + h, x:x + w]
        if patch.size == 0:
            return None
        matched = self._match_template(patch)
        if matched is None:
            return None
        box, score = matched
        self._miss_count = 0
        self._center = _box_center(box)
        self._mark_seen(frame, alt)
        self._update_motion(bg_delta)
        logger.info(
            "黄点当前内容区未命中，改用上一次成功内容区 (%d,%d,%d,%d) 重试命中（score=%.2f）",
            x,
            y,
            w,
            h,
            score,
        )
        return self._to_box(box, x, y, score, DOT_REBOX_SOURCE)

    def _hold(self, frame: FramePacket) -> DetectionBox | None:
        """短时丢失宽限：保持上一位置并显式标记陈旧；超限立刻返回 None。"""
        self._hold_frames += 1
        center = self._center_frame
        if center is None:
            return None
        elapsed: float | None = None
        if self._last_seen_at is not None and frame.captured_at > 0.0:
            elapsed = max(0.0, float(frame.captured_at) - self._last_seen_at)
        if self._hold_frames > DOT_HOLD_MAX_FRAMES or (
            elapsed is not None and elapsed > DOT_HOLD_SEC
        ):
            if not self._hold_expired_logged:
                self._hold_expired_logged = True
                logger.warning(
                    "黄点丢失超出宽限（%d 帧 / %s），显式失效并交由上层盲区保护",
                    self._hold_frames,
                    "时间戳不可用" if elapsed is None else f"{elapsed:.2f}s",
                )
            return None
        if self._hold_frames == 1:
            logger.info(
                "黄点本帧丢失，进入宽限：保持上一位置并标记陈旧（上限 %.2fs / %d 帧）",
                DOT_HOLD_SEC,
                DOT_HOLD_MAX_FRAMES,
            )
        freshness = 1.0 if elapsed is None else max(0.0, 1.0 - elapsed / DOT_HOLD_SEC)
        cx = int(round(center[0]))
        cy = int(round(center[1]))
        return DetectionBox(
            label="yellow_dot",
            x1=cx - 2,
            y1=cy - 2,
            x2=cx + 2,
            y2=cy + 2,
            confidence=float(freshness),
            source=DOT_HOLD_SOURCE,
        )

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
            if w <= 0 or h <= 0 or min(w, h) < DOT_MIN_SIDE:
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
        """连续低分后才允许重缓存，且新候选必须通过面积/方正度/实心度准入。

        吸收参考项目传送重锁设计：先找旧位置附近的候选；若附近一个都没有
        （传送/换图后角色黄点会瞬移到任意位置），再在全局候选里按
        「实心度 + 方正度 + 面积」几何质量挑选，而不是永久锁死旧位置。
        """
        if self._center is None:
            return None
        near_best: tuple[float, tuple[int, int, int, int]] | None = None
        global_best: tuple[tuple[float, float], tuple[int, int, int, int]] | None = None
        for box, solidity, area in candidates:
            if solidity < DOT_MIN_SOLIDITY or not DOT_MIN_AREA <= area <= DOT_MAX_AREA:
                continue
            x1, y1, x2, y2 = box
            width = max(1, x2 - x1)
            height = max(1, y2 - y1)
            aspect = max(width, height) / float(min(width, height))
            # 6x6 标准黄点参考面积；只在多个候选间做相对排序，不硬性淘汰
            size_score = 1.0 - min(1.0, abs(area - 36) / 72.0)
            geometry_score = min(
                0.90,
                0.50 * solidity + 0.35 * (1.0 / aspect) + 0.15 * size_score,
            )
            center = _box_center(box)
            distance = math.hypot(center[0] - self._center[0], center[1] - self._center[1])
            if distance <= self._search_radius * 2:
                if near_best is None or distance < near_best[0]:
                    near_best = (distance, box)
                continue
            # 同分优先更近（参考 score_tie 就近选择）
            key = (-round(geometry_score, 3), distance)
            if global_best is None or key < global_best[0]:
                global_best = (key, box)
        if near_best is not None:
            return near_best[1]
        if global_best is not None:
            logger.warning(
                "黄点连续丢失，附近无候选：按全局几何质量重锁（疑似传送/换图）"
            )
            return global_best[1]
        return None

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
