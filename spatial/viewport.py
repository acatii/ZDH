"""VR 视野窗口与滚动小地图几何工具。

职责（纯几何，不读图、不发按键）：
- 把滚动小地图视口偏移换算成当前可见世界矩形；
- 用 VR（镜头边界）约束滚动搜索范围，避免配准锁到 VR 之外；
- 黄点丢失时，根据滚动窗口与 VR 夹取模型做保守定位估计并返回不确定度。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from spatial.calibration import CalibrationProfile

DEFAULT_SCROLL_MARGIN_PX = 8.0


@dataclass(frozen=True, slots=True)
class VrLocateEstimate:
    """VR + 滚动视口给出的保守位置估计。

    determined_* 为 False 时表示该轴信息不足，调用方不得把它当成精确坐标。
    camera_clamped_* 表示镜头在该轴已顶到 VR 边界。
    """

    x: float
    y: float
    uncertainty_x: float
    uncertainty_y: float
    determined_x: bool
    determined_y: bool
    camera_clamped_x: bool
    camera_clamped_y: bool
    source: str = "vr_scroll"


def visible_world_rect(
    profile: CalibrationProfile,
    scroll: tuple[float, float],
    view_size: tuple[int, int],
) -> tuple[float, float, float, float]:
    """由滚动偏移和视口像素尺寸得到可见世界矩形 (left, top, right, bottom)。"""
    view_w, view_h = int(view_size[0]), int(view_size[1])
    if view_w <= 0 or view_h <= 0:
        raise ValueError(f"小地图视口尺寸必须为正：{view_size}")
    scroll_x, scroll_y = float(scroll[0]), float(scroll[1])
    if (
        scroll_x < -1e-6
        or scroll_y < -1e-6
        or scroll_x + view_w > profile.content_width + 1e-6
        or scroll_y + view_h > profile.content_height + 1e-6
    ):
        raise ValueError(
            f"滚动偏移越界：scroll=({scroll_x},{scroll_y}) view={view_size} "
            f"画布={profile.content_width}x{profile.content_height}"
        )
    sign = -1.0 if profile.flip_y else 1.0
    left = profile.origin_x + scroll_x * profile.scale_x
    right = profile.origin_x + (scroll_x + view_w) * profile.scale_x
    y1 = profile.origin_y + sign * scroll_y * profile.scale_y
    y2 = profile.origin_y + sign * (scroll_y + view_h) * profile.scale_y
    return (left, min(y1, y2), right, max(y1, y2))


def _camera_axis_range(view_world: float, vr_min: float, vr_max: float) -> tuple[float, float, bool]:
    """返回镜头起点允许范围与是否因视野大于 VR 而被固定居中。"""
    vr_size = vr_max - vr_min
    if view_world >= vr_size:
        fixed = (vr_min + vr_max - view_world) / 2.0
        return fixed, fixed, True
    return vr_min, vr_max - view_world, False


def scroll_search_bounds(
    profile: CalibrationProfile,
    vr_bounds: tuple[float, float, float, float],
    view_size: tuple[int, int],
    margin_px: float = DEFAULT_SCROLL_MARGIN_PX,
) -> tuple[int, int, int, int] | None:
    """用 VR 边界计算滚动小地图允许的视口左上角范围 (sx_min, sy_min, sx_max, sy_max)。

    范围是包含式的整数像素，并带 margin_px 容差以吸收小地图美术留白与整像素量化。
    """
    view_w, view_h = int(view_size[0]), int(view_size[1])
    if view_w <= 0 or view_h <= 0:
        raise ValueError(f"小地图视口尺寸必须为正：{view_size}")
    max_scroll_x = profile.content_width - view_w
    max_scroll_y = profile.content_height - view_h
    if max_scroll_x < 0 or max_scroll_y < 0:
        return None
    vr_left, vr_top, vr_right, vr_bottom = (float(v) for v in vr_bounds)
    if vr_right <= vr_left or vr_bottom <= vr_top:
        raise ValueError(f"VR 边界非法：{vr_bounds}")
    margin = max(0.0, float(margin_px))

    view_world_w = view_w * profile.scale_x
    cam_x_lo, cam_x_hi, _ = _camera_axis_range(view_world_w, vr_left, vr_right)
    sx_lo = (cam_x_lo - profile.origin_x) / profile.scale_x
    sx_hi = (cam_x_hi - profile.origin_x) / profile.scale_x

    view_world_h = view_h * profile.scale_y
    cam_y_lo, cam_y_hi, _ = _camera_axis_range(view_world_h, vr_top, vr_bottom)
    if not profile.flip_y:
        sy_lo = (cam_y_lo - profile.origin_y) / profile.scale_y
        sy_hi = (cam_y_hi - profile.origin_y) / profile.scale_y
    else:
        # flip_y 时可见世界 top = origin - (scroll + view_h) * scale
        sy_lo = (profile.origin_y - view_world_h - cam_y_hi) / profile.scale_y
        sy_hi = (profile.origin_y - view_world_h - cam_y_lo) / profile.scale_y

    x_min = max(0, int(math.floor(sx_lo - margin)))
    x_max = min(max_scroll_x, int(math.ceil(sx_hi + margin)))
    y_min = max(0, int(math.floor(sy_lo - margin)))
    y_max = min(max_scroll_y, int(math.ceil(sy_hi + margin)))
    if x_min > x_max or y_min > y_max:
        raise ValueError(
            f"VR 约束后的滚动范围为空：x[{x_min},{x_max}] y[{y_min},{y_max}] vr={vr_bounds}"
        )
    return (x_min, y_min, x_max, y_max)


def _clamp(value: float, low: float, high: float) -> float:
    if high < low:
        low, high = high, low
    return min(max(value, low), high)


def _estimate_axis(
    view_lo: float,
    view_hi: float,
    vr_lo: float,
    vr_hi: float,
    kinematic: float | None,
    quantization_world: float,
) -> tuple[float, float, bool, bool]:
    """单轴估计 → (坐标, 不确定度, 是否确定, 是否镜头夹边)。"""
    view_size = view_hi - view_lo
    vr_size = vr_hi - vr_lo
    center = (view_lo + view_hi) / 2.0
    tol = 1e-6

    if view_size >= vr_size:
        # 视野不小于 VR：镜头该轴固定居中，单靠镜头无法反推角色位置
        pos = center if kinematic is None else _clamp(kinematic, view_lo, view_hi)
        return pos, view_size, False, False

    cam_lo = vr_lo
    cam_hi = vr_hi - view_size
    if view_lo <= cam_lo + tol:
        # 镜头顶在低边界：角色位于 [view_lo, center] 之间，不能精确确定
        interval_lo, interval_hi = view_lo, center
        pos = center if kinematic is None else _clamp(kinematic, interval_lo, interval_hi)
        return pos, abs(interval_hi - interval_lo), False, True
    if view_lo >= cam_hi - tol:
        # 镜头顶在高边界：角色位于 [center, view_hi] 之间
        interval_lo, interval_hi = center, view_hi
        pos = center if kinematic is None else _clamp(kinematic, interval_lo, interval_hi)
        return pos, abs(interval_hi - interval_lo), False, True
    # 镜头未夹边：角色在可见窗口中心，误差仅来自小地图整像素量化
    return center, quantization_world, True, False


def estimate_player_from_vr_scroll(
    visible_rect: tuple[float, float, float, float],
    vr_bounds: tuple[float, float, float, float],
    kinematic_xy: tuple[float, float] | None = None,
    quantization_world: float = 16.0,
) -> VrLocateEstimate:
    """黄点丢失时，用可见区域 + VR 镜头夹取模型估角色坐标。

    只有镜头未顶到 VR 边界的轴才标记 determined=True；夹边轴只把运动学位置
    约束在可行区间内并显式给出不确定度，避免把猜测当精确定位。
    """
    left, top, right, bottom = (float(v) for v in visible_rect)
    vr_left, vr_top, vr_right, vr_bottom = (float(v) for v in vr_bounds)
    if right <= left or bottom <= top:
        raise ValueError(f"可见世界矩形非法：{visible_rect}")
    if vr_right <= vr_left or vr_bottom <= vr_top:
        raise ValueError(f"VR 边界非法：{vr_bounds}")
    kin_x = None if kinematic_xy is None else float(kinematic_xy[0])
    kin_y = None if kinematic_xy is None else float(kinematic_xy[1])
    x, unc_x, det_x, clamp_x = _estimate_axis(
        left, right, vr_left, vr_right, kin_x, quantization_world
    )
    y, unc_y, det_y, clamp_y = _estimate_axis(
        top, bottom, vr_top, vr_bottom, kin_y, quantization_world
    )
    return VrLocateEstimate(
        x=x,
        y=y,
        uncertainty_x=unc_x,
        uncertainty_y=unc_y,
        determined_x=det_x,
        determined_y=det_y,
        camera_clamped_x=clamp_x,
        camera_clamped_y=clamp_y,
    )
