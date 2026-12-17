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
from spatial.topology import MapTopology, PathLatch, PlatformNode, TourWaypoint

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
# 全图巡游（--tour）参数
TOUR_ARRIVE_X_TOL = 24.0
TOUR_EDGE_TRIGGER_TOL = 16.0
TOUR_STALL_DIST_EPS = 3.0
TOUR_STALL_PROGRESS_EPS = 48.0
TOUR_STALL_JUMP_SEC = 0.90
TOUR_JUMP_HOLD_SEC = 0.42
TOUR_ACTIVE_TIMEOUT_SEC = 5.0
TOUR_CLIMB_TOP_TOL = 6.0
TOUR_DROP_LAND_TOL = 4.0
TOUR_JUMP_LAND_TOL = 12.0
# 小地图黄点纵向存在约 30px 的锚点偏差（点精灵底边对齐脚底），吸附平台时放宽容差并用上一帧平台做滞回
LOCATE_FALLBACK_Y_TOL = 60.0
LOCATE_HYSTERESIS_Y_TOL = 55.0
DEFAULT_RNG_SEED = 20240101
MONSTER_LABELS = frozenset({"monster", "mob", "target", "enemy"})
OTHER_PLAYER_LABELS = frozenset({"other_player", "player_other", "other"})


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
    #: 全图巡游测试模式：按拓扑依次经过所有平台与绳索，不主动打怪/休息
    tour_mode: bool = False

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
        # 全图巡游状态：航点进度、当前边动作、台阶卡滞检测、受击标记
        self._tour_topology_id: int | None = None
        self._tour_waypoints: tuple[TourWaypoint, ...] = ()
        self._tour_index = 0
        self._tour_goal: TourWaypoint | None = None
        self._tour_last_node_id: str | None = None
        self._tour_covered_nodes: set[str] = set()
        self._tour_covered_edges: set[str] = set()
        self._tour_complete_logged = False
        self._tour_active_action: str | None = None
        self._tour_active_edge_id: str | None = None
        self._tour_active_target_x: float | None = None
        self._tour_active_start_x: float | None = None
        self._tour_active_land_y: float | None = None
        self._tour_active_started_at = 0.0
        self._tour_active_start_y: float | None = None
        self._tour_active_delta_y: float | None = None
        self._tour_active_to_node: str | None = None
        self._last_located_node_id: str | None = None
        self._tour_stall_since: float | None = None
        self._tour_last_x: float | None = None
        self._tour_progress_x: float | None = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir: str | None = None
        self._tour_grace_until = 0.0
        self._tour_damaged_pending = False
        self._tour_hold_log_at = 0.0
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
        self._clear_tour_active()
        self._tour_stall_since = None
        self._tour_last_x = None
        self._tour_progress_x = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir = None
        self._tour_grace_until = 0.0
        self._tour_damaged_pending = False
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

        # 血量未知（-1.0 或显式标记）时不得喂给受击/喝药统计，避免误判掉血与喝药失败
        hp_known = snapshot.hp_ratio >= 0.0 and not bool(snapshot.debug_meta.get("hp_unknown"))
        damaged = state.observe_vitals(snapshot.hp_ratio, snapshot.mp_ratio, timestamp) if hp_known else False
        if ctx.tour_mode and damaged:
            self._tour_damaged_pending = True
        # P0 条件先算出来：急停帧要冻结精力，并立即退出休息
        emergency = self._decide_p0(snapshot, cfg)

        monsters = self._monsters_world(snapshot, ctx)
        others = self._other_players_world(snapshot, ctx)
        node = self._locate_node(ctx, snapshot)

        # 在线记忆闭环：把本平台的同层怪物喂给经验记忆，热度/安全分随运行持续更新
        if ctx.memory is not None and node is not None:
            same_floor_xs = [
                monster_x
                for monster_x, monster_y in monsters
                if node.y_distance(monster_y) <= SAME_FLOOR_TOLERANCE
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
        if ctx.tour_mode and state.mode is FatigueMode.RESTING:
            # 全图巡游测试模式不就地休息，避免把巡游进度停在原地
            state.set_mode(FatigueMode.FOCUSED)
        stuck = state.update_position(timestamp, snapshot.world_x, snapshot.world_y)

        intent = (
            emergency
            or self._decide_p3(snapshot)
            or self._decide_p1(snapshot, cfg, timestamp)
            or self._decide_p2(ctx, node, timestamp, stuck)
            or self._decide_p4(snapshot, ctx, node, monsters, others, timestamp)
            or self._decide_p5(snapshot, ctx, node, timestamp)
        )

        intent = self._attach_observation(intent)
        state.set_activity(_ACTIVITY_BY_INTENT.get(intent.intent_type, "idle"), timestamp)
        return intent

    def _attach_observation(self, intent: ActionIntent) -> ActionIntent:
        """把本帧的 energy gap 与随机抽样五元组挂到 debug_meta，供黑匣子复盘。"""
        meta = dict(intent.debug_meta)
        gap = self._state.consume_energy_gap()
        if gap > 0.0:
            meta["energy_gap"] = round(gap, 6)
            meta["energy_gap_total"] = round(self._state.energy_gap_total, 6)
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
        ctx: ArbiterContext,
        node: PlatformNode | None,
        now: float,
        stuck: float,
    ) -> ActionIntent | None:
        cfg = ctx.config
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
        if ctx.tour_mode and self._tour_goal is not None:
            # 巡游中卡在台阶前时朝当前巡游目标跳，避免被平台中心带偏方向
            target_x = self._tour_goal.x
            target_y = self._tour_goal.y
        else:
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

        if ctx.tour_mode:
            tour_intent = self._tour_intent(snapshot, ctx, node, now)
            if tour_intent is not None:
                return self._attach_side(tour_intent, side)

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
            hits = skills.count_hits(
                skill, snapshot.world_x, snapshot.world_y, facing, monsters
            )
            state.mark_cast(skill.skill_id, now, skill.cooldown_sec)
            state.last_facing = facing
            self._track_target(monsters, snapshot, facing)
            self._advance_combo(skills, skill.skill_id, now)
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
                    f"选定技能 {skill.skill_id}（命中 {hits} 只，朝向 {facing}）",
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
        px, py = snapshot.world_x, snapshot.world_y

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
            if skills.count_hits(followup, px, py, facing, monsters) > 0:
                return followup

        best_aoe: AttackSkillSpec | None = None
        best_aoe_score = 0.0
        best_single: AttackSkillSpec | None = None
        best_single_score = 0.0
        count = len(monsters)
        for skill in skills.attacks:
            if not state.skill_ready(skill.skill_id, now):
                continue
            hits = skills.count_hits(skill, px, py, facing, monsters)
            if hits <= 0:
                continue
            score = skill.damage_weight * hits
            if skill.kind is AttackKind.FRONT_SINGLE:
                # 单体技能是兜底：屏幕怪多但只有 1 只进入射程时，仍要能出手
                if best_single is None or score > best_single_score:
                    best_single, best_single_score = skill, score
                continue
            if hits < cfg.combat.aoe_min_monsters:
                continue
            if best_aoe is None or score > best_aoe_score:
                best_aoe, best_aoe_score = skill, score
        if best_aoe is not None:
            return best_aoe
        # 多怪场景优先群攻；群攻凑不够命中数时允许单体兜底，避免「有怪却永远不打」
        return best_single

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
            snapshot.world_x,
            snapshot.world_y,
            goal[0],
            goal[1],
            blocked_edges=blocked,
            start_node_id=None if node is None else node.node_id,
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
                start_node_id=node.node_id,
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

    # ---------------- 全图巡游（--tour） ----------------

    def _clear_tour_active(self) -> None:
        self._tour_active_action = None
        self._tour_active_edge_id = None
        self._tour_active_target_x = None
        self._tour_active_start_x = None
        self._tour_active_land_y = None
        self._tour_active_start_y = None
        self._tour_active_started_at = 0.0
        self._tour_active_delta_y = None
        self._tour_active_to_node = None

    @staticmethod
    def _node_y_error(node: PlatformNode, x: float, y: float) -> float:
        if x < node.x_min - 8.0 or x > node.x_max + 8.0:
            return float("inf")
        near_heights = node.local_heights_near(x, radius=18.0)
        if near_heights:
            return min(abs(value - y) for value in near_heights)
        return node.y_distance(y)

    def _locate_node(
        self, ctx: ArbiterContext, snapshot: WorldSnapshot
    ) -> PlatformNode | None:
        """吸附当前平台：容忍小地图黄点纵向偏差，并优先保持上一帧平台避免重叠坡误跳。"""
        topology = ctx.topology
        x, y = snapshot.world_x, snapshot.world_y
        last = (
            topology.node(self._last_located_node_id)
            if self._last_located_node_id is not None
            else None
        )
        if last is not None and self._node_y_error(last, x, y) <= LOCATE_HYSTERESIS_Y_TOL:
            return last
        node = topology.locate_node(x, y, y_tolerance=LOCATE_FALLBACK_Y_TOL)
        if node is not None:
            self._last_located_node_id = node.node_id
        return node

    @staticmethod
    def _tour_nav(
        target_x: float | None,
        target_y: float | None,
        target_id: str | None,
        reason: str,
        debug_meta: dict | None = None,
    ) -> ActionIntent:
        return ActionIntent(
            P4_COMBAT,
            "navigate",
            target_x,
            target_y,
            target_id,
            False,
            False,
            (),
            reason,
            debug_meta=debug_meta or {},
        )

    @staticmethod
    def _tour_hold(reason: str) -> ActionIntent:
        return ActionIntent(P4_COMBAT, "hold", None, None, None, False, False, (), reason)

    def _ensure_tour_route(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
    ) -> None:
        topology = ctx.topology
        if self._tour_waypoints and self._tour_topology_id == id(topology):
            return
        waypoints = topology.build_full_map_tour()
        self._tour_topology_id = id(topology)
        self._tour_waypoints = waypoints
        self._tour_covered_nodes = set()
        self._tour_covered_edges = set()
        self._tour_complete_logged = False
        self._clear_tour_active()
        self._tour_stall_since = None
        self._tour_last_x = None
        self._tour_progress_x = None
        self._tour_progress_dir = 0
        self._tour_jump_until = 0.0
        self._tour_jump_dir = None
        self._tour_grace_until = 0.0
        self._tour_last_node_id = node.node_id if node is not None else None
        if not waypoints:
            self._tour_index = 0
            self._tour_goal = None
            logger.warning("全图巡游：地图没有可用平台，无法生成巡游路线")
            return
        start: int | None = None
        best_distance: float | None = None
        if node is not None:
            for index, waypoint in enumerate(waypoints):
                if waypoint.node_id != node.node_id:
                    continue
                distance = abs(waypoint.x - snapshot.world_x)
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    start = index
        self._tour_index = 0 if start is None else start
        self._tour_goal = waypoints[self._tour_index]
        node_total = len({wp.node_id for wp in waypoints})
        rope_total = sum(1 for edge in topology.edges if edge.action == "climb_up")
        logger.info(
            "全图巡游路线已生成：%d 个平台 / %d 个航点 / %d 条绳索，起点 %s（%.1f, %.1f）",
            node_total,
            len(waypoints),
            rope_total,
            self._tour_goal.label,
            self._tour_goal.x,
            self._tour_goal.y,
        )

    def _tour_arrived(
        self, snapshot: WorldSnapshot, node: PlatformNode | None, waypoint: TourWaypoint
    ) -> bool:
        if node is None or node.node_id != waypoint.node_id:
            return False
        if abs(snapshot.world_x - waypoint.x) > TOUR_ARRIVE_X_TOL:
            return False
        return abs(snapshot.vx) <= SETTLE_SPEED

    def _tour_cover_edge(self, edge) -> None:
        if edge.edge_id in self._tour_covered_edges:
            return
        self._tour_covered_edges.add(edge.edge_id)
        if edge.action in ("climb_up", "jump_up", "drop_down"):
            logger.info(
                "全图巡游经过边 %s（%s：%s → %s）",
                edge.edge_id,
                edge.action,
                edge.from_node,
                edge.to_node,
            )

    def _tour_check_complete(self, ctx: ArbiterContext) -> None:
        if self._tour_complete_logged:
            return
        all_nodes = {wp.node_id for wp in self._tour_waypoints}
        ropes = {edge.edge_id for edge in ctx.topology.edges if edge.action == "climb_up"}
        if all_nodes <= self._tour_covered_nodes and ropes <= self._tour_covered_edges:
            self._tour_complete_logged = True
            logger.info(
                "全图巡游覆盖完成：平台 %d/%d，绳索 %d/%d",
                len(all_nodes & self._tour_covered_nodes),
                len(all_nodes),
                len(ropes & self._tour_covered_edges),
                len(ropes),
            )

    def _tour_intent(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        now: float,
    ) -> ActionIntent | None:
        topology = ctx.topology
        latch = ctx.latch if ctx.latch is not None else self._latch
        self._ensure_tour_route(ctx, snapshot, node)
        waypoint = self._tour_goal
        if not self._tour_waypoints or waypoint is None:
            return self._tour_hold("全图巡游：地图没有可用航点")
        if (
            now < self._tour_grace_until
            and self._tour_last_node_id is not None
            and (node is None or node.node_id != self._tour_last_node_id)
        ):
            # 巡游小跳越台阶期间不切换平台，避免跳到半空被误判成上层平台
            previous = topology.node(self._tour_last_node_id)
            if previous is not None:
                node = previous
                self._last_located_node_id = previous.node_id

        if self._tour_damaged_pending:
            self._tour_damaged_pending = False
            latch.invalidate()
            self._clear_tour_active()
            self._tour_stall_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
            logger.warning(
                "全图巡游中受击（HP 下降）：保持目标 %s，自动重新规划回归路线",
                waypoint.label,
            )

        # 1) 正在执行原子边动作：按真实落地高度判断完成，避免被重叠坡的吸附误导
        active = self._tour_active_action
        if active == "climb_up":
            target_x = self._tour_active_target_x
            land_y = self._tour_active_land_y
            near_rope = target_x is not None and abs(snapshot.world_x - target_x) <= 20.0
            if near_rope and self._tour_active_start_y is None:
                # 真正走到绳子正下方才开始计爬升进度与超时；落点按相对高度差换算，抵消黄点纵向偏差
                self._tour_active_start_y = snapshot.world_y
                self._tour_active_started_at = now
                delta = self._tour_active_delta_y
                if delta is not None:
                    self._tour_active_land_y = snapshot.world_y + delta
            land_y = self._tour_active_land_y
            elapsed = now - self._tour_active_started_at
            start_x = (
                self._tour_active_start_x
                if self._tour_active_start_x is not None
                else target_x
            )
            drifted = start_x is not None and abs(snapshot.world_x - start_x) > 60.0
            stalled = (
                self._tour_active_start_y is not None
                and elapsed > 2.5
                and snapshot.world_y >= self._tour_active_start_y - 5.0
            )
            if land_y is not None and snapshot.world_y <= land_y + TOUR_CLIMB_TOP_TOL:
                target_node_id = self._tour_active_to_node
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            elif elapsed > TOUR_ACTIVE_TIMEOUT_SEC or stalled or drifted:
                logger.warning(
                    "全图巡游爬绳中断（偏移/坠落/超时）：从当前位置自动回归目标 %s",
                    waypoint.label,
                )
                self._clear_tour_active()
                latch.invalidate()
            else:
                return self._tour_nav(
                    target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游爬绳中：{self._tour_active_edge_id}",
                    {
                        "edge_action": "climb_up",
                        "edge_target_x": target_x,
                    },
                )
        elif active == "jump_up":
            elapsed = now - self._tour_active_started_at
            land_y = self._tour_active_land_y
            landed = (
                land_y is not None
                and abs(snapshot.world_y - land_y) <= TOUR_JUMP_LAND_TOL
                and abs(snapshot.vy) <= 60.0
            )
            if landed or elapsed > TOUR_ACTIVE_TIMEOUT_SEC:
                target_node_id = self._tour_active_to_node if landed else None
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            else:
                return self._tour_nav(
                    self._tour_active_target_x,
                    None,
                    self._tour_active_edge_id,
                    f"全图巡游跳跃中：{self._tour_active_edge_id}",
                    {
                        "edge_action": "jump_up",
                        "edge_target_x": self._tour_active_target_x,
                    },
                )
        elif active == "drop_down":
            elapsed = now - self._tour_active_started_at
            land_y = self._tour_active_land_y
            landed_drop = (
                land_y is not None
                and snapshot.world_y >= land_y - TOUR_DROP_LAND_TOL
            )
            if landed_drop or elapsed > TOUR_ACTIVE_TIMEOUT_SEC:
                target_node_id = self._tour_active_to_node if landed_drop else None
                self._clear_tour_active()
                if target_node_id is not None:
                    self._last_located_node_id = target_node_id
            else:
                if now - self._tour_hold_log_at >= 1.0:
                    self._tour_hold_log_at = now
                    logger.info(
                        "全图巡游下落中：边 %s world=(%.1f, %.1f) 期望落点 y=%.1f",
                        self._tour_active_edge_id,
                        snapshot.world_x,
                        snapshot.world_y,
                        -1.0 if land_y is None else land_y,
                    )
                return self._tour_hold(f"全图巡游下落中：{self._tour_active_edge_id}")
        elif active is not None:
            self._clear_tour_active()

        # 2) 到达当前航点：记录覆盖并推进到下一站
        if self._tour_arrived(snapshot, node, waypoint):
            if waypoint.node_id not in self._tour_covered_nodes:
                self._tour_covered_nodes.add(waypoint.node_id)
                total_nodes = len({wp.node_id for wp in self._tour_waypoints})
                logger.info(
                    "全图巡游覆盖平台 %s（%d/%d）",
                    waypoint.node_id,
                    len(self._tour_covered_nodes),
                    total_nodes,
                )
            self._tour_index = (self._tour_index + 1) % len(self._tour_waypoints)
            next_waypoint = self._tour_waypoints[self._tour_index]
            logger.info(
                "全图巡游到达 %s，下一站 %s（%d/%d）",
                waypoint.label,
                next_waypoint.label,
                self._tour_index + 1,
                len(self._tour_waypoints),
            )
            self._tour_goal = waypoint = next_waypoint
            self._tour_stall_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
            latch.invalidate()
            self._tour_check_complete(ctx)

        # 3) 偏离路线检测：被怪物撞落/掉到别的平台时保留当前目标并重算回归路径
        current_node_id = node.node_id if node is not None else None
        if (
            self._tour_last_node_id is not None
            and current_node_id is not None
            and current_node_id != self._tour_last_node_id
            and current_node_id != waypoint.node_id
        ):
            logger.warning(
                "全图巡游偏离路线（可能被怪物撞落/掉落）：%s → %s，目标仍为 %s，world=(%.1f, %.1f)，自动重算回归路径",
                self._tour_last_node_id,
                current_node_id,
                waypoint.label,
                snapshot.world_x,
                snapshot.world_y,
            )
            latch.invalidate()
            self._clear_tour_active()
            self._tour_stall_since = None
            self._tour_last_x = None
            self._tour_progress_x = None
            self._tour_progress_dir = 0
            self._tour_jump_until = 0.0
        if current_node_id is not None:
            self._tour_last_node_id = current_node_id

        if node is None:
            if now - self._tour_hold_log_at >= 1.0:
                self._tour_hold_log_at = now
                logger.info(
                    "全图巡游等待落地/重新吸附平台：world=(%.1f, %.1f) 目标=%s",
                    snapshot.world_x,
                    snapshot.world_y,
                    waypoint.label,
                )
            return self._tour_hold("全图巡游腾空中：等待落地后自动回归路线")

        blocked = self._state.blocked_edges(now)
        planned = topology.plan_path(
            snapshot.world_x,
            snapshot.world_y,
            waypoint.x,
            waypoint.y,
            blocked_edges=blocked,
            start_node_id=node.node_id,
        )
        path = latch.update(
            waypoint.node_id,
            planned,
            blocked,
            now=now,
            goal_xy=(waypoint.x, waypoint.y),
        )
        if path and path[0].from_node != node.node_id:
            logger.warning(
                "全图巡游落地偏离：路径首边 %s 起点 %s，当前在 %s，world=(%.1f, %.1f)，自动重算回归目标 %s",
                path[0].edge_id,
                path[0].from_node,
                node.node_id,
                snapshot.world_x,
                snapshot.world_y,
                waypoint.label,
            )
            path = latch.rebase(
                topology,
                snapshot.world_x,
                snapshot.world_y,
                blocked,
                now=now,
                start_node_id=node.node_id,
            )

        if path is None:
            if now - self._tour_hold_log_at >= 1.0:
                self._tour_hold_log_at = now
                logger.warning(
                    "全图巡游寻路失败：当前平台 %s world=(%.1f, %.1f) 目标 %s",
                    node.node_id,
                    snapshot.world_x,
                    snapshot.world_y,
                    waypoint.label,
                )
            return self._tour_hold(f"全图巡游无路可达：等待重规划到 {waypoint.label}")

        if not path:
            # 同平台走位；若前方有台阶/矮墙挡住，按一下跳并继续朝目标方向按住
            if now < self._tour_jump_until:
                direction = self._tour_jump_dir or (
                    "right" if waypoint.x >= snapshot.world_x else "left"
                )
                return self._tour_nav(
                    waypoint.x,
                    waypoint.y,
                    waypoint.node_id,
                    f"全图巡游跳跃越台阶（{direction}）",
                    {"edge_action": "jump_step", "jump_dir": direction},
                )
            if abs(snapshot.world_x - waypoint.x) <= TOUR_ARRIVE_X_TOL:
                self._tour_stall_since = None
                self._tour_last_x = snapshot.world_x
                return self._tour_nav(
                    waypoint.x,
                    waypoint.y,
                    waypoint.node_id,
                    f"全图巡游已在 {waypoint.label}，微调站位",
                )
            move_dir = 1 if waypoint.x > snapshot.world_x else -1
            if self._tour_progress_dir != move_dir or self._tour_progress_x is None:
                self._tour_progress_dir = move_dir
                self._tour_progress_x = snapshot.world_x
                self._tour_stall_since = now
            else:
                improved = (
                    snapshot.world_x - self._tour_progress_x
                    if move_dir > 0
                    else self._tour_progress_x - snapshot.world_x
                )
                # 小地图黄点 x 有像素级抖动（约 16px），只有真正前进超过阈值才刷新卡滞计时
                if improved >= TOUR_STALL_PROGRESS_EPS:
                    self._tour_progress_x = snapshot.world_x
                    self._tour_stall_since = now
            self._tour_last_x = snapshot.world_x
            if (
                self._tour_stall_since is not None
                and now - self._tour_stall_since >= TOUR_STALL_JUMP_SEC
            ):
                direction = "right" if move_dir > 0 else "left"
                self._tour_jump_dir = direction
                self._tour_jump_until = now + TOUR_JUMP_HOLD_SEC
                self._tour_grace_until = self._tour_jump_until + 0.35
                self._tour_stall_since = now
                self._tour_progress_x = snapshot.world_x
                logger.info(
                    "全图巡游遇到台阶/阻挡：朝 %s 跳跃前进（目标 %s）",
                    direction,
                    waypoint.label,
                )
                return self._tour_nav(
                    waypoint.x,
                    waypoint.y,
                    waypoint.node_id,
                    f"全图巡游跳跃越台阶（{direction}）",
                    {"edge_action": "jump_step", "jump_dir": direction},
                )
            return self._tour_nav(
                waypoint.x,
                waypoint.y,
                waypoint.node_id,
                f"全图巡游前往 {waypoint.label}",
            )

        edge = path[0]
        self._last_planned_edge = edge.edge_id
        trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        if abs(snapshot.world_x - trigger_x) > TOUR_EDGE_TRIGGER_TOL:
            # 先走到边触发点，避免在错误 x 处提前爬绳/下跳
            self._tour_stall_since = None
            self._tour_last_x = snapshot.world_x
            self._tour_progress_x = snapshot.world_x
            self._tour_progress_dir = 1 if trigger_x > snapshot.world_x else -1
            return self._tour_nav(
                trigger_x,
                node.y,
                edge.edge_id,
                f"全图巡游前往 {waypoint.label}：先到边 {edge.edge_id} 触发点",
            )
        self._tour_cover_edge(edge)
        target_node = topology.node(edge.to_node)
        land_y = edge.land_y
        if land_y is None and target_node is not None:
            local_y = target_node.height_at(edge.target_x)
            land_y = target_node.y if local_y is None else local_y
        self._tour_active_action = edge.action
        self._tour_active_edge_id = edge.edge_id
        self._tour_active_to_node = edge.to_node
        self._tour_active_target_x = trigger_x
        self._tour_active_start_x = snapshot.world_x
        self._tour_active_land_y = land_y
        self._tour_active_started_at = now
        self._tour_active_start_y = snapshot.world_y
        delta = (
            land_y - edge.exit_y
            if land_y is not None and edge.exit_y is not None
            else None
        )
        self._tour_active_delta_y = delta
        if delta is not None:
            # 用起点处实测 minimap y + 高度差推算落点，抵消黄点整体纵向偏差
            self._tour_active_land_y = snapshot.world_y + delta
        self._tour_stall_since = None
        self._tour_last_x = snapshot.world_x
        return self._tour_nav(
            trigger_x,
            node.y,
            edge.edge_id,
            f"全图巡游前往 {waypoint.label}：经边 {edge.edge_id}（{edge.action}）",
            {"edge_action": edge.action, "edge_target_x": edge.target_x},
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
            ActionIntent(P5_IDLE, "idle", None, None, None, False, False, (), "待机：无战斗目标"),
            side,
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
        return node.y_distance(snapshot.world_y) <= SAME_FLOOR_TOLERANCE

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
                total += skills.count_hits(
                    skill, snapshot.world_x, snapshot.world_y, facing, monsters
                )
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
                total += skill.damage_weight * skills.count_hits(
                    skill, snapshot.world_x, snapshot.world_y, facing, monsters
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
            snapshot.world_y + (box_y - anchor_y) * ctx.pixel_scale_y,
        )

    def _monsters_world(
        self, snapshot: WorldSnapshot, ctx: ArbiterContext
    ) -> list[tuple[float, float]]:
        if snapshot.player_box is None and snapshot.targets:
            logger.warning("缺少 player_box 锚点，无法把检测框换算到世界坐标")
            return []
        points: list[tuple[float, float]] = []
        for box in snapshot.targets:
            if box.label not in MONSTER_LABELS:
                continue
            point = self._world_point(box, snapshot, ctx)
            if point is not None:
                points.append(point)
        return points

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
