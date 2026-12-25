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
EDGE_ACTIONS = frozenset(
    {"drop_down", "climb_up", "portal", "jump_up", "jump_across", "jump_step", "rope_release"}
)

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
#: 黄点每像素约16世界px，绳 x 往往落在两列中点：死区须≥半格(8px)否则永远无法判定对齐；
#: 实测横向偏差≤10px 时可稳定抓住绳索
CLIMB_TRIGGER_DEADBAND = 8.0
#: 爬绳起手前必须先把横向速度压到此值以下，避免惯性冲过绳索位置后悬空按上
CLIMB_ALIGN_MAX_SPEED = 20.0
CLIMB_STALL_SEC = 0.80
#: 一些绳索底端高于角色站立可及高度，需要起跳抓绳；起跳后等待该时长再判断是否抓住
CLIMB_JUMP_CHECK_SEC = 0.95
CLIMB_TOP_DISMOUNT_TRIGGER_TOL = 36.0
CLIMB_JUMP_GRAB_MIN_RISE = 15.0
#: 起跳抓绳：接近绳索 x 该容差（一格）内后松开方向、只按住上抓绳
CLIMB_EDGE_GRAB_X_TOL = 16.0
#: 跳起后提前判定抓绳成功：过 0.70s 仍高出起跳点 30px 说明已挂在绳上继续上升
CLIMB_EARLY_GRAB_CHECK_SEC = 0.70
CLIMB_EARLY_GRAB_RISE = 30.0
#: 未拿到边数据里的 jump_x 时，按距绳该距离起跳兜底
CLIMB_RUNUP_TRIGGER_DIST = 34.0
#: 起跳瞬间不能按着 up（实测同时按会抓不住），下一帧（约0.07s）立即按住 up；延迟过久会错过绳底
CLIMB_JUMP_UP_DELAY_SEC = 0.03
#: 起跳提前量：观测/量化滞后会让实际位置比预测更靠近平台边缘，
#: 越界绳索需提前起跳；同时限制总横向跨度不超过安全跳跃距离
CLIMB_EARLY_TAKEOFF_MAX = 12.0
CLIMB_JUMP_SAFE_REACH = 58.0
#: 助跑抓绳的「空中提前收键」上限：绳底贴平台边沿时惯性会把角色带过绳掉层，
#: 上位机按实测过冲量下发提前量，这里只做安全封顶
CLIMB_RELEASE_LEAD_MAX_PX = 40.0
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
JUMP_ACROSS_MAX_AIR_SEC = 1.80
EDGE_MISTAKE_SHORT_HOLD_SEC = 0.12
MAX_JUMP_RETRIES = 2
PORTAL_COOLDOWN_SEC = 0.80
PORTAL_APPROACH_DEADBAND = 12.0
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
        self._climb_jump_at: float | None = None
        self._climb_jump_dir: str | None = None
        self._climb_grab_up_latched = False
        self._climb_runup_done = False
        self._across_launched = False
        self._edge_mistake = False
        self._edge_mistake_done = False
        self._edge_mistake_until = 0.0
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
            self._climb_jump_at = None
            self._climb_jump_dir = None
            self._climb_grab_up_latched = False
            self._climb_runup_done = False
            self._across_launched = False
            self._edge_mistake = False
            self._edge_mistake_done = False
            self._edge_mistake_until = 0.0
            raw_risk = intent.debug_meta.get("mistake_risk", 0.0)
            risk = float(raw_risk) if isinstance(raw_risk, (int, float)) else 0.0
            if risk > 0.0 and action in ("climb_up", "jump_up", "jump_across"):
                probability = min(
                    1.0, risk * float(self._config.fatigue.edge_mistake_prob_max)
                )
                if probability > 0.0 and self._rng.random() < probability:
                    self._edge_mistake = True
                    logger.info(
                        "精力不足触发边动作失误：%s（风险 %.2f，概率 %.2f）",
                        action,
                        risk,
                        probability,
                    )

        if action == "drop_down":
            return self._edge_drop_down(now)

        if action == "climb_up":
            return self._edge_climb_up(intent, snapshot, now)

        if action == "portal":
            return self._edge_portal(intent, snapshot, now)

        if action == "jump_up":
            return self._edge_jump_up(intent, snapshot, now)

        if action == "jump_across":
            return self._edge_jump_across(intent, snapshot, now)

        if action == "jump_step":
            return self._edge_jump_step(intent, snapshot, now)

        if action == "rope_release":
            # 挂在绳索中间时先按住 down 顺着绳索爬回下方平台；若仍悬空则跳+方向同时输入跳离，
            # 每轮交替左右方向，避免卡在单侧死角
            if self._edge_phase == 0:
                if now - self._edge_phase_at < 2.8:
                    holds.add("down")
                    return holds, pulses
                self._edge_phase = 1
                self._edge_phase_at = now
                release_dir = getattr(self, "_rope_release_dir", "right")
                holds.add(release_dir)
                pulses.append(("jump", JUMP_PULSE_MS))
                return holds, pulses
            if self._edge_phase == 1:
                release_dir = getattr(self, "_rope_release_dir", "right")
                if now - self._edge_phase_at < 0.6:
                    holds.add(release_dir)
                    return holds, pulses
                self._rope_release_dir = "left" if release_dir == "right" else "right"
                self._edge_phase = 0
                self._edge_phase_at = now
                self._edge_action = None
            return holds, pulses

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
        raw_rope_x = intent.debug_meta.get("rope_x")
        rope_x = float(raw_rope_x) if isinstance(raw_rope_x, (int, float)) else None
        raw_jump_dir = intent.debug_meta.get("jump_grab_dir")
        jump_grab_dir = raw_jump_dir if raw_jump_dir in ("left", "right") else None
        raw_jump_x = intent.debug_meta.get("jump_x")
        jump_x = float(raw_jump_x) if isinstance(raw_jump_x, (int, float)) else None
        raw_lead = intent.debug_meta.get("climb_release_lead")
        release_lead = 0.0
        if isinstance(raw_lead, (int, float)):
            release_lead = min(CLIMB_RELEASE_LEAD_MAX_PX, max(0.0, float(raw_lead)))

        if self._edge_phase == 0:
            if target_x is not None:
                aligned = (
                    abs(target_x - snapshot.world_x) <= CLIMB_TRIGGER_DEADBAND
                    and abs(target_x - predicted_x) <= CLIMB_TRIGGER_DEADBAND
                    and abs(snapshot.vx) <= CLIMB_ALIGN_MAX_SPEED
                )
                if not aligned:
                    holds |= self._steer(intent, snapshot, now)
                    return holds, pulses
            # 到达触发点且横向速度已压住：刹停进入起手保护窗
            self._edge_phase = 1
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            return holds, pulses

        if self._edge_phase == 1:
            if now - self._edge_phase_at < CLIMB_GUARD_SEC:
                return holds, pulses
            self._edge_phase = 2
            self._edge_phase_at = now
            self._climb_runup_done = False
            if self._edge_anchor_y is None:
                self._edge_anchor_y = snapshot.world_y

        if self._edge_mistake and not self._edge_mistake_done:
            # 疲劳失误：爬绳起手误跳一次（松开 up 跳起），由正常重试流程纠正
            self._edge_mistake_done = True
            self._edge_phase_at = now
            pulses.append(("jump", JUMP_PULSE_MS))
            return holds, pulses

        # 上爬绳索采用「助跑起跳抓绳」：从助跑起点朝绳方向跑，到起跳点按跳并继续按住方向+上
        if (
            jump_grab_dir is not None
            and self._climb_jump_at is None
            and not self._climb_runup_done
        ):
            sign = 1.0 if jump_grab_dir == "right" else -1.0
            if jump_x is None and rope_x is not None:
                jump_x = rope_x - sign * CLIMB_RUNUP_TRIGGER_DIST
            reached = False
            if jump_x is not None:
                early = CLIMB_EARLY_TAKEOFF_MAX
                if rope_x is not None:
                    early = min(
                        CLIMB_EARLY_TAKEOFF_MAX,
                        max(0.0, CLIMB_JUMP_SAFE_REACH - abs(jump_x - rope_x)),
                    )
                reached = (
                    predicted_x >= jump_x - early
                    if sign > 0
                    else predicted_x <= jump_x + early
                )
            if not reached:
                holds.add(jump_grab_dir)
                return holds, pulses
            self._climb_runup_done = True
            self._climb_jump_at = now
            self._climb_jump_dir = jump_grab_dir
            self._climb_grab_up_latched = False
            pulses.append(("jump", JUMP_PULSE_MS))
            holds.add(jump_grab_dir)
            return holds, pulses

        # 跳跃抓绳窗口：起跳瞬间不能按着 up，离地后按住方向+上抓绳；接近绳索 x 后锁定只按上
        if self._climb_jump_at is not None:
            jump_elapsed = now - self._climb_jump_at
            jump_dir = self._climb_jump_dir
            predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
            if rope_x is not None and jump_elapsed >= 0.08:
                # 提前量把「到绳才松键」改成「离绳还有 release_lead 就松键」：
                # 绳底贴边沿的绳松晚一步就会被惯性带过绳、越过平台边缘掉层
                grab_tol = CLIMB_EDGE_GRAB_X_TOL * 0.5 + release_lead
                if jump_dir == "left":
                    reached_rope = predicted_x <= rope_x + grab_tol
                elif jump_dir == "right":
                    reached_rope = predicted_x >= rope_x - grab_tol
                else:
                    reached_rope = abs(predicted_x - rope_x) <= grab_tol
                if reached_rope:
                    # 到达绳索 x 后才锁存「只按上」：提前锁存会松方向，导致差一格抓不到绳
                    # 而掉下平台；锁存后不会因量化读数回跳又补按方向把角色推离绳
                    self._climb_grab_up_latched = True
            if jump_dir is not None and not self._climb_grab_up_latched:
                holds.add(jump_dir)
            if jump_elapsed >= CLIMB_JUMP_UP_DELAY_SEC:
                holds.add("up")
            anchor_y = (
                self._edge_anchor_y if self._edge_anchor_y is not None else snapshot.world_y
            )
            early_grab = (
                jump_elapsed >= CLIMB_EARLY_GRAB_CHECK_SEC
                and snapshot.world_y < anchor_y - CLIMB_EARLY_GRAB_RISE
            )
            if jump_elapsed < CLIMB_JUMP_CHECK_SEC and not early_grab:
                return holds, pulses
            if snapshot.world_y < anchor_y - CLIMB_JUMP_GRAB_MIN_RISE:
                logger.info("爬绳跳起抓绳成功：离地 %.1fpx", anchor_y - snapshot.world_y)
                self._climb_jump_at = None
                self._climb_jump_dir = None
                self._climb_grab_up_latched = False
                self._edge_anchor_y = snapshot.world_y
                self._edge_phase_at = now
                self._edge_retries = 0
                holds.clear()
                holds.add("up")
            else:
                self._climb_jump_at = None
                self._climb_jump_dir = None
                self._climb_grab_up_latched = False
                self._edge_anchor_y = anchor_y
                self._edge_phase_at = now
            return holds, pulses

        # 绳顶翻越：接近绳顶必须继续按住 up + 朝平台内侧方向跨上平台，
        # 只按 up 会挂在绳顶，只按左右不会离开绳索。
        raw_top_y = intent.debug_meta.get("rope_top_y")
        dismount_dir = intent.debug_meta.get("dismount_dir")
        if (
            isinstance(raw_top_y, (int, float))
            and dismount_dir in ("left", "right")
            and snapshot.world_y <= float(raw_top_y) + CLIMB_TOP_DISMOUNT_TRIGGER_TOL
        ):
            holds.add("up")
            holds.add(str(dismount_dir))
            return holds, pulses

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
                if target_x is not None and abs(target_x - snapshot.world_x) > CLIMB_TRIGGER_DEADBAND:
                    # 站在绳索旁边但没抓住：回到起手阶段重新对准绳索 x，而不是原地盲按上
                    self._edge_phase = 0
                    self._climb_runup_done = False
                    logger.info(
                        "爬绳 %s 秒未上升且横向偏差 %.1fpx，第 %d 次重新对齐触发点",
                        CLIMB_STALL_SEC,
                        abs(target_x - snapshot.world_x),
                        self._edge_retries,
                    )
                else:
                    # 站得准却上不去：跳起抓绳（有助跑方向则朝绳索方向跑跳）
                    self._climb_jump_at = now
                    self._climb_jump_dir = jump_grab_dir
                    self._climb_grab_up_latched = False
                    self._climb_runup_done = True
                    logger.info(
                        "爬绳 %s 秒未上升，%s，第 %d 次跳跃抓绳",
                        CLIMB_STALL_SEC,
                        (
                            f"朝 {jump_grab_dir} 跑跳抓绳"
                            if jump_grab_dir is not None
                            else "绳索底端高于站立可及范围"
                        ),
                        self._edge_retries,
                    )
                    pulses.append(("jump", JUMP_PULSE_MS))
                    # 起跳当帧先松开 up，等离地后再按住上抓绳
                    holds.discard("up")
                    return holds, pulses
            else:
                logger.warning("爬绳重试已达上限，交回上层重新规划")
                self._mark_fail(FailCode.CLIMB_RETRY_EXHAUSTED)
                self._edge_action = None
                self._edge_phase = 0
                self._climb_jump_at = None
                self._climb_jump_dir = None
                self._climb_runup_done = False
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
            # 到位但仍在滑动：先反向点刹，避免惯性把角色带出平台边缘
            if abs(snapshot.vx) > JUMP_LAUNCH_SETTLE_SPEED:
                holds.add("left" if snapshot.vx > 0.0 else "right")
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
                if abs(snapshot.vx) > JUMP_LAUNCH_SETTLE_SPEED:
                    holds.add("left" if snapshot.vx > 0.0 else "right")
                return holds, pulses
            if self._edge_mistake and not self._edge_mistake_done:
                # 疲劳失误：上跳时机慢一拍，本帧漏发起跳，后续仍由正常重试完成
                self._edge_mistake_done = True
                self._edge_phase_at = now
                return holds, pulses
            pulses.append(("jump", JUMP_PULSE_MS))
            self._edge_phase = 2
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            return holds, pulses

        anchor_y = self._edge_anchor_y if self._edge_anchor_y is not None else snapshot.world_y
        air_elapsed = now - self._edge_phase_at
        # 上升途中 vy 也会经过 0，必须等过顶点后再按 vy≈0 判稳；否则会把顶点当成落地
        if (
            air_elapsed >= 0.45
            and snapshot.world_y <= anchor_y - JUMP_LAND_RISE_EPS
            and abs(snapshot.vy) <= JUMP_LAND_VY_EPS
        ):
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

    def _edge_jump_across(
        self, intent: ActionIntent, snapshot: WorldSnapshot, now: float
    ) -> tuple[set[str], list[tuple[str, int]]]:
        """横向跨空隙跳跃：走到起跳点刹停，起跳并持续按住方向，落地或超时结束。"""
        holds: set[str] = set()
        pulses: list[tuple[str, int]] = []
        direction = intent.debug_meta.get("jump_dir")
        if direction not in ("left", "right"):
            target_x = intent.target_x
            direction = "right" if (target_x is None or target_x >= snapshot.world_x) else "left"
        predicted_x = snapshot.world_x + snapshot.vx * self._obs_lag_sec
        target_x = intent.target_x
        raw_takeoff_x = intent.debug_meta.get("takeoff_x")
        takeoff_x = float(raw_takeoff_x) if isinstance(raw_takeoff_x, (int, float)) else None

        if self._edge_phase == 0:
            if target_x is not None and abs(target_x - predicted_x) > JUMP_TRIGGER_DEADBAND:
                holds |= self._steer(intent, snapshot, now)
                return holds, pulses
            # 已到助跑起点附近但还在滑动：先反向点刹稳住，避免惯性把角色带出平台边缘
            if abs(snapshot.vx) > JUMP_LAUNCH_SETTLE_SPEED:
                holds.add("left" if snapshot.vx > 0.0 else "right")
                return holds, pulses
            self._edge_phase = 1
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            return holds, pulses

        if self._edge_phase == 1:
            elapsed = now - self._edge_phase_at
            if elapsed < JUMP_LAUNCH_GUARD_SEC or (
                abs(snapshot.vx) > JUMP_LAUNCH_SETTLE_SPEED and elapsed < 0.35
            ):
                return holds, pulses
            self._edge_phase = 2
            self._across_launched = False
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            # 不立即返回：继续走下面的助跑/起跳逻辑

        if not self._across_launched:
            # 助跑：从助跑起点朝起跳点跑，到达起跳点（或助跑超时）时按跳
            if takeoff_x is not None:
                reached = (
                    predicted_x >= takeoff_x
                    if direction == "right"
                    else predicted_x <= takeoff_x
                )
                if not reached and now - self._edge_phase_at < 1.2:
                    holds.add(direction)
                    return holds, pulses
            self._across_launched = True
            pulses.append(("jump", JUMP_PULSE_MS))
            self._edge_phase_at = now
            self._edge_anchor_y = snapshot.world_y
            if self._edge_mistake and not self._edge_mistake_done:
                # 疲劳失误：起跳瞬间慢按方向，导致跳跃距离偏短
                self._edge_mistake_done = True
                self._edge_mistake_until = now + EDGE_MISTAKE_SHORT_HOLD_SEC
                return holds, pulses
            holds.add(direction)
            return holds, pulses

        elapsed = now - self._edge_phase_at
        # 上升最高点（约 0.28s）vy 也接近 0；世界坐标有 16px 量化，必须过顶点（>=0.45s）才认落地，
        # 否则上升途中 y 读数跳一格就会被误判为已落地，提前松开方向键掉进空隙。
        landed = elapsed >= 0.45 and abs(snapshot.vy) <= JUMP_LAND_VY_EPS
        if landed or elapsed >= JUMP_ACROSS_MAX_AIR_SEC:
            self._edge_phase = 0
            self._edge_action = None
            return holds, pulses
        if self._edge_mistake and now < self._edge_mistake_until:
            return holds, pulses
        holds.add(direction)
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
            if target_x is not None and abs(target_x - predicted_x) > PORTAL_APPROACH_DEADBAND:
                holds |= self._steer(intent, snapshot, now)
                return holds, pulses
            # 到门口先松开方向键再按上：传送到达后若还按着左右键，会直接走下小平台坠落
            pulses.append(("up", self._pulse_ms()))
            self._edge_phase = 1
            self._portal_cooldown_until = now + PORTAL_COOLDOWN_SEC
            return holds, pulses

        # 过图等待：冷却内不按方向键；冷却结束仍未切换动作则原地补一次 up，绝不朝旧触发点反向走位
        if now < self._portal_cooldown_until:
            return holds, pulses
        pulses.append(("up", self._pulse_ms()))
        self._portal_cooldown_until = now + PORTAL_COOLDOWN_SEC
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
