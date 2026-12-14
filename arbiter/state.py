"""Arbiter 运行时状态：姿态、精力、Buff/连招计时、失败边冷却、卡死与喝药判定。

本模块只有可变状态与纯时间戳计算，不读画面、不发输入、不产出 ActionIntent。
"""

from __future__ import annotations

from enum import Enum

from config.bot_config import FatigueTuning


class FatigueMode(Enum):
    """精力三态：高效专注 / 佛系巡逻 / 安全回神。"""

    FOCUSED = "focused"
    PATROL = "patrol"
    RESTING = "resting"


POTION_CHECK_DELAY_SEC = 0.5
HP_EPSILON = 1e-6
STUCK_MOVE_EPSILON = 1.0
IDLE_PAUSE_COOLDOWN_SEC = 12.0


class ArbiterState:
    """跨帧保留的裁决状态（非跨层契约，不冻结）。"""

    def __init__(self, initial_energy: float = 1.0) -> None:
        self.energy = min(1.0, max(0.0, float(initial_energy)))
        self.mode = FatigueMode.FOCUSED
        self.rest_spot: tuple[str, float, float] | None = None
        self.rest_started_at: float | None = None
        self.failed_potions = 0
        self.last_facing = 1
        self.last_target: tuple[float, float] | None = None

        self._last_activity: str | None = None
        self._last_energy_time: float | None = None
        self._buff_until: dict[str, float] = {}
        self._skill_ready_at: dict[str, float] = {}
        self._combo_stacks: dict[str, int] = {}
        self._combo_followup_until: dict[str, float] = {}
        self._combo_unlock_until: dict[str, float] = {}
        self._edge_block_until: dict[str, float] = {}
        self._last_hp: float | None = None
        self._last_mp: float | None = None
        self._pending_potion: tuple[str, float, float, float] | None = None
        self._last_pet_feed: float | None = None
        self._stuck_since: float | None = None
        self._last_position: tuple[float, float] | None = None
        self._whiff_since: float | None = None
        self._whiff_signature: tuple[int, float, float] | None = None
        self._whiff_block_node: str | None = None
        self._whiff_block_until = 0.0
        self._idle_pause_until = 0.0
        self._idle_pause_cooldown_until = 0.0
        self._last_sweep_at: float | None = None

    # ---------------- 精力 ----------------

    def advance_energy(self, now: float, fatigue: FatigueTuning) -> None:
        """按上一帧的活动类型结算精力：战斗/移动消耗，休息恢复，待机不变。"""
        if self._last_energy_time is None:
            self._last_energy_time = now
            return
        dt = min(max(now - self._last_energy_time, 0.0), 0.5)
        self._last_energy_time = now
        if dt <= 0.0:
            return
        if self._last_activity == "rest":
            self.energy += fatigue.energy_gain_per_sec * dt
        elif self._last_activity in ("attack", "move"):
            self.energy -= fatigue.energy_drain_per_sec * dt
        self.energy = min(1.0, max(0.0, self.energy))

    def set_activity(self, activity: str, now: float) -> None:
        self._last_activity = activity
        if self._last_energy_time is None:
            self._last_energy_time = now

    @property
    def last_activity(self) -> str | None:
        return self._last_activity

    def reset_transient(self) -> None:
        """清空瞬态计时与残留判断，保留精力/Buff/失败边等长期状态。"""
        self._stuck_since = None
        self._last_position = None
        self._whiff_since = None
        self._whiff_signature = None
        self._pending_potion = None
        self._idle_pause_until = 0.0
        self._last_energy_time = None
        self._last_activity = None

    def enter_rest(self, spot: tuple[str, float, float] | None, now: float) -> None:
        self.mode = FatigueMode.RESTING
        self.rest_spot = spot
        self.rest_started_at = now

    def exit_rest(self) -> None:
        self.mode = FatigueMode.FOCUSED
        self.rest_spot = None
        self.rest_started_at = None

    def set_mode(self, mode: FatigueMode) -> None:
        self.mode = mode
        if mode is not FatigueMode.RESTING:
            self.rest_spot = None
            self.rest_started_at = None

    # ---------------- 技能 / Buff ----------------

    def skill_ready(self, skill_id: str, now: float) -> bool:
        return now >= self._skill_ready_at.get(skill_id, 0.0)

    def mark_cast(self, skill_id: str, now: float, cooldown_sec: float) -> None:
        self._skill_ready_at[skill_id] = now + max(0.0, cooldown_sec)

    def register_buff(self, skill_id: str, now: float, duration_sec: float) -> None:
        self._buff_until[skill_id] = now + max(0.0, duration_sec)

    def buff_remaining(self, skill_id: str, now: float) -> float:
        return max(0.0, self._buff_until.get(skill_id, 0.0) - now)

    # ---------------- 连招 ----------------

    @property
    def combo_stacks(self) -> dict[str, int]:
        return dict(self._combo_stacks)

    def add_combo_stack(self, rule_id: str, now: float, required_stacks: int) -> bool:
        """累加 A 技能层数；满层则清零并返回 True（由调用方打开解锁窗口）。"""
        stacks = self._combo_stacks.get(rule_id, 0) + 1
        if stacks >= required_stacks:
            self._combo_stacks[rule_id] = 0
            return True
        self._combo_stacks[rule_id] = stacks
        return False

    def set_combo_unlock(self, rule_id: str, now: float, window_sec: float) -> None:
        self._combo_unlock_until[rule_id] = now + max(0.0, window_sec)

    def open_combo_sequence(self, rule_id: str, now: float, window_sec: float) -> None:
        self._combo_followup_until[rule_id] = now + max(0.0, window_sec)

    def is_combo_followup(self, rule_id: str, now: float) -> bool:
        return now <= self._combo_followup_until.get(rule_id, -1.0)

    def is_combo_unlocked(self, rule_id: str, now: float) -> bool:
        return now <= self._combo_unlock_until.get(rule_id, -1.0)

    def clear_combo(self, rule_id: str) -> None:
        self._combo_followup_until.pop(rule_id, None)
        self._combo_unlock_until.pop(rule_id, None)
        self._combo_stacks.pop(rule_id, None)

    def close_combo_windows(self, rule_id: str) -> None:
        """只关闭时间窗（连招已完成），保留层数计数。"""
        self._combo_followup_until.pop(rule_id, None)
        self._combo_unlock_until.pop(rule_id, None)

    # ---------------- 失败边遗忘冷却 ----------------

    def block_edge(self, edge_id: str, now: float, ttl_sec: float) -> None:
        self._edge_block_until[edge_id] = now + max(0.0, ttl_sec)

    def is_edge_blocked(self, edge_id: str, now: float) -> bool:
        until = self._edge_block_until.get(edge_id)
        if until is None:
            return False
        if now >= until:
            self._edge_block_until.pop(edge_id, None)
            return False
        return True

    def blocked_edges(self, now: float) -> frozenset[str]:
        """当前仍生效的黑名单边；到点即自动遗忘。"""
        expired = [eid for eid, until in self._edge_block_until.items() if now >= until]
        for eid in expired:
            self._edge_block_until.pop(eid, None)
        return frozenset(self._edge_block_until)

    # ---------------- 喝药与受击 ----------------

    def has_pending_potion(self, now: float) -> bool:
        if self._pending_potion is None:
            return False
        return (now - self._pending_potion[3]) < POTION_CHECK_DELAY_SEC

    def note_potion(self, kind: str, hp: float, mp: float, now: float) -> None:
        self._pending_potion = (kind, float(hp), float(mp), now)

    def observe_vitals(self, hp: float, mp: float, now: float) -> bool:
        """判定喝药是否生效并累计无效次数；返回本帧是否掉血（受击）。"""
        damaged = self._last_hp is not None and hp < self._last_hp - HP_EPSILON
        self._last_hp = hp
        self._last_mp = mp

        if self._pending_potion is None:
            return damaged
        kind, hp_at, mp_at, at = self._pending_potion
        if now - at < POTION_CHECK_DELAY_SEC:
            return damaged
        if kind == "hp":
            healed = hp > hp_at + HP_EPSILON
        else:
            healed = mp > mp_at + HP_EPSILON
        self.failed_potions = 0 if healed else self.failed_potions + 1
        self._pending_potion = None
        return damaged

    # ---------------- 宠物喂养 ----------------

    def pet_feed_due(self, now: float, interval_sec: float, jitter_sec: float) -> bool:
        if self._last_pet_feed is None:
            self._last_pet_feed = now
            return False
        due_at = max(1.0, interval_sec - max(0.0, jitter_sec))
        return (now - self._last_pet_feed) >= due_at

    def mark_pet_fed(self, now: float) -> None:
        self._last_pet_feed = now

    # ---------------- 卡死判定 ----------------

    def update_position(self, now: float, x: float, y: float) -> float:
        """返回"该动却没动"的持续时长；只在上一帧是移动指令时累计。"""
        if self._last_position is None:
            self._last_position = (x, y)
            self._stuck_since = None
            return 0.0
        moved = abs(x - self._last_position[0]) + abs(y - self._last_position[1])
        self._last_position = (x, y)
        if self._last_activity != "move":
            self._stuck_since = None
            return 0.0
        if moved >= STUCK_MOVE_EPSILON:
            self._stuck_since = None
            return 0.0
        if self._stuck_since is None:
            self._stuck_since = now
        return now - self._stuck_since

    def reset_stuck(self) -> None:
        self._stuck_since = None

    # ---------------- 空挥（打不动）判定 ----------------

    def update_whiff(
        self,
        now: float,
        monsters: list[tuple[float, float]] | tuple[tuple[float, float], ...],
        px: float,
        py: float,
    ) -> float:
        """攻击中目标数量与最近目标坐标长时间不变时，返回空挥持续时长。"""
        if self._last_activity != "attack" or not monsters:
            self._whiff_since = None
            self._whiff_signature = None
            return 0.0
        nearest = min(monsters, key=lambda m: abs(m[0] - px) + abs(m[1] - py))
        signature = (len(monsters), round(nearest[0], 1), round(nearest[1], 1))
        if signature != self._whiff_signature:
            self._whiff_signature = signature
            self._whiff_since = now
            return 0.0
        if self._whiff_since is None:
            self._whiff_since = now
            return 0.0
        return now - self._whiff_since

    def reset_whiff(self) -> None:
        self._whiff_since = None
        self._whiff_signature = None

    def block_whiff_area(self, node_id: str | None, now: float, ttl_sec: float) -> None:
        self._whiff_block_node = node_id
        self._whiff_block_until = now + max(0.0, ttl_sec)

    def is_whiff_blocked(self, node_id: str, now: float) -> bool:
        if now >= self._whiff_block_until:
            return False
        return self._whiff_block_node == node_id

    # ---------------- 拟人走神停顿 ----------------

    def idle_pause_active(self, now: float) -> bool:
        if now < self._idle_pause_until:
            return True
        if self._idle_pause_until > 0.0:
            self._idle_pause_cooldown_until = self._idle_pause_until + IDLE_PAUSE_COOLDOWN_SEC
            self._idle_pause_until = 0.0
        return False

    def idle_pause_allowed(self, now: float) -> bool:
        return now >= self._idle_pause_cooldown_until

    def start_idle_pause(self, now: float, duration_sec: float) -> None:
        self._idle_pause_until = now + max(0.0, duration_sec)

    # ---------------- 定时溜达清地板 ----------------

    def patrol_sweep_due(self, now: float, interval_sec: float) -> bool:
        if self._last_sweep_at is None:
            self._last_sweep_at = now
            return False
        return (now - self._last_sweep_at) >= interval_sec

    def mark_sweep(self, now: float) -> None:
        self._last_sweep_at = now
