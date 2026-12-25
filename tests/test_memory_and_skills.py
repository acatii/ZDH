"""地图经验记忆与职业技能档案的独立验证。

只覆盖 spatial/memory.py 与 config/skill_profile.py，不依赖 tests/sandbox.py，
也不触碰既有 test_spatial.py 的用例。
"""

from __future__ import annotations

import copy

import pytest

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
from spatial.memory import MapExperienceMemory, ZoneKey
from spatial.topology import MapTopology, PlatformNode

TOPO_DATA = {
    "map_id": "memory_test",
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
        },
    ],
}

DERIVE_DATA = {
    "map_id": "derive_test",
    "nodes": [
        {"node_id": "top_floor", "x_min": 100, "x_max": 300, "y": -120},
        {"node_id": "mid_floor", "x_min": 150, "x_max": 400, "y": 0},
        {"node_id": "deep_floor", "x_min": 180, "x_max": 260, "y": 200},
        {"node_id": "solid_floor", "x_min": 0, "x_max": 500, "y": 60, "pass_through": False},
    ],
    "edges": [],
}


def _topology() -> MapTopology:
    return MapTopology.from_dict(TOPO_DATA)


# ---------------- 经验记忆 ----------------

def test_memory_distinguishes_hotspot_and_safe_zone():
    memory = MapExperienceMemory()
    # 高热区：连续 4 轮视野里有怪
    for cycle in range(4):
        memory.observe("p_left", 50.0, [55.0, 65.0], now=cycle * 10.0)
    # 安全区：路过 6 次都不见怪
    for visit in range(6):
        memory.observe("p_right", 520.0, [], now=100.0 + visit)

    hotspots = memory.score_hotspots(140.0)

    assert hotspots
    assert hotspots[0][0] == ZoneKey("p_left", 0)
    assert hotspots[0][1] > 0
    assert all(zone.node_id != "p_right" for zone, _score in hotspots)

    spot = memory.pick_safe_rest_spot(450.0, 0.0, _topology(), min_safe_score=3.0)

    assert spot is not None
    assert spot[0] == "p_right"
    assert spot[1] == pytest.approx(550.0)
    assert spot[2] == pytest.approx(0.0)


def test_memory_converges_respawn_interval_over_cycles():
    memory = MapExperienceMemory(ema_alpha=0.3)
    # 每轮：整点刷怪，5 秒后清光 → 清光到再刷的间隔恒为 15s
    for cycle in range(5):
        spawn_at = cycle * 20.0
        memory.observe("p_left", 50.0, [55.0], now=spawn_at)
        memory.observe("p_left", 50.0, [], now=spawn_at + 5.0)
    memory.observe("p_left", 50.0, [55.0], now=100.0)

    interval = memory.respawn_interval_sec("p_left", 50.0)

    assert interval is not None
    assert interval == pytest.approx(15.0, abs=1e-6)

    zone = ZoneKey("p_left", 0)
    assert memory.respawn_readiness(zone, 100.0) == pytest.approx(0.0)
    assert memory.respawn_readiness(zone, 107.5) == pytest.approx(0.5)
    assert memory.respawn_readiness(zone, 120.0) == pytest.approx(1.0)


def test_memory_readiness_suppresses_score_right_after_spawn():
    memory = MapExperienceMemory()
    memory.observe("p_left", 50.0, [55.0], now=0.0)
    memory.observe("p_left", 50.0, [], now=5.0)
    memory.observe("p_left", 50.0, [55.0], now=20.0)

    assert memory.score_hotspots(20.0) == []
    later = memory.score_hotspots(40.0)
    assert later[0][0] == ZoneKey("p_left", 0)
    assert later[0][1] > 0


def test_memory_penalty_drops_rest_spot():
    memory = MapExperienceMemory()
    topology = _topology()
    for visit in range(4):
        memory.observe("p_right", 520.0, [], now=float(visit))

    assert memory.pick_safe_rest_spot(450.0, 0.0, topology, min_safe_score=5.0) is None
    assert memory.pick_safe_rest_spot(450.0, 0.0, topology, min_safe_score=3.0) is not None

    # 在休息点意外受击：4 - 5 → 0，不再达标
    memory.penalize_safe_spot("p_right", 520.0)

    assert memory.pick_safe_rest_spot(450.0, 0.0, topology, min_safe_score=3.0) is None


def test_memory_ignores_unknown_node_in_rest_spot():
    memory = MapExperienceMemory()
    for visit in range(4):
        memory.observe("ghost_platform", 50.0, [], now=float(visit))

    assert memory.pick_safe_rest_spot(50.0, 0.0, _topology(), min_safe_score=3.0) is None


def test_memory_validates_constructor_and_bin_index():
    with pytest.raises(ValueError):
        MapExperienceMemory(bin_width=0.0)
    with pytest.raises(ValueError):
        MapExperienceMemory(ema_alpha=0.0)
    with pytest.raises(ValueError):
        MapExperienceMemory(ema_alpha=1.5)

    memory = MapExperienceMemory(bin_width=100.0)

    assert memory.bin_index(0.0) == 0
    assert memory.bin_index(99.9) == 0
    assert memory.bin_index(-50.0) == -1
    assert memory.zone_of("p_left", 250.0) == ZoneKey("p_left", 2)


# ---------------- 职业技能档案 ----------------

def _job_profile() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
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
        ),
        dashes=(
            DashSkillSpec(
                skill_id="d_free",
                key="q",
                kind=DashKind.FREE_BLINK,
                dash_distance=90.0,
                min_trigger_dist=0.0,
                max_trigger_dist=0.0,
                damage_weight=0.0,
                cooldown_sec=3.0,
            ),
            DashSkillSpec(
                skill_id="d_target",
                key="w",
                kind=DashKind.TARGET_BLINK,
                dash_distance=80.0,
                min_trigger_dist=30.0,
                max_trigger_dist=120.0,
                damage_weight=1.5,
                cooldown_sec=6.0,
            ),
            DashSkillSpec(
                skill_id="d_push",
                key="e",
                kind=DashKind.PUSH_RUSH,
                dash_distance=70.0,
                min_trigger_dist=20.0,
                max_trigger_dist=100.0,
                damage_weight=1.8,
                cooldown_sec=8.0,
            ),
        ),
        buffs=(
            BuffSkillSpec(
                skill_id="b_sustain",
                key="1",
                kind=BuffKind.SUSTAIN,
                duration_sec=60.0,
                cooldown_sec=1.0,
                renew_before_sec=3.0,
                can_cast_moving=True,
            ),
            BuffSkillSpec(
                skill_id="b_burst",
                key="2",
                kind=BuffKind.BURST,
                duration_sec=15.0,
                cooldown_sec=30.0,
            ),
        ),
        combos=(
            ComboRuleSpec(
                rule_id="c_seq",
                kind=ComboKind.SEQUENCE,
                trigger_skill_id="a_front_aoe",
                followup_skill_id="a_front_single",
                window_sec=1.2,
            ),
            ComboRuleSpec(
                rule_id="c_stack",
                kind=ComboKind.STACK_UNLOCK,
                trigger_skill_id="a_front_single",
                followup_skill_id="a_centered",
                required_stacks=3,
                window_sec=8.0,
            ),
        ),
        pet_feed=PetFeedSpec(key="f1", interval_sec=600.0, jitter_sec=30.0),
    )


def _platform() -> PlatformNode:
    return PlatformNode(node_id="p_left", x_min=0.0, x_max=200.0, y=0.0)


def test_centered_aoe_hits_both_sides_front_aoe_single_side():
    profile = _job_profile()
    centered = profile.get_skill_by_id("a_centered")
    front = profile.get_skill_by_id("a_front_aoe")
    assert isinstance(centered, AttackSkillSpec)
    assert isinstance(front, AttackSkillSpec)

    # 前方 50、后方 50 各一只；第三只纵向超出射程
    monsters = [(150.0, 0.0), (50.0, 0.0), (150.0, 300.0)]

    assert profile.count_hits(centered, 100.0, 0.0, 1, monsters) == 2
    assert profile.count_hits(front, 100.0, 0.0, 1, monsters) == 1
    assert profile.count_hits(front, 100.0, 0.0, 1, []) == 0


def test_front_skill_rejects_back_range():
    with pytest.raises(ValueError):
        AttackSkillSpec(
            skill_id="bad_front",
            key="x",
            kind=AttackKind.FRONT_AOE,
            range_front=100.0,
            range_back=10.0,
            range_up=50.0,
            range_down=50.0,
            damage_weight=1.0,
            cooldown_sec=1.0,
            cast_lock_sec=0.1,
        )


def test_dash_blocked_near_cliff_edge():
    profile = _job_profile()
    platform = _platform()
    free = profile.get_skill_by_id("d_free")
    assert isinstance(free, DashSkillSpec)

    assert profile.is_dash_safe(free, 80.0, 1, platform) is True
    assert profile.is_dash_safe(free, 150.0, 1, platform) is False
    assert profile.is_dash_safe(free, 50.0, -1, platform) is False
    assert profile.can_trigger_dash(free, 150.0, 0.0, 1, platform, ()) is False


def test_target_and_push_dash_require_monster():
    profile = _job_profile()
    platform = _platform()
    target = profile.get_skill_by_id("d_target")
    push = profile.get_skill_by_id("d_push")
    assert isinstance(target, DashSkillSpec)
    assert isinstance(push, DashSkillSpec)

    assert profile.can_trigger_dash(target, 80.0, 0.0, 1, platform, []) is False
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, []) is False

    assert profile.can_trigger_dash(target, 80.0, 0.0, 1, platform, [(140.0, 0.0)]) is True
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, [(40.0, 0.0)]) is False
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, [(120.0, 0.0)]) is True


def test_free_blink_rejects_damage_weight():
    with pytest.raises(ValueError):
        DashSkillSpec(
            skill_id="bad_blink",
            key="x",
            kind=DashKind.FREE_BLINK,
            dash_distance=50.0,
            min_trigger_dist=0.0,
            max_trigger_dist=0.0,
            damage_weight=1.0,
            cooldown_sec=1.0,
        )


def test_buff_spec_sustain_vs_burst_constraints():
    sustain = BuffSkillSpec(
        skill_id="b_ok",
        key="1",
        kind=BuffKind.SUSTAIN,
        duration_sec=60.0,
        cooldown_sec=1.0,
    )
    assert sustain.renew_before_sec == 5.0
    assert sustain.can_cast_moving is False

    with pytest.raises(ValueError):
        BuffSkillSpec(
            skill_id="b_bad",
            key="1",
            kind=BuffKind.SUSTAIN,
            duration_sec=10.0,
            cooldown_sec=10.0,
        )

    burst = BuffSkillSpec(
        skill_id="b_burst_ok",
        key="2",
        kind=BuffKind.BURST,
        duration_sec=15.0,
        cooldown_sec=15.0,
    )
    assert burst.cooldown_sec >= burst.duration_sec

    with pytest.raises(ValueError):
        BuffSkillSpec(
            skill_id="b_burst_bad",
            key="2",
            kind=BuffKind.BURST,
            duration_sec=15.0,
            cooldown_sec=14.9,
        )


def test_pet_feed_spec_validation():
    feed = PetFeedSpec(key="f1", interval_sec=600.0)
    assert feed.jitter_sec == 30.0
    assert feed.enabled is True

    with pytest.raises(ValueError):
        PetFeedSpec(key="f1", interval_sec=0.0)
    with pytest.raises(ValueError):
        PetFeedSpec(key="f1", interval_sec=600.0, jitter_sec=-1.0)


def test_combo_rule_spec_validation():
    with pytest.raises(ValueError):
        ComboRuleSpec(
            rule_id="c_bad_stack",
            kind=ComboKind.SEQUENCE,
            trigger_skill_id="a_front_aoe",
            followup_skill_id="a_front_single",
            required_stacks=2,
        )
    with pytest.raises(ValueError):
        ComboRuleSpec(
            rule_id="c_bad_window",
            kind=ComboKind.STACK_UNLOCK,
            trigger_skill_id="a_front_single",
            followup_skill_id="a_centered",
            required_stacks=3,
            window_sec=0.0,
        )


def test_job_profile_rejects_combo_with_unknown_skill_id():
    attacks = _job_profile().attacks
    broken = ComboRuleSpec(
        rule_id="c_ghost",
        kind=ComboKind.SEQUENCE,
        trigger_skill_id="a_front_aoe",
        followup_skill_id="ghost_skill",
    )

    with pytest.raises(ValueError):
        JobSkillProfile(attacks=attacks, combos=(broken,))


def test_job_profile_rejects_duplicate_rule_id():
    attacks = _job_profile().attacks
    rule = ComboRuleSpec(
        rule_id="c_dup",
        kind=ComboKind.SEQUENCE,
        trigger_skill_id="a_front_aoe",
        followup_skill_id="a_front_single",
    )

    with pytest.raises(ValueError):
        JobSkillProfile(attacks=attacks, combos=(rule, rule))


def test_get_skill_by_id_covers_all_skill_types():
    profile = _job_profile()

    assert isinstance(profile.get_skill_by_id("a_centered"), AttackSkillSpec)
    assert isinstance(profile.get_skill_by_id("d_free"), DashSkillSpec)
    assert isinstance(profile.get_skill_by_id("b_sustain"), BuffSkillSpec)
    assert profile.get_skill_by_id("not_exist") is None

    assert profile.combo("c_stack").required_stacks == 3
    assert profile.pet_feed is not None
    assert profile.pet_feed.interval_sec == 600.0


# ---------------- 拓扑增强：自动下跳与全点对代价 ----------------

def test_derive_drop_edges_generates_overlapping_drops():
    topology = MapTopology.from_dict(DERIVE_DATA)

    derived = topology.derive_drop_edges()

    pairs = {(edge.from_node, edge.to_node) for edge in derived}
    assert pairs == {
        ("top_floor", "mid_floor"),
        ("top_floor", "solid_floor"),
        ("mid_floor", "solid_floor"),
        ("mid_floor", "deep_floor"),
    }
    assert all(edge.action == "drop_down" for edge in derived)
    assert all(edge.base_cost == pytest.approx(1.2) for edge in derived)

    top_mid = next(
        edge for edge in derived if edge.from_node == "top_floor" and edge.to_node == "mid_floor"
    )
    assert top_mid.trigger_x_min == pytest.approx(150.0)
    assert top_mid.trigger_x_max == pytest.approx(300.0)
    assert top_mid.target_x == pytest.approx(225.0)

    # solid_floor 不可穿透 → 不产出下跳边；derive 不改动原图
    assert all(edge.from_node != "solid_floor" for edge in derived)
    assert len(topology.edges) == 0


def test_derive_drop_edges_respects_limits():
    topology = MapTopology.from_dict(DERIVE_DATA)

    shallow = topology.derive_drop_edges(max_drop_dy=100.0)
    assert {(edge.from_node, edge.to_node) for edge in shallow} == {
        ("mid_floor", "solid_floor"),
    }

    wide = topology.derive_drop_edges(min_overlap_x=200.0)
    assert {(edge.from_node, edge.to_node) for edge in wide} == {
        ("top_floor", "solid_floor"),
        ("mid_floor", "solid_floor"),
    }


def test_derive_drop_edges_rejects_non_positive_limits():
    topology = MapTopology.from_dict(DERIVE_DATA)

    with pytest.raises(ValueError):
        topology.derive_drop_edges(max_drop_dy=0.0)
    with pytest.raises(ValueError):
        topology.derive_drop_edges(min_overlap_x=0.0)
    with pytest.raises(ValueError):
        topology.derive_drop_edges(base_cost=0.0)


def test_derive_drop_edges_skips_existing_drop_pair():
    data = copy.deepcopy(DERIVE_DATA)
    data["edges"] = [
        {
            "edge_id": "e_manual_drop",
            "from_node": "mid_floor",
            "to_node": "solid_floor",
            "action": "drop_down",
            "trigger_x_min": 160,
            "trigger_x_max": 240,
            "target_x": 200,
            "base_cost": 0.8,
        }
    ]
    topology = MapTopology.from_dict(data)

    derived = topology.derive_drop_edges()

    pairs = {(edge.from_node, edge.to_node) for edge in derived}
    assert ("mid_floor", "solid_floor") not in pairs
    assert len(derived) == 3


def test_from_dict_auto_derive_drops_merges_into_graph():
    data = copy.deepcopy(DERIVE_DATA)
    data["auto_derive_drops"] = True

    topology = MapTopology.from_dict(data)

    actions = [edge.action for edge in topology.edges]
    assert actions.count("drop_down") == 4
    one_drop = topology.min_cost("top_floor", "mid_floor")
    two_drops = topology.min_cost("top_floor", "deep_floor")
    assert one_drop > 0.0
    assert two_drops > one_drop, "耗时模型下两段下跳必须严格贵于一段（旧逻辑两段都是 2.4 常数）"

    path = topology.plan_path(200.0, -120.0, 220.0, 200.0)
    assert path is not None
    assert [edge.action for edge in path] == ["drop_down", "drop_down"]


def test_min_cost_all_pairs_cache():
    topology = _topology()

    assert topology.min_cost("p_left", "p_left") == 0.0
    # walk 边耗时 = 0.2s 起步刹停 + |460-185|/125px/s（不再是写死的 base_cost=1.0）
    assert topology.min_cost("p_left", "p_right") == pytest.approx(2.4)
    assert topology.min_cost("p_right", "p_left") is None
    assert topology.min_cost("p_left", "ghost") is None


# ---------------- 记忆与拓扑路程成本联动 ----------------

def test_memory_applies_travel_cost_from_topology():
    memory = MapExperienceMemory()
    for cycle in range(4):
        memory.observe("p_right", 520.0, [530.0], now=cycle * 10.0)

    plain = dict(memory.score_hotspots(100.0))
    costed = dict(
        memory.score_hotspots(
            100.0,
            current_node_id="p_left",
            topology=_topology(),
            travel_cost_weight=0.2,
        )
    )

    zone = ZoneKey("p_right", 5)
    assert zone in plain
    # 经验评分按「拓扑估计耗时」折算路程代价，不写死具体秒数
    travel_cost = _topology().min_cost("p_left", "p_right")
    assert costed[zone] == pytest.approx(plain[zone] - 0.2 * travel_cost)


def test_memory_excludes_unreachable_hotspot():
    memory = MapExperienceMemory()
    for cycle in range(4):
        memory.observe("p_left", 50.0, [55.0], now=cycle * 10.0)

    assert memory.score_hotspots(100.0)  # 不给拓扑时仍可见
    assert (
        memory.score_hotspots(100.0, current_node_id="p_right", topology=_topology()) == []
    )


def test_memory_skips_unreachable_rest_spot():
    memory = MapExperienceMemory()
    for visit in range(4):
        memory.observe("p_left", 50.0, [], now=float(visit))

    # p_left -> p_right 单向；站在 p_right 回不到 p_left
    assert memory.pick_safe_rest_spot(520.0, 0.0, _topology(), min_safe_score=3.0) is None
