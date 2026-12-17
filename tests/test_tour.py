from __future__ import annotations

import logging

from arbiter.arbiter import Arbiter, ArbiterContext
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import DetectionBox, WorldSnapshot
from spatial.topology import MapTopology

MAP_ID = "104000100"

TOUR_TOPO_DATA = {
    "map_id": MAP_ID,
    "nodes": [
        {
            "node_id": "p0",
            "x_min": -662,
            "x_max": -418,
            "y": 587.0,
            "segments": [[-662, 587, -418, 587]],
        },
        {
            "node_id": "p1",
            "x_min": -669,
            "x_max": 2649,
            "y": 579.12,
            "y_min": 395.0,
            "y_max": 755.0,
            "segments": [
                [-669, 695, -141, 695],
                [-141, 755, 231, 755],
                [231, 695, 321, 695],
                [321, 635, 411, 635],
                [411, 575, 1761, 575],
                [1761, 515, 1941, 515],
                [1941, 455, 2031, 455],
                [2031, 395, 2649, 395],
            ],
        },
        {
            "node_id": "p2",
            "x_min": -527,
            "x_max": 797,
            "y": 532.53,
            "y_min": 437.0,
            "y_max": 677.0,
            "segments": [
                [-527, 677, -405, 677],
                [-405, 677, -315, 617],
                [-315, 617, -225, 557],
                [-225, 557, 225, 557],
                [225, 557, 315, 497],
                [315, 497, 405, 437],
                [405, 437, 797, 437],
            ],
        },
        {
            "node_id": "p3",
            "x_min": -662,
            "x_max": 572,
            "y": 307.62,
            "y_min": 287.0,
            "y_max": 407.0,
            "segments": [
                [-662, 287, 270, 287],
                [270, 287, 360, 347],
                [360, 347, 450, 407],
                [450, 407, 572, 407],
            ],
        },
    ],
    "edges": [
        {
            "edge_id": "climb_p1_p2_0",
            "from_node": "p1",
            "to_node": "p2",
            "action": "climb_up",
            "edge_type": "climb_up",
            "trigger_x_min": 744,
            "trigger_x_max": 760,
            "target_x": 752,
            "base_cost": 1.0,
            "exit_y": 575.0,
            "land_y": 437.0,
        },
        {
            "edge_id": "jump_p2_p3",
            "from_node": "p2",
            "to_node": "p3",
            "action": "jump_up",
            "edge_type": "jump_up",
            "trigger_x_min": 400,
            "trigger_x_max": 560,
            "target_x": 480,
            "base_cost": 1.25,
            "exit_y": 437.0,
            "land_y": 407.0,
        },
        {
            "edge_id": "drop_p3_p0",
            "from_node": "p3",
            "to_node": "p0",
            "action": "drop_down",
            "edge_type": "drop_down",
            "trigger_x_min": -662,
            "trigger_x_max": -418,
            "target_x": -540,
            "base_cost": 1.2,
            "exit_y": 287.0,
            "land_y": 587.0,
        },
        {
            "edge_id": "drop_p0_p1",
            "from_node": "p0",
            "to_node": "p1",
            "action": "drop_down",
            "edge_type": "drop_down",
            "trigger_x_min": -662,
            "trigger_x_max": -530,
            "target_x": -596,
            "base_cost": 1.2,
            "exit_y": 587.0,
            "land_y": 695.0,
        },
        {
            "edge_id": "drop_p2_p1",
            "from_node": "p2",
            "to_node": "p1",
            "action": "drop_down",
            "edge_type": "drop_down",
            "trigger_x_min": -527,
            "trigger_x_max": 797,
            "target_x": 135,
            "base_cost": 1.2,
            "exit_y": 557.0,
            "land_y": 755.0,
        },
        {
            "edge_id": "drop_p3_p2",
            "from_node": "p3",
            "to_node": "p2",
            "action": "drop_down",
            "edge_type": "drop_down",
            "trigger_x_min": -418,
            "trigger_x_max": 572,
            "target_x": 77,
            "base_cost": 1.2,
            "exit_y": 287.0,
            "land_y": 557.0,
        },
        {
            "edge_id": "jump_p1_p2",
            "from_node": "p1",
            "to_node": "p2",
            "action": "jump_up",
            "edge_type": "jump_up",
            "trigger_x_min": -527,
            "trigger_x_max": -405,
            "target_x": -466,
            "base_cost": 1.25,
            "exit_y": 695.0,
            "land_y": 677.0,
        },
    ],
}


def _skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a_slash",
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


def _topology() -> MapTopology:
    return MapTopology.from_dict(TOUR_TOPO_DATA)


def _context(skills: JobSkillProfile) -> ArbiterContext:
    return ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=BotConfig.standard(MAP_ID, skills),
        tour_mode=True,
    )


def _snapshot(world: tuple[float, float], vx: float = 0.0, vy: float = 0.0) -> WorldSnapshot:
    player = DetectionBox("player", 100, 100, 120, 140, 0.9, "test")
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=MAP_ID,
        world_x=world[0],
        world_y=world[1],
        vx=vx,
        vy=vy,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=1.0,
        mp_ratio=1.0,
        targets=(player,),
        player_box=player,
        lie_detect_triggered=False,
        frame_stale=False,
    )


def test_full_map_tour_covers_every_platform_and_rope_edge():
    topology = _topology()
    waypoints = topology.build_full_map_tour()

    assert {wp.node_id for wp in waypoints} == {"p0", "p1", "p2", "p3"}
    for waypoint in waypoints:
        located = topology.locate_node(waypoint.x, waypoint.y)
        assert located is not None and located.node_id == waypoint.node_id

    used_edges: set[str] = set()
    actions: set[str] = set()
    for index, start in enumerate(waypoints):
        end = waypoints[(index + 1) % len(waypoints)]
        path = topology.plan_path(start.x, start.y, end.x, end.y)
        assert path is not None, f"{start.label} -> {end.label} 应可达"
        for edge in path:
            used_edges.add(edge.edge_id)
            actions.add(edge.action)

    assert "climb_p1_p2_0" in used_edges, "全图巡游必须经过绳索"
    assert {"climb_up", "jump_up", "drop_down"} <= actions


def test_tour_mode_advances_waypoints_and_jumps_over_step_when_stalled():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    first = arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)
    assert first.intent_type == "navigate"
    assert first.target_x == 2609.0
    assert "p1 右端" in first.reason

    arbiter.decide(_snapshot((-500.0, 665.0)), now=1.3)
    stalled = arbiter.decide(_snapshot((-500.0, 665.0)), now=2.2)
    assert stalled.intent_type == "navigate"
    assert stalled.debug_meta.get("edge_action") == "jump_step"
    assert stalled.debug_meta.get("jump_dir") == "right"
    assert stalled.target_x == 2609.0


def test_tour_mode_recovers_to_current_waypoint_after_knockback(caplog):
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)

    with caplog.at_level(logging.WARNING, logger="arbiter.arbiter"):
        knocked = arbiter.decide(_snapshot((752.0, 407.0)), now=1.2)

    assert "偏离路线" in caplog.text
    assert knocked.intent_type == "navigate"
    assert knocked.target_x == 135.0, "被撞落到 p2 后应走向 p2→p1 的下跳触发点回归"
    assert "p1 右端" in knocked.reason, "受击后必须继续当前巡游目标而不是跳过"
    assert "drop_p2_p1" in knocked.reason

    trigger = arbiter.decide(_snapshot((135.0, 527.0)), now=1.3)
    assert trigger.debug_meta.get("edge_action") == "drop_down"

    falling = arbiter.decide(_snapshot((135.0, 670.0)), now=1.4)
    assert falling.intent_type == "hold"
    assert "下落中" in falling.reason

    landed = arbiter.decide(_snapshot((135.0, 725.0)), now=1.5)
    assert landed.intent_type == "navigate"
    assert landed.target_x == 2609.0
    assert "p1 右端" in landed.reason


def test_tour_mode_keeps_climbing_rope_until_reaching_top_platform():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)
    at_right = arbiter.decide(_snapshot((2609.0, 365.0)), now=1.1)
    assert "p2 左端" in at_right.reason

    approach = arbiter.decide(_snapshot((2609.0, 365.0)), now=1.15)
    assert approach.target_x == 752.0
    assert approach.debug_meta.get("edge_action") is None

    climbing = arbiter.decide(_snapshot((752.0, 545.0)), now=1.2)
    assert climbing.debug_meta.get("edge_action") == "climb_up"

    # 爬到 p2 高度区间内时 locate_node 已会判成 p2，但还没到绳顶，不得提前松手
    mid = arbiter.decide(_snapshot((752.0, 490.0)), now=1.3)
    assert mid.intent_type == "navigate"
    assert mid.debug_meta.get("edge_action") == "climb_up"

    near_top = arbiter.decide(_snapshot((752.0, 415.0)), now=1.8)
    assert near_top.debug_meta.get("edge_action") == "climb_up"

    top = arbiter.decide(_snapshot((752.0, 407.0)), now=2.0)
    assert top.intent_type == "navigate"
    assert top.target_x == -487.0
    assert top.debug_meta.get("edge_action") is None
    assert "p2 左端" in top.reason


def test_locate_node_tolerates_minimap_x_error_at_step_boundary():
    topology = MapTopology.from_dict(TOUR_TOPO_DATA)
    # 小地图黄点 x 偏到台阶右侧（-136），真实脚底高度仍对应左侧 695 段
    node = topology.locate_node(-136.4, 664.0, y_tolerance=60.0)
    assert node is not None
    assert node.node_id == "p1"


def test_tour_jump_step_grace_prevents_midair_platform_switch(caplog):
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    first = arbiter.decide(_snapshot((-487.0, 647.0)), now=1.0)
    assert "p2 右端" in first.reason
    arbiter.decide(_snapshot((-450.0, 647.0)), now=1.2)
    jumped = arbiter.decide(_snapshot((-450.0, 647.0)), now=2.2)
    assert jumped.debug_meta.get("edge_action") == "jump_step"

    with caplog.at_level(logging.WARNING, logger="arbiter.arbiter"):
        midair = arbiter.decide(_snapshot((433.0, 350.5)), now=2.4)
    assert "偏离路线" not in caplog.text
    assert midair.intent_type == "navigate"
    assert midair.target_x == 757.0
    assert midair.debug_meta.get("edge_action") == "jump_step"
