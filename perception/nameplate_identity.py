"""玩家名字标签字形身份校验。

与"整块灰度模板相似即认定玩家"不同，这里要求字形结构、三段分布、
墨迹重叠与对比度同时成立，避免怪物名、地名、装饰文字冒充玩家名字。

设计参考了资料库 MAC 的 NameplateIdentity：提名（模板分数）与身份接受分离，
任何单一指标都不足以证明"这是玩家"。
"""

from __future__ import annotations

import cv2
import numpy as np

#: 字形结构相关（签名局部对比度）最低分
MIN_GLYPH_SCORE = 0.88
#: 左/中/右三段中最差一段的最低分，防止"只有一个字相同"就通过
MIN_BLOCK_SCORE = 0.80
#: 观察墨迹与模板字形的位置重叠率
MIN_INK_OVERLAP = 0.75
#: 墨迹对比度：笔画处必须有足够反差（纯发光/纯底板不算字形）
MIN_INK_CONTRAST = 0.65
#: 整块灰度相关与方差的宽松兜底门槛
MIN_GRAY_SCORE = 0.68
MIN_GRAY_STD = 8.0
#: 允许部分匹配时的单侧门槛（仅强锚定场景使用）
MIN_PARTIAL_SCORE = 0.88
MIN_PARTIAL_INK = 0.65
MIN_PARTIAL_WIDTH = 60
#: 模板尺寸合法性：过高的模板多为整角色/勋章，不是名字
MAX_TEMPLATE_HEIGHT = 55
MIN_TEMPLATE_WIDTH = 48


class NameplateIdentity:
    """名字标签字形身份判定器。

    ``available`` 为 False 表示模板不含可解析字形（旧版整块模板），
    此时 ``accepts`` 恒为 True，保持向后兼容，不改变原有行为。
    """

    def __init__(self, template: np.ndarray) -> None:
        self.gray: np.ndarray | None = None
        self.white: np.ndarray | None = None
        self.strokes: np.ndarray | None = None
        self.rect = (0, 0, 0, 0)
        self.polarity = "bright"
        array = np.asarray(template)
        self.template_shape = tuple(int(v) for v in array.shape[:2])
        if array.ndim != 3:
            return
        height, width = array.shape[:2]
        if height > MAX_TEMPLATE_HEIGHT or width < MIN_TEMPLATE_WIDTH or width < height * 2:
            return

        hsv = cv2.cvtColor(array, cv2.COLOR_BGR2HSV)
        white = ((hsv[:, :, 1] < 80) & (hsv[:, :, 2] > 160)).astype(np.uint8)
        border_x, border_y = max(2, width // 10), max(1, height // 8)
        # 排除最外圈：UI 缩放的亮边框会干扰连通域统计
        white[:, :border_x] = 0
        white[:, -border_x:] = 0
        white[:border_y] = 0
        white[-border_y:] = 0
        count, labels, stats, _ = cv2.connectedComponentsWithStats(white, 8)
        keep = np.zeros(count, dtype=bool)
        for index in range(1, count):
            _x, _y, comp_w, comp_h, area = stats[index]
            keep[index] = area >= 3 and comp_h >= 3 and comp_w <= comp_h * 2.5
        pixels = keep[labels]
        ys, xs = np.where(pixels)
        if keep.sum() < 4 or len(xs) < 25 or (xs.max() - xs.min()) < width * 0.40:
            return

        x1 = max(0, int(xs.min()) - 2)
        y1 = max(0, int(ys.min()) - 2)
        x2 = min(width, int(xs.max()) + 3)
        y2 = min(height, int(ys.max()) + 3)
        if x2 <= x1 or y2 <= y1:
            return
        self.rect = (x1, y1, x2 - x1, y2 - y1)
        self.gray = cv2.cvtColor(array[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
        self.white = pixels[y1:y2, x1:x2]
        self.strokes = self.stroke_image(self.gray)

    @property
    def available(self) -> bool:
        return self.gray is not None and self.white is not None and self.strokes is not None

    @staticmethod
    def stroke_image(gray: np.ndarray) -> np.ndarray:
        """签名局部对比度：减掉缓慢变化的底板色，只保留笔画结构。"""
        source = gray.astype(np.float32)
        return source - cv2.GaussianBlur(source, (5, 5), 0)

    @staticmethod
    def correlation(current: np.ndarray, reference: np.ndarray) -> float:
        if float(np.std(current)) < 2.0 or float(np.std(reference)) < 2.0:
            return -1.0
        value = float(cv2.matchTemplate(current, reference, cv2.TM_CCOEFF_NORMED)[0, 0])
        return value if np.isfinite(value) else -1.0

    @staticmethod
    def observed_ink(crop: np.ndarray) -> np.ndarray:
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        return (hsv[:, :, 1] < 200) & (hsv[:, :, 2] > 145)

    def assess(self, patch: np.ndarray, allow_partial: bool = False) -> dict:
        """返回独立字形证据；半截名字永远不算完整。"""
        result = {
            "accepted": False,
            "complete": False,
            "strong_glyph": False,
            "reason": "invalid_patch",
        }
        if not self.available:
            return dict(result, accepted=True, reason="legacy_no_glyph_template")
        if patch is None or np.asarray(patch).ndim != 3:
            return result
        x, y, width, height = self.rect
        crop = np.asarray(patch)[y : y + height, x : x + width]
        if crop.shape[:2] != self.gray.shape:
            return result

        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        observed = self.observed_ink(crop)
        overlap = float(observed[self.white].mean())
        gray_score = self.correlation(gray, self.gray)
        strokes = self.stroke_image(gray)
        glyph_score = self.correlation(strokes, self.strokes)
        blocks = [
            self.correlation(strokes[:, left:right], self.strokes[:, left:right])
            for left, right in (
                (0, width // 3),
                (width // 3, 2 * width // 3),
                (2 * width // 3, width),
            )
        ]
        ink_contrast = float((strokes[self.white] > 5.0).mean())
        strong = bool(
            glyph_score >= MIN_GLYPH_SCORE
            and min(blocks) >= MIN_BLOCK_SCORE
            and overlap >= MIN_INK_OVERLAP
            and ink_contrast >= MIN_INK_CONTRAST
        )
        complete = bool(
            strong
            or (
                gray_score >= MIN_GRAY_SCORE
                and float(np.std(gray)) >= MIN_GRAY_STD
                and overlap >= 0.65
            )
        )
        partial = False
        if not complete and allow_partial and width >= MIN_PARTIAL_WIDTH:
            for left, right in ((0, width // 2), (width // 2, width)):
                ink = self.white[:, left:right]
                if ink.sum() < 12:
                    continue
                if (
                    self.correlation(gray[:, left:right], self.gray[:, left:right])
                    >= MIN_PARTIAL_SCORE
                    and float(observed[:, left:right][ink].mean()) >= MIN_PARTIAL_INK
                ):
                    partial = True
                    break
        accepted = bool(complete or partial)
        if strong:
            reason = "complete_glyph"
        elif complete:
            reason = "complete_gray"
        elif partial:
            reason = "trusted_partial"
        elif overlap < 0.65:
            reason = "insufficient_ink"
        else:
            reason = "glyph_mismatch"
        return {
            "accepted": accepted,
            "complete": complete,
            "strong_glyph": strong,
            "reason": reason,
            "gray_score": gray_score,
            "glyph_score": glyph_score,
            "block_scores": blocks,
            "ink_overlap": overlap,
            "ink_contrast": ink_contrast,
        }

    def accepts(self, patch: np.ndarray, allow_partial: bool = False) -> bool:
        return bool(self.assess(patch, allow_partial)["accepted"])
