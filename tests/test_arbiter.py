"""arbiter：双模式配置护栏 + P0~P5 裁决、连招/Buff/喂宠、疲劳与避嫌验证。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from arbiter.arbiter import (
    PORTAL_TRANSITION_GRACE_SEC,
    TOUR_BLIND_HOLD_SEC,
    Arbiter,
    ArbiterContext,
)
from arbiter.state import FatigueMode
from config.bot_config import BotConfig, ConfigMode
from config.physics_profile import (
    DEFAULT_OBS_LAG_SEC,
    SOURCE_MEASURED,
    PhysicsProfile,
    default_physics_profile,
)
from config.skill_profile import (
    AttackKind,
    AttackSkillSpec,
    BuffKind,
    BuffSkillSpec,
    ComboKind,
    ComboRuleSpec,
    DashKind,
    DashSkillSpec,
    JobSkillProfile,
    PetFeedSpec,
)
from core.contracts import DetectionBox, WorldSnapshot
from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology

MAP_ID = "henesys"

TOPO_DATA = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "p_left", "x_min": 0, "x_max": 200, "y": 0},
        {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
    ],
    "edges": [
        {
            "edge_id": "e_walk",
            "from_node": "p_left",
            "to_node": "p_right",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 190,
            "target_x": 460,
        }
    ],
}


def _topology() -> MapTopology:
    return MapTopology.from_dict(TOPO_DATA)


def _attacks() -> tuple[AttackSkillSpec, ...]:
    return (
        AttackSkillSpec(
            skill_id="a_centered",
            key="a",
            kind=AttackKind.CENTERED_AOE,
            range_front=110.0,
            range_back=110.0,
            range_up=60.0,
            range_down=60.0,
            damage_weight=1.0,
            cooldown_sec=0.9,
            cast_lock_sec=0.2,
        ),
        AttackSkillSpec(
            skill_id="a_front_aoe",
            key="s",
            kind=AttackKind.FRONT_AOE,
            range_front=140.0,
            range_back=0.0,
            range_up=60.0,
            range_down=60.0,
            damage_weight=1.2,
            cooldown_sec=1.4,
            cast_lock_sec=0.3,
        ),
        AttackSkillSpec(
            skill_id="a_front_single",
            key="d",
            kind=AttackKind.FRONT_SINGLE,
            range_front=160.0,
            range_back=0.0,
            range_up=80.0,
            range_down=80.0,
            damage_weight=2.4,
            cooldown_sec=0.6,
            cast_lock_sec=0.25,
        ),
    )


def _dashes() -> tuple[DashSkillSpec, ...]:
    return (
        DashSkillSpec(
            skill_id="d_free",
            key="q",
            kind=DashKind.FREE_BLINK,
            dash_distance=60.0,
            min_trigger_dist=0.0,
            max_trigger_dist=0.0,
            damage_weight=0.0,
            cooldown_sec=3.0,
        ),
        DashSkillSpec(
            skill_id="d_target",
            key="w",
            kind=DashKind.TARGET_BLINK,
            dash_distance=40.0,
            min_trigger_dist=20.0,
            max_trigger_dist=90.0,
            damage_weight=1.5,
            cooldown_sec=6.0,
        ),
        DashSkillSpec(
            skill_id="d_push",
            key="e",
            kind=DashKind.PUSH_RUSH,
            dash_distance=40.0,
            min_trigger_dist=10.0,
            max_trigger_dist=80.0,
            damage_weight=1.8,
            cooldown_sec=8.0,
        ),
    )


def _basic_skills() -> JobSkillProfile:
    return JobSkillProfile(attacks=_attacks(), dashes=_dashes())


def _combo_skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=_attacks(),
        dashes=_dashes(),
        combos=(
            ComboRuleSpec(
                rule_id="c_seq",
                kind=ComboKind.SEQUENCE,
                trigger_skill_id="a_front_aoe",
                followup_skill_id="a_front_single",
                window_sec=1.0,
            ),
            ComboRuleSpec(
                rule_id="c_stk",
                kind=ComboKind.STACK_UNLOCK,
                trigger_skill_id="a_front_single",
                followup_skill_id="a_centered",
                required_stacks=2,
                window_sec=2.0,
            ),
        ),
    )


def _sustain_skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=_attacks(),
        dashes=_dashes(),
        buffs=(
            BuffSkillSpec(
                skill_id="b_sustain",
                key="1",
                kind=BuffKind.SUSTAIN,
                duration_sec=60.0,
                cooldown_sec=1.0,
                renew_before_sec=5.0,
            ),
        ),
    )


def _burst_skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=_attacks(),
        dashes=_dashes(),
        buffs=(
            BuffSkillSpec(
                skill_id="b_burst",
                key="2",
                kind=BuffKind.BURST,
                duration_sec=15.0,
                cooldown_sec=30.0,
            ),
        ),
    )


def _pet_skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=_attacks(),
        dashes=_dashes(),
        pet_feed=PetFeedSpec(key="f1", interval_sec=10.0, jitter_sec=0.0),
    )


def _dash_skills() -> JobSkillProfile:
    short_attack = AttackSkillSpec(
        skill_id="a_short",
        key="a",
        kind=AttackKind.FRONT_SINGLE,
        range_front=20.0,
        range_back=0.0,
        range_up=10.0,
        range_down=10.0,
        damage_weight=1.0,
        cooldown_sec=0.5,
        cast_lock_sec=0.05,
    )
    return JobSkillProfile(attacks=(short_attack,), dashes=_dashes())


def _snapshot(
    monsters: tuple[tuple[float, float], ...] = (),
    others: tuple[tuple[float, float], ...] = (),
    world: tuple[float, float] = (50.0, 0.0),
    hp: float = 1.0,
    mp: float = 1.0,
    map_id: str = MAP_ID,
    vx: float = 0.0,
    lie: bool = False,
    stale: bool = False,
    blind: bool = False,
    blind_duration: float = 0.0,
    debug_meta: dict | None = None,
) -> WorldSnapshot:
    player = DetectionBox("player", 100, 100, 120, 140, 0.9, "test")
    targets: list[DetectionBox] = [player]
    for dx, dy in monsters:
        cx, cy = 110.0 + dx, 120.0 - dy
        targets.append(DetectionBox("monster", cx - 8, cy - 10, cx + 8, cy + 10, 0.8, "test"))
    for dx, dy in others:
        cx, cy = 110.0 + dx, 120.0 - dy
        targets.append(
            DetectionBox("other_player", cx - 8, cy - 10, cx + 8, cy + 10, 0.8, "test")
        )
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=map_id,
        world_x=world[0],
        world_y=world[1],
        vx=vx,
        vy=0.0,
        loc_source="test",
        is_blind=blind,
        blind_duration=blind_duration,
        hp_ratio=hp,
        mp_ratio=mp,
        targets=tuple(targets),
        player_box=player,
        lie_detect_triggered=lie,
        frame_stale=stale,
        debug_meta={} if debug_meta is None else dict(debug_meta),
    )


def _context(
    skills: JobSkillProfile,
    memory: MapExperienceMemory | None = None,
    config: BotConfig | None = None,
) -> ArbiterContext:
    cfg = config if config is not None else BotConfig.standard(MAP_ID, skills)
    return ArbiterContext(topology=_topology(), skills=skills, config=cfg, memory=memory)


def _memory_with_safe_spot(node_id: str = "p_right", x: float = 520.0, visits: int = 3):
    memory = MapExperienceMemory()
    for index in range(visits):
        memory.observe(node_id, x, [], now=float(index))
    return memory


# ---------------- 血量未知保护 ----------------

def test_hp_unknown_forces_emergency_stop_without_potion_failures():
    skills = _basic_skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    unknown = replace(_snapshot(hp=-1.0), debug_meta={"hp_unknown": True})
    intent = arbiter.decide(unknown, now=1.0)
    assert intent.intent_type == "emergency_stop"
    assert "血量未知" in intent.reason
    assert arbiter.state.failed_potions == 0, "血量未知不得计入喝药失败"

    negative = _snapshot(hp=-1.0)
    intent_negative = arbiter.decide(negative, now=1.05)
    assert intent_negative.intent_type == "emergency_stop"
    assert "血量未知" in intent_negative.reason
    assert arbiter.state.failed_potions == 0

    recovered = _snapshot(hp=0.8, monsters=((60.0, 0.0),))
    intent_recovered = arbiter.decide(recovered, now=1.1)
    assert intent_recovered.intent_type != "emergency_stop", "恢复有效血量后必须自动放行"
    assert arbiter.state.failed_potions == 0


# ---------------- 定位盲区超时保护 ----------------

def test_blind_timeout_floor_allows_inertia_then_hard_stops():
    skills = _basic_skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    short_blind = _snapshot(monsters=((60.0, 0.0),), blind=True, blind_duration=0.10)
    intent_short = arbiter.decide(short_blind, now=1.0)
    assert intent_short.intent_type != "emergency_stop", "短盲区必须允许惯性推演继续"

    expired = _snapshot(blind=True, blind_duration=0.25)
    intent_expired = arbiter.decide(expired, now=1.2)
    assert intent_expired.intent_type == "emergency_stop"
    assert "盲区" in intent_expired.reason

    recovered = _snapshot(monsters=((60.0, 0.0),))
    intent_recovered = arbiter.decide(recovered, now=1.4)
    assert intent_recovered.intent_type != "emergency_stop", "恢复定位后必须自动放行"


# ---------------- 配置护栏 ----------------

def test_standard_config_is_ready_to_use():
    config = BotConfig.standard(MAP_ID, _basic_skills())

    assert config.mode is ConfigMode.NORMAL
    assert config.map_id == MAP_ID
    assert config.safety.edge_margin == pytest.approx(15.0)
    assert config.fatigue.rest_energy_threshold < config.fatigue.patrol_energy_threshold
    assert config.combat.aoe_min_monsters == 2


def test_advanced_overrides_are_clamped_to_safe_floors():
    config = BotConfig.advanced(
        MAP_ID,
        _basic_skills(),
        overrides={
            "combat.aoe_min_monsters": 5,
            "safety.edge_margin": 2.0,
            "safety.max_failed_potions": 1,
            "safety.stuck_timeout_sec": 0.2,
            "safety.potion_hp_threshold": 1.5,
            "humanize.edge_block_ttl_sec": 1.0,
        },
    )

    assert config.mode is ConfigMode.ADVANCED
    assert config.combat.aoe_min_monsters == 5
    # 高危参数被夹回安全下限
    assert config.safety.edge_margin == pytest.approx(10.0)
    assert config.safety.max_failed_potions == 2
    assert config.safety.stuck_timeout_sec == pytest.approx(1.0)
    assert config.safety.potion_hp_threshold == pytest.approx(0.95)
    assert config.humanize.edge_block_ttl_sec == pytest.approx(5.0)


def test_advanced_rejects_unknown_override_path():
    with pytest.raises(ValueError):
        BotConfig.advanced(MAP_ID, _basic_skills(), overrides={"safety.not_exist": 1.0})
    with pytest.raises(ValueError):
        BotConfig.advanced(MAP_ID, _basic_skills(), overrides={"unknown.field": 1.0})


# ---------------- 优先级与保命 ----------------

def test_p0_map_mismatch_triggers_emergency_stop():
    arbiter = Arbiter()
    snapshot = _snapshot(map_id="kerning")

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.priority == 0
    assert intent.intent_type == "emergency_stop"
    assert intent.force_preempt is True
    assert "脱图" in intent.reason


def test_p0_tolerates_single_frame_unknown_map_then_stops():
    """过传送门瞬间地图读不出来（map_id 为空）不得单帧就踢停整轮，超宽限仍必须急停。"""
    arbiter = Arbiter()
    ctx = _context(_basic_skills())
    unknown = _snapshot(map_id="")

    first = arbiter.decide(unknown, now=0.0, context=ctx)
    assert first.priority != 0, "单帧读不到地图只应视为过图，不应立即急停"

    still_ok = arbiter.decide(unknown, now=1.5, context=ctx)
    assert still_ok.priority != 0, "宽限期内仍不得急停"

    stopped = arbiter.decide(unknown, now=PORTAL_TRANSITION_GRACE_SEC + 0.1, context=ctx)
    assert stopped.priority == 0
    assert stopped.intent_type == "emergency_stop"
    assert "脱图" in stopped.reason


def test_p0_unknown_map_timer_resets_when_map_readable_again():
    """读到正确地图后必须清零宽限计时，避免下一段过图白占宽限。"""
    arbiter = Arbiter()
    ctx = _context(_basic_skills())
    unknown = _snapshot(map_id="")

    arbiter.decide(unknown, now=0.0, context=ctx)
    arbiter.decide(_snapshot(), now=2.0, context=ctx)

    again = arbiter.decide(unknown, now=3.0, context=ctx)
    assert again.priority != 0, "地图曾恢复可读，重新不可读必须重新计时"


def test_tour_blind_holds_then_stops_after_hold_limit():
    """巡游中短暂失位只握持不发键，超过握持上限仍必须按定位丢失急停。"""
    arbiter = Arbiter()
    ctx = replace(_context(_basic_skills()), tour_mode=True)
    arbiter.bind(ctx)

    held = arbiter.decide(_snapshot(blind=True, blind_duration=1.0), now=1.0, context=ctx)
    assert held.priority != 0, "巡游中短暂失位不得直接急停"
    assert held.intent_type == "hold", "失位期间必须握持不发键"

    stopped = arbiter.decide(
        _snapshot(blind=True, blind_duration=TOUR_BLIND_HOLD_SEC + 0.5),
        now=TOUR_BLIND_HOLD_SEC + 1.0,
        context=ctx,
    )
    assert stopped.priority == 0
    assert "定位丢失" in stopped.reason


def test_p0_fires_when_potions_keep_failing():
    arbiter = Arbiter()
    ctx = _context(_basic_skills())
    snapshot = _snapshot(hp=0.2, mp=1.0)

    priorities = [arbiter.decide(snapshot, now=t, context=ctx).priority for t in (0.0, 0.6, 1.2, 1.8, 2.4)]
    final = arbiter.decide(snapshot, now=3.0, context=ctx)

    assert priorities[0] == 2
    assert 0 in priorities
    assert final.priority == 0
    assert final.intent_type == "emergency_stop"
    assert "喝药" in final.reason


def test_low_hp_triggers_potion_pulse():
    arbiter = Arbiter()
    intent = arbiter.decide(_snapshot(hp=0.3, mp=1.0), now=0.0, context=_context(_basic_skills()))

    assert intent.priority == 2
    assert intent.intent_type == "potion"
    assert intent.force_preempt is False, "喝药必须作为旁路动作，不得抢占原子动作"
    assert intent.side_actions == ("1",)


def test_lie_detection_yields_without_attacking():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0),), lie=True)

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.priority == 1
    assert intent.intent_type == "yield"
    assert intent.debug_meta["fail_code"] == "F003_LIE_DETECT"


def test_priority_matrix_emergency_lie_potion_unstuck_combat_idle():
    """P0 急停 > P1 测谎 > P2 喝药 > P3 脱困 > P4 战斗 > P5 待机。"""
    from arbiter.arbiter import (
        P0_EMERGENCY,
        P1_YIELD,
        P2_SURVIVAL,
        P3_UNSTUCK,
        P4_COMBAT,
        P5_IDLE,
    )

    assert (
        P0_EMERGENCY
        < P1_YIELD
        < P2_SURVIVAL
        < P3_UNSTUCK
        < P4_COMBAT
        < P5_IDLE
    )

    skills = _basic_skills()
    emergency = Arbiter().decide(
        _snapshot(map_id="kerning", hp=0.1, lie=True),
        now=0.0,
        context=_context(skills),
    )
    lie = Arbiter().decide(
        _snapshot(hp=0.1, monsters=((50.0, 0.0),), lie=True),
        now=0.0,
        context=_context(skills),
    )
    potion = Arbiter().decide(
        _snapshot(hp=0.1, monsters=((50.0, 0.0),)),
        now=0.0,
        context=_context(skills),
    )
    attack = Arbiter().decide(
        _snapshot(monsters=((50.0, 0.0),)), now=0.0, context=_context(skills)
    )

    config = BotConfig.advanced(
        MAP_ID,
        skills,
        overrides={
            "safety.stuck_timeout_sec": 1.0,
            "fatigue.energy_drain_per_sec": 0.0,
            "humanize.idle_pause_probability": 0.0,
        },
    )
    ctx = _context(skills, config=config)
    stuck_arbiter = Arbiter()
    stuck_arbiter.decide(_snapshot(), now=0.0, context=ctx)
    stuck_arbiter.decide(_snapshot(), now=1.0, context=ctx)
    unstuck = stuck_arbiter.decide(_snapshot(), now=2.1, context=ctx)

    idle = Arbiter().decide(
        _snapshot(world=(9999.0, 9999.0), hp=1.0), now=0.0, context=_context(skills)
    )

    assert emergency.intent_type == "emergency_stop" and emergency.priority == 0
    assert lie.intent_type == "yield" and lie.priority == 1
    assert potion.intent_type == "potion" and potion.priority == 2
    assert unstuck.intent_type == "unstuck" and unstuck.priority == 3
    assert unstuck.debug_meta["fail_code"] == "F001_STUCK"
    assert attack.intent_type == "attack" and attack.priority == 4
    assert idle.intent_type == "idle" and idle.priority == 5


def test_unstuck_escalates_to_deliberate_drop_after_repeated_no_progress():
    """原地连续脱困无位移时必须升级为主动下跳换层。

    真机实测角色在 world=(-160,-3905) 卡死 60s+：脱困（跳+方向）与松绳恢复互相打断，
    每 2.5s 各刷一条告警，位置一动不动，整轮巡游就此废掉。
    """
    skills = _basic_skills()
    config = BotConfig.advanced(
        MAP_ID,
        skills,
        overrides={
            "safety.stuck_timeout_sec": 1.0,
            "fatigue.energy_drain_per_sec": 0.0,
            "humanize.idle_pause_probability": 0.0,
        },
    )
    ctx = _context(skills, config=config)
    arbiter = Arbiter()
    stuck_world = (50.0, 0.0)
    intents = [
        arbiter.decide(_snapshot(world=stuck_world), now=1.05 * step, context=ctx)
        for step in range(0, 8)
    ]
    unstuck = [it for it in intents if it.intent_type == "unstuck"]
    drop = [it for it in intents if it.debug_meta.get("edge_action") == "drop_down"]
    assert len(unstuck) >= 2, f"原地不动应先持续触发普通脱困，实际 {[it.intent_type for it in intents]}"
    assert all(it.debug_meta.get("edge_action") != "drop_down" for it in unstuck), (
        "普通脱困只跳+换方向，不带下跳动作"
    )
    assert drop, f"连续脱困都没位移后必须主动下跳换层，实际 {[it.intent_type for it in intents]}"
    assert drop[0].debug_meta["fail_code"] == "F001_STUCK"


# ---------------- 战斗与技能 ----------------

def test_centered_aoe_preferred_when_monsters_on_both_sides():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0), (-50.0, 0.0)))

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.priority == 4
    assert intent.intent_type == "attack"
    assert intent.target_id == "a_centered"


def test_front_single_used_as_fallback_when_only_one_monster_in_reach():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0), (800.0, 0.0)))

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.intent_type == "attack"
    assert intent.target_id == "a_front_single", "群攻凑不够 2 只命中时，单体技能必须兜底出手"


def test_front_single_preferred_for_single_monster():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0),))

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.intent_type == "attack"
    assert intent.target_id == "a_front_single"


def test_dash_is_blocked_near_cliff_edge():
    ctx = _context(_dash_skills())
    near_cliff = _snapshot(monsters=((50.0, 0.0),), world=(180.0, 0.0))

    blocked = Arbiter().decide(near_cliff, now=0.0, context=ctx)
    safe_spot = Arbiter().decide(
        _snapshot(monsters=((50.0, 0.0),), world=(100.0, 0.0)), now=0.0, context=ctx
    )

    assert blocked.intent_type != "dash"
    assert safe_spot.intent_type == "dash"
    assert safe_spot.target_id == "d_target"


def test_sequence_combo_casts_followup_inside_window():
    arbiter = Arbiter()
    ctx = _context(_combo_skills(), config=_steady_config(_combo_skills()))
    monsters = ((40.0, 0.0), (70.0, 0.0), (100.0, 0.0))
    snapshot = _snapshot(monsters=monsters)

    first = arbiter.decide(snapshot, now=0.0, context=ctx)
    followup = arbiter.decide(snapshot, now=0.1, context=ctx)

    assert first.target_id == "a_front_aoe"
    assert followup.target_id == "a_front_single"


def test_stack_unlock_combo_spams_followup_after_full_stacks():
    arbiter = Arbiter()
    ctx = _context(_combo_skills(), config=_steady_config(_combo_skills()))
    snapshot = _snapshot(monsters=((50.0, 0.0),))

    first = arbiter.decide(snapshot, now=0.0, context=ctx)
    second = arbiter.decide(snapshot, now=0.7, context=ctx)
    unlocked = arbiter.decide(snapshot, now=0.8, context=ctx)

    assert first.target_id == "a_front_single"
    assert second.target_id == "a_front_single"
    assert unlocked.target_id == "a_centered"


# ---------------- 拟人化与记忆联动 ----------------

def test_sustain_buff_renews_before_expiry_when_safe():
    arbiter = Arbiter()
    ctx = _context(_sustain_skills())

    first = arbiter.decide(_snapshot(), now=0.0, context=ctx)
    mid = arbiter.decide(_snapshot(), now=1.0, context=ctx)
    renew = arbiter.decide(_snapshot(), now=56.0, context=ctx)

    assert first.intent_type == "buff"
    assert first.target_id == "b_sustain"
    assert mid.target_id != "b_sustain"
    assert renew.intent_type == "buff"
    assert renew.target_id == "b_sustain"


def test_burst_buff_requires_enough_monsters():
    ctx = _context(_burst_skills())
    two = _snapshot(monsters=((40.0, 0.0), (70.0, 0.0)))
    three = _snapshot(monsters=((40.0, 0.0), (70.0, 0.0), (100.0, 0.0)))

    not_ready = Arbiter().decide(two, now=0.0, context=ctx)
    ready = Arbiter().decide(three, now=0.0, context=ctx)

    assert not_ready.target_id != "b_burst"
    assert ready.intent_type == "buff"
    assert ready.target_id == "b_burst"


def test_pet_feed_due_joins_side_actions():
    arbiter = Arbiter()
    ctx = _context(_pet_skills())

    arbiter.decide(_snapshot(), now=0.0, context=ctx)
    intent = arbiter.decide(_snapshot(), now=11.0, context=ctx)

    assert "pet_feed" in intent.side_actions


def test_fatigue_rests_in_place_after_boundary_yield():
    memory = _memory_with_safe_spot()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter(initial_energy=0.1)

    intent = arbiter.decide(_snapshot(), now=0.0, context=ctx)

    assert arbiter.state.mode is FatigueMode.RESTING
    assert intent.intent_type == "rest"
    assert intent.target_x is None, "就地休息不得再走向安全点"
    assert intent.target_y is None
    assert intent.target_id == "p_left"


def test_rest_yields_to_nearby_monster():
    memory = _memory_with_safe_spot()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter(initial_energy=0.1)

    intent = arbiter.decide(_snapshot(monsters=((30.0, 0.0),)), now=0.0, context=ctx)

    # 低精力且当前位置有怪：不原地休息，优先前往已知安全区
    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.rest_destination is not None
    assert intent.target_id == "e_walk"

    # 到达安全区且无怪后自动进入休息
    arrived = arbiter.decide(_snapshot(world=(520.0, 0.0)), now=12.0, context=ctx)
    assert arbiter.state.mode is FatigueMode.RESTING
    assert arbiter.state.rest_destination is None
    assert arrived.intent_type == "rest"


def test_low_energy_continuous_efficiency_and_attack_miss():
    skills = _basic_skills()
    base = BotConfig.standard(MAP_ID, skills)
    cfg = replace(
        base,
        humanize=replace(base.humanize, idle_pause_probability=0.0),
        fatigue=replace(
            base.fatigue,
            attack_interval_penalty_sec=0.8,
            attack_miss_prob_max=1.0,
        ),
    )
    ctx = _context(skills, config=cfg)
    arbiter = Arbiter(initial_energy=0.0)
    snapshot = _snapshot(monsters=((80.0, 0.0),))

    first = arbiter.decide(snapshot, now=0.0, context=ctx)
    assert first.intent_type == "attack"
    assert first.debug_meta.get("mistake") == "attack_miss"
    assert first.debug_meta.get("energy_efficiency", 1.0) < 1.0
    assert first.debug_meta.get("mistake_risk") == pytest.approx(1.0)
    assert first.debug_meta.get("facing") in (-1, 1)

    # 疲劳导致攻击后间隔增加：紧接着的帧不能再次攻击
    blocked = arbiter.decide(snapshot, now=0.10, context=ctx)
    assert blocked.intent_type != "attack"
    # 间隔结束后恢复攻击（体现“刷怪效率逐步降低”）
    ready = arbiter.decide(snapshot, now=0.60, context=ctx)
    assert ready.intent_type == "attack"


def test_damage_interrupts_rest_and_starts_clear_cooldown():
    memory = _memory_with_safe_spot()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter(initial_energy=0.1)

    arbiter.decide(_snapshot(), now=0.0, context=ctx)
    assert arbiter.state.mode is FatigueMode.RESTING

    intent = arbiter.decide(_snapshot(hp=0.6, mp=1.0), now=1.0, context=ctx)

    assert arbiter.state.mode is not FatigueMode.RESTING
    assert arbiter.state.rest_interrupts == 1
    assert arbiter.state.last_rest_exit_reason == "monster"
    assert arbiter.state.rest_cooldown_active(1.0) is True
    # 就地休息不再占用记忆里的安全点，因此安全分不应被扣
    assert memory.pick_safe_rest_spot(50.0, 0.0, _topology()) is not None
    assert intent.intent_type != "rest"


def test_other_player_nearby_makes_arbiter_change_platform():
    arbiter = Arbiter()
    ctx = _context(_basic_skills())

    intent = arbiter.decide(_snapshot(others=((50.0, 0.0),)), now=0.0, context=ctx)

    assert intent.intent_type == "navigate"
    assert intent.target_id == "e_walk"
    assert intent.target_x == pytest.approx(185.0)


def test_blocked_edge_is_forgotten_after_ttl():
    arbiter = Arbiter()
    ctx = _context(_basic_skills())
    arbiter.bind(ctx)

    arbiter.block_edge("e_walk", now=0.0)

    assert "e_walk" in arbiter.blocked_edges(0.0)
    assert "e_walk" in arbiter.blocked_edges(44.0)
    assert arbiter.blocked_edges(45.5) == frozenset()


# ---------------- Step 5A 补全 ----------------

def _steady_config(skills: JobSkillProfile, **overrides) -> BotConfig:
    """精力不消耗、不走神的稳定配置：便于观察战斗/走位等单点行为。"""
    base = {
        "fatigue.energy_drain_per_sec": 0.0,
        "humanize.idle_pause_probability": 0.0,
    }
    base.update(overrides)
    return BotConfig.advanced(MAP_ID, skills, overrides=base)


def test_stack_unlock_can_release_followup_twice_in_window():
    arbiter = Arbiter()
    ctx = _context(_combo_skills(), config=_steady_config(_combo_skills()))
    snapshot = _snapshot(monsters=((50.0, 0.0),))

    arbiter.decide(snapshot, now=0.0, context=ctx)
    arbiter.decide(snapshot, now=0.7, context=ctx)
    first_b = arbiter.decide(snapshot, now=0.8, context=ctx)
    second_b = arbiter.decide(snapshot, now=1.8, context=ctx)

    assert first_b.target_id == "a_centered"
    assert second_b.target_id == "a_centered"


def test_attack_debug_meta_contains_skill_fields():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0), (-50.0, 0.0)))

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.debug_meta["facing"] == 1
    assert intent.debug_meta["skill_key"] == "a"
    assert intent.debug_meta["can_hold"] is True
    assert intent.debug_meta["cast_lock_sec"] == pytest.approx(0.2)


def test_dash_debug_meta_contains_skill_key():
    intent = Arbiter().decide(
        _snapshot(monsters=((50.0, 0.0),), world=(100.0, 0.0)),
        now=0.0,
        context=_context(_dash_skills()),
    )

    assert intent.intent_type == "dash"
    assert intent.debug_meta == {"facing": 1, "skill_key": "w"}


def test_navigate_debug_meta_contains_edge_fields():
    intent = Arbiter().decide(
        _snapshot(others=((50.0, 0.0),)), now=0.0, context=_context(_basic_skills())
    )

    assert intent.debug_meta["edge_action"] == "walk"
    assert intent.debug_meta["edge_target_x"] == pytest.approx(460.0)


def test_decide_feeds_memory_observations_online():
    memory = MapExperienceMemory()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter()

    for moment in (0.0, 1.0, 2.0):
        arbiter.decide(_snapshot(world=(520.0, 0.0)), now=moment, context=ctx)
    safe_spot = memory.pick_safe_rest_spot(520.0, 0.0, _topology())

    assert safe_spot is not None
    assert safe_spot[0] == "p_right"

    Arbiter().decide(_snapshot(monsters=((50.0, 0.0),)), now=3.0, context=ctx)
    hotspots = memory.score_hotspots(3.0)

    assert any(zone.node_id == "p_left" for zone, _score in hotspots)


def test_decide_feeds_visible_monster_memory_only_inside_vr_window():
    memory = MapExperienceMemory()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter()

    # 可见窗口覆盖 p_left 与 p_right：p_right 上的怪也要写入平台刷怪记忆
    arbiter.decide(
        _snapshot(
            world=(50.0, 0.0),
            monsters=((470.0, 0.0),),
            debug_meta={"visible_world_rect": (-10.0, -60.0, 700.0, 60.0)},
        ),
        now=1.0,
        context=ctx,
    )
    right = memory.platform_spawn("p_right")
    assert right is not None
    assert right.last_count == 1
    assert right.last_seen_at == pytest.approx(1.0)

    # 可见窗口只覆盖 p_left 时，窗口外 p_right 的怪不得写入/清光记忆
    offscreen_memory = MapExperienceMemory()
    offscreen_ctx = _context(_basic_skills(), memory=offscreen_memory)
    Arbiter().decide(
        _snapshot(
            world=(50.0, 0.0),
            monsters=((470.0, 0.0),),
            debug_meta={"visible_world_rect": (-10.0, -60.0, 220.0, 60.0)},
        ),
        now=1.0,
        context=offscreen_ctx,
    )
    assert offscreen_memory.platform_spawn("p_right") is None


def test_choose_goal_uses_offscreen_monster_estimate_when_no_visible_monsters():
    skills = _basic_skills()
    topo = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p_left", "x_min": 0, "x_max": 200, "y": 0},
                {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
                {"node_id": "p_top", "x_min": 0, "x_max": 200, "y": -100},
            ],
            "edges": [
                {
                    "edge_id": "e_walk",
                    "from_node": "p_left",
                    "to_node": "p_right",
                    "action": "walk",
                    "trigger_x_min": 180,
                    "trigger_x_max": 190,
                    "target_x": 460,
                },
                {
                    "edge_id": "e_top",
                    "from_node": "p_left",
                    "to_node": "p_top",
                    "action": "walk",
                    "trigger_x_min": 60,
                    "trigger_x_max": 70,
                    "target_x": 100,
                    "base_cost": 0.5,
                },
            ],
        }
    )
    memory = MapExperienceMemory()
    # 窗口外 p_right 已知刷新周期 20s，当前仍残留 1 只（但本轮被空挥拉黑）
    memory.observe("p_right", 520.0, [520.0], now=0.0)
    memory.observe("p_right", 520.0, [], now=1.0)
    memory.observe("p_right", 520.0, [520.0], now=21.0)
    # 当前可见窗口只有 p_left，且没有怪
    memory.observe("p_left", 50.0, [], now=30.0)

    ctx = ArbiterContext(
        topology=topo,
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        memory=memory,
    )
    arbiter = Arbiter()
    arbiter.state.block_whiff_area("p_right", 30.0, 60.0)
    goal = arbiter._choose_goal(
        ctx,
        _snapshot(world=(50.0, 0.0)),
        topo.locate_node(50.0, 0.0),
        [],
        [],
        30.0,
    )

    assert goal == pytest.approx((100.0, -100.0), abs=1e-6), "应选择窗口外未探索平台 p_top"


def test_low_energy_no_longer_switches_to_local_patrol_state():
    memory = MapExperienceMemory()
    memory.observe("p_right", 520.0, [520.0], now=0.0)
    memory.observe("p_right", 520.0, [520.0], now=1.0)
    ctx = _context(_basic_skills(), memory=memory)

    focused = Arbiter(initial_energy=1.0).decide(_snapshot(), now=2.0, context=ctx)
    tired = Arbiter(initial_energy=0.5).decide(_snapshot(), now=2.0, context=ctx)

    # 0.5 精力仍高于休息阈值，不应切成“只准本层”的三档状态，
    # 而是继续正常目标选择、由连续效率/失误曲线体现疲劳
    assert focused.target_id == "e_walk"
    assert tired.target_id == "e_walk"
    assert tired.debug_meta.get("energy_efficiency", 1.0) < 1.0
    assert tired.debug_meta.get("mistake_risk", 0.0) > 0.0


def test_rest_respects_min_and_max_duration():
    memory = _memory_with_safe_spot()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter(initial_energy=0.1)

    arbiter.decide(_snapshot(), now=0.0, context=ctx)
    target = arbiter.state.rest_target_sec
    assert target is not None
    assert ctx.config.fatigue.min_rest_sec <= target <= ctx.config.fatigue.max_rest_sec
    still_resting = arbiter.decide(_snapshot(), now=0.5, context=ctx)

    assert arbiter.state.mode is FatigueMode.RESTING
    assert still_resting.intent_type == "rest"

    # 即使精力已提前达到 recover 阈值，也要把安全区随机休息时长睡满
    finished = arbiter.decide(_snapshot(), now=target + 0.1, context=ctx)

    assert arbiter.state.mode is FatigueMode.FOCUSED
    assert finished.intent_type != "rest"


def test_whiff_against_unchanged_target_triggers_reposition():
    arbiter = Arbiter()
    ctx = _context(_basic_skills(), config=_steady_config(_basic_skills()))
    snapshot = _snapshot(monsters=((50.0, 0.0),))

    intent = None
    for moment in (0.0, 1.0, 2.0, 3.0, 4.5, 5.5):
        intent = arbiter.decide(snapshot, now=moment, context=ctx)

    assert intent is not None
    assert intent.intent_type == "reposition"
    assert intent.target_x == pytest.approx(520.0)
    assert intent.debug_meta["fail_code"] == "F002_WHIFF"


def test_frame_stale_carries_stable_fail_code():
    intent = Arbiter().decide(
        _snapshot(stale=True), now=0.0, context=_context(_basic_skills())
    )

    assert intent.intent_type == "emergency_stop"
    assert intent.debug_meta["fail_code"] == "F004_FRAME_STALE"


def test_buff_requiring_standstill_waits_until_stopped():
    ctx = _context(_sustain_skills())

    moving = Arbiter().decide(_snapshot(vx=40.0), now=0.0, context=ctx)
    stopped = Arbiter().decide(_snapshot(vx=0.0), now=1.0, context=ctx)

    assert moving.target_id != "b_sustain"
    assert stopped.intent_type == "buff"
    assert stopped.target_id == "b_sustain"


def test_idle_pause_uses_rng_and_cools_down():
    from core.random_source import RandomSource

    skills = _basic_skills()
    config = BotConfig.advanced(
        MAP_ID,
        skills,
        overrides={
            "fatigue.energy_drain_per_sec": 0.0,
            "humanize.idle_pause_probability": 0.5,
            "humanize.idle_pause_duration": (0.2, 0.2),
        },
    )
    ctx = _context(skills, config=config)
    arbiter = Arbiter(random_source=RandomSource(seed=1))

    first = arbiter.decide(_snapshot(), now=0.0, context=ctx)
    during = arbiter.decide(_snapshot(), now=0.1, context=ctx)
    after = arbiter.decide(_snapshot(), now=0.5, context=ctx)

    assert first.intent_type == "hold"
    assert during.intent_type == "hold"
    assert after.intent_type != "hold"


def test_idle_pause_yields_to_emergency_and_lie_detection():
    skills = _basic_skills()
    config = BotConfig.advanced(
        MAP_ID, skills, overrides={"humanize.idle_pause_probability": 0.5}
    )
    ctx = _context(skills, config=config)

    lie = Arbiter().decide(_snapshot(lie=True), now=0.0, context=ctx)
    emergency = Arbiter().decide(_snapshot(map_id="kerning"), now=0.0, context=ctx)
    survival = Arbiter().decide(_snapshot(hp=0.3), now=0.0, context=ctx)

    assert lie.priority == 1 and lie.intent_type == "yield"
    assert emergency.priority == 0 and emergency.intent_type == "emergency_stop"
    assert survival.priority == 2 and survival.intent_type == "potion"


# ---------------- 物理档案注入 ----------------

def _physics_profile(**overrides: float) -> PhysicsProfile:
    base = default_physics_profile()
    values = dict(base.values)
    sources = dict(base.sources)
    for name, value in overrides.items():
        values[name] = float(value)
        sources[name] = SOURCE_MEASURED
    return PhysicsProfile(
        schema_version=base.schema_version,
        values=values,
        sources=sources,
        degraded_fields=base.degraded_fields,
    )


def test_context_reads_pixel_scale_and_obs_lag_from_physics_profile():
    skills = _basic_skills()
    physics = _physics_profile(pixel_scale=2.5, obs_lag=0.12)
    ctx = ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        physics=physics,
    )

    assert ctx.pixel_scale_x == pytest.approx(2.5)
    assert ctx.pixel_scale_y == pytest.approx(2.5)
    assert ctx.obs_lag_sec == pytest.approx(0.12)
    assert ctx.physics is physics


def test_context_explicit_values_override_physics_profile():
    skills = _basic_skills()
    ctx = ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        physics=_physics_profile(pixel_scale=2.5, obs_lag=0.12),
        pixel_scale_x=3.0,
        obs_lag_sec=0.02,
    )

    assert ctx.pixel_scale_x == pytest.approx(3.0)
    assert ctx.pixel_scale_y == pytest.approx(2.5), "未显式给的 y 向仍取档案"
    assert ctx.obs_lag_sec == pytest.approx(0.02)


def test_context_without_profile_uses_schema_defaults_instead_of_magic_numbers():
    skills = _basic_skills()
    ctx = ArbiterContext(
        topology=_topology(), skills=skills, config=BotConfig.standard(MAP_ID, skills)
    )

    assert ctx.pixel_scale_x == pytest.approx(default_physics_profile().pixel_scale)
    assert ctx.obs_lag_sec == pytest.approx(DEFAULT_OBS_LAG_SEC)


def test_context_rejects_non_positive_pixel_scale():
    skills = _basic_skills()
    with pytest.raises(ValueError, match="像素比例必须为正"):
        ArbiterContext(
            topology=_topology(),
            skills=skills,
            config=BotConfig.standard(MAP_ID, skills),
            pixel_scale_x=0.0,
        )


def test_world_point_uses_profile_pixel_scale():
    skills = _basic_skills()
    ctx = ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        physics=_physics_profile(pixel_scale=2.0),
    )
    arbiter = Arbiter()
    box = DetectionBox("monster", 112, 112, 128, 128, 0.8, "test")

    point = arbiter._world_point(box, _snapshot(world=(50.0, 0.0)), ctx)

    assert point == pytest.approx((70.0, 0.0)), "10px 偏移按档案比例放大为 20 世界单位"


def test_world_point_y_increases_downward_with_screen():
    """地图/小地图世界 y 向下为正：屏幕下方的怪世界 y 更大，符号不能反。"""
    skills = _basic_skills()
    ctx = ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        physics=_physics_profile(pixel_scale=2.0),
    )
    arbiter = Arbiter()
    box = DetectionBox("monster", 112, 132, 128, 148, 0.8, "test")

    point = arbiter._world_point(box, _snapshot(world=(50.0, 0.0)), ctx)

    assert point == pytest.approx((70.0, 40.0)), "屏幕下方 20px 放大为世界 y +40"
