"""Arbiter 主裁决器：只读 WorldSnapshot，只产 ActionIntent。

裁决顺序严格按 P0 → P5：
P0 急停（脱图/画面冻结/药尽）→ P1 喝药保命 → P2 卡死脱困 → P3 测谎让权 →
P4 战斗/选技/连招/位移/寻路/顺路清怪 → P5 低优先级休息/溜达。

本层不发任何键鼠指令，也不修改 Perception/Capture 的结果，只做决策与状态记账。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace

from arbiter.state import ArbiterState, FatigueMode
from config.bot_config import BotConfig
from config.skill_profile import (
    AttackKind,
    AttackSkillSpec,
    BuffKind,
    ComboKind,
    DashKind,
    JobSkillProfile,
)
from core.contracts import ActionIntent, DetectionBox, WorldSnapshot
from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology, PathLatch, PlatformNode

logger = logging.getLogger(__name__)

P0_EMERGENCY = 0
P1_SURVIVAL = 1
P2_UNSTUCK = 2
P3_YIELD = 3
P4_COMBAT = 4
P5_IDLE = 5

REST_CLEAR_RADIUS = 120.0
SETTLE_SPEED = 12.0
SAFE_BUFF_RADIUS = 120.0
STICKY_BAND = 8.0
MONSTER_LABELS = frozenset({"monster", "mob", "target", "enemy"})
OTHER_PLAYER_LABELS = frozenset({"other_player", "player_other", "other"})


@dataclass(frozen=True, slots=True)
class ArbiterContext:
    """裁决所需的只读上下文：地图、技能、配置，以及可选的记忆/锁存。"""

    topology: MapTopology
    skills: JobSkillProfile
    config: BotConfig
    memory: MapExperienceMemory | None = None
    latch: PathLatch | None = None
    pixel_scale_x: float = 1.0
    pixel_scale_y: float = 1.0
    goal_x: float | None = None
    goal_y: float | None = None


class Arbiter:
    """P0~P5 主裁决器。"""

    def __init__(self, initial_energy: float = 1.0, latch: PathLatch | None = None) -> None:
        self._state = ArbiterState(initial_energy)
        self._latch = latch if latch is not None else PathLatch()
        self._context: ArbiterContext | None = None
        self._last_planned_edge: str | None = None

    # ---------------- 对外 ----------------

    @property
    def state(self) -> ArbiterState:
        return self._state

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

        damaged = state.observe_vitals(snapshot.hp_ratio, snapshot.mp_ratio, timestamp)
        if damaged and state.mode is FatigueMode.RESTING:
            self._interrupt_rest(ctx)

        monsters = self._monsters_world(snapshot, ctx)
        others = self._other_players_world(snapshot, ctx)
        node = ctx.topology.locate_node(snapshot.world_x, snapshot.world_y)

        state.advance_energy(timestamp, cfg.fatigue)
        self._update_fatigue_mode(snapshot, monsters, cfg, timestamp, ctx)
        stuck = state.update_position(timestamp, snapshot.world_x, snapshot.world_y)

        intent = (
            self._decide_p0(snapshot, cfg)
            or self._decide_p1(snapshot, cfg, timestamp)
            or self._decide_p2(cfg, node, timestamp, stuck)
            or self._decide_p3(snapshot)
            or self._decide_p4(snapshot, ctx, node, monsters, others, timestamp)
            or self._decide_p5(snapshot, ctx, node, timestamp)
        )

        state.set_activity(_ACTIVITY_BY_INTENT.get(intent.intent_type, "idle"), timestamp)
        return intent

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
            P1_SURVIVAL,
            "potion",
            None,
            None,
            kind,
            True,
            True,
            (key,),
            f"{'血量' if hp_low else '蓝量'}过低：hp={snapshot.hp_ratio:.2f} mp={snapshot.mp_ratio:.2f}，先喝药保命",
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
            P2_UNSTUCK,
            "unstuck",
            target_x,
            target_y,
            None,
            True,
            True,
            ("jump",),
            f"移动指令无效 {stuck:.1f}s，脱困并换点",
        )

    def _decide_p3(self, snapshot: WorldSnapshot) -> ActionIntent | None:
        if not snapshot.lie_detect_triggered:
            return None
        return ActionIntent(
            P3_YIELD, "yield", None, None, None, True, False, (), "测谎触发：停止输出让权"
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
                ),
                side,
            )

        dash_intent = self._dash_intent(snapshot, monsters, node, facing, skills, cfg, now)
        if dash_intent is not None:
            return self._attach_side(dash_intent, side)

        return self._navigate_intent(snapshot, ctx, node, others, now, side)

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

        best: AttackSkillSpec | None = None
        best_score = 0.0
        count = len(monsters)
        for skill in skills.attacks:
            if not state.skill_ready(skill.skill_id, now):
                continue
            hits = skills.count_hits(skill, px, py, facing, monsters)
            if hits <= 0:
                continue
            if skill.kind is AttackKind.FRONT_SINGLE:
                if count > cfg.combat.single_target_max:
                    continue
            elif hits < cfg.combat.aoe_min_monsters:
                continue
            score = skill.damage_weight * hits
            if best is None or score > best_score:
                best, best_score = skill, score
        return best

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
            )
        return None

    def _navigate_intent(
        self,
        snapshot: WorldSnapshot,
        ctx: ArbiterContext,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        now: float,
        side: list[str],
    ) -> ActionIntent | None:
        goal = self._choose_goal(ctx, snapshot, node, others, now)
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
        path = latch.update(goal_node.node_id, planned, blocked, now=now)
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
            ),
            side,
        )

    def _choose_goal(
        self,
        ctx: ArbiterContext,
        snapshot: WorldSnapshot,
        node: PlatformNode | None,
        others: list[tuple[float, float]],
        now: float,
    ) -> tuple[float, float] | None:
        cfg = ctx.config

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

        # 2) 经验热点（含跨层赶路成本）
        if ctx.memory is not None:
            hotspots = ctx.memory.score_hotspots(
                now, None if node is None else node.node_id, ctx.topology
            )
            for zone, _score in hotspots:
                target = ctx.topology.node(zone.node_id)
                if target is None:
                    continue
                center = (zone.bin_idx + 0.5) * ctx.memory.bin_width
                clamped = min(max(center, target.x_min), target.x_max)
                return (clamped, target.y)

        # 3) 外部指定目标
        if ctx.goal_x is not None and ctx.goal_y is not None:
            return (ctx.goal_x, ctx.goal_y)

        # 4) 就地巡游 / 站位微调
        if node is not None:
            return ((node.x_min + node.x_max) / 2.0, node.y)
        return None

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
            spot = state.rest_spot
            if spot is not None:
                node_id, spot_x, spot_y = spot
                return self._attach_side(
                    ActionIntent(
                        P5_IDLE,
                        "rest",
                        spot_x,
                        spot_y,
                        node_id,
                        False,
                        False,
                        (),
                        f"精力不足（{state.energy:.2f}），前往安全休息点 {node_id}",
                    ),
                    side,
                )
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
                    "精力不足且无达标安全点，原地回神",
                ),
                side,
            )
        return self._attach_side(
            ActionIntent(P5_IDLE, "idle", None, None, None, False, False, (), "待机：无战斗目标"),
            side,
        )

    # ---------------- 状态机辅助 ----------------

    def _update_fatigue_mode(
        self,
        snapshot: WorldSnapshot,
        monsters: list[tuple[float, float]],
        cfg: BotConfig,
        now: float,
        ctx: ArbiterContext,
    ) -> None:
        state = self._state
        fatigue = cfg.fatigue
        if state.mode is FatigueMode.RESTING:
            if state.energy >= fatigue.recover_energy_threshold:
                logger.info("精力恢复到 %.2f，结束休息", state.energy)
                state.exit_rest()
            return
        if state.energy <= fatigue.rest_energy_threshold:
            if not self._rest_boundary_ok(snapshot, monsters):
                state.set_mode(FatigueMode.PATROL)
                return
            spot = None
            if ctx.memory is not None:
                spot = ctx.memory.pick_safe_rest_spot(
                    snapshot.world_x, snapshot.world_y, ctx.topology
                )
            logger.info("精力不足 %.2f，进入安全休息（spot=%s）", state.energy, spot)
            state.enter_rest(spot, now)
            return
        if state.energy <= fatigue.patrol_energy_threshold:
            state.set_mode(FatigueMode.PATROL)
        else:
            state.set_mode(FatigueMode.FOCUSED)

    def _rest_boundary_ok(
        self, snapshot: WorldSnapshot, monsters: list[tuple[float, float]]
    ) -> bool:
        """边界让权：脚边无怪且站稳才允许收工去休息。"""
        if abs(snapshot.vx) > SETTLE_SPEED:
            return False
        for monster_x, monster_y in monsters:
            if (
                abs(monster_x - snapshot.world_x) + abs(monster_y - snapshot.world_y)
                <= REST_CLEAR_RADIUS
            ):
                return False
        return True

    def _interrupt_rest(self, ctx: ArbiterContext) -> None:
        spot = self._state.rest_spot
        if spot is not None and ctx.memory is not None:
            node_id, spot_x, _spot_y = spot
            ctx.memory.penalize_safe_spot(node_id, spot_x)
            logger.warning("休息点 %s 受击，扣减安全清净分", node_id)
        self._state.exit_rest()

    def _advance_combo(self, skills: JobSkillProfile, cast_skill_id: str, now: float) -> None:
        state = self._state
        for rule in skills.combos:
            if rule.trigger_skill_id == cast_skill_id:
                if rule.kind is ComboKind.SEQUENCE:
                    state.open_combo_sequence(rule.rule_id, now, rule.window_sec)
                elif state.add_combo_stack(rule.rule_id, now, rule.required_stacks):
                    state.set_combo_unlock(rule.rule_id, now, rule.window_sec)
                    logger.info("组合技 %s 层数已满，解锁 %s", rule.rule_id, rule.followup_skill_id)
            if rule.followup_skill_id == cast_skill_id:
                state.close_combo_windows(rule.rule_id)

    def _collect_side(self, ctx: ArbiterContext, now: float) -> list[str]:
        feed = ctx.skills.pet_feed
        if feed is None or not feed.enabled:
            return []
        if self._state.pet_feed_due(now, feed.interval_sec, feed.jitter_sec):
            self._state.mark_pet_fed(now)
            return ["pet_feed"]
        return []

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
            snapshot.world_y - (box_y - anchor_y) * ctx.pixel_scale_y,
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
