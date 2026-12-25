"""Arbiter 运行时状态：姿态、精力、Buff/连招计时、失败边冷却、卡死与喝药判定。

本模块只有可变状态与纯时间戳计算，不读画面、不发输入、不产出 ActionIntent。
"""

from __future__ import annotations

from enum import Enum

from config.bot_config import FatigueTuning


class FatigueMode(Enum):
    """精力只分活动/休息；效率与失误由连续精力值驱动，不再做三档行为切换。"""

    ACTIVE = "active"
    # 旧名称保留为别名，避免外部日志/旧测试按旧枚举名引用时崩溃
    FOCUSED = "active"
    PATROL = "active"
    RESTING = "resting"


POTION_CHECK_DELAY_SEC = 0.5
HP_EPSILON = 1e-6
STUCK_MOVE_EPSILON = 1.0


class ArbiterState:
    """跨帧保留的裁决状态（非跨层契约，不冻结）。"""

    def __init__(self, initial_energy: float = 1.0) -> None:
        self.energy = min(1.0, max(0.0, float(initial_energy)))
        self.mode = FatigueMode.ACTIVE
        self.rest_spot: tuple[str, float, float] | None = None
        self.rest_destination: tuple[str, float, float] | None = None
        self.rest_started_at: float | None = None
        self.rest_entry_energy: float | None = None
        self.rest_target_sec: float | None = None
        self.rest_interrupts = 0
        self.rest_completions = 0
        self.short_rest_until = 0.0
        self.next_short_rest_at: float | None = None
        self.short_rest_completions = 0
        self.rest_reentry_cooldown_until = 0.0
        self.last_rest_exit_reason = ""
        self.energy_gap_total = 0.0
        self.last_energy_gap = 0.0
        self.idle_pauses = 0
        self.failed_potions = 0
        self.last_facing = 1
        self.last_target: tuple[float, float] | None = None

        self._last_activity: str | None = None
        self._last_energy_time: float | None = None
        self._energy_frozen = False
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
        self._idle_pause_started_at: float | None = None
        self._idle_pause_activity: str | None = None
        self._idle_pause_cooldown_until = 0.0
        self._idle_probe_at: float | None = None
        self._last_nudge_at: float | None = None
        self._last_sweep_at: float | None = None
        self._attack_fatigue_ready_at = 0.0

    # ---------------- 精力 ----------------

    def advance_energy(
        self, now: float, fatigue: FatigueTuning, *, frozen: bool = False
    ) -> None:
        """按上一帧的活动类型结算精力：战斗/移动消耗，休息恢复，待机不变。

        frozen=True（急停/失焦/人工接管）时只推进时间戳，绝不加减精力。
        """
        if self._last_energy_time is None:
            self._last_energy_time = now
            return
        dt = min(max(now - self._last_energy_time, 0.0), 0.5)
        self._last_energy_time = now
        if dt <= 0.0 or frozen or self._energy_frozen:
            return
        if self._last_activity == "rest":
            self.energy += self._rest_energy_rate(fatigue) * dt
        elif self._last_activity in ("attack", "move"):
            self.energy -= fatigue.energy_drain_per_sec * dt
        self.energy = min(1.0, max(0.0, self.energy))

    def _rest_energy_rate(self, fatigue: FatigueTuning) -> float:
        """休息回速：最快也只会让「最短休息」刚好补到 recover 阈值。

        这样"按已休息时长比例补回"才有意义：休息 1/8 时长就只补回约 1/8 缺口，
        不会出现 0.2 秒就睡饱、打断后直接满血的情况。
        """
        rate = max(0.0, fatigue.energy_gain_per_sec)
        if self.rest_started_at is None or self.rest_entry_energy is None:
            return rate
        span = self.rest_target_sec
        if span is None:
            span = fatigue.min_rest_sec
        span = max(1e-6, float(span))
        needed = max(0.0, fatigue.recover_energy_threshold - self.rest_entry_energy)
        return min(rate, needed / span)

    def freeze_energy(self, now: float) -> None:
        """冻结精力：期间不消耗也不恢复（急停/失焦/人工接管）。"""
        self._energy_frozen = True
        self._last_energy_time = float(now)

    def resume_energy(self, now: float) -> None:
        """解除冻结并从当前时刻重新计时，避免把暂停时长一次性补算。"""
        self._energy_frozen = False
        self._last_energy_time = float(now)

    @property
    def energy_frozen(self) -> bool:
        return self._energy_frozen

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
        self._idle_pause_started_at = None
        self._idle_probe_at = None
        self._last_energy_time = None
        self._last_activity = None
        self._energy_frozen = False
        self._attack_fatigue_ready_at = 0.0

    def enter_rest(
        self,
        spot: tuple[str, float, float] | None,
        now: float,
        target_sec: float | None = None,
    ) -> None:
        self.mode = FatigueMode.RESTING
        self.rest_spot = spot
        self.rest_started_at = now
        self.rest_entry_energy = self.energy
        self.rest_target_sec = None if target_sec is None else max(1e-6, float(target_sec))

    def exit_rest(self) -> None:
        self.mode = FatigueMode.ACTIVE
        self.rest_spot = None
        self.rest_started_at = None
        self.rest_entry_energy = None
        self.rest_target_sec = None

    def set_mode(self, mode: FatigueMode) -> None:
        self.mode = mode
        if mode is not FatigueMode.RESTING:
            self.rest_spot = None
            self.rest_started_at = None
            self.rest_entry_energy = None
            self.rest_target_sec = None

    def clear_rest_destination(self) -> None:
        self.rest_destination = None

    def attack_fatigue_blocked(self, now: float) -> bool:
        return float(now) < self._attack_fatigue_ready_at

    def apply_attack_fatigue(
        self, now: float, efficiency: float, fatigue: FatigueTuning
    ) -> float:
        """精力越低攻击后额外间隔越长，体现刷怪效率连续下降。"""
        delay = max(0.0, 1.0 - min(1.0, max(0.0, float(efficiency)))) * max(
            0.0, float(fatigue.attack_interval_penalty_sec)
        )
        self._attack_fatigue_ready_at = float(now) + delay
        return delay

    # ---------------- 就地休息：补回 / 冷却 / 指标 ----------------

    def rest_elapsed(self, now: float) -> float:
        if self.rest_started_at is None:
            return 0.0
        return max(0.0, float(now) - self.rest_started_at)

    def interrupt_rest(self, now: float, fatigue: FatigueTuning, reason: str) -> float:
        """被打断：按已休息时长比例补回精力（封顶 rest_recover_cap）。

        返回补回后的精力值。补回量只取决于"已经休息了多久"，不引入随机，
        因此不会出现"刚睡醒又要睡"的随机抖动。
        """
        elapsed = self.rest_elapsed(now)
        span = self.rest_target_sec if self.rest_target_sec is not None else fatigue.min_rest_sec
        ratio = min(1.0, elapsed / max(1e-6, float(span)))
        entry = self.energy if self.rest_entry_energy is None else self.rest_entry_energy
        target = entry + max(0.0, fatigue.recover_energy_threshold - entry) * ratio
        self.energy = min(fatigue.rest_recover_cap, max(self.energy, target))
        self.rest_interrupts += 1
        self.last_rest_exit_reason = str(reason)
        self.exit_rest()
        return self.energy

    def wake_from_rest(self, fatigue: FatigueTuning, jitter: float = 0.0) -> float:
        """自然睡醒：精力下限恒为 recover_energy_threshold，随机只会更高。"""
        floor = fatigue.recover_energy_threshold
        wake = floor + max(0.0, float(jitter))
        self.energy = min(1.0, max(self.energy, wake))
        self.rest_completions += 1
        self.last_rest_exit_reason = "recovered"
        self.exit_rest()
        return self.energy

    def set_rest_cooldown(self, until: float) -> None:
        self.rest_reentry_cooldown_until = float(until)

    def rest_cooldown_active(self, now: float) -> bool:
        return float(now) < self.rest_reentry_cooldown_until

    def rest_cooldown_remaining(self, now: float) -> float:
        return max(0.0, self.rest_reentry_cooldown_until - float(now))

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
        return self._idle_pause_until > 0.0 and now < self._idle_pause_until

    def end_idle_pause(self, now: float, cooldown_sec: float) -> float:
        """结束已到期的走神停顿：返回实际停顿秒数（未结束返回 0）。"""
        if self._idle_pause_started_at is None or now < self._idle_pause_until:
            return 0.0
        paused = max(0.0, self._idle_pause_until - self._idle_pause_started_at)
        self._idle_pause_cooldown_until = self._idle_pause_until + max(0.0, float(cooldown_sec))
        self._idle_pause_until = 0.0
        self._idle_pause_started_at = None
        return paused

    def apply_idle_energy_gap(self, paused_sec: float, fatigue: FatigueTuning) -> float:
        """阻塞结束后补算精力：按停顿前的活动强度补扣，发呆本身不计恢复。

        返回本帧补扣掉的精力值（energy gap），供黑匣子记录。
        """
        activity = self._idle_pause_activity
        self._idle_pause_activity = None
        if paused_sec <= 0.0 or activity not in ("attack", "move"):
            return 0.0
        before = self.energy
        self.energy = max(0.0, self.energy - fatigue.energy_drain_per_sec * paused_sec)
        applied = before - self.energy
        self.energy_gap_total += applied
        self.last_energy_gap = applied
        return applied

    def consume_energy_gap(self) -> float:
        """取走最近一次 energy gap（一次性，供写进本帧 debug_meta）。"""
        gap = self.last_energy_gap
        self.last_energy_gap = 0.0
        return gap

    def idle_probe_due(self, now: float, interval_sec: float) -> bool:
        """10Hz 节流：走神概率只在固定间隔评估一次，避免逐帧重抽。"""
        interval = max(1e-3, float(interval_sec))
        if self._idle_probe_at is None or now - self._idle_probe_at >= interval:
            self._idle_probe_at = float(now)
            return True
        return False

    def idle_pause_allowed(self, now: float) -> bool:
        return now >= self._idle_pause_cooldown_until

    def start_idle_pause(self, now: float, duration_sec: float) -> None:
        duration = max(0.0, float(duration_sec))
        if duration <= 0.0:
            return
        self._idle_pause_until = now + duration
        self._idle_pause_started_at = float(now)
        self._idle_pause_activity = self._last_activity
        self.idle_pauses += 1

    # ---------------- P5 微调脉冲 ----------------

    def p5_nudge_due(self, now: float, interval_sec: float) -> bool:
        if self._last_nudge_at is None:
            self._last_nudge_at = float(now)
            return False
        return (now - self._last_nudge_at) >= max(1.0, float(interval_sec))

    def mark_p5_nudge(self, now: float) -> None:
        self._last_nudge_at = float(now)

    # ---------------- 定时溜达清地板 ----------------

    def patrol_sweep_due(self, now: float, interval_sec: float) -> bool:
        if self._last_sweep_at is None:
            self._last_sweep_at = now
            return False
        return (now - self._last_sweep_at) >= interval_sec

    def mark_sweep(self, now: float) -> None:
        self._last_sweep_at = now
