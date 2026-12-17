"""Executor：把 ActionIntent 非阻塞地翻译成 InputCommand。

原则：
- 绝不调用硬件、绝不 sleep；所有长动作都由「时间戳 + 相位」推进，单帧只算一小步；
- 输出只有三样：期望长按集合 desired_holds、脉冲序列 pulses、急停释放标记 release_all；
- 左右方向互斥由本层硬保证，出现冲突直接丢弃 right。

内部状态只有相位与计时，不缓存画面、不参与决策。
"""

from __future__ import annotations

import logging
import random

from config.bot_config import BotConfig
from config.physics_profile import DEFAULT_OBS_LAG_SEC
from config.skill_profile import JobSkillProfile
from core.contracts import ActionIntent, InputCommand, WorldSnapshot
from core.failcodes import FailCode

logger = logging.getLogger(__name__)

DEFAULT_RNG_SEED = 20240101
PREEMPT_INTENT_TYPES = frozenset({"emergency_stop", "yield"})
EDGE_ACTIONS = frozenset({"drop_down", "climb_up", "portal", "jump_up", "jump_step"})

ARRIVE_DEADBAND = 3.0
BRAKE_GAIN_SEC = 0.12
PULSE_MS_MIN = 45
PULSE_MS_MAX = 85
FACING_ALIGN_MS = 45
NUDGE_PULSE_MIN_MS = 20
NUDGE_PULSE_MAX_MS = 200

DASH_ISOLATE_SEC = 0.35
AIR_LOCK_SEC = 0.25
DROP_PRESS_SEC = 0.10
DROP_POST_JUMP_SEC = 0.08
DROP_JUMP_MS = 60
CLIMB_GUARD_SEC = 0.15
CLIMB_TRIGGER_DEADBAND = 6.0
CLIMB_STALL_SEC = 0.80
CLIMB_RISE_EPS = 2.0
MAX_CLIMB_RETRIES = 2
JUMP_TRIGGER_DEADBAND = 10.0
JUMP_PULSE_MS = 60
JUMP_LAUNCH_GUARD_SEC = 0.10
JUMP_LAUNCH_SETTLE_SPEED = 30.0
JUMP_MAX_AIR_SEC = 0.95
JUMP_LAND_RISE_EPS = 8.0
JUMP_LAND_VY_EPS = 30.0
JUMP_STEP_HOLD_SEC = 0.45
MAX_JUMP_RETRIES = 2
PORTAL_COOLDOWN_SEC = 0.60
BREATH_RELEASE_SEC = 0.08
BREATH_HOLD_MIN_SEC = 2.5
BREATH_HOLD_MAX_SEC = 3.5


class Executor:
    """非阻塞双手执行状态机。"""

    def __init__(
        self,
        skills: JobSkillProfile,
        config: BotConfig,
        obs_lag_sec: float = DEFAULT_OBS_LAG_SEC,
        rng: random.Random | None = None,
    ) -> None:
        self._skills = skills
        self._config = config
        self._obs_lag_sec = max(0.0, float(obs_lag_sec))
        self._rng = rng if rng is not None else random.Random(DEFAULT_RNG_SEED)
        self.reset()

    # ---------------- 对外 ----------------

    def reset(self) -> None:
        """清空一切瞬态：施法锁、连招键、爬绳重试、瞬移/空中屏障。"""
        self._dash_isolate_until = 0.0
        self._air_lock_until = 0.0
        self._cast_lock_until = 0.0
        self._attack_holds: set[str] = set()
        self._attack_hold_since: float | None = None
        self._attack_release_until = 0.0
        self._hold_breath_sec = self._rng.uniform(BREATH_HOLD_MIN_SEC, BREATH_HOLD_MAX_SEC)
        self._facing: int | None = None
        self._edge_action: str | None = None
        self._edge_phase = 0
        self._edge_phase_at = 0.0
        self._edge_started_at = 0.0
        self._edge_retries = 0
        self._edge_anchor_y: float | None = None
        self._portal_cooldown_until = 0.0
        # 原子动作边界内挂起的旁路动作（如喝药）与上一帧持键
        self._pending_side: list[str] = []
        self._last_holds: set[str] = set()
        self._step_fail_codes: list[str] = []

    # ---------------- 对外只读 ----------------

    def pop_fail_codes(self) -> tuple[str, ...]:
        """取出本帧产生的稳定失败码（由 Runner 合并进 debug_meta/黑匣子）。"""
        codes = tuple(self._step_fail_codes)
        self._step_fail_codes = []
        return codes

    def _mark_fail(self, code: FailCode) -> None:
        value = code.value
        if value not in self._step_fail_codes:
            self._step_fail_codes.append(value)

    def step(self, intent: ActionIntent, snapshot: WorldSnapshot, now: float) -> InputCommand:
        """单帧推进：返回本帧应下发的输入命令。"""
        timestamp = float(now)
        self._step_fail_codes = []

        # 喝药是旁路动作：原子动作窗口内只挂起，绝不 reset/全释放抢占
        if intent.intent_type == "potion":
            return self._handle_potion(intent, timestamp)

        if intent.force_preempt or intent.intent_type in PREEMPT_INTENT_TYPES:
            self.reset()
            return InputCommand(frozenset(), (), True, timestamp)

        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        emitted: set[str] = set()

        # 动作边界已到：先补发此前挂起的旁路动作（例如喝药）
        if self._pending_side and not self._atomic_action_active(timestamp):
            for key in self._pending_side:
                pulses.append((key, self._pulse_ms()))
                emitted.add(key)
            self._pending_side.clear()

        # 旁路动作：喂宠 / 喝药等，只发短脉冲，不打断移动长按
        for action in intent.side_actions:
            key = self._resolve_side_key(action)
            if key is None or key in emitted:
                continue
            if self._atomic_action_active(timestamp):
                self._queue_pending_side(key)
                continue
            pulses.append((key, self._pulse_ms()))
            emitted.add(key)

        # P5 微调脉冲：时长 = 基础毫秒 × 疲劳系数，系数只从 debug_meta 读取
        for key, duration_ms in self._nudge_pulses(intent):
            if key in emitted:
                continue
            pulses.append((key, duration_ms))
            emitted.add(key)

        if intent.intent_type == "attack":
            attack_holds, attack_pulses = self._handle_attack(intent, snapshot, timestamp)
            holds |= attack_holds
            pulses.extend(attack_pulses)
        elif intent.intent_type == "dash":
            dash_holds, dash_pulses = self._handle_dash(intent, snapshot, timestamp)
            holds |= dash_holds
            pulses.extend(dash_pulses)
        elif intent.intent_type in ("navigate", "reposition", "rest"):
            edge_action = intent.debug_meta.get("edge_action")
            if isinstance(edge_action, str) and edge_action in EDGE_ACTIONS:
                edge_holds, edge_pulses = self._handle_edge(
                    edge_action, intent, snapshot, timestamp
                )
                holds |= edge_holds
                pulses.extend(edge_pulses)
            else:
                self._edge_action = None
                holds |= self._steer(intent, snapshot, timestamp)
        elif intent.intent_type == "unstuck":
            pulses.append(("jump", self._pulse_ms()))
            target_x = intent.target_x
            direction = "right" if (target_x is None or target_x >= snapshot.world_x) else "left"
            pulses.append((direction, self._pulse_ms()))
            self._edge_action = None
        else:
            # hold / idle / potion / buff 类：只保留旁路脉冲；
            # 已起手的下跳动作要继续走完按键时序，不能被 hold 中途掐断
            if self._edge_action == "drop_down":
                edge_holds, edge_pulses = self._handle_edge(
                    "drop_down", intent, snapshot, timestamp
                )
                holds |= edge_holds
                pulses.extend(edge_pulses)
            else:
                self._edge_action = None

        if intent.intent_type != "attack":
            self._attack_holds.clear()
            self._attack_hold_since = None

        # 左右互斥硬保证
        if "left" in holds and "right" in holds:
            logger.warning("左右方向冲突，丢弃 right")
            holds.discard("right")

        self._last_holds = set(holds)
        return InputCommand(frozenset(holds), tuple(pulses), False, timestamp)

    # ---------------- 喝药挂起 ----------------

    def _atomic_action_active(self, now: float) -> bool:
        """爬绳/下跳/滞空/后摇期间不得被喝药抢占。"""
        return (
            self._edge_action is not None
            or now < self._air_lock_until
            or now < self._cast_lock_until
        )

    def _queue_pending_side(self, key: str) -> None:
        if key not in self._pending_side:
            self._pending_side.append(key)
            logger.info("原子动作进行中，旁路动作 %s 已挂起等待动作边界", key)

    def _handle_potion(self, intent: ActionIntent, now: float) -> InputCommand:
        """喝药只发旁路脉冲：原子动作窗口内挂起，边界到后再补发。"""
        pulses: list[tuple[str, int]] = []
        emitted: set[str] = set()
        atomic = self._atomic_action_active(now)

        for action in intent.side_actions:
            key = self._resolve_side_key(action)
            if key is None:
                continue
            if atomic:
                self._queue_pending_side(key)
                continue
            pulses.append((key, self._pulse_ms()))
            emitted.add(key)

        if atomic:
            # 保持爬绳/下跳等当前持键，不 reset、不 release_all
            holds = set(self._last_holds) if self._edge_action is not None else set()
            return InputCommand(frozenset(holds), tuple(pulses), False, now)

        # 非原子窗口：先把此前挂起的旁路动作补发，再执行本次喝药
        if self._pending_side:
            for key in self._pending_side:
                if key not in emitted:
                    pulses.append((key, self._pulse_ms()))
                    emitted.add(key)
            self._pending_side.clear()
        self._attack_holds.clear()
        self._attack_hold_since = None
        self._last_holds = set()
        return InputCommand(frozenset(), tuple(pulses), False, now)

    # ---------------- P5 微调脉冲 ----------------

    def _nudge_pulses(self, intent: ActionIntent) -> tuple[tuple[str, int], ...]:
        """只认 debug_meta 里的微调参数：本层绝不回读上层裁决状态。

        非 P5（idle/rest）意图或缺少参数时一律不发，保证安全动作不受影响。
        """
        if intent.intent_type not in ("idle", "rest"):
            return ()
        key = intent.debug_meta.get("nudge_key")
        base = intent.debug_meta.get("nudge_pulse_ms")
        if not isinstance(key, str) or not key:
            return ()
        if not isinstance(base, (int, float)):
            return ()
        raw_factor = intent.debug_meta.get("humanize_k_dur", 1.0)
        factor = float(raw_factor) if isinstance(raw_factor, (int, float)) else 1.0
        duration = int(round(max(0.0, float(base)) * max(0.0, factor)))
        return ((key, min(NUDGE_PULSE_MAX_MS, max(NUDGE_PULSE_MIN_MS, duration))),)

    # ---------------- 走位 ----------------

    def _steer(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> set[str]:
        """前瞻补偿 + 惯性刹车：速度越大越早松键，且绝不同按左右。"""
        if now < self._dash_isolate_until or now < self._air_lock_until:
            return set()
        target_x = intent.target_x
        if target_x is None:
            return set()
        predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
        delta = target_x - predicted_x
        brake_distance = abs(snapshot.vx) * BRAKE_GAIN_SEC + ARRIVE_DEADBAND
        if abs(delta) <= brake_distance:
            return set()
        direction = "right" if delta > 0 else "left"
        self._facing = 1 if direction == "right" else -1
        return {direction}

    # ---------------- 攻击 ----------------

    def _handle_attack(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        key = self._skill_key(intent.target_id)
        if key is None:
            return holds, pulses

        facing = intent.debug_meta.get("facing")
        if isinstance(facing, int) and facing != 0 and facing != self._facing:
            pulses.append(("right" if facing > 0 else "left", FACING_ALIGN_MS))
            self._facing = facing

        can_hold = bool(intent.debug_meta.get("can_hold", True))
        cast_lock = float(intent.debug_meta.get("cast_lock_sec", 0.0) or 0.0)

        if can_hold and self._config.combat.hold_basic_attack:
            if now < self._attack_release_until:
                return holds, pulses
            if self._attack_hold_since is None:
                self._attack_hold_since = now
                self._cast_lock_until = now + cast_lock
            if now - self._attack_hold_since >= self._hold_breath_sec:
                # 真人换气：短暂松手再续按
                self._attack_hold_since = None
                self._attack_release_until = now + BREATH_RELEASE_SEC
                self._hold_breath_sec = self._rng.uniform(
                    BREATH_HOLD_MIN_SEC, BREATH_HOLD_MAX_SEC
                )
                self._attack_holds.discard(key)
                return holds, pulses
            holds.add(key)
            return holds, pulses

        if now < self._cast_lock_until and key not in self._attack_holds:
            self._mark_fail(FailCode.POST_CAST_CONFLICT)
            return holds, pulses
        self._cast_lock_until = now + cast_lock
        self._attack_holds.add(key)
        pulses.append((key, self._pulse_ms()))
        return holds, pulses

    # ---------------- 位移 ----------------

    def _handle_dash(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        key = self._skill_key(intent.target_id)
        if key is None:
            return holds, pulses

        facing = intent.debug_meta.get("facing")
        if isinstance(facing, int) and facing != 0 and facing != self._facing:
            pulses.append(("right" if facing > 0 else "left", FACING_ALIGN_MS))
            self._facing = facing

        pulses.append((key, self._pulse_ms()))
        # 落定隔离窗：瞬移后旧坐标不可信，暂不按旧位置反向走位
        self._dash_isolate_until = now + DASH_ISOLATE_SEC
        return holds, pulses

    # ---------------- 边动作（非阻塞组合键） ----------------

    def _handle_edge(
        self,
        action: str,
        intent: ActionIntent,
        snapshot: WorldSnapshot,
        now: float,
    ) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []

        if self._edge_action != action:
            self._edge_action = action
            self._edge_phase = 0
            self._edge_started_at = now
            self._edge_phase_at = now
            self._edge_retries = 0
            self._edge_anchor_y = None

        if action == "drop_down":
            return self._edge_drop_down(now)

        if action == "climb_up":
            return self._edge_climb_up(intent, snapshot, now)

        if action == "portal":
            return self._edge_portal(intent, snapshot, now)

        if action == "jump_up":
            return self._edge_jump_up(intent, snapshot, now)

        if action == "jump_step":
            return self._edge_jump_step(intent, snapshot, now)

        return holds, pulses

    def _edge_drop_down(self, now: float) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        if self._edge_phase == 0:
            if now - self._edge_started_at < DROP_PRESS_SEC:
                holds.add("down")
                return holds, pulses
            # 按下 down 后起跳，进入穿板
            self._edge_phase = 1
            self._edge_phase_at = now
            holds.add("down")
            pulses.append(("jump", DROP_JUMP_MS))
            return holds, pulses
        if self._edge_phase == 1:
            if now - self._edge_phase_at < DROP_POST_JUMP_SEC:
                holds.add("down")
                return holds, pulses
            # 松开 down，并锁住空中误触直到落地
            self._edge_phase = 0
            self._edge_action = None
            self._air_lock_until = now + AIR_LOCK_SEC
            return holds, pulses
        return holds, pulses

    def _edge_climb_up(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
        target_x = intent.target_x

        if self._edge_phase == 0:
            if target_x is not None and abs(target_x - predicted_x) > CLIMB_TRIGGER_DEADBAND:
                holds |= self._steer(intent, snapshot, now)
                return holds, pulses
            # 到达触发点：刹停进入起跳保护窗
            self._edge_phase = 1
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            return holds, pulses

        if self._edge_phase == 1:
            if now - self._edge_phase_at < CLIMB_GUARD_SEC:
                return holds, pulses
            self._edge_phase = 2
            self._edge_phase_at = now
            if self._edge_anchor_y is None:
                self._edge_anchor_y = snapshot.world_y

        # 持续按住 up 爬绳
        holds.add("up")
        anchor_y = self._edge_anchor_y if self._edge_anchor_y is not None else snapshot.world_y
        if snapshot.world_y < anchor_y - CLIMB_RISE_EPS:
            self._edge_anchor_y = snapshot.world_y
            self._edge_phase_at = now
            self._edge_retries = 0
            return holds, pulses

        if now - self._edge_phase_at >= CLIMB_STALL_SEC:
            if self._edge_retries < MAX_CLIMB_RETRIES:
                self._edge_retries += 1
                self._edge_phase_at = now
                side = "left" if self._edge_retries % 2 == 1 else "right"
                logger.info("爬绳 %s 秒未上升，第 %d 次微挪重试", CLIMB_STALL_SEC, self._edge_retries)
                pulses.append((side, self._pulse_ms()))
            else:
                logger.warning("爬绳重试已达上限，交回上层重新规划")
                self._mark_fail(FailCode.CLIMB_RETRY_EXHAUSTED)
                self._edge_action = None
                self._edge_phase = 0
        return holds, pulses

    def _edge_jump_up(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        """原地/矮台向上跳：先走到触发点刹停，再按跳；空中等待落定。"""
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
        target_x = intent.target_x

        if self._edge_phase == 0:
            if target_x is not None and abs(target_x - predicted_x) > JUMP_TRIGGER_DEADBAND:
                holds |= self._steer(intent, snapshot, now)
                return holds, pulses
            self._edge_phase = 1
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            self._edge_retries = 0
            return holds, pulses

        if self._edge_phase == 1:
            elapsed = now - self._edge_phase_at
            if elapsed < JUMP_LAUNCH_GUARD_SEC or (
                abs(snapshot.vx) > JUMP_LAUNCH_SETTLE_SPEED and elapsed < 0.35
            ):
                return holds, pulses
            pulses.append(("jump", JUMP_PULSE_MS))
            self._edge_phase = 2
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            return holds, pulses

        anchor_y = self._edge_anchor_y if self._edge_anchor_y is not None else snapshot.world_y
        if snapshot.world_y <= anchor_y - JUMP_LAND_RISE_EPS and abs(snapshot.vy) <= JUMP_LAND_VY_EPS:
            self._edge_phase = 0
            self._edge_action = None
            return holds, pulses
        if now - self._edge_phase_at >= JUMP_MAX_AIR_SEC:
            if self._edge_retries < MAX_JUMP_RETRIES:
                self._edge_retries += 1
                self._edge_phase = 1
                self._edge_phase_at = now
            else:
                logger.warning("跳跃上台阶重试已达上限，交回上层重新规划")
                self._edge_action = None
                self._edge_phase = 0
        return holds, pulses

    def _edge_jump_step(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        """遇台阶/矮墙时跳起并持续按住方向，越过台阶后由上层恢复普通走位。"""
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        direction = intent.debug_meta.get("jump_dir")
        if direction not in ("left", "right"):
            target_x = intent.target_x
            direction = "right" if (target_x is None or target_x >= snapshot.world_x) else "left"

        if self._edge_phase == 0:
            pulses.append(("jump", JUMP_PULSE_MS))
            self._edge_phase = 1
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            holds.add(direction)
            return holds, pulses

        if now - self._edge_phase_at < JUMP_STEP_HOLD_SEC:
            holds.add(direction)
            return holds, pulses

        self._edge_action = None
        self._edge_phase = 0
        return holds, pulses

    def _edge_portal(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
        target_x = intent.target_x

        if self._edge_phase == 0:
            if target_x is not None and abs(target_x - predicted_x) > ARRIVE_DEADBAND:
                holds |= self._steer(intent, snapshot, now)
                return holds, pulses
            pulses.append(("up", self._pulse_ms()))
            self._edge_phase = 1
            self._portal_cooldown_until = now + PORTAL_COOLDOWN_SEC
            return holds, pulses

        # 防回传冷却：冷却内不按旧坐标反向走位
        if now < self._portal_cooldown_until:
            return holds, pulses
        self._edge_phase = 0
        self._edge_action = None
        return holds, pulses

    # ---------------- 工具 ----------------

    def _resolve_side_key(self, action: str) -> str | None:
        if action == "pet_feed":
            feed = self._skills.pet_feed
            if feed is None or not feed.enabled:
                return None
            return feed.key
        return action or None

    def _skill_key(self, skill_id: str | None) -> str | None:
        if not skill_id:
            return None
        skill = self._skills.get_skill_by_id(skill_id)
        return None if skill is None else skill.key

    def _pulse_ms(self) -> int:
        return self._rng.randint(PULSE_MS_MIN, PULSE_MS_MAX)
