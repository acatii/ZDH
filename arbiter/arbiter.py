"""Arbiter 主裁决器：只读 WorldSnapshot，只产 ActionIntent。

裁决顺序严格按 P0 → P5：
P0 急停（脱图/画面冻结/药尽）→ P1 测谎让权 → P2 喝药保命 → P3 卡死脱困 →
P4 战斗/选技/连招/位移/寻路/顺路清怪 → P5 低优先级休息/溜达。

本层不发任何键鼠指令，也不修改 Perception/Capture 的结果，只做决策与状态记账。
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, replace

from arbiter.humanize import FatigueFactors, fatigue_factors
from arbiter.state import ArbiterState, FatigueMode
from config.bot_config import BotConfig, FatigueTuning
from config.physics_profile import PhysicsProfile, default_physics_profile
from config.skill_profile import (
    AttackKind,
    AttackSkillSpec,
    BuffKind,
    ComboKind,
    DashKind,
    JobSkillProfile,
)
from core.contracts import ActionIntent, DetectionBox, WorldSnapshot
from core.failcodes import FailCode
from core.random_source import RandomSource
from spatial.memory import MapExperienceMemory
from spatial.positioning import select_aoe_station
from spatial.topology import MapTopology, PathLatch, PlatformNode

logger = logging.getLogger(__name__)

P0_EMERGENCY = 0
P1_YIELD = 1
P2_SURVIVAL = 2
P3_UNSTUCK = 3
P4_COMBAT = 4
P5_IDLE = 5

REST_CLEAR_RADIUS = 120.0
REST_ALERT_RADIUS = 120.0
SETTLE_SPEED = 12.0
SAFE_BUFF_RADIUS = 120.0
STICKY_BAND = 8.0
SAME_FLOOR_TOLERANCE = 40.0
WHIFF_MIN_SEC = 4.0
WHIFF_BLOCK_TTL_SEC = 15.0
SWEEP_INTERVAL_SEC = 60.0
DEFAULT_RNG_SEED = 20240101
MONSTER_LABELS = frozenset({"monster", "mob", "target", "enemy"})
OTHER_PLAYER_LABELS = frozenset({"other_player", "player_other", "other"})

# ---------------- 锚点可信度与降级 ----------------
#: 本帧实时识别到玩家位置，怪物世界坐标可用于精确命中判定
ANCHOR_LIVE = "live"
#: 名字被遮挡，沿用上次真实识别到的位置（镜头跟随角色，位置基本不变），标为低置信
ANCHOR_HOLD = "hold"
#: 锚点已失效并回退到画面中心/缺失，换算出的怪物坐标可能整体偏移 100~200px
ANCHOR_DEGRADED = "degraded"
HOLD_ANCHOR_SOURCES = frozenset({"player_hold"})
DEGRADED_ANCHOR_SOURCES = frozenset({"camera_center"})
#: 不同可信度下的命中框放宽倍率：坐标越不可信，越不能因为差几十像素就整帧待机
RANGE_RELAX_BY_TRUST = {ANCHOR_LIVE: 1.0, ANCHOR_HOLD: 1.25, ANCHOR_DEGRADED: 2.0}
#: 多怪时单体技能不再整条跳过，只按该系数降权（群攻仍优先，无群攻可用时单体兜底）
SINGLE_CROWD_PENALTY = 0.5
#: 战斗诊断日志限频（秒）：既能把跳过原因讲清楚，又不刷屏
COMBAT_DIAG_INTERVAL_SEC = 1.0
#: 缺少锚点告警限频（秒）
ANCHOR_MISSING_LOG_INTERVAL_SEC = 5.0
#: 世界坐标不落在任何平台上（定位未标定）时的告警限频（秒）
NODE_MISSING_LOG_INTERVAL_SEC = 5.0


@dataclass(frozen=True, slots=True)
class ArbiterContext:
    """裁决所需的只读上下文：地图、技能、配置、物理档案，以及可选的记忆/锁存。

    pixel_scale 与 obs_lag 不再硬编码：优先取显式入参，其次取物理档案，
    档案缺失时退到内置估计档案（其来源已标记为「内置估计」并由加载器告警）。
    """

    topology: MapTopology
    skills: JobSkillProfile
    config: BotConfig
    memory: MapExperienceMemory | None = None
    latch: PathLatch | None = None
    physics: PhysicsProfile | None = None
    pixel_scale_x: float | None = None
    pixel_scale_y: float | None = None
    obs_lag_sec: float | None = None
    goal_x: float | None = None
    goal_y: float | None = None

    def __post_init__(self) -> None:
        baseline = self.physics if self.physics is not None else default_physics_profile()
        scale_x = baseline.pixel_scale if self.pixel_scale_x is None else float(self.pixel_scale_x)
        scale_y = baseline.pixel_scale if self.pixel_scale_y is None else float(self.pixel_scale_y)
        lag = baseline.obs_lag if self.obs_lag_sec is None else float(self.obs_lag_sec)
        if scale_x <= 0.0 or scale_y <= 0.0:
            raise ValueError(f"像素比例必须为正：pixel_scale=({scale_x}, {scale_y})")
        if lag < 0.0:
            raise ValueError(f"观测延迟不得为负：obs_lag_sec={lag}")
        object.__setattr__(self, "pixel_scale_x", scale_x)
        object.__setattr__(self, "pixel_scale_y", scale_y)
        object.__setattr__(self, "obs_lag_sec", lag)


class Arbiter:
    """P0~P5 主裁决器。"""

    def __init__(
        self,
        initial_energy: float = 1.0,
        latch: PathLatch | None = None,
        rng: random.Random | None = None,
        random_source: RandomSource | None = None,
    ) -> None:
        self._state = ArbiterState(initial_energy)
        self._latch = latch if latch is not None else PathLatch()
        self._context: ArbiterContext | None = None
        self._last_planned_edge: str | None = None
        # 本帧锚点可信度与降级原因（只影响命中判定，不改变任何跨层契约）
        self._anchor_trust: str = ANCHOR_LIVE
        self._anchor_reason: str = ""
        self._prev_anchor_trust: str = ANCHOR_LIVE
        self._anchor_missing_logged_at: float | None = None
        # 本帧每个攻击技能被跳过的原因，供 P5 待机 reason 与黑匣子复盘
        self._skill_reject: dict[str, str] = {}
        self._monster_count = 0
        self._last_combat_diag_at: float | None = None
        self._node_missing_logged_at: float | None = None
        self._node_missing = False
        # 拟人化随机统一走 RandomSource：(seed, stream, tag, tick, index) 可回放；
        # 仍兼容旧的 rng 入参，但只用来派生一个稳定种子。
        if random_source is not None:
            self._random = random_source
        elif rng is not None:
            self._random = RandomSource(rng.getrandbits(63))
        else:
            self._random = RandomSource(DEFAULT_RNG_SEED)
        self._factors: FatigueFactors = fatigue_factors(self._state.energy)

    # ---------------- 对外 ----------------

    @property
    def state(self) -> ArbiterState:
        return self._state

    @property
    def random_source(self) -> RandomSource:
        return self._random

    def freeze_energy(self, now: float | None = None) -> None:
        """急停/失焦/人工接管期间冻结精力（只推进时间戳，不加减）。"""
        self._state.freeze_energy(time.monotonic() if now is None else float(now))

    def resume_energy(self, now: float | None = None) -> None:
        """解除精力冻结并从当前时刻重新计时。"""
        self._state.resume_energy(time.monotonic() if now is None else float(now))

    def bind(self, context: ArbiterContext) -> None:
        self._context = context

    def block_edge(self, edge_id: str, now: float | None = None) -> None:
        """外部上报失败边：按配置的 TTL 拉黑，到期自动遗忘。"""
        ctx = self._context
        if ctx is None:
            raise ValueError("Arbiter 未绑定 ArbiterContext，无法读取遗忘冷却配置")
        timestamp = time.monotonic() if now is None else float(now)
        self._state.block_edge(edge_id, timestamp, ctx.config.humanize.edge_block_ttl_sec)

    def blocked_edges(self, now: float | None = None) -> frozenset[str]:
        timestamp = time.monotonic() if now is None else float(now)
        return self._state.blocked_edges(timestamp)

    def reset_transient(self) -> None:
        """清空裁决瞬态（卡死/空挥/喝药/走神计时）并解除路径锁存。"""
        self._state.reset_transient()
        latch = self._latch
        if latch is None:
            return
        reset = getattr(latch, "reset", None)
        if callable(reset):
            reset()
            return
        invalidate = getattr(latch, "invalidate", None)
        if callable(invalidate):
            invalidate()

    def decide(
        self,
        snapshot: WorldSnapshot,
        now: float | None = None,
        context: ArbiterContext | None = None,
    ) -> ActionIntent:
        ctx = context if context is not None else self._context
        if ctx is None:
            raise ValueError("Arbiter 需要 ArbiterContext 才能裁决")
        timestamp = time.monotonic() if now is None else float(now)
        cfg = ctx.config
        state = self._state
        self._random.next_tick()
        self._skill_reject = {}

        # 血量未知（-1.0 或显式标记）时不得喂给受击/喝药统计，避免误判掉血与喝药失败
        hp_known = snapshot.hp_ratio >= 0.0 and not bool(snapshot.debug_meta.get("hp_unknown"))
        damaged = state.observe_vitals(snapshot.hp_ratio, snapshot.mp_ratio, timestamp) if hp_known else False
        # P0 条件先算出来：急停帧要冻结精力，并立即退出休息
        emergency = self._decide_p0(snapshot, cfg)

        trust, anchor_reason = self._resolve_anchor_trust(snapshot)
        self._anchor_trust = trust
        self._anchor_reason = anchor_reason
        anchor_edge = self._note_anchor_trust(trust, anchor_reason)

        monsters = self._monsters_world(snapshot, ctx, timestamp)
        self._monster_count = len(monsters)
        others = self._other_players_world(snapshot, ctx)
        node = ctx.topology.locate_node(snapshot.world_x, snapshot.world_y)
        self._node_missing = node is None
        if node is None and monsters:
            self._log_node_missing(snapshot, timestamp)

        # 在线记忆闭环：把本平台的同层怪物喂给经验记忆，热度/安全分随运行持续更新
        if ctx.memory is not None and node is not None:
            same_floor_xs = [
                monster_x
                for monster_x, monster_y in monsters
                if abs(monster_y - node.y) <= SAME_FLOOR_TOLERANCE
            ]
            ctx.memory.observe(node.node_id, snapshot.world_x, same_floor_xs, timestamp)

        state.advance_energy(timestamp, cfg.fatigue, frozen=emergency is not None)
        self._factors = fatigue_factors(state.energy)
        self._update_fatigue_mode(
            snapshot,
            monsters,
            node,
            cfg,
            timestamp,
            emergency=emergency is not None,
            damaged=damaged,
            hp_known=hp_known,
        )
        stuck = state.update_position(timestamp, snapshot.world_x, snapshot.world_y)

        intent = (
            emergency
            or self._decide_p3(snapshot)
            or self._decide_p1(snapshot, cfg, timestamp)
            or self._decide_p2(cfg, node, timestamp, stuck)
            or self._decide_p4(snapshot, ctx, node, monsters, others, timestamp)
            or self._decide_p5(snapshot, ctx, node, timestamp)
        )

        intent = self._attach_observation(intent, anchor_edge=anchor_edge)
        state.set_activity(_ACTIVITY_BY_INTENT.get(intent.intent_type, "idle"), timestamp)
        return intent

    def _attach_observation(self, intent: ActionIntent, *, anchor_edge: bool = False) -> ActionIntent:
        """把本帧的 energy gap、随机抽样五元组与锚点可信度挂到 debug_meta，供黑匣子复盘。"""
        meta = dict(intent.debug_meta)
        gap = self._state.consume_energy_gap()
        if gap > 0.0:
            meta["energy_gap"] = round(gap, 6)
            meta["energy_gap_total"] = round(self._state.energy_gap_total, 6)
        if self._anchor_trust != ANCHOR_LIVE:
            meta["anchor_trust"] = self._anchor_trust
            meta["anchor_reason"] = self._anchor_reason
            meta["range_relax"] = RANGE_RELAX_BY_TRUST[self._anchor_trust]
        if anchor_edge:
            # 降级瞬间打一次失败码（边沿触发），持续降级期间只写 debug_meta，避免逐帧刷告警
            meta["fail_code"] = FailCode.ANCHOR_DEGRADED.value
        if self._skill_reject and intent.intent_type in ("attack", "idle", "hold"):
            # 只挂在战斗/待机/原地等待帧：位移与寻路帧的 debug_meta 由 Executor 消费，保持干净
            meta["skill_reject"] = dict(self._skill_reject)
        draws = self._random.drain()
        # 只把「真正影响拟人动作」的抽样挂到黑匣子：走神/P5 微调帧，或休息相关抽样；
        # 其余逐帧探针抽样只写 DEBUG 日志，避免污染战斗/走位意图的 debug_meta。
        if draws and (
            intent.intent_type in ("hold", "rest", "idle")
            or any(draw.stream == "rest" for draw in draws)
        ):
            meta["random_draws"] = [draw.to_token() for draw in draws]
        if not meta:
            return intent
        return replace(intent, debug_meta=meta)

    # ---------------- P0 ~ P3 ----------------

    def _decide_p0(self, snapshot: WorldSnapshot, cfg: BotConfig) -> ActionIntent | None:
        if cfg.map_id and snapshot.map_id != cfg.map_id:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"脱图：期望地图 {cfg.map_id}，实际 {snapshot.map_id or '未知'}",
            )
        if snapshot.frame_stale:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                "画面冻结（frame_stale），停手保护",
                debug_meta={"fail_code": FailCode.FRAME_STALE.value},
            )
        if snapshot.is_blind and snapshot.blind_duration >= cfg.safety.blind_timeout_sec:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"定位丢失（盲区 {snapshot.blind_duration:.2f}s），停手保护",
            )
        if snapshot.hp_ratio < 0.0 or bool(snapshot.debug_meta.get("hp_unknown")):
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                "血量未知，停止输出保护",
            )
        emergency_hp = cfg.safety.emergency_hp_threshold
        if 0.0 < emergency_hp and snapshot.hp_ratio < emergency_hp:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"血量 {snapshot.hp_ratio:.2f} 低于紧急阈值 {emergency_hp:.2f}，立即停手保命",
            )
        if self._state.failed_potions >= cfg.safety.max_failed_potions:
            return ActionIntent(
                P0_EMERGENCY,
                "emergency_stop",
                None,
                None,
                None,
                True,
                True,
                (),
                f"连续喝药无效 {self._state.failed_potions} 次，疑似脱图/无法回血",
            )
        return None

    def _decide_p1(
        self, snapshot: WorldSnapshot, cfg: BotConfig, now: float
    ) -> ActionIntent | None:
        safety = cfg.safety
        if self._state.has_pending_potion(now):
            return None
        hp_low = snapshot.hp_ratio < safety.potion_hp_threshold
        mp_low = snapshot.mp_ratio < safety.potion_mp_threshold
        if not (hp_low or mp_low):
            return None
        kind = "hp" if hp_low else "mp"
        key = safety.hp_key if hp_low else safety.mp_key
        self._state.note_potion(kind, snapshot.hp_ratio, snapshot.mp_ratio, now)
        return ActionIntent(
            P2_SURVIVAL,
            "potion",
            None,
            None,
            kind,
            True,
            False,
            (key,),
            f"{'血量' if hp_low else '蓝量'}过低：hp={snapshot.hp_ratio:.2f} mp={snapshot.mp_ratio:.2f}，先喝药保命（旁路动作，不抢占原子动作）",
        )

    def _decide_p2(
        self,
        cfg: BotConfig,
        node: PlatformNode | None,
        now: float,
        stuck: float,
    ) -> ActionIntent | None:
        if stuck < cfg.safety.stuck_timeout_sec:
            return None
        if self._last_planned_edge is not None:
            self._state.block_edge(
                self._last_planned_edge, now, cfg.humanize.edge_block_ttl_sec
            )
            logger.warning(
                "卡死 %.1fs：拉黑边 %s 并尝试脱困", stuck, self._last_planned_edge
            )
        self._state.reset_stuck()
        target_x = None if node is None else (node.x_min + node.x_max) / 2.0
        target_y = None if node is None else node.y
        return ActionIntent(
            P3_UNSTUCK,
            "unstuck",
            target_x,
            target_y,
            None,
            True,
            True,
            ("jump",),
            f"移动指令无效 {stuck:.1f}s，脱困并换点",
            debug_meta={"fail_code": FailCode.STUCK.value},
        )

    def _decide_p3(self, snapshot: WorldSnapshot) -> ActionIntent | None:
        if not snapshot.lie_detect_triggered:
            return None
        return ActionIntent(
            P1_YIELD,
            "yield",
            None,
            None,
            None,
            True,
            False,
            (),
            "测谎触发：停止输出让权",
            debug_meta={"fail_code": FailCode.LIE_DETECT.value},
        )

    # ---------------- P4 战斗与移动 ----------------

    def _decide_p4(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        monsters: list[tuple[float, float]],
        others: list[tuple[float, float]],
        now: float,
    ) -> ActionIntent | None:
        skills = ctx.skills
        cfg = ctx.config
        state = self._state

        resting = state.mode is FatigueMode.RESTING
        side = [] if resting else self._collect_side(ctx, now)

        buff_intent = self._buff_intent(snapshot, monsters, skills, cfg, now)
        if buff_intent is not None:
            return self._attach_side(buff_intent, side)

        if resting:
            return None  # 休息交给 P5（边路喂宠等由 P5 统一挂接）

        pause_intent = self._maybe_idle_pause(cfg, now)
        if pause_intent is not None:
            return self._attach_side(pause_intent, side)

        # 空挥/打不动：目标长时间不变 → 临时拉黑当前区域并换点
        whiff_sec = state.update_whiff(now, monsters, snapshot.world_x, snapshot.world_y)
        whiff_timeout = max(cfg.safety.stuck_timeout_sec, WHIFF_MIN_SEC)
        if whiff_sec >= whiff_timeout:
            state.reset_whiff()
            state.block_whiff_area(
                None if node is None else node.node_id, now, WHIFF_BLOCK_TTL_SEC
            )
            logger.warning("空挥 %.1fs 未造成变化，临时换点", whiff_sec)
            reposition = self._reposition_goal(ctx, snapshot, node)
            if reposition is not None:
                return self._attach_side(
                    ActionIntent(
                        P4_COMBAT,
                        "reposition",
                        reposition[0],
                        reposition[1],
                        None if node is None else node.node_id,
                        False,
                        False,
                        (),
                        f"空挥 {whiff_sec:.1f}s 无进展，临时换点清怪",
                        debug_meta={"fail_code": FailCode.WHIFF.value},
                    ),
                    side,
                )

        facing = self._choose_facing(monsters, snapshot, skills, cfg)
        skill = self._select_attack(skills, monsters, snapshot, facing, cfg, now)
        if skill is not None:
            hits = self._hits(skills, skill, snapshot, facing, monsters)
            state.mark_cast(skill.skill_id, now, skill.cooldown_sec)
            state.last_facing = facing
            self._track_target(monsters, snapshot, facing)
            self._advance_combo(skills, skill.skill_id, now)
            trust_note = (
                ""
                if self._anchor_trust == ANCHOR_LIVE
                else f"，锚点 {self._anchor_trust} 已放宽 {RANGE_RELAX_BY_TRUST[self._anchor_trust]:.2f}x"
            )
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "attack",
                    None,
                    None,
                    skill.skill_id,
                    False,
                    False,
                    (),
                    f"选定技能 {skill.skill_id}（命中 {hits} 只，朝向 {facing}{trust_note}）",
                    debug_meta={
                        "facing": facing,
                        "skill_key": skill.key,
                        "can_hold": skill.can_hold,
                        "cast_lock_sec": skill.cast_lock_sec,
                    },
                ),
                side,
            )

        dash_intent = self._dash_intent(snapshot, monsters, node, facing, skills, cfg, now)
        if dash_intent is not None:
            return self._attach_side(dash_intent, side)

        return self._navigate_intent(snapshot, ctx, node, others, monsters, now, side)

    def _buff_intent(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        skills: JobSkillProfile,
        cfg: BotConfig,
        now: float,
    ) -> ActionIntent | None:
        state = self._state
        for buff in skills.buffs:
            if not state.skill_ready(buff.skill_id, now):
                continue
            # 需要站稳的 Buff：移动中不施法，等停下再开
            if not buff.can_cast_moving and abs(snapshot.vx) > SETTLE_SPEED:
                continue
            remaining = state.buff_remaining(buff.skill_id, now)
            if buff.kind is BuffKind.SUSTAIN:
                if remaining <= buff.renew_before_sec and self._is_safe(
                    snapshot, monsters, SAFE_BUFF_RADIUS
                ):
                    state.mark_cast(buff.skill_id, now, buff.cooldown_sec)
                    state.register_buff(buff.skill_id, now, buff.duration_sec)
                    return ActionIntent(
                        P4_COMBAT,
                        "buff",
                        None,
                        None,
                        buff.skill_id,
                        False,
                        False,
                        (buff.key,),
                        f"趁安全续期持续 Buff {buff.skill_id}（剩余 {remaining:.1f}s）",
                    )
            elif remaining <= 0.0 and len(monsters) >= cfg.combat.burst_min_monsters:
                state.mark_cast(buff.skill_id, now, buff.cooldown_sec)
                state.register_buff(buff.skill_id, now, buff.duration_sec)
                return ActionIntent(
                    P4_COMBAT,
                    "buff",
                    None,
                    None,
                    buff.skill_id,
                    False,
                    False,
                    (buff.key,),
                    f"怪数 {len(monsters)} 达标，开启爆发 Buff {buff.skill_id}",
                )
        return None

    def _select_attack(
        self,
        skills: JobSkillProfile,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        facing: int,
        cfg: BotConfig,
        now: float,
    ) -> AttackSkillSpec | None:
        state = self._state

        # 连招优先：时间窗内的 B 技能无条件优先
        for rule in skills.combos:
            if not (
                state.is_combo_followup(rule.rule_id, now)
                or state.is_combo_unlocked(rule.rule_id, now)
            ):
                continue
            followup = skills.attack(rule.followup_skill_id)
            if followup is None or not state.skill_ready(followup.skill_id, now):
                continue
            if self._hits(skills, followup, snapshot, facing, monsters) > 0:
                return followup

        rejects: dict[str, str] = {}
        best = self._pick_attack(
            skills,
            monsters,
            snapshot,
            facing,
            cfg,
            now,
            aoe_min=cfg.combat.aoe_min_monsters,
            rejects=rejects,
        )
        if best is None and monsters:
            # 降级：严格门限下一招都出不了时，群攻门限放宽到 hits>=1（单体门限同步放宽），
            # 宁可打出一次可能落空的攻击，也不要全程待机看着怪不打。
            relaxed: dict[str, str] = {}
            best = self._pick_attack(
                skills, monsters, snapshot, facing, cfg, now, aoe_min=1, rejects=relaxed
            )
            for skill_id, why in relaxed.items():
                rejects.setdefault(skill_id, why)
            if best is not None:
                logger.info(
                    "技能门限降级：严格门限（群攻>=%d只、单体<=%d怪）下一招不可用，"
                    "改为群攻>=1只放出 %s（原有跳过原因 %s）",
                    cfg.combat.aoe_min_monsters,
                    cfg.combat.single_target_max,
                    best.skill_id,
                    self._format_rejects(rejects),
                )
        self._skill_reject = rejects
        if best is None and monsters:
            self._log_attack_gap(monsters, snapshot, now, rejects)
        return best

    def _pick_attack(
        self,
        skills: JobSkillProfile,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        facing: int,
        cfg: BotConfig,
        now: float,
        *,
        aoe_min: int,
        rejects: dict[str, str],
    ) -> AttackSkillSpec | None:
        """按命中数与伤害权重选最优技能；每个被跳过的技能都写入 rejects（禁止静默跳过）。"""
        state = self._state
        count = len(monsters)
        best: AttackSkillSpec | None = None
        best_score = 0.0
        for skill in skills.attacks:
            if not state.skill_ready(skill.skill_id, now):
                rejects[skill.skill_id] = "冷却中"
                continue
            hits = self._hits(skills, skill, snapshot, facing, monsters)
            if hits <= 0:
                rejects[skill.skill_id] = "射程不足"
                continue
            penalty = 1.0
            scoring_hits = hits
            if skill.kind is AttackKind.FRONT_SINGLE:
                # 单体技能一次只打一只：命中数按 1 计，避免多怪时评分虚高盖过群攻
                scoring_hits = 1
                if count > cfg.combat.single_target_max:
                    # 多怪时单体不再整条跳过：只降权，群攻仍优先，群攻不可用时单体兜底
                    penalty = SINGLE_CROWD_PENALTY
            elif hits < aoe_min:
                rejects[skill.skill_id] = f"数量门限(命中 {hits} < {aoe_min})"
                continue
            score = skill.damage_weight * scoring_hits * penalty
            if best is None or score > best_score:
                best, best_score = skill, score
        return best

    @staticmethod
    def _format_rejects(rejects: dict[str, str]) -> str:
        if not rejects:
            return "无"
        return "、".join(f"{skill_id}={why}" for skill_id, why in sorted(rejects.items()))

    def _log_attack_gap(
        self,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        now: float,
        rejects: dict[str, str],
    ) -> None:
        """有怪却一招都出不了：限频打印技能跳过原因 + 怪物相对坐标 + 锚点可信度。"""
        last = self._last_combat_diag_at
        if last is not None and now - last < COMBAT_DIAG_INTERVAL_SEC:
            return
        self._last_combat_diag_at = now
        offsets = [
            (round(monster_x - snapshot.world_x, 1), round(monster_y - snapshot.world_y, 1))
            for monster_x, monster_y in monsters[:5]
        ]
        logger.info(
            "有怪但无技能可用：怪数 %d，相对坐标 %s，锚点 %s（放宽 %.2fx），跳过原因 %s",
            len(monsters),
            offsets,
            self._anchor_trust,
            RANGE_RELAX_BY_TRUST.get(self._anchor_trust, 1.0),
            self._format_rejects(rejects),
        )

    def _dash_intent(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        facing: int,
        skills: JobSkillProfile,
        cfg: BotConfig,
        now: float,
    ) -> ActionIntent | None:
        if node is None or not monsters:
            return None
        state = self._state
        for dash in skills.dashes:
            if not state.skill_ready(dash.skill_id, now):
                continue
            if dash.kind is DashKind.FREE_BLINK and len(monsters) < cfg.combat.aoe_min_monsters:
                continue
            if dash.kind is DashKind.PUSH_RUSH and not cfg.combat.push_gather_enabled:
                continue
            if not skills.can_trigger_dash(
                dash, snapshot.world_x, snapshot.world_y, facing, node, monsters
            ):
                continue
            state.mark_cast(dash.skill_id, now, dash.cooldown_sec)
            state.last_facing = facing
            return ActionIntent(
                P4_COMBAT,
                "dash",
                None,
                None,
                dash.skill_id,
                False,
                False,
                (),
                f"位移技能 {dash.skill_id}（{dash.kind.value}）落点安全",
                debug_meta={"facing": facing, "skill_key": dash.key},
            )
        return None

    def _navigate_intent(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        monsters: list[tuple[float, float]],
        now: float,
        side: list[str],
    ) -> ActionIntent | None:
        goal = self._choose_goal(ctx, snapshot, node, others, monsters, now)
        if goal is None:
            return None
        goal_node = ctx.topology.locate_node(goal[0], goal[1])
        if goal_node is None:
            logger.warning("导航目标 (%.1f, %.1f) 不在任何平台上，放弃本次寻路", *goal)
            return None
        blocked = self._state.blocked_edges(now)
        planned = ctx.topology.plan_path(
            snapshot.world_x, snapshot.world_y, goal[0], goal[1], blocked_edges=blocked
        )
        latch = ctx.latch if ctx.latch is not None else self._latch
        path = latch.update(
            goal_node.node_id,
            planned,
            blocked,
            now=now,
            goal_xy=(goal[0], goal[1]),
        )
        if path and node is not None and path[0].from_node != node.node_id:
            # 落地偏离（下跳/跳跃落到别的平台）：只重算到原目标的局部路径，
            # 目标与任务链保持不变，不重启整条导航链。
            logger.info(
                "落地偏离：路径首边 %s 起点为 %s，当前在 %s，局部重算到原目标 %s",
                path[0].edge_id,
                path[0].from_node,
                node.node_id,
                goal_node.node_id,
            )
            path = latch.rebase(
                ctx.topology,
                snapshot.world_x,
                snapshot.world_y,
                blocked,
                now=now,
            )
        if path is None:
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "hold",
                    None,
                    None,
                    goal_node.node_id,
                    False,
                    False,
                    (),
                    "无路可达，原地等待重规划",
                ),
                side,
            )
        if not path:
            return self._attach_side(
                ActionIntent(
                    P4_COMBAT,
                    "navigate",
                    goal[0],
                    goal[1],
                    goal_node.node_id,
                    False,
                    False,
                    (),
                    f"已在 {goal_node.node_id}，微调站位",
                ),
                side,
            )
        edge = path[0]
        self._last_planned_edge = edge.edge_id
        trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        return self._attach_side(
            ActionIntent(
                P4_COMBAT,
                "navigate",
                trigger_x,
                None if node is None else node.y,
                edge.edge_id,
                False,
                False,
                (),
                f"前往 {goal_node.node_id}：先到触发点 {edge.edge_id}",
                debug_meta={"edge_action": edge.action, "edge_target_x": edge.target_x},
            ),
            side,
        )

    def _choose_goal(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        monsters: list[tuple[float, float]],
        now: float,
    ) -> tuple[float, float] | None:
        cfg = ctx.config
        state = self._state

        # 1) 避嫌：他人在场 → 优先换平台
        if node is not None and others:
            radius = cfg.safety.other_player_avoid_radius
            for other_x, other_y in others:
                if abs(other_x - snapshot.world_x) + abs(other_y - snapshot.world_y) <= radius:
                    alt = self._nearest_other_node(ctx, node)
                    if alt is not None:
                        logger.info("他人在场，避嫌换到 %s", alt.node_id)
                        return ((alt.x_min + alt.x_max) / 2.0, alt.y)
                    break

        # 2) 佛系巡逻：只在本平台溜达/吃本层热点，不主动跨层爬绳
        if state.mode is FatigueMode.PATROL and node is not None:
            if ctx.memory is not None:
                for zone, _score in ctx.memory.score_hotspots(
                    now, node.node_id, ctx.topology
                ):
                    if zone.node_id != node.node_id:
                        continue
                    center = (zone.bin_idx + 0.5) * ctx.memory.bin_width
                    return (min(max(center, node.x_min), node.x_max), node.y)
            return ((node.x_min + node.x_max) / 2.0, node.y)

        # 3) 经验热点（含跨层赶路成本）；空挥拉黑的区域先跳过
        if ctx.memory is not None:
            hotspots = ctx.memory.score_hotspots(
                now, None if node is None else node.node_id, ctx.topology
            )
            for zone, _score in hotspots:
                if state.is_whiff_blocked(zone.node_id, now):
                    continue
                target = ctx.topology.node(zone.node_id)
                if target is None:
                    continue
                center = (zone.bin_idx + 0.5) * ctx.memory.bin_width
                clamped = min(max(center, target.x_min), target.x_max)
                return (clamped, target.y)

        # 4) 外部指定目标
        if ctx.goal_x is not None and ctx.goal_y is not None:
            return (ctx.goal_x, ctx.goal_y)

        # 5) AOE 站位：本平台看得见怪但任何技能都够不着 → 走到命中数最多的群攻站位
        if (
            monsters
            and node is not None
            and self._reachable_hits(ctx.skills, snapshot, monsters) == 0
        ):
            station = select_aoe_station(
                ctx.skills,
                node,
                monsters,
                snapshot.world_x,
                edge_margin=cfg.safety.edge_margin,
            )
            if station is not None:
                logger.info(
                    "AOE 站位：目标 x=%.1f 命中 %d 只（技能 %s 朝向 %d，怪堆 %d 只）",
                    station.goal_x,
                    station.expected_hits,
                    station.skill_id,
                    station.facing,
                    station.cluster_size,
                )
                return (station.goal_x, station.goal_y)

        # 6) 无怪且久未溜达：本平台顺路溜达点清地板捡漏
        if node is not None and not monsters:
            if state.patrol_sweep_due(now, SWEEP_INTERVAL_SEC):
                state.mark_sweep(now)
                margin = min(cfg.safety.edge_margin, (node.x_max - node.x_min) / 4.0)
                sweep_x = self._random.uniform(
                    node.x_min + margin, node.x_max - margin, stream="arbiter", tag="sweep_x"
                )
                logger.info("无怪溜达清地板：目标 x=%.1f", sweep_x)
                return (sweep_x, node.y)

        # 7) 就地巡游 / 站位微调
        if node is not None:
            return ((node.x_min + node.x_max) / 2.0, node.y)
        return None

    def _maybe_idle_pause(self, cfg: BotConfig, now: float) -> ActionIntent | None:
        """拟人走神停顿：10Hz 节流 + 疲劳系数，带冷却防连抽。

        - 概率 / 时长只在这里受疲劳系数影响（k_prob / k_dur）；
        - 停顿结束的那一帧补算精力（energy gap），发呆本身不计恢复；
        - 该逻辑只在 P4 战斗路径内，P0/P1/P2/P3 永不经过这里。
        """
        state = self._state
        humanize = cfg.humanize

        if state.idle_pause_active(now):
            return ActionIntent(
                P4_COMBAT, "hold", None, None, None, False, False, (), "拟人走神停顿中"
            )

        paused = state.end_idle_pause(now, humanize.idle_pause_cooldown_sec)
        if paused > 0.0:
            gap = state.apply_idle_energy_gap(paused, cfg.fatigue)
            logger.debug("走神停顿结束 %.2fs，补算精力 %.4f（发呆不计恢复）", paused, gap)

        if not state.idle_probe_due(now, humanize.idle_pause_probe_interval_sec):
            return None
        if not state.idle_pause_allowed(now):
            return None

        factors = self._factors
        probability = min(0.5, humanize.idle_pause_probability * factors.k_prob)
        if not self._random.chance(probability, stream="humanize", tag="idle_pause_prob"):
            return None
        low, high = humanize.idle_pause_duration
        duration = self._random.uniform(
            min(low, high), max(low, high), stream="humanize", tag="idle_pause_dur"
        ) * factors.k_dur
        if duration <= 0.0:
            return None
        state.start_idle_pause(now, duration)
        logger.debug("拟人走神停顿 %.2fs（k_dur=%.2f）", duration, factors.k_dur)
        return ActionIntent(
            P4_COMBAT,
            "hold",
            None,
            None,
            None,
            False,
            False,
            (),
            f"拟人走神停顿 {duration:.2f}s",
            debug_meta={
                "idle_pause_sec": round(duration, 4),
                "humanize_factor": self._factor_meta(factors),
            },
        )

    @staticmethod
    def _factor_meta(factors: FatigueFactors) -> dict[str, float]:
        return {
            "k_prob": round(factors.k_prob, 4),
            "k_dur": round(factors.k_dur, 4),
            "energy": round(factors.energy, 4),
        }

    def _reposition_goal(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
    ) -> tuple[float, float] | None:
        """空挥换点：优先换平台，没有其他平台就走到本平台另一端。"""
        if node is None:
            return None
        alt = self._nearest_other_node(ctx, node)
        if alt is not None:
            return ((alt.x_min + alt.x_max) / 2.0, alt.y)
        margin = min(ctx.config.safety.edge_margin, (node.x_max - node.x_min) / 4.0)
        center = (node.x_min + node.x_max) / 2.0
        other_x = node.x_min + margin if snapshot.world_x >= center else node.x_max - margin
        return (other_x, node.y)

    def _nearest_other_node(
        self, ctx: ArbiterContext, node: PlatformNode
    ) -> PlatformNode | None:
        best: tuple[float, str] | None = None
        best_node: PlatformNode | None = None
        for candidate in ctx.topology.nodes:
            if candidate.node_id == node.node_id:
                continue
            cost = ctx.topology.min_cost(node.node_id, candidate.node_id)
            if cost is None:
                continue
            key = (cost, candidate.node_id)
            if best is None or key < best:
                best = key
                best_node = candidate
        return best_node

    # ---------------- P5 ----------------

    def _decide_p5(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        now: float,
    ) -> ActionIntent:
        state = self._state
        side = self._collect_side(ctx, now)
        if state.mode is FatigueMode.RESTING:
            return self._attach_side(
                ActionIntent(
                    P5_IDLE,
                    "rest",
                    None,
                    None,
                    None if node is None else node.node_id,
                    False,
                    False,
                    (),
                    f"就地休息：精力 {state.energy:.2f}，附近无怪且已站稳",
                ),
                side,
            )
        nudge = self._maybe_p5_nudge(ctx.config, now)
        if nudge is not None:
            return self._attach_side(nudge, side)
        return self._attach_side(
            ActionIntent(
                P5_IDLE, "idle", None, None, None, False, False, (), self._idle_reason()
            ),
            side,
        )

    def _idle_reason(self) -> str:
        """待机原因必须可解释：有怪时把「为什么打不到」直接写进 reason。"""
        if self._monster_count <= 0:
            return "待机：无战斗目标"
        detail = self._format_rejects(self._skill_reject)
        node_note = "，且当前坐标不在任何平台上（寻路/AOE 站位不可用，请先标定地图）" if self._node_missing else ""
        if self._anchor_trust == ANCHOR_LIVE:
            return f"待机：视野内 {self._monster_count} 只怪均未进入命中框（{detail}）{node_note}"
        return (
            f"待机：视野内 {self._monster_count} 只怪在锚点 {self._anchor_trust}"
            f"（{self._anchor_reason}）放宽 {RANGE_RELAX_BY_TRUST[self._anchor_trust]:.2f}x 后仍打不到（{detail}）{node_note}"
        )

    def _log_node_missing(self, snapshot: WorldSnapshot, now: float) -> None:
        """世界坐标不在任何平台上：说明寻路与 AOE 站位不可用，提示标定（限频告警）。"""
        last = self._node_missing_logged_at
        if last is not None and now - last < NODE_MISSING_LOG_INTERVAL_SEC:
            return
        self._node_missing_logged_at = now
        logger.warning(
            "当前世界坐标 (%.1f, %.1f) 不落在任何平台上（定位来源 %s）：寻路与 AOE 站位不可用，"
            "请用 python tools/calibrate_map.py 标定小地图/平台坐标",
            snapshot.world_x,
            snapshot.world_y,
            snapshot.loc_source or "未知",
        )

    def _maybe_p5_nudge(self, cfg: BotConfig, now: float) -> ActionIntent | None:
        """P5 微调脉冲：待机时偶尔轻点一下方向，降低机械感。

        脉冲时长 = 基础毫秒 × 疲劳系数 k_dur，经 debug_meta 交给 Executor；
        Executor 只读 debug_meta，绝不回读 Arbiter 状态。
        """
        state = self._state
        humanize = cfg.humanize
        if humanize.nudge_pulse_ms <= 0:
            return None
        if not state.p5_nudge_due(now, humanize.nudge_interval_sec):
            return None
        state.mark_p5_nudge(now)
        factors = self._factors
        key = "left" if self._random.chance(0.5, stream="humanize", tag="p5_nudge_dir") else "right"
        return ActionIntent(
            P5_IDLE,
            "idle",
            None,
            None,
            None,
            False,
            False,
            (),
            f"P5 微调脉冲 {key}（{humanize.nudge_pulse_ms}ms × k_dur={factors.k_dur:.2f}）",
            debug_meta={
                "nudge_key": key,
                "nudge_pulse_ms": int(humanize.nudge_pulse_ms),
                "humanize_k_dur": round(factors.k_dur, 4),
                "humanize_factor": self._factor_meta(factors),
            },
        )

    # ---------------- 状态机辅助 ----------------

    def _update_fatigue_mode(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        cfg: BotConfig,
        now: float,
        *,
        emergency: bool,
        damaged: bool,
        hp_known: bool,
    ) -> None:
        state = self._state
        fatigue = cfg.fatigue
        if state.mode is FatigueMode.RESTING:
            reason = self._rest_exit_reason(
                snapshot,
                monsters,
                node,
                cfg,
                emergency=emergency,
                damaged=damaged,
                hp_known=hp_known,
            )
            if reason is not None:
                self._leave_rest(reason, cfg, now)
                return
            elapsed = state.rest_elapsed(now)
            if elapsed < fatigue.min_rest_sec:
                return  # 最短休息时长未到：继续就地休息
            if state.energy >= fatigue.recover_energy_threshold:
                jitter = self._wake_jitter(fatigue)
                energy = state.wake_from_rest(fatigue, jitter)
                logger.info("精力恢复到 %.2f，结束就地休息", energy)
            elif elapsed >= fatigue.max_rest_sec:
                logger.info("就地休息已达上限 %.1fs，先回到工作状态", elapsed)
                state.wake_from_rest(fatigue)
            return
        if state.energy <= fatigue.rest_energy_threshold:
            if state.rest_cooldown_active(now):
                # 打断后的"先清怪"共享冷却：宁可继续巡逻也不立刻再睡
                logger.debug(
                    "休息冷却中（剩余 %.1fs），暂不进入就地休息",
                    state.rest_cooldown_remaining(now),
                )
                state.set_mode(FatigueMode.PATROL)
                return
            if not self._rest_gate_ok(snapshot, monsters, node):
                state.set_mode(FatigueMode.PATROL)
                return
            logger.info("精力不足 %.2f，就地休息（无怪、已站稳、未离地）", state.energy)
            state.enter_rest(None, now)
            return
        if state.energy <= fatigue.patrol_energy_threshold:
            state.set_mode(FatigueMode.PATROL)
        else:
            state.set_mode(FatigueMode.FOCUSED)

    def _rest_gate_ok(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
    ) -> bool:
        """就地安全门控：附近无怪、速度足够低、落地或已出绳。"""
        if abs(snapshot.vx) > SETTLE_SPEED:
            return False
        if not self._is_grounded(snapshot, node):
            return False
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_CLEAR_RADIUS
            ):
                return False
        return True

    def _rest_exit_reason(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        node: PlatformNode | None,
        cfg: BotConfig,
        *,
        emergency: bool,
        damaged: bool,
        hp_known: bool,
    ) -> str | None:
        """四类退出：急停 / 低血 / 来怪（含受击）/ 离地。"""
        if emergency:
            return "emergency_stop"
        if hp_known and snapshot.hp_ratio < cfg.safety.potion_hp_threshold:
            return "low_hp"
        if damaged:
            return "monster"
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_ALERT_RADIUS
            ):
                return "monster"
        if not self._is_grounded(snapshot, node):
            return "airborne"
        return None

    def _is_grounded(self, snapshot: WorldSnapshot, node: PlatformNode | None) -> bool:
        """落地判定：在绳上/空中/脚点不在平台上都视为离地。"""
        if bool(snapshot.debug_meta.get("on_rope")):
            return False
        if bool(snapshot.debug_meta.get("airborne")):
            return False
        if abs(snapshot.vy) > SETTLE_SPEED:
            return False
        if node is None:
            return False
        return abs(snapshot.world_y - node.y) <= SAME_FLOOR_TOLERANCE

    def _leave_rest(self, reason: str, cfg: BotConfig, now: float) -> None:
        """离开就地休息：急停不补回（当帧起能量冻结）；其余按比例补回并进入清怪冷却。"""
        state = self._state
        if reason == "emergency_stop":
            # 不在这里锁存 freeze：decide() 已对本帧传 frozen=True，
            # 急停条件消失后精力会自动恢复结算，避免永久冻结。
            state.exit_rest()
            state.last_rest_exit_reason = reason
            logger.warning("急停打断就地休息：能量冻结，等待解除")
            return
        energy = state.interrupt_rest(now, cfg.fatigue, reason)
        low, high = cfg.fatigue.rest_interrupt_cooldown
        cooldown = self._random.uniform(low, high, stream="rest", tag="interrupt_cooldown")
        state.set_rest_cooldown(now + cooldown)
        logger.info(
            "就地休息被打断（%s）：按已休息时长补回精力至 %.2f，清怪冷却 %.1fs",
            reason,
            energy,
            cooldown,
        )

    def _wake_jitter(self, fatigue: FatigueTuning) -> float:
        """自然睡醒的随机抖动；下限恒为 0，因此回血值永远 >= recover 阈值。"""
        ceiling = float(fatigue.rest_wake_jitter)
        if ceiling <= 0.0:
            return 0.0
        return self._random.uniform(0.0, ceiling, stream="rest", tag="wake_jitter")

    def _advance_combo(self, skills: JobSkillProfile, cast_skill_id: str, now: float) -> None:
        state = self._state
        for rule in skills.combos:
            if rule.trigger_skill_id == cast_skill_id:
                if rule.kind is ComboKind.SEQUENCE:
                    state.open_combo_sequence(rule.rule_id, now, rule.window_sec)
                elif state.add_combo_stack(rule.rule_id, now, rule.required_stacks):
                    state.set_combo_unlock(rule.rule_id, now, rule.window_sec)
                    logger.info("组合技 %s 层数已满，解锁 %s", rule.rule_id, rule.followup_skill_id)
            if rule.followup_skill_id == cast_skill_id and rule.kind is ComboKind.SEQUENCE:
                # SEQUENCE 是一次性接招；STACK_UNLOCK 在窗口到期前允许连续释放 B
                state.close_combo_windows(rule.rule_id)

    def _collect_side(self, ctx: ArbiterContext, now: float) -> list[str]:
        feed = ctx.skills.pet_feed
        if feed is None or not feed.enabled:
            return []
        if self._state.pet_feed_due(now, feed.interval_sec, feed.jitter_sec):
            self._state.mark_pet_fed(now)
            return ["pet_feed"]
        return []

    def _reachable_hits(
        self,
        skills: JobSkillProfile,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
    ) -> int:
        """当前站位、两个朝向、所有攻击技能合计能打到多少只怪（用于判断是否需要挪位）。"""
        total = 0
        for facing in (1, -1):
            for skill in skills.attacks:
                total += self._hits(skills, skill, snapshot, facing, monsters)
        return total

    def _choose_facing(
        self,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        skills: JobSkillProfile,
        cfg: BotConfig,
    ) -> int:
        state = self._state
        if state.last_target is not None and monsters:
            target_x, target_y = state.last_target
            for monster_x, monster_y in monsters:
                if (
                    abs(monster_x - target_x) <= STICKY_BAND
                    and abs(monster_y - target_y) <= STICKY_BAND
                    and abs(target_x - snapshot.world_x) > 1e-6
                ):
                    return 1 if target_x > snapshot.world_x else -1

        scores: dict[int, float] = {}
        for facing in (1, -1):
            total = 0.0
            for skill in skills.attacks:
                total += skill.damage_weight * self._hits(
                    skills, skill, snapshot, facing, monsters
                )
            if facing == state.last_facing:
                total += cfg.humanize.direction_inertia
            scores[facing] = total
        if scores[1] == scores[-1]:
            return state.last_facing
        return 1 if scores[1] > scores[-1] else -1

    def _track_target(
        self,
        monsters: list[tuple[float, float]],
        snapshot: WorldSnapshot,
        facing: int,
    ) -> None:
        best: tuple[float, float] | None = None
        best_distance: float | None = None
        for monster_x, monster_y in monsters:
            forward = (monster_x - snapshot.world_x) * facing
            if forward < 0:
                continue
            distance = forward + abs(monster_y - snapshot.world_y)
            if best_distance is None or distance < best_distance:
                best = (monster_x, monster_y)
                best_distance = distance
        if best is not None:
            self._state.last_target = best

    def _is_safe(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        radius: float,
    ) -> bool:
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= radius
            ):
                return False
        return True

    # ---------------- 坐标换算 ----------------

    @staticmethod
    def _resolve_anchor_trust(snapshot: WorldSnapshot) -> tuple[str, str]:
        """判定本帧玩家锚点可信度，返回（可信度, 可读原因）。

        优先读感知层显式写入的 `debug_meta["player_anchor"]`（live/hold/center/missing），
        缺失时按 player_box.source 兜底推断；两者都没有异常才视为实时可信。
        """
        box = snapshot.player_box
        if box is None:
            return ANCHOR_DEGRADED, "缺少 player_box 锚点"
        meta = snapshot.debug_meta if isinstance(snapshot.debug_meta, dict) else {}
        declared = str(meta.get("player_anchor") or "").strip()
        source = str(getattr(box, "source", "") or "")
        if declared in ("center", "missing") or source in DEGRADED_ANCHOR_SOURCES:
            return ANCHOR_DEGRADED, f"锚点回退画面中心（source={source or '未知'}）"
        if declared == "hold" or source in HOLD_ANCHOR_SOURCES:
            return ANCHOR_HOLD, f"锚点惯性续接中（source={source or '未知'}）"
        return ANCHOR_LIVE, ""

    def _note_anchor_trust(self, trust: str, reason: str) -> bool:
        """记录锚点可信度跃迁；仅在进入不可信状态的那一帧返回 True（供失败码边沿触发）。"""
        previous = self._prev_anchor_trust
        if trust == previous:
            return False
        self._prev_anchor_trust = trust
        if trust == ANCHOR_LIVE:
            logger.info("玩家锚点恢复实时可信：命中判定回到精确世界坐标")
            return False
        logger.warning(
            "玩家锚点降级为 %s（%s）：坐标不再可信，命中框放宽 %.2f 倍继续输出，"
            "避免「看到怪却全程待机」",
            trust,
            reason,
            RANGE_RELAX_BY_TRUST[trust],
        )
        return True

    def _relaxed_skill(self, skill: AttackSkillSpec) -> AttackSkillSpec:
        """按锚点可信度放宽命中框；live 时原样返回，不影响精确判定。"""
        factor = RANGE_RELAX_BY_TRUST.get(self._anchor_trust, 1.0)
        if factor == 1.0:
            return skill
        return replace(
            skill,
            range_front=skill.range_front * factor,
            range_back=skill.range_back * factor,
            range_up=skill.range_up * factor,
            range_down=skill.range_down * factor,
        )

    def _hits(
        self,
        skills: JobSkillProfile,
        skill: AttackSkillSpec,
        snapshot: WorldSnapshot,
        facing: int,
        monsters: list[tuple[float, float]],
    ) -> int:
        """统计命中数；锚点降级期间用放宽后的命中框，避免几十像素偏差就整帧不出招。"""
        return skills.count_hits(
            self._relaxed_skill(skill), snapshot.world_x, snapshot.world_y, facing, monsters
        )

    def _world_point(
        self, box: DetectionBox, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> tuple[float, float] | None:
        anchor = snapshot.player_box
        if anchor is None:
            return None
        anchor_x = (anchor.x1 + anchor.x2) / 2.0
        anchor_y = (anchor.y1 + anchor.y2) / 2.0
        box_x = (box.x1 + box.x2) / 2.0
        box_y = (box.y1 + box.y2) / 2.0
        return (
            snapshot.world_x + (box_x - anchor_x) * ctx.pixel_scale_x,
            snapshot.world_y - (box_y - anchor_y) * ctx.pixel_scale_y,
        )

    def _monsters_world(
        self, snapshot: WorldSnapshot, ctx: ArbiterContext, now: float | None = None
    ) -> list[tuple[float, float]]:
        if snapshot.player_box is None:
            if snapshot.targets:
                self._log_anchor_missing(len(snapshot.targets), now)
            return []
        points: list[tuple[float, float]] = []
        for box in snapshot.targets:
            if box.label not in MONSTER_LABELS:
                continue
            point = self._world_point(box, snapshot, ctx)
            if point is not None:
                points.append(point)
        return points

    def _log_anchor_missing(self, target_count: int, now: float | None) -> None:
        """缺锚点告警限频：既显式说明换算被放弃，又不逐帧刷屏。"""
        timestamp = time.monotonic() if now is None else float(now)
        last = self._anchor_missing_logged_at
        if last is not None and timestamp - last < ANCHOR_MISSING_LOG_INTERVAL_SEC:
            return
        self._anchor_missing_logged_at = timestamp
        logger.warning(
            "缺少 player_box 锚点：本帧放弃把 %d 个检测框换算成世界坐标（显式失效，不猜坐标）",
            target_count,
        )

    def _other_players_world(
        self, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> list[tuple[float, float]]:
        if snapshot.player_box is None:
            return []
        points: list[tuple[float, float]] = []
        for box in snapshot.targets:
            if box.label not in OTHER_PLAYER_LABELS:
                continue
            point = self._world_point(box, snapshot, ctx)
            if point is not None:
                points.append(point)
        return points

    @staticmethod
    def _attach_side(intent: ActionIntent, side: list[str]) -> ActionIntent:
        if not side:
            return intent
        return replace(intent, side_actions=tuple(intent.side_actions) + tuple(side))


_ACTIVITY_BY_INTENT = {
    "attack": "attack",
    "dash": "attack",
    "navigate": "move",
    "unstuck": "move",
    "rest": "rest",
}
