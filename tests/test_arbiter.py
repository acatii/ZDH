"""arbiter：双模式配置护栏 + P0~P5 裁决、连招/Buff/喂宠、疲劳与避嫌验证。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from arbiter.arbiter import Arbiter, ArbiterContext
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


# ---------------- 战斗与技能 ----------------

def test_centered_aoe_preferred_when_monsters_on_both_sides():
    arbiter = Arbiter()
    snapshot = _snapshot(monsters=((50.0, 0.0), (-50.0, 0.0)))

    intent = arbiter.decide(snapshot, now=0.0, context=_context(_basic_skills()))

    assert intent.priority == 4
    assert intent.intent_type == "attack"
    assert intent.target_id == "a_centered"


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

    assert arbiter.state.mode is not FatigueMode.RESTING
    assert intent.intent_type == "attack"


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


def test_patrol_stays_on_current_platform_while_focused_crosses_floor():
    memory = MapExperienceMemory()
    memory.observe("p_right", 520.0, [520.0], now=0.0)
    memory.observe("p_right", 520.0, [520.0], now=1.0)
    ctx = _context(_basic_skills(), memory=memory)

    focused = Arbiter(initial_energy=1.0).decide(_snapshot(), now=2.0, context=ctx)
    patrol = Arbiter(initial_energy=0.5).decide(_snapshot(), now=2.0, context=ctx)

    assert focused.target_id == "e_walk"  # 专注：跨层去热点
    assert patrol.target_id == "p_left"  # 巡逻：只在本层
    assert patrol.target_x == pytest.approx(100.0)


def test_rest_respects_min_and_max_duration():
    memory = _memory_with_safe_spot()
    ctx = _context(_basic_skills(), memory=memory)
    arbiter = Arbiter(initial_energy=0.1)

    arbiter.decide(_snapshot(), now=0.0, context=ctx)
    still_resting = arbiter.decide(_snapshot(), now=0.5, context=ctx)

    assert arbiter.state.mode is FatigueMode.RESTING
    assert still_resting.intent_type == "rest"

    finished = arbiter.decide(_snapshot(), now=30.0, context=ctx)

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


# ---------------- 锚点降级（P0：看到怪却不打）与技能门限降级 ----------------

def _world_skills() -> JobSkillProfile:
    """按实机 warrior.json 的射程构造技能：slash 前 120 / thrust 前 170 / spin 四周 90。"""
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="slash",
                key="1",
                kind=AttackKind.FRONT_AOE,
                range_front=120.0,
                range_back=0.0,
                range_up=60.0,
                range_down=70.0,
                damage_weight=1.0,
                cooldown_sec=0.9,
                cast_lock_sec=0.3,
            ),
            AttackSkillSpec(
                skill_id="thrust",
                key="ctrl",
                kind=AttackKind.FRONT_SINGLE,
                range_front=170.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=2.2,
                cooldown_sec=0.75,
                cast_lock_sec=0.35,
                can_hold=False,
            ),
            AttackSkillSpec(
                skill_id="spin",
                key="shift",
                kind=AttackKind.CENTERED_AOE,
                range_front=90.0,
                range_back=90.0,
                range_up=50.0,
                range_down=50.0,
                damage_weight=1.4,
                cooldown_sec=1.6,
                cast_lock_sec=0.45,
                can_hold=False,
            ),
        )
    )


def _anchored_snapshot(
    offsets: tuple[tuple[float, float], ...],
    *,
    truth: tuple[float, float] = (760.0, 420.0),
    anchor: tuple[float, float] = (760.0, 420.0),
    source: str = "test",
    anchor_state: str | None = None,
    world: tuple[float, float] = (50.0, 0.0),
) -> WorldSnapshot:
    """按「真实角色位置 truth / 锚点框中心 anchor」构造快照，模拟锚点偏移。"""
    player = DetectionBox(
        "player",
        int(anchor[0]) - 10,
        int(anchor[1]) - 20,
        int(anchor[0]) + 10,
        int(anchor[1]) + 20,
        1.0,
        source,
    )
    targets: list[DetectionBox] = [player]
    for dx, dy in offsets:
        cx, cy = truth[0] + dx, truth[1] - dy
        targets.append(
            DetectionBox("monster", int(cx) - 8, int(cy) - 10, int(cx) + 8, int(cy) + 10, 0.85, "template")
        )
    meta: dict[str, object] = {}
    if anchor_state is not None:
        meta["player_anchor"] = anchor_state
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=MAP_ID,
        world_x=world[0],
        world_y=world[1],
        vx=0.0,
        vy=0.0,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=1.0,
        mp_ratio=1.0,
        targets=tuple(targets),
        player_box=player,
        lie_detect_triggered=False,
        frame_stale=False,
        debug_meta=meta,
    )


def test_degraded_camera_center_anchor_still_attacks_visible_monsters():
    """P0 回归：锚点回退画面中心时坐标整体偏移 180~240px，放宽命中框后必须照样出招。"""
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    # 真实角色 (760,420)，回退锚点 (640,360)：屏幕偏移被算成 +180/+240，实为 +60/+60
    degraded = _anchored_snapshot(
        ((60.0, 0.0), (60.0, 20.0)),
        anchor=(640.0, 360.0),
        source="camera_center",
        anchor_state="center",
    )

    intent = Arbiter().decide(degraded, now=0.0, context=ctx)

    assert intent.intent_type == "attack", "坐标不可信也必须能打，不能全程待机"
    assert intent.priority == 4
    assert intent.debug_meta["anchor_trust"] == "degraded"
    assert intent.debug_meta["range_relax"] == pytest.approx(2.0)
    assert intent.debug_meta["fail_code"] == "F009_ANCHOR_DEGRADED"


def test_degraded_anchor_fail_code_is_edge_triggered_only():
    """持续降级期间只写 debug_meta，不再逐帧抛失败码，避免日志刷屏。"""
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    snapshot = _anchored_snapshot(
        ((60.0, 0.0),), anchor=(640.0, 360.0), source="camera_center", anchor_state="center"
    )
    arbiter = Arbiter()

    first = arbiter.decide(snapshot, now=0.0, context=ctx)
    second = arbiter.decide(snapshot, now=2.0, context=ctx)

    assert first.debug_meta["fail_code"] == "F009_ANCHOR_DEGRADED"
    assert "fail_code" not in second.debug_meta
    assert second.debug_meta["anchor_trust"] == "degraded"


def test_hold_anchor_relaxes_range_and_live_anchor_does_not():
    """名字遮挡续接（低置信）时轻微放宽；实时可信时绝不放宽，射程不足就该待机。"""
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    far = ((200.0, 0.0),)  # 超出 thrust 170，但在 1.25 倍放宽内（212.5）

    live = Arbiter().decide(
        _anchored_snapshot(far, world=(9999.0, 9999.0)), now=0.0, context=ctx
    )
    held = Arbiter().decide(
        _anchored_snapshot(far, source="player_hold", anchor_state="hold"),
        now=0.0,
        context=ctx,
    )

    assert live.intent_type == "idle"
    assert "射程不足" in live.reason
    assert live.debug_meta["skill_reject"]["slash"] == "射程不足"
    assert held.intent_type == "attack"
    assert held.target_id == "thrust"
    assert held.debug_meta["anchor_trust"] == "hold"


def test_missing_anchor_box_is_explicit_and_rate_limited(caplog):
    """没有锚点时显式失效：不猜坐标、不出招，并且告警限频而不是逐帧刷屏。"""
    import logging

    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    snapshot = replace(
        _anchored_snapshot(((60.0, 0.0),), world=(9999.0, 9999.0)), player_box=None
    )
    arbiter = Arbiter()
    caplog.set_level(logging.WARNING, logger="arbiter.arbiter")

    first = arbiter.decide(snapshot, now=0.0, context=ctx)
    arbiter.decide(snapshot, now=0.5, context=ctx)
    arbiter.decide(snapshot, now=6.0, context=ctx)

    assert first.intent_type == "idle"
    warnings = [record for record in caplog.records if "放弃把" in record.getMessage()]
    assert len(warnings) == 2, "5 秒内只允许告警一次"


def test_single_target_skill_is_not_skipped_when_multiple_monsters():
    """多怪时单体技能不再被 single_target_max=1 整条跳过（最近目标兜底）。"""
    single_only = JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="thrust",
                key="ctrl",
                kind=AttackKind.FRONT_SINGLE,
                range_front=170.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=2.2,
                cooldown_sec=0.75,
                cast_lock_sec=0.35,
                can_hold=False,
            ),
        )
    )
    ctx = _context(single_only, config=_steady_config(single_only))
    snapshot = _anchored_snapshot(((60.0, 0.0), (100.0, 0.0), (140.0, 0.0)))

    intent = Arbiter().decide(snapshot, now=0.0, context=ctx)

    assert intent.intent_type == "attack"
    assert intent.target_id == "thrust"


def test_aoe_still_preferred_over_penalised_single_target():
    """单体只是降权兜底：群攻能打到更多怪时依然优先群攻。"""
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    snapshot = _anchored_snapshot(((60.0, 0.0), (100.0, 0.0), (140.0, 0.0)))

    intent = Arbiter().decide(snapshot, now=0.0, context=ctx)

    assert intent.target_id == "slash", "三只怪都在 slash 射程内，应优先群攻"


def test_aoe_threshold_downgrade_allows_single_hit():
    """没有别的技能可用时，群攻门限从 hits>=2 降级到 hits>=1，并记录降级原因。"""
    aoe_only = JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="slash",
                key="1",
                kind=AttackKind.FRONT_AOE,
                range_front=120.0,
                range_back=0.0,
                range_up=60.0,
                range_down=70.0,
                damage_weight=1.0,
                cooldown_sec=0.9,
                cast_lock_sec=0.3,
            ),
        )
    )
    ctx = _context(aoe_only, config=_steady_config(aoe_only))
    snapshot = _anchored_snapshot(((50.0, 0.0),))

    intent = Arbiter().decide(snapshot, now=0.0, context=ctx)

    assert intent.intent_type == "attack"
    assert intent.target_id == "slash"
    assert intent.debug_meta["skill_reject"]["slash"] == "数量门限(命中 1 < 2)"


def test_idle_reason_explains_why_monsters_are_not_attacked():
    """待机不再只写「无战斗目标」：有怪时把射程/门限/冷却与锚点状态写进 reason。"""
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    snapshot = _anchored_snapshot(((600.0, 0.0),), world=(9999.0, 9999.0))

    intent = Arbiter().decide(snapshot, now=0.0, context=ctx)

    assert intent.intent_type == "idle"
    assert "视野内 1 只怪" in intent.reason
    assert "射程不足" in intent.reason
    assert "不在任何平台" in intent.reason, "定位未标定导致的不可导航也必须写进 reason"
    assert set(intent.debug_meta["skill_reject"]) == {"slash", "thrust", "spin"}


def test_anchor_degrade_cycle_never_goes_fully_idle_while_monsters_visible():
    """复刻实机 2 分 17 秒的「识别→惯性续接→回退画面中心」循环：每个阶段都必须能出招。

    修复前：回退画面中心阶段怪物坐标整体偏 100~200px，命中数恒为 0，整段 idle；
    修复后：锚点降级期间按放宽射程判定，三个阶段的攻击帧数都必须 > 0。
    """
    skills = _world_skills()
    ctx = _context(skills, config=_steady_config(skills))
    arbiter = Arbiter()
    dt = 1.0 / 12.0
    counts: dict[str, dict[str, int]] = {"live": {}, "hold": {}, "center": {}}

    for index in range(144):
        phase = index % 48
        mode = "live" if phase < 24 else ("hold" if phase < 36 else "center")
        source = {"live": "test", "hold": "player_hold", "center": "camera_center"}[mode]
        anchor = (760.0, 420.0) if mode != "center" else (640.0, 360.0)
        snapshot = _anchored_snapshot(
            ((60.0, 0.0), (120.0, 0.0)),
            anchor=anchor,
            source=source,
            anchor_state=None if mode == "live" else mode,
            world=(9999.0, 9999.0),
        )
        intent = arbiter.decide(snapshot, now=index * dt, context=ctx)
        counts[mode][intent.intent_type] = counts[mode].get(intent.intent_type, 0) + 1

    for mode in ("live", "hold", "center"):
        assert counts[mode].get("attack", 0) > 0, f"{mode} 阶段出现「看到怪却全程待机」：{counts[mode]}"
