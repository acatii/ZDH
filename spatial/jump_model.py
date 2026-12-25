"""跳跃可达性模型（吸收 WS 解包 Physics.img 参数与参考项目抛物线算法）。

客户端 Physics.img 实测常量：
- walkSpeed = 125
- jumpSpeed = 555
- gravityAcc = 2000
- fallSpeed = 670

跳跃弧顶高度 h = v0^2 / (2g)，平地滞空时间 t = 2*v0 / g，
平地满速横向距离 d = move_speed * t；实际规划再乘安全系数 0.90。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: 解包 Physics.img 实测默认参数（101000000 / 国服客户端）
DEFAULT_WALK_SPEED = 125.0
DEFAULT_JUMP_SPEED = 555.0
DEFAULT_GRAVITY = 2000.0
DEFAULT_FALL_SPEED = 670.0
DEFAULT_JUMP_SAFETY = 0.90
DEFAULT_GRID_ERROR_PX = 16.0


@dataclass(frozen=True, slots=True)
class JumpMetrics:
    """由客户端物理参数推导出的跳跃能力上限。"""

    move_speed: float
    jump_speed: float
    gravity: float
    apex_height: float
    flat_airtime: float
    flat_range: float
    safe_rise: float
    safe_range: float


def physical_jump_metrics(
    move_speed: float = DEFAULT_WALK_SPEED,
    jump_speed: float = DEFAULT_JUMP_SPEED,
    gravity: float = DEFAULT_GRAVITY,
    safety: float = DEFAULT_JUMP_SAFETY,
) -> JumpMetrics:
    """按客户端物理参数计算跳高、滞空和满速横向距离。"""
    if move_speed <= 0 or jump_speed <= 0 or gravity <= 0:
        raise ValueError(
            f"物理参数必须为正：move={move_speed}, jump={jump_speed}, gravity={gravity}"
        )
    if not 0.0 < safety <= 1.0:
        raise ValueError(f"安全系数必须落在 (0, 1]：{safety}")
    apex = jump_speed * jump_speed / (2.0 * gravity)
    airtime = 2.0 * jump_speed / gravity
    flat_range = move_speed * airtime
    return JumpMetrics(
        move_speed=move_speed,
        jump_speed=jump_speed,
        gravity=gravity,
        apex_height=apex,
        flat_airtime=airtime,
        flat_range=flat_range,
        safe_rise=apex * safety,
        safe_range=flat_range * safety,
    )


def jump_airtime_for_rise(
    rise: float,
    jump_speed: float = DEFAULT_JUMP_SPEED,
    gravity: float = DEFAULT_GRAVITY,
) -> float:
    """到达上升高度 rise 的滞空时间；超过弧顶或负高度时显式报错。"""
    if jump_speed <= 0 or gravity <= 0:
        raise ValueError("跳跃物理参数必须为正")
    apex = jump_speed * jump_speed / (2.0 * gravity)
    if rise < 0.0 or rise > apex + 1e-9:
        raise ValueError(f"上升高度 {rise} 超出弧顶范围 0..{apex:.2f}")
    discriminant = max(0.0, jump_speed * jump_speed - 2.0 * gravity * rise)
    return (jump_speed - math.sqrt(discriminant)) / gravity


def quantize_world_x(value: float, grid: float = DEFAULT_GRID_ERROR_PX) -> float:
    """把世界坐标按小地图一格误差对齐，供起跳/落点容差使用。"""
    if grid <= 0:
        raise ValueError("grid 必须为正")
    return round(value / grid) * grid
