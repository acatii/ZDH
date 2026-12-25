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
#: 小残差时的软纠偏增益：不直接改写位置，避免单帧量化噪声污染速度积分
MINIMAP_SOFT_GAIN = 0.35
#: 超过"容差×该倍数"的观测视为可疑大跳变（快速下落/滚动滞后/黄点钳制），
#: 必须连续多帧自证一致才允许重锚，禁止单帧瞬跳直接改写坐标
MINIMAP_JUMP_PIXELS = 3.0
MINIMAP_JUMP_CONFIRM_FRAMES = 3
#: 重锚还必须具备"独立证据"：观测轨迹单调（净位移/总行程≥该比例），
#: 否则恒定重复的错值（小地图黄点被视口钳制）会把错误坐标确认成真值
MINIMAP_REANCHOR_MONOTONIC_RATIO = 0.85
MINIMAP_REANCHOR_MIN_TRAVEL = 0.5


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
        minimap_pixel_span: float = 16.0,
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
        self._obs_pending: tuple[float, float] | None = None
        self._obs_first: tuple[float, float] | None = None
        self._obs_travel = 0.0
        self._obs_consistent = 0
        self.observation_epoch = 0
        self.reanchor_count = 0
        self.initialized = False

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
        self._obs_pending = None
        self._obs_first = None
        self._obs_travel = 0.0
        self._obs_consistent = 0
        self.initialized = True

    def bump_epoch(self) -> None:
        """观测基准换代（换图/钳制状态切换/分辨率变化）。

        换代后禁止跨基准累计"连续一致"证据，否则两段不同基准下的
        相同读数会被拼成一次虚假确认。
        """
        self.observation_epoch += 1
        self._obs_pending = None
        self._obs_first = None
        self._obs_travel = 0.0
        self._obs_consistent = 0

    def preview_position(
        self, dt: float, last_holds: Iterable[str]
    ) -> tuple[float, float]:
        """按给定按键与时长外推位置，但**不改写任何内部状态**。

        用于补偿流水线延迟：感知结果来自 `captured_at` 时刻的帧，裁决在 `now` 执行，
        两者之间的位移必须补上，否则裁决拿到的是滞后一个感知周期的坐标。
        这里复用同一套积分公式（同一个 `_predict`），只是把结果算完立刻回滚，
        因此不会污染真实速度/位置，也不会影响下一次融合。
        """
        if dt < 0:
            raise ValueError(f"dt 不得为负：{dt}")
        step = min(float(dt), self._max_dt_sec)
        if step <= 0.0:
            return (self.world_x, self.world_y)
        state = (self.world_x, self.world_y, self.vx, self.vy, self._idle_sec)
        try:
            self._predict(step, set(last_holds))
            return (self.world_x, self.world_y)
        finally:
            self.world_x, self.world_y, self.vx, self.vy, self._idle_sec = state

    def update(
        self,
        dt: float,
        last_holds: Iterable[str],
        player_world_pos: tuple[float, float] | None = None,
        minimap_world_pos: tuple[float, float] | None = None,
        *,
        minimap_y_valid: bool = True,
        minimap_force_reanchor: bool = False,
    ) -> None:
        """先按上一帧按键积分预测，再按观测优先级融合；观测全缺则进入盲区统计。

        minimap_y_valid=False 表示纵轴观测被 UI 钳制/不可信，只用横轴纠偏；
        minimap_force_reanchor=True 表示上层已有独立证据（例如观测落在合法平台），
        允许跳过"轨迹单调"检查直接重锚。
        """
        if dt < 0:
            raise ValueError(f"dt 不得为负：{dt}")
        step = min(float(dt), self._max_dt_sec)
        self._last_dt = step

        self._predict(step, set(last_holds))

        if player_world_pos is not None:
            self._apply_exact(player_world_pos, step)
            self._clear_blind()
        elif minimap_world_pos is not None:
            self._apply_minimap(
                minimap_world_pos,
                y_valid=minimap_y_valid,
                force_reanchor=minimap_force_reanchor,
            )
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
            decay = min(1.0, self._damping * dt)
            # 水平/垂直轴独立处理：例如按上爬绳时水平速度必须衰减归零，
            # 否则会带着跑动残余 vx 无限横移，把世界坐标带离绳索触发假漂移
            if direction_x == 0:
                self.vx -= self.vx * decay
            else:
                self.vx += self._accel * direction_x * dt
                self.vx = max(-self._walk_speed, min(self._walk_speed, self.vx))
            if direction_y == 0:
                self.vy -= self.vy * decay
            else:
                self.vy += self._accel * direction_y * dt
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

    def _reset_obs_evidence(self) -> None:
        self._obs_pending = None
        self._obs_first = None
        self._obs_travel = 0.0
        self._obs_consistent = 0

    def _apply_minimap(
        self,
        observation: tuple[float, float],
        *,
        y_valid: bool = True,
        force_reanchor: bool = False,
    ) -> None:
        """融合小地图观测：容差内软纠偏，大跳变需连续一致 + 轨迹单调才重锚。

        快速下落/滚动滞后/黄点被视口钳制时，小地图单帧观测可能是错位值
        （实测偏差可达 125px）；若"超容差就改写坐标"，会被错误观测拉走后锁死。
        y_valid=False 表示纵轴被 UI 钳制，只保留横轴纠偏。
        """
        obs_x = float(observation[0])
        obs_y = float(observation[1])
        if not self.initialized:
            # 首帧定位（含 VR+滚动窗口回退）没有先验可比，直接采信
            self.world_x = obs_x
            if y_valid:
                self.world_y = obs_y
            self.vx = 0.0
            self.vy = 0.0
            self.initialized = True
            return
        if not y_valid:
            # 纵轴不可信：保持运动学预测，只纠横轴
            obs_y = self.world_y

        span = self._minimap_pixel_span * self._minimap_snap_pixels
        error_x = obs_x - self.world_x
        error_y = obs_y - self.world_y
        error = max(abs(error_x), abs(error_y))
        if error <= span * MINIMAP_JUMP_PIXELS:
            # 容差范围内（≥2 个量化步长）：软纠偏，不覆盖速度
            self.world_x += error_x * MINIMAP_SOFT_GAIN
            self.world_y += error_y * MINIMAP_SOFT_GAIN
            self._reset_obs_evidence()
            return

        # 可疑大跳变：累计"连续一致"与"轨迹行程"，二者都要满足才允许重锚
        if self._obs_pending is not None and max(
            abs(obs_x - self._obs_pending[0]), abs(obs_y - self._obs_pending[1])
        ) <= span:
            self._obs_consistent += 1
            self._obs_travel += max(
                abs(obs_x - self._obs_pending[0]), abs(obs_y - self._obs_pending[1])
            )
        else:
            self._obs_consistent = 1
            self._obs_travel = 0.0
            self._obs_first = (obs_x, obs_y)
        self._obs_pending = (obs_x, obs_y)

        first = self._obs_first or (obs_x, obs_y)
        net = max(abs(obs_x - first[0]), abs(obs_y - first[1]))
        monotonic = (
            self._obs_travel > 0.0
            and net >= span * MINIMAP_REANCHOR_MIN_TRAVEL
            and net / self._obs_travel >= MINIMAP_REANCHOR_MONOTONIC_RATIO
        )
        if self._obs_consistent >= MINIMAP_JUMP_CONFIRM_FRAMES:
            if force_reanchor or monotonic:
                old_x, old_y = self.world_x, self.world_y
                self.world_x = obs_x
                if y_valid:
                    self.world_y = obs_y
                self.vx = 0.0
                self.vy = 0.0
                self.reanchor_count += 1
                self._reset_obs_evidence()
                logger.warning(
                    "小地图大跳变重锚到 (%.1f, %.1f)（原预测 %.1f, %.1f，独立证据=%s）",
                    obs_x,
                    obs_y,
                    old_x,
                    old_y,
                    "上层确认" if force_reanchor else "轨迹单调",
                )
            elif self._obs_consistent == MINIMAP_JUMP_CONFIRM_FRAMES:
                # 多帧完全相同且无位移：典型的小地图贴边钳制，拒绝该值
                logger.warning(
                    "拒绝恒定大跳变观测 (%.1f, %.1f)：轨迹无位移，疑似黄点被视口钳制",
                    obs_x,
                    obs_y,
                )

