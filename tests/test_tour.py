from __future__ import annotations

import logging
from dataclasses import replace

import pytest

from arbiter.arbiter import Arbiter, ArbiterContext
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import DetectionBox, WorldSnapshot
from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology, TourWaypoint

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
    base = BotConfig.standard(MAP_ID, skills)
    # 巡游路线测试只验证导航/边动作，关闭精力消耗避免测试中途进入休息
    config = replace(
        base,
        fatigue=replace(base.fatigue, energy_drain_per_sec=0.0, energy_gain_per_sec=0.0),
    )
    return ArbiterContext(
        topology=_topology(),
        skills=skills,
        config=config,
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

    # 耗时模型下 A* 会选更快的跳台而不是爬绳，绳索覆盖由「强制边任务」保证
    assert any(wp.edge_id == "climb_p1_p2_0" for wp in waypoints), "巡游必须安排爬绳任务"
    assert {"jump_up", "drop_down"} <= actions, "相邻航点间应能自动走跳台/下跳"
    required_ids = {edge.edge_id for edge in topology.tour_required_edges()}
    assert required_ids <= {wp.edge_id for wp in waypoints if wp.edge_id}, (
        "每条必需边都必须有对应的巡游任务航点"
    )


def test_full_map_tour_chains_units_from_current_position():
    """路线必须从当前位置所在平台续接，再按距离就近串联，而不是从出生点重排。"""
    topology = MapTopology.from_dict(
        {
            "map_id": "chain",
            "nodes": [
                {"node_id": "p_a", "x_min": 0, "x_max": 300, "y": 0, "segments": [[0, 0, 300, 0]]},
                {
                    "node_id": "p_b",
                    "x_min": 1000,
                    "x_max": 1300,
                    "y": 0,
                    "segments": [[1000, 0, 1300, 0]],
                },
                {
                    "node_id": "p_c",
                    "x_min": 2000,
                    "x_max": 2300,
                    "y": 0,
                    "segments": [[2000, 0, 2300, 0]],
                },
            ],
            "edges": [],
        }
    )

    waypoints = topology.build_full_map_tour(start_xy=(1150.0, 0.0))

    assert waypoints[0].node_id == "p_b", "必须先走当前位置所在平台"
    order = [wp.node_id for wp in waypoints]
    assert order == ["p_b", "p_b", "p_c", "p_c", "p_a", "p_a"], (
        "串联顺序应就近递进（b→c→a），不得来回交叉"
    )


def test_full_map_tour_platform_block_follows_entry_direction():
    """一个平台只在顺路方向走一遍：从右侧进入就先走右端，避免横穿后再折返。"""
    topology = MapTopology.from_dict(
        {
            "map_id": "single",
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 900, "y": 0, "segments": [[0, 0, 900, 0]]}
            ],
            "edges": [],
        }
    )

    from_right = topology.build_full_map_tour(start_xy=(900.0, 0.0))
    assert [wp.x for wp in from_right] == [836.0, 64.0]

    from_left = topology.build_full_map_tour(start_xy=(0.0, 0.0))
    assert [wp.x for wp in from_left] == [64.0, 836.0]


def test_full_map_tour_keeps_start_node_when_yellow_dot_y_is_off():
    """小地图纵向量化偏差会让坐标吸附失败：上层传入的平台 id 仍要锁定续接起点。"""
    topology = MapTopology.from_dict(
        {
            "map_id": "offset",
            "nodes": [
                {"node_id": "p_a", "x_min": 0, "x_max": 300, "y": 0, "segments": [[0, 0, 300, 0]]},
                {
                    "node_id": "p_b",
                    "x_min": 1000,
                    "x_max": 1300,
                    "y": -200,
                    "segments": [[1000, -200, 1300, -200]],
                },
            ],
            "edges": [],
        }
    )

    # 黄点 y 偏 30px（超过吸附容差 12px），但上层已吸附到 p_b
    waypoints = topology.build_full_map_tour(start_xy=(1150.0, -170.0), start_node_id="p_b")

    assert waypoints[0].node_id == "p_b", "不能因为吸附失败就退回最低平台重新开局"


def test_tour_route_starts_from_current_platform_without_returning_to_spawn():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    # 站在 p1 右端（y 偏 30px，依赖上位机容差吸附），路线必须从 p1 续接
    arbiter.decide(_snapshot((2585.0, 365.0)), now=1.0)

    assert arbiter._tour_waypoints[0].node_id == "p1"
    assert arbiter._tour_goal is not None
    assert arbiter._tour_goal.node_id == "p1", (
        "到达近端后应继续留在 p1 上走远端，而不是回头跑去出生点"
    )


def test_full_map_tour_edge_task_leads_into_landing_platform():
    """边任务执行完就落在目标平台，下一步必须续接该平台，不得再爬回去补平台航点。"""
    topology = MapTopology.from_dict(
        {
            "map_id": "climb",
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 300, "y": 0, "segments": [[0, 0, 300, 0]]},
                {
                    "node_id": "p1",
                    "x_min": 0,
                    "x_max": 300,
                    "y": -100,
                    "segments": [[0, -100, 300, -100]],
                },
            ],
            "edges": [
                {
                    "edge_id": "climb_r",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 190,
                    "trigger_x_max": 210,
                    "target_x": 200,
                    "takeoff_x": 190,
                    "land_x": 200,
                    "exit_y": 0.0,
                    "land_y": -100.0,
                }
            ],
        }
    )

    waypoints = topology.build_full_map_tour(start_xy=(30.0, 0.0))
    edge_index = next(i for i, wp in enumerate(waypoints) if wp.edge_id == "climb_r")

    assert edge_index > 0
    assert waypoints[edge_index + 1].node_id == "p1", "爬绳落点平台应紧接在边任务之后"


def test_tour_mode_advances_waypoints_and_jumps_over_step_when_stalled():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    first = arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)
    assert first.intent_type == "navigate"
    assert first.target_x == 2585.0
    assert "p1 右端" in first.reason

    arbiter.decide(_snapshot((-500.0, 665.0)), now=1.3)
    stalled = arbiter.decide(_snapshot((-500.0, 665.0)), now=2.2)
    assert stalled.intent_type == "navigate"
    assert stalled.debug_meta.get("edge_action") == "jump_step"
    assert stalled.debug_meta.get("jump_dir") == "right"
    assert stalled.target_x == 2585.0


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

    landed = arbiter.decide(_snapshot((135.0, 750.0)), now=1.5)
    assert landed.intent_type == "navigate"
    assert landed.target_x == 2585.0
    assert "p1 右端" in landed.reason


def test_tour_mode_keeps_climbing_rope_until_reaching_top_platform():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)
    at_right = arbiter.decide(_snapshot((2585.0, 365.0)), now=1.1)
    assert "climb_p1_p2_0" in at_right.reason

    approach = arbiter.decide(_snapshot((2585.0, 365.0)), now=1.15)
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

    # 到绳顶后仍要按住 up+平台内侧方向完成翻越，不能只按上挂着或提前松手
    top = arbiter.decide(_snapshot((752.0, 407.0)), now=2.0)
    assert top.debug_meta.get("edge_action") == "climb_up"
    # 绳顶高度使用地图真实落点高度（世界坐标已对齐地图；不再用起点快照累加量化误差）
    assert top.debug_meta.get("rope_top_y") == pytest.approx(437.0)
    assert top.debug_meta.get("dismount_dir") == "left"

    # 只靠高度不够：横向还没离开绳子时仍不得算完成
    still_hanging = arbiter.decide(_snapshot((752.0, 407.0)), now=2.6)
    assert still_hanging.debug_meta.get("edge_action") == "climb_up"

    # 横移到平台内部 >=20px 后才算翻上去
    dismounted = arbiter.decide(_snapshot((724.0, 407.0)), now=2.7)
    assert dismounted.intent_type == "navigate"
    assert dismounted.debug_meta.get("edge_action") is None
    # 路线按进入方向串联：绳顶落在 p2 右侧，先顺路补 右端 站位，不再横穿整块平台回左端
    assert "p2 右端" in dismounted.reason
    assert "climb_p1_p2_0" in arbiter.tour_coverage()["ropes_covered"]

    crossed = arbiter.decide(_snapshot((724.0, 407.0)), now=2.8)
    assert crossed.target_x == -463.0
    assert "p2 左端" in crossed.reason


def test_locate_node_tolerates_minimap_x_error_at_step_boundary():
    topology = MapTopology.from_dict(TOUR_TOPO_DATA)
    # 小地图黄点 x 偏到台阶右侧（-136），真实脚底高度仍对应左侧 695 段
    node = topology.locate_node(-136.4, 664.0, y_tolerance=60.0)
    assert node is not None
    assert node.node_id == "p1"


def test_tour_portal_edge_task_executes_portal_and_marks_covered():
    skills = _skills()
    portal_topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0.0, "segments": [[0, 0, 100, 0]]},
                {"node_id": "p1", "x_min": 200, "x_max": 300, "y": 0.0, "segments": [[200, 0, 300, 0]]},
            ],
            "edges": [
                {
                    "edge_id": "portal_a_b",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "portal",
                    "edge_type": "portal",
                    "trigger_x_min": 45,
                    "trigger_x_max": 55,
                    "target_x": 50,
                    "takeoff_x": 50,
                    "land_x": 250,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                },
                {
                    "edge_id": "portal_b_a",
                    "from_node": "p1",
                    "to_node": "p0",
                    "action": "portal",
                    "edge_type": "portal",
                    "trigger_x_min": 245,
                    "trigger_x_max": 255,
                    "target_x": 250,
                    "takeoff_x": 250,
                    "land_x": 50,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                },
            ],
        }
    )
    base = BotConfig.standard(MAP_ID, skills)
    config = replace(
        base,
        fatigue=replace(base.fatigue, energy_drain_per_sec=0.0, energy_gain_per_sec=0.0),
    )
    context = ArbiterContext(
        topology=portal_topology, skills=skills, config=config, tour_mode=True
    )
    arbiter = Arbiter()
    arbiter.bind(context)

    waypoints = portal_topology.build_full_map_tour()
    assert any(wp.edge_id == "portal_a_b" for wp in waypoints)

    started = arbiter.decide(_snapshot((52.0, 0.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "portal"
    assert started.target_x == 50.0

    teleported = arbiter.decide(_snapshot((250.0, 0.0)), now=1.1)
    assert teleported.intent_type == "navigate"
    coverage = arbiter.tour_coverage()
    assert "portal_a_b" in coverage["portals_covered"]
    assert "portal_a_b" in coverage["portals_total"]


def test_tour_mode_rests_when_energy_low_and_resumes_same_goal():
    skills = _skills()
    base = BotConfig.standard(MAP_ID, skills)
    config = replace(
        base,
        fatigue=replace(
            base.fatigue,
            min_rest_sec=8.0,
            max_rest_sec=8.0,
            energy_drain_per_sec=1.5,
        ),
    )
    context = ArbiterContext(
        topology=_topology(), skills=skills, config=config, tour_mode=True
    )
    arbiter = Arbiter(initial_energy=0.3)
    arbiter.bind(context)

    moving = arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)
    assert moving.intent_type == "navigate"
    resting = arbiter.decide(_snapshot((-629.0, 665.0)), now=2.0)
    assert resting.intent_type == "rest"

    # 8 秒安全区休息到期后自动结束休息并继续原巡游目标
    # 注意状态机单帧 dt 上限 0.5s，需按真实帧节奏推进
    resumed = None
    for step in range(1, 40):
        now = 2.0 + 0.5 * step
        intent = arbiter.decide(_snapshot((-629.0, 665.0)), now=now)
        if intent.intent_type != "rest":
            resumed = intent
            break
    assert resumed is not None and resumed.intent_type == "navigate"
    assert "全图巡游" in resumed.reason or "p1" in resumed.reason


def test_tour_jump_step_grace_prevents_midair_platform_switch(caplog):
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))

    first = arbiter.decide(_snapshot((-487.0, 647.0)), now=1.0)
    assert "p2 右端" in first.reason
    arbiter.decide(_snapshot((-450.0, 647.0)), now=1.2)
    jumped = arbiter.decide(_snapshot((-450.0, 647.0)), now=2.2)
    assert jumped.debug_meta.get("edge_action") == "jump_step"
    until_before = arbiter._tour_jump_until
    extra = arbiter.decide(_snapshot((-450.0, 647.0)), now=2.25)
    assert extra.debug_meta.get("edge_action") == "jump_step"
    assert arbiter._tour_jump_until == pytest.approx(until_before)

    with caplog.at_level(logging.WARNING, logger="arbiter.arbiter"):
        midair = arbiter.decide(_snapshot((433.0, 350.5)), now=2.4)
    assert "偏离路线" not in caplog.text
    assert midair.intent_type == "navigate"
    assert midair.target_x == 733.0
    assert midair.debug_meta.get("edge_action") == "jump_step"


def test_tour_portal_task_claims_approach_before_trigger_tolerance():
    """传送门提前在接近段接管，避免普通走位直接踩门自动过图导致边任务漏记。"""
    skills = _skills()
    portal_topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 300, "y": 0.0, "segments": [[0, 0, 300, 0]]},
                {"node_id": "p1", "x_min": 400, "x_max": 500, "y": 0.0, "segments": [[400, 0, 500, 0]]},
            ],
            "edges": [
                {
                    "edge_id": "portal_a_b",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "portal",
                    "edge_type": "portal",
                    "trigger_x_min": 145,
                    "trigger_x_max": 155,
                    "target_x": 150,
                    "takeoff_x": 150,
                    "land_x": 450,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                },
                {
                    "edge_id": "portal_b_a",
                    "from_node": "p1",
                    "to_node": "p0",
                    "action": "portal",
                    "edge_type": "portal",
                    "trigger_x_min": 445,
                    "trigger_x_max": 455,
                    "target_x": 450,
                    "takeoff_x": 450,
                    "land_x": 150,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                },
            ],
        }
    )
    base = BotConfig.standard(MAP_ID, skills)
    config = replace(
        base,
        fatigue=replace(base.fatigue, energy_drain_per_sec=0.0, energy_gain_per_sec=0.0),
    )
    context = ArbiterContext(
        topology=portal_topology, skills=skills, config=config, tour_mode=True
    )
    arbiter = Arbiter()
    arbiter.bind(context)
    arbiter._tour_waypoints = portal_topology.build_full_map_tour()
    arbiter._tour_topology_id = id(portal_topology)
    arbiter._tour_index = next(
        i for i, wp in enumerate(arbiter._tour_waypoints) if wp.edge_id == "portal_a_b"
    )
    arbiter._tour_goal = arbiter._tour_waypoints[arbiter._tour_index]

    started = arbiter.decide(_snapshot((190.0, 0.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "portal"
    assert started.target_x == 150.0


def _context_for(topology: MapTopology, skills: JobSkillProfile, energy_drain: float = 0.0):
    base = BotConfig.standard(MAP_ID, skills)
    config = replace(
        base,
        fatigue=replace(
            base.fatigue,
            energy_drain_per_sec=energy_drain,
            energy_gain_per_sec=0.0,
        ),
    )
    return ArbiterContext(topology=topology, skills=skills, config=config, tour_mode=True)


def test_tour_edge_task_keeps_advancing_when_standing_without_platform():
    """边任务途中坐标纵轴被钳制偏高时，站稳后应按目标 x 继续推进，不得反复松绳空转。"""
    skills = _skills()
    topology = _topology()
    arbiter = Arbiter()
    ctx = _context_for(topology, skills)
    arbiter.bind(ctx)
    waypoints = topology.build_full_map_tour()
    edge_index = next(i for i, wp in enumerate(waypoints) if wp.edge_id == "climb_p1_p2_0")
    arbiter._tour_waypoints = waypoints
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = edge_index
    arbiter._tour_goal = waypoints[edge_index]
    edge = topology.edge("climb_p1_p2_0")
    assert edge is not None
    node = topology.node(edge.from_node)
    assert node is not None
    probe_x = (node.x_min + node.x_max) / 2.0
    standing_y = None
    for candidate_y in (node.y - 130.0, node.y + 130.0, node.y - 200.0, node.y + 200.0):
        if arbiter._locate_node(ctx, _snapshot((probe_x, candidate_y))) is None:
            standing_y = candidate_y
            break
    assert standing_y is not None, "需要构造一个无平台记录的站立点"

    arbiter.decide(_snapshot((probe_x, standing_y)), now=1.0)
    decision = arbiter.decide(_snapshot((probe_x, standing_y)), now=1.5)

    expected_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
    assert decision.intent_type == "navigate"
    assert decision.debug_meta.get("edge_action") is None, "站稳时不应下发松绳恢复"
    assert decision.target_x == pytest.approx(expected_x, abs=1.0)


def test_tour_edge_approach_jumps_step_and_abandons_when_no_progress():
    skills = _skills()
    topology = _topology()
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoints = topology.build_full_map_tour()
    edge_index = next(i for i, wp in enumerate(waypoints) if wp.edge_id == "climb_p1_p2_0")
    arbiter._tour_waypoints = waypoints
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = edge_index
    arbiter._tour_goal = waypoints[edge_index]

    first = arbiter.decide(_snapshot((-300.0, 695.0)), now=1.0)
    assert first.intent_type == "navigate"
    assert first.target_x == 752.0
    assert first.debug_meta.get("edge_action") is None

    stalled = arbiter.decide(_snapshot((-300.0, 695.0)), now=1.95)
    assert stalled.debug_meta.get("edge_action") == "jump_step"
    assert stalled.debug_meta.get("jump_dir") == "right"

    abandoned = None
    for step in range(1, 30):
        intent = arbiter.decide(_snapshot((-300.0, 695.0)), now=1.95 + 0.5 * step)
        if "放弃卡住航点" in intent.reason:
            abandoned = intent
            break
    assert abandoned is not None
    assert arbiter._tour_index != edge_index
    assert "climb_p1_p2_0" not in arbiter.tour_coverage()["ropes_covered"]


def test_tour_low_energy_settles_before_rest_when_still_moving():
    skills = _skills()
    topology = _topology()
    base = BotConfig.standard(MAP_ID, skills)
    config = replace(
        base,
        fatigue=replace(
            base.fatigue,
            min_rest_sec=8.0,
            max_rest_sec=8.0,
            energy_drain_per_sec=1.5,
            energy_gain_per_sec=0.0,
        ),
    )
    context = ArbiterContext(
        topology=topology, skills=skills, config=config, tour_mode=True
    )
    arbiter = Arbiter(initial_energy=0.3)
    arbiter.bind(context)

    moving = arbiter.decide(_snapshot((-629.0, 665.0), vx=120.0), now=1.0)
    assert moving.intent_type == "navigate"
    settle = arbiter.decide(_snapshot((-629.0, 665.0), vx=120.0), now=2.0)
    assert settle.intent_type == "hold"
    assert "站稳" in settle.reason
    rest = arbiter.decide(_snapshot((-629.0, 665.0), vx=0.0), now=2.1)
    assert rest.intent_type == "rest"


def test_tour_long_no_movement_triggers_rope_release_recovery():
    skills = _skills()
    topology = MapTopology.from_dict(TOUR_TOPO_DATA)
    arbiter = Arbiter()
    ctx = _context_for(topology, skills)
    arbiter.bind(ctx)
    waypoint = TourWaypoint("p0", -500.0, 587.0, "p0 远端")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint
    node = topology.node("p0")
    snapshot = _snapshot((-650.0, 587.0))

    for now in (1.0, 2.5, 3.5, 4.5, 5.1):
        intent = arbiter._tour_intent(snapshot, ctx, node, now)
    assert intent is not None
    assert intent.target_id == "rope_release"
    assert intent.debug_meta.get("edge_action") == "rope_release"


def test_tour_arrived_tolerates_minimap_quantization_and_residual_velocity():
    arbiter = Arbiter()
    topology = MapTopology.from_dict(TOUR_TOPO_DATA)
    node = topology.node("p0")
    waypoint = TourWaypoint("p0", -640.0, 587.0, "p0 右端")
    assert arbiter._tour_arrived(_snapshot((-671.0, 587.0), vx=40.0), node, waypoint) is True
    assert arbiter._tour_arrived(_snapshot((-676.0, 587.0), vx=0.0), node, waypoint) is False
    assert arbiter._tour_arrived(_snapshot((-650.0, 587.0), vx=120.0), node, waypoint) is False


def test_tour_jump_across_does_not_false_complete_before_takeoff():
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 300, "y": 0.0, "segments": [[0, 0, 300, 0]]},
                {"node_id": "p1", "x_min": 350, "x_max": 700, "y": -10.0, "segments": [[350, -10, 700, -10]]},
            ],
            "edges": [
                {
                    "edge_id": "across_p0_p1_right",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": 196,
                    "trigger_x_max": 204,
                    "target_x": 200,
                    "takeoff_x": 200,
                    "land_x": 250,
                    "exit_y": 0.0,
                    "land_y": -10.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint(
        "p0", 200.0, 0.0, "边 across_p0_p1_right", edge_id="across_p0_p1_right"
    )
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    started = arbiter.decide(_snapshot((200.0, 0.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "jump_across"
    early = arbiter.decide(_snapshot((250.0, -10.0)), now=1.05)
    assert early.debug_meta.get("edge_action") == "jump_across"
    assert "across_p0_p1_right" not in arbiter.tour_coverage()["edges_covered"]
    # 落点必须在目标平台 p1（x≥350）上才算完成：land_x=250 仍在源平台上方，不能误判落地
    landed = arbiter.decide(_snapshot((360.0, -10.0)), now=1.5)
    assert "across_p0_p1_right" in arbiter.tour_coverage()["edges_covered"]
    assert landed.debug_meta.get("edge_action") is None


def test_tour_jump_across_fails_when_landing_back_on_source_platform():
    """跳完仍落在源平台（没跳过去）必须判失败并退避，而不是靠 land_y 容差误判成功。"""
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 300, "y": 0.0, "segments": [[0, 0, 300, 0]]},
                {"node_id": "p1", "x_min": 350, "x_max": 700, "y": -10.0, "segments": [[350, -10, 700, -10]]},
            ],
            "edges": [
                {
                    "edge_id": "across_p0_p1_right",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": 196,
                    "trigger_x_max": 204,
                    "target_x": 200,
                    "takeoff_x": 200,
                    "land_x": 360,
                    "exit_y": 0.0,
                    "land_y": -10.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint(
        "p0", 200.0, 0.0, "边 across_p0_p1_right", edge_id="across_p0_p1_right"
    )
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    arbiter.decide(_snapshot((200.0, 0.0)), now=1.0)
    arbiter.decide(_snapshot((250.0, -10.0)), now=1.5)
    failed = arbiter.decide(_snapshot((250.0, 0.0)), now=2.5)

    events = arbiter.pop_edge_events()
    assert any(
        event["edge_id"] == "across_p0_p1_right" and event["result"] == "fail"
        for event in events
    ), "落回源平台必须上报失败事件"
    assert "across_p0_p1_right" in arbiter.blocked_edges(now=2.5)
    assert "across_p0_p1_right" not in arbiter.tour_coverage()["edges_covered"]
    assert failed is not None


def test_edge_backoff_escalates_and_success_resets():
    arbiter = Arbiter()
    arbiter.bind(_context(_skills()))

    first = arbiter._block_edge_with_backoff("e1", 100.0)
    second = arbiter._block_edge_with_backoff("e1", 200.0)
    third = arbiter._block_edge_with_backoff("e1", 300.0)

    assert (first, second, third) == (15.0, 45.0, 90.0)

    arbiter._record_edge_event("e1", "success")
    assert arbiter._block_edge_with_backoff("e1", 400.0) == 15.0, "成功后退避必须重置"


def test_tour_edge_rope_requires_jump_grab_and_dismount_into_platform():
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 200, "y": 0.0, "segments": [[0, 0, 200, 0]]},
                {"node_id": "p1", "x_min": 0, "x_max": 300, "y": -100.0, "segments": [[0, -100, 300, -100]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_r",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 196,
                    "trigger_x_max": 200,
                    "target_x": 230,
                    "takeoff_x": 196,
                    "land_x": 230,
                    "exit_y": 0.0,
                    "land_y": -100.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoints = topology.build_full_map_tour()
    edge_index = next(i for i, wp in enumerate(waypoints) if wp.edge_id == "climb_r")
    arbiter._tour_waypoints = waypoints
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = edge_index
    arbiter._tour_goal = waypoints[edge_index]

    started = arbiter.decide(_snapshot((198.0, 0.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "climb_up"
    assert started.debug_meta.get("jump_grab_dir") == "right"
    assert started.debug_meta.get("rope_x") == 230.0

    climbing = arbiter.decide(_snapshot((198.0, 0.0)), now=1.05)
    assert climbing.debug_meta.get("edge_action") == "climb_up"
    jumping = arbiter.decide(_snapshot((230.0, -50.0)), now=1.2)
    assert jumping.debug_meta.get("edge_action") == "climb_up"
    assert jumping.debug_meta.get("jump_grab_dir") == "right"

    at_top = arbiter.decide(_snapshot((230.0, -100.0)), now=1.5)
    assert at_top.debug_meta.get("edge_action") == "climb_up"
    assert "climb_r" not in arbiter.tour_coverage()["ropes_covered"]

    done = arbiter.decide(_snapshot((208.0, -100.0)), now=1.6)
    assert "climb_r" in arbiter.tour_coverage()["ropes_covered"]
    assert done.debug_meta.get("edge_action") is None


def test_tour_progress_restore_skips_covered_but_reports_full_totals():
    """恢复历史进度后只走未覆盖航点，报告总数仍是全图平台数而不是本轮剩余数。"""
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))
    arbiter.restore_tour_progress(
        {"covered_nodes": ["p0", "p1"], "covered_edges": ["climb_p1_p2_0"]}
    )

    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)

    remaining = arbiter._tour_waypoints
    assert remaining, "还应剩下未覆盖平台的航点"
    assert all(wp.node_id not in {"p0", "p1"} for wp in remaining)
    assert all(wp.edge_id != "climb_p1_p2_0" for wp in remaining)

    coverage = arbiter.tour_coverage()
    assert set(coverage["nodes_total"]) == {"p0", "p1", "p2", "p3"}
    assert {"p0", "p1"} <= set(coverage["nodes_covered"])
    assert "climb_p1_p2_0" in coverage["ropes_covered"]


def test_tour_progress_roundtrip_accumulates_to_complete():
    """历史已覆盖全部平台与必需边时，恢复后直接判定巡游完成，不再重复跑图。"""
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))
    arbiter.restore_tour_progress(
        {
            "covered_nodes": ["p0", "p1", "p2", "p3"],
            "covered_edges": ["climb_p1_p2_0"],
        }
    )

    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)

    coverage = arbiter.tour_coverage()
    assert coverage["complete"] is True
    assert arbiter._tour_waypoints == ()


def test_tour_abandoned_waypoint_is_requeued_once_after_main_route():
    """卡滞放弃的航点必须在主路线走完后回补一轮，且只回补一轮。"""
    skills = _skills()
    arbiter = Arbiter()
    ctx = _context(skills)
    arbiter.bind(ctx)
    wp_a = TourWaypoint("p0", -598.0, 587.0, "p0 左端")
    wp_b = TourWaypoint("p1", -605.0, 695.0, "p1 左端")
    wp_c = TourWaypoint("p2", -463.0, 677.0, "p2 左端")
    arbiter._tour_waypoints = (wp_a, wp_b)
    arbiter._tour_index = 0
    arbiter._tour_goal = wp_a

    arbiter._tour_abandon_waypoint(ctx, wp_a, 10.0, "横跳无进展")

    assert arbiter._tour_deferred == [wp_a], "放弃的航点必须进入回补队列"
    assert arbiter.tour_coverage()["abandon_reasons"], "放弃原因必须计数"

    arbiter._tour_advance_waypoint()
    assert len(arbiter._tour_waypoints) == 3, "主路线走完后应把放弃航点补回路线"
    assert arbiter._tour_requeue_done is True
    assert arbiter._tour_deferred == []

    arbiter._tour_deferred = [wp_c]
    arbiter._tour_advance_waypoint()
    assert len(arbiter._tour_waypoints) == 3, "只回补一轮，避免无限循环"
    assert arbiter._tour_deferred == [wp_c]


SAME_HEIGHT_GAP_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "gap_a", "x_min": 0.0, "x_max": 200.0, "y": 0.0, "segments": [[0.0, 0.0, 200.0, 0.0]]},
        {"node_id": "gap_b", "x_min": 300.0, "x_max": 500.0, "y": 0.0, "segments": [[300.0, 0.0, 500.0, 0.0]]},
    ],
    "edges": [],
}


def test_locate_node_switches_when_x_leaves_previous_platform():
    """同高度、中间有 100px 空隙的两块平台：横跨到 gap_b 后吸附必须切换。

    迟滞只按 y 判定时，角色沿同高度平台横向走几百像素仍被锁在旧平台，
    于是「目标点」被当成在自己脚下这块平台内，一路径直走进空隙掉到下层。
    """
    skills = _skills()
    topology = MapTopology.from_dict(SAME_HEIGHT_GAP_TOPO)
    ctx = _context_for(topology, skills)
    arbiter = Arbiter()
    arbiter.bind(ctx)

    on_a = arbiter._locate_node(ctx, _snapshot((100.0, 0.0)))
    assert on_a is not None and on_a.node_id == "gap_a"

    on_b = arbiter._locate_node(ctx, _snapshot((400.0, 0.0)))
    assert on_b is not None and on_b.node_id == "gap_b", (
        "横跨空隙后仍吸附在旧平台 gap_a：会把空隙对面的目标当成同平台目标，直接走进空隙"
    )


def test_locate_node_keeps_platform_inside_x_tolerance():
    """仍在旧平台 x 范围内（含边界量化误差）时必须保持平台，避免边界抖动来回跳平台。"""
    skills = _skills()
    topology = MapTopology.from_dict(SAME_HEIGHT_GAP_TOPO)
    ctx = _context_for(topology, skills)
    arbiter = Arbiter()
    arbiter.bind(ctx)

    assert arbiter._locate_node(ctx, _snapshot((100.0, 0.0))).node_id == "gap_a"
    # 小地图横向量化误差：刚越过 x_max 几个像素仍应算在 gap_a 上
    kept = arbiter._locate_node(ctx, _snapshot((204.0, 0.0)))
    assert kept is not None and kept.node_id == "gap_a", "边界量化误差内不应切换平台"


OVERLAP_SHELF_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "top", "x_min": 0.0, "x_max": 1400.0, "y": -1000.0},
        {"node_id": "shelf", "x_min": 1200.0, "x_max": 1400.0, "y": -1100.0},
    ],
    "edges": [],
}


def test_locate_node_ignores_y_quantization_between_overlapping_platforms():
    """小地图纵向量化噪声让上下相邻平台互相吸附时必须保持身份不变。

    实测 p39/p43/p44、p66/p68 这类上下相距 50~100px 的重叠平台，同一次站立的
    纵向读数会来回跳 30~90px，两帧内先吸附上层再吸附下层；每帧都判「偏离路线」
    就会清空进行中的跳跃/爬绳动作，角色于是反复走回边缘掉下去。
    """
    skills = _skills()
    topology = MapTopology.from_dict(OVERLAP_SHELF_TOPO)
    ctx = _context_for(topology, skills)
    arbiter = Arbiter()
    arbiter.bind(ctx)

    first = arbiter._locate_node(ctx, _snapshot((1300.0, -1040.0)), now=1.0)
    assert first is not None and first.node_id == "top"

    seen = set()
    now = 1.0
    for index in range(30):
        now += 0.017
        # 同一次站立的两帧读数：一格=16px 量化 + 配准噪声，先偏上后偏下
        y = -1040.0 if index % 2 == 0 else -1060.0
        located = arbiter._locate_node(ctx, _snapshot((1300.0, y)), now=now)
        assert located is not None
        seen.add(located.node_id)
    assert seen == {"top"}, f"纵向量化抖动导致平台身份反复切换：{seen}"


def test_locate_node_switches_after_candidate_persists():
    """真正站到另一层平台时，候选持续存在必须在确认时限内接管身份。"""
    skills = _skills()
    topology = MapTopology.from_dict(OVERLAP_SHELF_TOPO)
    ctx = _context_for(topology, skills)
    arbiter = Arbiter()
    arbiter.bind(ctx)

    assert arbiter._locate_node(ctx, _snapshot((1300.0, -1040.0)), now=1.0).node_id == "top"

    now = 1.0
    located = None
    for _ in range(30):
        now += 0.017
        located = arbiter._locate_node(ctx, _snapshot((1300.0, -1060.0)), now=now)
    assert located is not None and located.node_id == "shelf", "稳定站在下层却仍锁在上层平台"


def test_locate_node_switches_immediately_while_falling():
    """下落过程中不得沿用旧平台：否则会误以为还站在上层而不做落地判定。"""
    skills = _skills()
    topology = MapTopology.from_dict(OVERLAP_SHELF_TOPO)
    ctx = _context_for(topology, skills)
    arbiter = Arbiter()
    arbiter.bind(ctx)

    assert arbiter._locate_node(ctx, _snapshot((1300.0, -1040.0)), now=1.0).node_id == "top"
    falling = arbiter._locate_node(
        ctx, _snapshot((1300.0, -1060.0), vy=600.0), now=1.017
    )
    assert falling is not None and falling.node_id == "shelf", "下落中必须立刻改判落点平台"


ALIAS_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "hall_a", "x_min": 0.0, "x_max": 1400.0, "y": -1000.0},
        {"node_id": "ledge_b", "x_min": 1200.0, "x_max": 1400.0, "y": -1008.0},
    ],
    "edges": [],
}


def test_tour_arrived_accepts_alias_platform_sharing_same_surface():
    """上下重叠、高度只差几像素的重复平台（p39/p43、p66/p68）必须算作已到达。

    这类平台吸附时不可区分，按 node_id 严格判定会让这些航点永远判不出到达，
    巡游覆盖永远缺这几块平台，同时反复重跳同一条 no-op 跳跃边。
    """
    skills = _skills()
    topology = MapTopology.from_dict(ALIAS_TOPO)
    ctx = _context_for(topology, skills)
    arbiters = Arbiter()
    arbiters.bind(ctx)
    node = topology.node("hall_a")
    waypoint = TourWaypoint("ledge_b", 1300.0, -1008.0, "ledge_b")

    arrived = arbiters._tour_arrived(_snapshot((1300.0, -1000.0)), node, waypoint, topology)
    assert arrived is True, "同一块地面上的别名平台必须算到达"

    far_waypoint = TourWaypoint("ledge_b", 400.0, -1008.0, "ledge_b 远端点")
    assert (
        arbiters._tour_arrived(_snapshot((1300.0, -1000.0)), node, far_waypoint, topology)
        is False
    ), "离开航点容差仍不得判到达"


def test_topology_shares_surface_matches_alias_platforms_only():
    """同一块地面的判据：x 重叠且重叠处高度差在容差内。"""
    alias = MapTopology.from_dict(ALIAS_TOPO)
    assert alias.shares_surface("hall_a", "ledge_b") is True
    assert alias.shares_surface("ledge_b", "hall_a") is True
    assert alias.shares_surface("hall_a", "hall_a") is False

    step = MapTopology.from_dict(OVERLAP_SHELF_TOPO)
    assert step.shares_surface("top", "shelf") is False, "相差 100px 的上下两层不是同一块地面"


PING_PONG_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "start_a", "x_min": 0.0, "x_max": 1400.0, "y": -1000.0},
        {"node_id": "shelf", "x_min": 1200.0, "x_max": 1400.0, "y": -1100.0},
        {"node_id": "far", "x_min": 3000.0, "x_max": 3400.0, "y": -1000.0},
    ],
    "edges": [],
}


def test_tour_waypoint_deadline_breaks_endless_replan_loop():
    """平台身份来回抖动导致每秒「偏离路线」重规划时，单个航点仍必须有时限。

    实测在 p39/p43/p44、p66/p68 这类上下重叠平台处，身份每 1~4s 翻转一次，
    每次偏离都会清零「无进展」计时，于是同一条路线可以无限重规划、永不前进。
    """
    skills = _skills()
    topology = MapTopology.from_dict(PING_PONG_TOPO)
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("far", 3200.0, -1000.0, "far")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    abandoned = False
    for step in range(0, 80):
        # 同一位置读数的纵向量化抖动：每秒在上下两块平台之间翻转一次
        y = -1040.0 if step % 2 == 0 else -1060.0
        arbiter.decide(_snapshot((1300.0, y)), now=1.0 + step)
        # R3 之后寻路无解会先按「连续 6s 无解」放弃，硬时限只兜住还有路但走不动的情况
        if arbiter._tour_abandon_reasons.get("单航点超时") or (
            arbiter._tour_abandon_reasons.get("连续 6s 寻路无解")
        ):
            abandoned = True
            break
    assert abandoned, "单航点必须有时限，否则会在两块平台之间无限来回重规划"


HOLE_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {
            "node_id": "hall",
            "x_min": 0.0,
            "x_max": 1000.0,
            "y": -1000.0,
            "y_min": -1100.0,
            "y_max": -900.0,
            "segments": [[0.0, -1000.0, 300.0, -1000.0], [700.0, -1000.0, 1000.0, -1000.0]],
        }
    ],
    "edges": [],
}


def test_topology_has_floor_rejects_hole_inside_multi_segment_platform():
    """节点 x 区间覆盖的地方不一定有地面：探空必须按原始段几何给结论。"""
    topology = MapTopology.from_dict(HOLE_TOPO)
    assert topology.locate_node(500.0, -1000.0) is not None, "节点区间会误吸附到空隙里"
    assert topology.has_floor(290.0, -1000.0) is True
    assert topology.has_floor(500.0, -1000.0) is False


def test_tour_jumps_over_gap_inside_multi_segment_platform():
    """多段平台内部有空隙：走到边缘必须起跳过去，不能按目标 x 径直走进空隙掉到下层。"""
    skills = _skills()
    topology = MapTopology.from_dict(HOLE_TOPO)
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("hall", 950.0, -1000.0, "hall 右端")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    decision = arbiter.decide(_snapshot((290.0, -1000.0)), now=1.0)

    assert decision.debug_meta.get("edge_action") == "jump_step", (
        "探到空隙必须起跳跨过去（除下跳外任何缝隙都要跳），不得静默继续走"
    )
    assert decision.debug_meta.get("jump_dir") == "right"


JUMPABLE_GAP_TOPO = {
    "map_id": MAP_ID,
    "nodes": [
        {
            "node_id": "ledge",
            "x_min": 0.0,
            "x_max": 1000.0,
            "y": -1000.0,
            "y_min": -1100.0,
            "y_max": -900.0,
            "segments": [[0.0, -1000.0, 300.0, -1000.0], [340.0, -1000.0, 1000.0, -1000.0]],
        }
    ],
    "edges": [],
}


def test_tour_jumps_over_gap_within_jump_reach():
    """空隙在跳跃能力内时必须起跳跨过去（不是停下，也不是直接走进缝里）。"""
    skills = _skills()
    topology = MapTopology.from_dict(JUMPABLE_GAP_TOPO)
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("ledge", 900.0, -1000.0, "ledge 右端")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    decision = arbiter.decide(_snapshot((290.0, -1000.0)), now=1.0)

    assert decision.debug_meta.get("edge_action") == "jump_step", "可跳空隙必须起跳"
    assert decision.debug_meta.get("jump_dir") == "right"


def test_tour_jump_up_landing_uses_relative_rise_not_absolute_land_y():
    """上跳的落地判定必须按「相对起点上升量」，不能拿绝对 land_y 卡 12px。

    小地图黄点纵轴有几十像素系统偏置（点精灵对齐脚底 + 16px 量化 + 滚动配准），
    实测同一块平台上读数可在 -2082~-2146 之间漂：绝对判据要么永远判不到（耗满超时
    反复重跳），要么在起跳前就误判成功（真实跑图里 jump_p59_p60 单边空转 38s）。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p_low", "x_min": 0, "x_max": 300, "y": 0.0, "segments": [[0, 0, 300, 0]]},
                {"node_id": "p_high", "x_min": 200, "x_max": 500, "y": -40.0, "segments": [[200, -40, 500, -40]]},
            ],
            "edges": [
                {
                    "edge_id": "jump_p_low_p_high",
                    "from_node": "p_low",
                    "to_node": "p_high",
                    "action": "jump_up",
                    "edge_type": "jump_up",
                    "trigger_x_min": 196,
                    "trigger_x_max": 204,
                    "target_x": 200,
                    "exit_y": 0.0,
                    "land_y": -40.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("p_low", 200.0, 0.0, "边 jump_p_low_p_high", edge_id="jump_p_low_p_high")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    started = arbiter.decide(_snapshot((200.0, 0.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "jump_up"

    # 只上升 30px（离落点还差 10px）：绝对判据 |y+40|<=12 会误判成已落地，这里必须判否
    assert arbiter._tour_jump_up_landed(_snapshot((200.0, -30.0)), 1.6) is False
    # 上升 55px（已越过目标面）：绝对判据差 15px 会判否，这里必须承认已经上去了
    assert arbiter._tour_jump_up_landed(_snapshot((200.0, -55.0)), 1.6) is True
    # 起跳太早的帧不认：0.45s 之前还在上升段
    assert arbiter._tour_jump_up_landed(_snapshot((200.0, -40.0)), 0.1) is False


def test_tour_jump_up_timeout_reports_failure_and_backs_off():
    """上跳超时必须显式判失败并退避，不能每 5s 清掉重跳（真机实测单边空转 38s）。"""
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "p_low", "x_min": 0, "x_max": 300, "y": 0.0, "segments": [[0, 0, 300, 0]]},
                {"node_id": "p_high", "x_min": 200, "x_max": 500, "y": -40.0, "segments": [[200, -40, 500, -40]]},
            ],
            "edges": [
                {
                    "edge_id": "jump_p_low_p_high",
                    "from_node": "p_low",
                    "to_node": "p_high",
                    "action": "jump_up",
                    "edge_type": "jump_up",
                    "trigger_x_min": 196,
                    "trigger_x_max": 204,
                    "target_x": 200,
                    "exit_y": 0.0,
                    "land_y": -40.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("p_low", 200.0, 0.0, "边 jump_p_low_p_high", edge_id="jump_p_low_p_high")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    arbiter.decide(_snapshot((200.0, 0.0)), now=1.0)
    arbiter.pop_edge_events()
    for step in range(1, 12):
        arbiter.decide(_snapshot((200.0, 0.0)), now=1.0 + 0.2 * step)

    events = arbiter.pop_edge_events()
    assert any(
        event["edge_id"] == "jump_p_low_p_high" and event["result"] == "fail"
        for event in events
    ), "一直站原地没上升，超时必须上报失败事件"
    assert "jump_p_low_p_high" in arbiter.blocked_edges(now=3.5)
    assert "jump_p_low_p_high" not in arbiter.tour_coverage()["edges_covered"]


def test_tour_gap_probe_uses_standing_platform_height_when_observed_y_is_off():
    """黄点纵轴偏低几十像素时 floor_height 会返回 None：探空不能因此整段跳过。

    真机实测 `前方空隙` 整轮 0 次触发，角色一路走进缝隙掉层；根因就是探空基准取不到
    就直接 return None（静默放过）。基准应优先用「脚下平台的真实高度」。
    """
    skills = _skills()
    topology = MapTopology.from_dict(HOLE_TOPO)
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    node = topology.node("hall")
    assert node is not None

    # 观测 y 比平台面低 70px：floor_height 的 60px 容差取不到基准
    assert topology.floor_height(290.0, -930.0) is None
    decision = arbiter._tour_gap_handle(
        topology,
        _snapshot((290.0, -930.0)),
        950.0,
        -1000.0,
        "hall",
        1.0,
        "同平台走位",
        reference_node=node,
    )
    assert decision is not None, "有脚下平台高度可用时不得跳过探空"
    assert decision.debug_meta.get("edge_action") == "jump_step"
    assert decision.debug_meta.get("jump_dir") == "right"


def test_tour_covering_edge_also_marks_both_endpoints():
    """走过一条边等于两端平台都到过：重叠平台吸附会漏记端点（实测 p52 永远差 1 个）。"""
    skills = _skills()
    topology = MapTopology.from_dict(TOUR_TOPO_DATA)
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))

    edge = topology.edge("jump_p2_p3")
    assert edge is not None
    arbiter._tour_cover_edge(edge)

    assert "jump_p2_p3" in arbiter._tour_covered_edges
    assert {"p2", "p3"} <= arbiter._tour_covered_nodes


def test_tour_climb_edge_aligns_under_rope_when_map_trigger_is_off_rope():
    """绳子没在触发点正上方时，必须先走到绳子正下方再起跳。

    真机实测 climb_p83_p88_29：地图触发点 x≈1018、绳在 x=1063（差 45px），
    角色按触发点站定后原地起跳 → 抓不到绳 → 从左边缘掉下去（3 次后该绳被判缺失）。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "base", "x_min": 900, "x_max": 1200, "y": -3116.0, "segments": [[900, -3116, 1200, -3116]]},
                {"node_id": "top", "x_min": 900, "x_max": 1200, "y": -3761.0, "segments": [[900, -3761, 1200, -3761]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 1012,
                    "trigger_x_max": 1024,
                    "target_x": 1018,
                    "land_x": 1063,
                    "exit_y": -3116.0,
                    "land_y": -3761.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("base", 1018.0, -3116.0, "边 climb_base_top", edge_id="climb_base_top")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    # 第一次仍走地图给出的助跑起跳点（不影响已经跑通的绳）
    first = arbiter.decide(_snapshot((1018.0, -3116.0)), now=1.0)
    assert first.debug_meta.get("edge_action") == "climb_up"
    assert first.target_x == 1018.0
    # 第二次起改为走到绳正下方（1063）再起跳
    arbiter._clear_tour_active()
    arbiter._tour_edge_attempts["climb_base_top"] = 1
    intent = arbiter.decide(_snapshot((1018.0, -3116.0)), now=2.0)
    assert intent.debug_meta.get("edge_action") == "climb_up"
    assert intent.debug_meta.get("rope_x") == 1063.0
    assert intent.target_x == 1063.0, "必须走到绳子正下方（1063）再起跳，而不是停在触发点 1018"
    # 已经站在绳正下方时不能再按方向（绳底贴边沿，多按一次就冲出边缘掉层）
    aligned = arbiter.decide(_snapshot((1063.0, -3116.0)), now=3.0)
    assert aligned.debug_meta.get("edge_action") == "climb_up"
    assert "jump_grab_dir" not in aligned.debug_meta
    assert aligned.debug_meta.get("jump_x") == 1063.0


def test_tour_climb_drift_failure_switches_to_short_hop_with_early_release():
    """爬绳助跑冲过绳头掉层后，下一次必须改走「助跑+空中提前收键」的短跳。

    真机 climb_p45_p53_15：绳在 x=722、地图触发点 x≈675，按下发助跑点在 688 起跳、
    到绳前 8px 才松方向，结果惯性冲到 755.7（过冲 33.7px）越过平台边沿掉到下层，
    连续多轮都拿不到这条绳。过冲量必须回灌成「提前收键」的提前量，并且保留助跑
    （不能再去绳正下方原地跳，因为该处实测站不住）。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "base", "x_min": 660, "x_max": 960, "y": -1650.0, "segments": [[660, -1650, 960, -1650]]},
                {"node_id": "top", "x_min": 660, "x_max": 960, "y": -1934.0, "segments": [[660, -1934, 960, -1934]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 669,
                    "trigger_x_max": 681,
                    "target_x": 675,
                    "takeoff_x": 688,
                    "land_x": 722,
                    "exit_y": -1650.0,
                    "land_y": -1934.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("base", 675.0, -1650.0, "边 climb_base_top", edge_id="climb_base_top")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    started = arbiter.decide(_snapshot((675.0, -1650.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "climb_up"
    assert "climb_release_lead" not in started.debug_meta, "首次仍走默认助跑，不提前收键"

    # 冲过绳 33.7px（真机实测 755.7）→ 必须判漂移中断
    arbiter.decide(_snapshot((755.7, -1450.0)), now=1.9)
    arbiter._tour_edge_attempts["climb_base_top"] = 1

    retry = arbiter.decide(_snapshot((675.0, -1650.0)), now=2.5)
    assert retry.debug_meta.get("edge_action") == "climb_up"
    lead = retry.debug_meta.get("climb_release_lead")
    assert isinstance(lead, float) and lead > 0.0, "过冲后必须下发提前收键的提前量"
    assert retry.target_x == 675.0, "短跳仍要按地图触发点助跑，不能改去绳正下方原地跳"
    assert retry.debug_meta.get("jump_grab_dir") == "right"
    assert retry.debug_meta.get("jump_x") == 688.0


def test_tour_climb_step_off_timeout_fires_when_stuck_between_16_and_36px():
    """卡在绳顶下方 16~36px 区间时，绳顶翻越超时必须真正触发。

    旧实现先用 at_rope_top（容差 16）把 _tour_climb_top_since 清零，紧接着又用更宽的
    at_top_for_stepoff（容差 36）重新赋值成 now，于是 16~36px 区间内计时每帧归零，
    TOUR_CLIMB_STEP_OFF_TIMEOUT_SEC 永远到不了，角色会一直挂在绳上耗到整轮超时。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "base", "x_min": 660, "x_max": 960, "y": -1650.0, "segments": [[660, -1650, 960, -1650]]},
                {"node_id": "top", "x_min": 660, "x_max": 960, "y": -1934.0, "segments": [[660, -1934, 960, -1934]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 669,
                    "trigger_x_max": 681,
                    "target_x": 675,
                    "takeoff_x": 688,
                    "land_x": 722,
                    "exit_y": -1650.0,
                    "land_y": -1934.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("base", 675.0, -1650.0, "边 climb_base_top", edge_id="climb_base_top")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    started = arbiter.decide(_snapshot((675.0, -1650.0)), now=1.0)
    assert started.debug_meta.get("edge_action") == "climb_up"
    assert arbiter._tour_active_action == "climb_up"

    # 挂在绳顶下方 30px（16 < 30 < 36）：既不属于已到顶，也没到可以翻越的完成判定
    hanging = arbiter.decide(_snapshot((722.0, -1904.0)), now=1.3)
    assert arbiter._tour_active_action == "climb_up"
    assert hanging.debug_meta.get("edge_action") == "climb_up"

    # 1.3s 之后必须判「绳顶翻越超时」并清掉当前动作，不能每帧把计时重置
    arbiter.decide(_snapshot((722.0, -1904.0)), now=2.6)
    assert arbiter._tour_active_action is None, (
        "卡在 16~36px 区间超过翻越超时时间必须复位重试，不能无限挂着"
    )


def test_tour_approach_edge_trigger_jumps_over_gap_before_walking():
    """走去普通路径边触发点的路上也要探空起跳，不能直接踩空掉层。"""
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {
                    "node_id": "ledge",
                    "x_min": 0.0,
                    "x_max": 1000.0,
                    "y": -1000.0,
                    "segments": [[0.0, -1000.0, 300.0, -1000.0], [340.0, -1000.0, 1000.0, -1000.0]],
                },
                {
                    "node_id": "upper",
                    "x_min": 0.0,
                    "x_max": 1000.0,
                    "y": -1100.0,
                    "segments": [[0.0, -1100.0, 1000.0, -1100.0]],
                },
            ],
            "edges": [
                {
                    "edge_id": "jump_ledge_upper",
                    "from_node": "ledge",
                    "to_node": "upper",
                    "action": "jump_up",
                    "edge_type": "jump_up",
                    "trigger_x_min": 595,
                    "trigger_x_max": 605,
                    "target_x": 600,
                    "exit_y": -1000.0,
                    "land_y": -1100.0,
                }
            ],
        }
    )
    arbiter = Arbiter()
    ctx = _context_for(topology, skills)
    arbiter.bind(ctx)
    waypoint = TourWaypoint(
        "ledge", 600.0, -1000.0, "边 jump_ledge_upper", edge_id="jump_ledge_upper"
    )
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint
    edge = topology.edge("jump_ledge_upper")
    node = topology.node("ledge")
    assert edge is not None and node is not None

    # 站在 290：前方 300~340 是空隙，触发点在 600
    intent = arbiter._tour_start_edge(
        edge, _snapshot((290.0, -1000.0)), node, waypoint, arbiter._latch, 1.0, ctx=ctx
    )
    assert intent.debug_meta.get("edge_action") == "jump_step", (
        "前往边触发点的路上探到空隙必须先起跳，不能继续按住方向走进缝里"
    )
    assert intent.debug_meta.get("jump_dir") == "right"


def test_tour_steady_and_airborne_recovery_logs_are_independent(caplog):
    """「无平台记录但已站稳」与「持续悬空/挂绳」两条告警不能被等待落地日志吞掉。"""
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "solo", "x_min": 0.0, "x_max": 200.0, "y": 0.0, "segments": [[0.0, 0.0, 200.0, 0.0]]}
            ],
            "edges": [],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("solo", 100.0, 0.0, "solo 平台")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    with caplog.at_level(logging.WARNING, logger="arbiter.arbiter"):
        # 远离任何平台：node=None，先触发「等待落地」info，再站稳 → 必须能输出「已站稳」
        arbiter.decide(_snapshot((100.0, -3000.0)), now=10.0)
        arbiter.decide(_snapshot((100.0, -3000.0)), now=10.6)
        assert any("已站稳" in record.message for record in caplog.records), (
            "已站稳告警被等待落地的节流时间戳吞掉了"
        )

        # 换成持续下坠：1.2s 后必须能输出「持续悬空/挂绳」
        arbiter.decide(_snapshot((100.0, -3010.0), vy=-200.0), now=11.0)
        arbiter.decide(_snapshot((100.0, -3040.0), vy=-200.0), now=11.6)
        assert any("持续悬空" in record.message for record in caplog.records), (
            "持续悬空告警被等待落地的节流时间戳吞掉了"
        )


def test_tour_abandons_waypoint_when_path_unresolvable_for_six_seconds():
    """寻路连续无解 6s 必须放弃当前航点，且期间不能被「长时间无位移」抢占成松绳。"""
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "here", "x_min": 0.0, "x_max": 200.0, "y": 0.0, "segments": [[0.0, 0.0, 200.0, 0.0]]},
                {"node_id": "island", "x_min": 600.0, "x_max": 800.0, "y": 0.0, "segments": [[600.0, 0.0, 800.0, 0.0]]},
            ],
            "edges": [],
        }
    )
    arbiter = Arbiter()
    arbiter.bind(_context_for(topology, skills))
    waypoint = TourWaypoint("island", 700.0, 0.0, "island 平台")
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topology)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    intents = [arbiter.decide(_snapshot((100.0, 0.0)), now=1.0)]
    for stamp in (2.0, 3.0, 4.0, 5.0, 6.0, 6.5, 7.2):
        intents.append(arbiter.decide(_snapshot((100.0, 0.0)), now=stamp))

    assert all(
        intent.debug_meta.get("edge_action") != "rope_release" for intent in intents
    ), "寻路无解等待期间不能因为 4s 无位移就被误判成挂绳松绳"
    assert arbiter._tour_abandon_reasons.get("连续 6s 寻路无解") == 1, (
        "连续 6s 寻路无解必须放弃当前航点并进回补队列"
    )
    # 只有一个航点时放弃会立刻回补，因此校验回补队列已触发而不是列表仍有元素
    assert arbiter._tour_requeue_done is True


def test_tour_progress_export_matches_coverage():
    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(_context(skills))
    arbiter.restore_tour_progress({"covered_nodes": ["p2"], "covered_edges": []})
    arbiter.decide(_snapshot((-629.0, 665.0)), now=1.0)

    progress = arbiter.tour_progress()
    assert "p2" in progress["covered_nodes"], "恢复的历史覆盖必须保留在导出进度里"
    assert progress["covered_nodes"] == arbiter.tour_coverage()["nodes_covered"]
    assert progress["covered_edges"] == []


def test_tour_edge_prior_log_is_deduplicated_until_params_change(caplog):
    """同一条边的同一套先验只打一次日志，参数变了才再打。

    真机长跑实测：站在边触发点上时 `_tour_start_edge` 每帧调用一次，5 分钟刷出
    6553 行 / 1.3MB「采用触发点先验」，把真正的失败证据全埋了。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "base", "x_min": 660, "x_max": 960, "y": -1650.0, "segments": [[660, -1650, 960, -1650]]},
                {"node_id": "top", "x_min": 660, "x_max": 960, "y": -1934.0, "segments": [[660, -1934, 960, -1934]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 669,
                    "trigger_x_max": 681,
                    "target_x": 675,
                    "takeoff_x": 688,
                    "land_x": 722,
                    "exit_y": -1650.0,
                    "land_y": -1934.0,
                }
            ],
        }
    )
    memory = MapExperienceMemory(map_id=MAP_ID)
    for _ in range(2):
        memory.record_edge_event(
            {
                "edge_id": "climb_base_top",
                "result": "success",
                "action": "climb_up",
                "trigger_x_offset": 16.0,
                "release_lead": 8.0,
                "land_x": 722.0,
                "land_y": -1934.0,
            }
        )
    ctx = replace(_context_for(topology, skills), memory=memory)
    arbiter = Arbiter()
    arbiter.bind(ctx)
    waypoint = TourWaypoint("base", 675.0, -1650.0, "边 climb_base_top", edge_id="climb_base_top")
    edge = topology.edge("climb_base_top")
    node = topology.node("base")
    assert edge is not None and node is not None
    snapshot = _snapshot((675.0, -1650.0))

    with caplog.at_level(logging.INFO, logger="arbiter.arbiter"):
        for now in (1.0, 1.02, 1.04):
            arbiter._tour_start_edge(
                edge, snapshot, node, waypoint, arbiter._latch, now, ctx=ctx
            )
        trigger_logs = [r for r in caplog.records if "采用触发点先验" in r.message]
        assert len(trigger_logs) == 1, (
            f"同一套先验被每帧重复打印：{len(trigger_logs)} 行"
        )
        assert "map_memory" in trigger_logs[0].message
        assert len([r for r in caplog.records if "爬绳先验" in r.message]) == 1

        # 新样本把偏移推大（16 → 20.8）→ 参数确实变了，允许再打印一次
        memory.record_edge_event(
            {
                "edge_id": "climb_base_top",
                "result": "success",
                "action": "climb_up",
                "trigger_x_offset": 32.0,
                "release_lead": 8.0,
                "land_x": 722.0,
                "land_y": -1934.0,
            }
        )
        arbiter._tour_start_edge(
            edge, snapshot, node, waypoint, arbiter._latch, 1.06, ctx=ctx
        )
        trigger_logs = [r for r in caplog.records if "采用触发点先验" in r.message]
        assert len(trigger_logs) == 2, "先验参数变化后必须重新打印一次，便于事后取证"


def test_tour_arrival_log_distinguishes_first_lap_from_already_covered(caplog):
    """本轮刚覆盖的边打「到达」；上一轮/上次进度就覆盖的残留航点只打「跳过已覆盖」。

    旧实现不区分圈次，新一圈开头的残留边航点会在几十毫秒内连发一串「到达」，
    看起来像瞬间跑完好几条边；但首圈真的完成一条边时也不能被误打成「跳过已覆盖」。
    """
    skills = _skills()
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_ID,
            "nodes": [
                {"node_id": "a", "x_min": 0, "x_max": 200, "y": 0.0, "segments": [[0, 0, 200, 0]]},
                {"node_id": "b", "x_min": 400, "x_max": 600, "y": 0.0, "segments": [[400, 0, 600, 0]]},
            ],
            "edges": [
                {
                    "edge_id": "across_a_b",
                    "from_node": "a",
                    "to_node": "b",
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": 190,
                    "trigger_x_max": 200,
                    "target_x": 195,
                    "takeoff_x": 200,
                    "land_x": 400,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                }
            ],
        }
    )
    edge = topology.edge("across_a_b")
    assert edge is not None

    def _prepare(arbiter: Arbiter) -> None:
        waypoint = TourWaypoint("a", 195.0, 0.0, "边 across_a_b", edge_id="across_a_b")
        arbiter._tour_waypoints = (waypoint, TourWaypoint("b", 500.0, 0.0, "b 平台"))
        arbiter._tour_topology_id = id(topology)
        arbiter._tour_index = 0
        arbiter._tour_goal = waypoint

    # 1) 首圈本轮刚覆盖 → 必须打「到达」
    fresh = Arbiter()
    fresh.bind(_context_for(topology, skills))
    _prepare(fresh)
    fresh._tour_cover_edge(edge)
    with caplog.at_level(logging.INFO, logger="arbiter.arbiter"):
        fresh.decide(_snapshot((100.0, 0.0)), now=1.0)
    assert any("全图巡游到达" in r.message for r in caplog.records), (
        "首圈真正完成一条边时必须打「到达」，不能一律打成「跳过已覆盖」"
    )
    assert not any("跳过已覆盖" in r.message for r in caplog.records)

    caplog.clear()

    # 2) 上一圈已覆盖（新一圈里残留的边航点）→ 只打「跳过已覆盖」
    warm = Arbiter()
    warm.bind(_context_for(topology, skills))
    _prepare(warm)
    warm._tour_covered_edges = {"across_a_b"}
    warm._tour_edge_covered_lap = {"across_a_b": 0}
    warm._tour_lap = 1
    with caplog.at_level(logging.INFO, logger="arbiter.arbiter"):
        warm.decide(_snapshot((100.0, 0.0)), now=1.0)
    assert any("跳过已覆盖" in r.message for r in caplog.records)
    assert not any("全图巡游到达" in r.message for r in caplog.records)

    caplog.clear()

    # 3) 上次进程恢复的覆盖（没有圈次记录）同样按「跳过已覆盖」处理
    restored = Arbiter()
    restored.bind(_context_for(topology, skills))
    _prepare(restored)
    restored._tour_covered_edges = {"across_a_b"}
    with caplog.at_level(logging.INFO, logger="arbiter.arbiter"):
        restored.decide(_snapshot((100.0, 0.0)), now=1.0)
    assert any("跳过已覆盖" in r.message for r in caplog.records)
