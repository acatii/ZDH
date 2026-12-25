"""小地图像素 ↔ 世界坐标标定。

只做坐标换算与最小二乘拟合，不做路径规划、不发任何输入指令。
尺寸不符、越界一律显式抛错，禁止把错误标定硬套到画面上。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CalibrationProfile:
    """单个地图的标定档案：像素到世界的仿射换算参数。"""

    map_id: str
    content_width: int
    content_height: int
    origin_x: float
    origin_y: float
    scale_x: float
    scale_y: float
    flip_y: bool = False
    bounds: tuple[float, float, float, float] | None = None
    #: 小地图黄点标记本身相对角色实际碰撞脚底点的世界坐标偏移（解包地图实测）
    marker_offset_x: float = 0.0
    marker_offset_y: float = 0.0

    def __post_init__(self) -> None:
        if self.content_width <= 0 or self.content_height <= 0:
            raise ValueError(
                f"标定尺寸必须为正：content={self.content_width}x{self.content_height}"
            )
        if self.scale_x <= 0 or self.scale_y <= 0:
            raise ValueError(f"标定比例必须为正：scale=({self.scale_x}, {self.scale_y})")
        if self.bounds is not None:
            min_x, min_y, max_x, max_y = self.bounds
            if max_x <= min_x or max_y <= min_y:
                raise ValueError(f"bounds 必须满足 min < max：{self.bounds}")


def _fit_line(xs: Sequence[float], ys: Sequence[float]) -> tuple[float, float]:
    """一元最小二乘回归，返回 (斜率, 截距)。"""
    count = len(xs)
    if count < 2:
        raise ValueError("拟合至少需要 2 个点")
    mean_x = sum(xs) / count
    mean_y = sum(ys) / count
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx == 0.0:
        raise ValueError("自变量全部相同，无法反解斜率")
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = sxy / sxx
    return slope, mean_y - slope * mean_x


class MinimapCalibrator:
    """按标定档案做像素/世界坐标双向换算。"""

    def __init__(self, profile: CalibrationProfile) -> None:
        self._profile = profile

    @property
    def profile(self) -> CalibrationProfile:
        return self._profile

    def pixel_to_world(
        self,
        px: float,
        py: float,
        current_size: tuple[int, int],
        clamp_tolerance: float = 5.0,
    ) -> tuple[float, float]:
        """像素 → 世界坐标；尺寸不符或越界时抛 ValueError。"""
        size = (int(current_size[0]), int(current_size[1]))
        expected = (self._profile.content_width, self._profile.content_height)
        if size != expected:
            raise ValueError(f"小地图尺寸不匹配：标定 {expected}，当前 {size}（禁止硬套错误标定）")

        sign = -1.0 if self._profile.flip_y else 1.0
        world_x = (
            self._profile.origin_x + px * self._profile.scale_x + self._profile.marker_offset_x
        )
        world_y = (
            self._profile.origin_y + sign * py * self._profile.scale_y + self._profile.marker_offset_y
        )
        self._check_bounds(world_x, world_y, clamp_tolerance)
        return world_x, world_y

    def rect_pixel_to_world(
        self, px: float, py: float, width: float, height: float
    ) -> tuple[float, float, float, float]:
        """小地图矩形区域 → 世界区域 (left, top, right, bottom)。

        与 pixel_to_world 不同：这里不叠加玩家黄点 marker_offset，也不裁切校验 bounds，
        因为滚动视口描述的是地图可见区域，允许包含小地图美术留白。
        """
        if width <= 0 or height <= 0:
            raise ValueError(f"小地图区域宽高必须为正：{width}x{height}")
        p = self._profile
        if (
            px < -1e-6
            or py < -1e-6
            or px + width > p.content_width + 1e-6
            or py + height > p.content_height + 1e-6
        ):
            raise ValueError(
                f"小地图区域越界：({px},{py},{width},{height}) "
                f"超出完整画布 {p.content_width}x{p.content_height}"
            )
        sign = -1.0 if p.flip_y else 1.0
        x1 = p.origin_x + px * p.scale_x
        x2 = p.origin_x + (px + width) * p.scale_x
        y1 = p.origin_y + sign * py * p.scale_y
        y2 = p.origin_y + sign * (py + height) * p.scale_y
        return (x1, min(y1, y2), x2, max(y1, y2))

    def world_to_pixel(self, wx: float, wy: float) -> tuple[float, float]:
        """世界坐标 → 小地图像素（逆算）。"""
        px = (wx - self._profile.marker_offset_x - self._profile.origin_x) / self._profile.scale_x
        sign = -1.0 if self._profile.flip_y else 1.0
        py = (
            wy - self._profile.marker_offset_y - self._profile.origin_y
        ) / (sign * self._profile.scale_y)
        return px, py

    def _check_bounds(self, world_x: float, world_y: float, clamp_tolerance: float) -> None:
        bounds = self._profile.bounds
        if bounds is None:
            return
        min_x, min_y, max_x, max_y = bounds
        if not (
            min_x - clamp_tolerance <= world_x <= max_x + clamp_tolerance
            and min_y - clamp_tolerance <= world_y <= max_y + clamp_tolerance
        ):
            raise ValueError(
                f"标定越界：({world_x:.2f}, {world_y:.2f}) 超出 {bounds} "
                f"± 容差 {clamp_tolerance}（疑似异常跳点）"
            )

    @staticmethod
    def fit_from_points(
        map_id: str,
        content_size: tuple[int, int],
        points: Sequence[tuple[float, float, float, float]],
        flip_y: bool = False,
        bounds: tuple[float, float, float, float] | None = None,
    ) -> CalibrationProfile:
        """用 (px, py, wx, wy) 标定点最小二乘反解 origin 与 scale。"""
        if len(points) < 2:
            raise ValueError("标定点不足：至少需要 2 个点")

        px_list = [float(point[0]) for point in points]
        py_list = [float(point[1]) for point in points]
        wx_list = [float(point[2]) for point in points]
        wy_list = [float(point[3]) for point in points]

        if len(set(px_list)) < 2:
            raise ValueError("x 方向标定点不足：需要至少 2 个不同的 px")
        if len(set(py_list)) < 2:
            raise ValueError("y 方向标定点不足：需要至少 2 个不同的 py")

        scale_x, origin_x = _fit_line(px_list, wx_list)
        if scale_x <= 0:
            raise ValueError(f"拟合出的 scale_x 非正：{scale_x}")

        # flip_y=True 时 wy 与 py 反向，用 -py 回归，斜率即 scale_y
        regress_py = [-value for value in py_list] if flip_y else py_list
        scale_y, origin_y = _fit_line(regress_py, wy_list)
        if scale_y <= 0:
            raise ValueError(f"拟合出的 scale_y 非正：{scale_y}")

        return CalibrationProfile(
            map_id=map_id,
            content_width=int(content_size[0]),
            content_height=int(content_size[1]),
            origin_x=origin_x,
            origin_y=origin_y,
            scale_x=scale_x,
            scale_y=scale_y,
            flip_y=flip_y,
            bounds=bounds,
        )
