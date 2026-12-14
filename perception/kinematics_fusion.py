"""物理运动学积分 + 多源融合定位。

只做坐标估计：不认识地图、不寻路、不做任何按键决策。
预测用上一帧实际按键集合与 dt 做半隐式欧拉；更新按 精确观测 > 小地图黄点 > 纯积分 的优先级融合。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

logger = logging.getLogger(__name__)

MAX_DT_SEC = 0.25
IDLE_STOP_SEC = 0.15


def _axis_direction(holds: Iterable[str], positive: str, negative: str) -> int:
    has_positive = positive in holds
    has_negative = negative in holds
    if has_positive == has_negative:  # 同时按下按互斥拦截处理：原地不动
        return 0
    return 1 if has_positive else -1


class KinematicsFusionLocator:
    """坐标系估计器：预测步 + 三级观测融合。"""

    def __init__(
        self,
        walk_speed: float = 120.0,
        accel: float = 900.0,
        damping: float = 8.0,
        exact_gain: float = 0.85,
        minimap_pixel_span: float = 6.0,
        minimap_snap_pixels: float = 2.0,
        idle_stop_sec: float = IDLE_STOP_SEC,
        max_dt_sec: float = MAX_DT_SEC,
    ) -> None:
        if walk_speed <= 0 or accel <= 0:
            raise ValueError("walk_speed 与 accel 必须为正")
        if not 0.0 < exact_gain <= 1.0:
            raise ValueError("exact_gain 必须落在 (0, 1]")
        if minimap_pixel_span <= 0 or minimap_snap_pixels <= 0:
            raise ValueError("小地图像素跨度必须为正")
        if max_dt_sec <= 0:
            raise ValueError("max_dt_sec 必须为正")

        self._walk_speed = walk_speed
        self._accel = accel
        self._damping = damping
        self._exact_gain = exact_gain
        self._minimap_pixel_span = minimap_pixel_span
        self._minimap_snap_pixels = minimap_snap_pixels
        self._idle_stop_sec = idle_stop_sec
        self._max_dt_sec = max_dt_sec

        self.world_x = 0.0
        self.world_y = 0.0
        self.vx = 0.0
        self.vy = 0.0
        self.is_blind = False
        self.blind_duration = 0.0
        self._idle_sec = 0.0
        self._last_dt = 0.0
        self._last_exact: tuple[float, float] | None = None

    @property
    def position(self) -> tuple[float, float]:
        return self.world_x, self.world_y

    def reanchor(self, world_x: float, world_y: float) -> None:
        """显式重锚：换图或脱困结束时调用，清空历史速度与遮挡统计。"""
        self.world_x = float(world_x)
        self.world_y = float(world_y)
        self.vx = 0.0
        self.vy = 0.0
        self._idle_sec = 0.0
        self.is_blind = False
        self.blind_duration = 0.0
        self._last_exact = None

    def update(
        self,
        dt: float,
        last_holds: Iterable[str],
        player_world_pos: tuple[float, float] | None = None,
        minimap_world_pos: tuple[float, float] | None = None,
    ) -> None:
        """先按上一帧按键积分预测，再按观测优先级融合；观测全缺则进入盲区统计。"""
        if dt < 0:
            raise ValueError(f"dt 不得为负：{dt}")
        step = min(float(dt), self._max_dt_sec)
        self._last_dt = step

        self._predict(step, set(last_holds))

        if player_world_pos is not None:
            self._apply_exact(player_world_pos, step)
            self._clear_blind()
        elif minimap_world_pos is not None:
            self._apply_minimap(minimap_world_pos)
            self._clear_blind()
        else:
            self._last_exact = None
            self.is_blind = True
            self.blind_duration += step

    def _clear_blind(self) -> None:
        self.is_blind = False
        self.blind_duration = 0.0

    def _predict(self, dt: float, holds: set[str]) -> None:
        if dt <= 0.0:
            return
        direction_x = _axis_direction(holds, "right", "left")
        direction_y = _axis_direction(holds, "down", "up")

        if direction_x == 0 and direction_y == 0:
            self._idle_sec += dt
            if self._idle_sec >= self._idle_stop_sec:
                self.vx = 0.0
                self.vy = 0.0
            else:
                decay = min(1.0, self._damping * dt)
                self.vx -= self.vx * decay
                self.vy -= self.vy * decay
        else:
            self._idle_sec = 0.0
            self.vx += self._accel * direction_x * dt
            self.vy += self._accel * direction_y * dt
            self.vx = max(-self._walk_speed, min(self._walk_speed, self.vx))
            self.vy = max(-self._walk_speed, min(self._walk_speed, self.vy))

        # 半隐式欧拉：先用新速度更新位置
        self.world_x += self.vx * dt
        self.world_y += self.vy * dt

    def _apply_exact(self, observation: tuple[float, float], dt: float) -> None:
        obs_x, obs_y = float(observation[0]), float(observation[1])
        # 高权重精校：同时用相邻两次精确观测反推速度，避免积分速度把位置顶过头
        if self._last_exact is not None and dt > 0.0:
            estimated_vx = (obs_x - self._last_exact[0]) / dt
            estimated_vy = (obs_y - self._last_exact[1]) / dt
            self.vx += (estimated_vx - self.vx) * self._exact_gain
            self.vy += (estimated_vy - self.vy) * self._exact_gain
        self.world_x += (obs_x - self.world_x) * self._exact_gain
        self.world_y += (obs_y - self.world_y) * self._exact_gain
        self._last_exact = (obs_x, obs_y)

    def _apply_minimap(self, observation: tuple[float, float]) -> None:
        obs_x, obs_y = float(observation[0]), float(observation[1])
        span = self._minimap_pixel_span * self._minimap_snap_pixels
        error_x = obs_x - self.world_x
        error_y = obs_y - self.world_y
        if abs(error_x) > span or abs(error_y) > span:
            # 稀疏量化纠偏：偏差超过容差才拉回，平时不拉偏物理速度
            self.world_x = obs_x
            self.world_y = obs_y
            logger.debug("小地图观测纠偏：误差 (%.2f, %.2f) 超出容差 %.2f", error_x, error_y, span)
