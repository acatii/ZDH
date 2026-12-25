"""空间层验证：标定拟合与校验、拓扑寻路与绕路、路径锁存、离线寻路沙盒。

另外覆盖地图经验记忆（热度/安全点/刷新就绪度）与职业技能纯几何判定。
"""

from __future__ import annotations

import copy
import json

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
from sandbox import run_memory_navigation_sandbox, run_navigation_sandbox
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.jump_model import jump_airtime_for_rise, physical_jump_metrics
from spatial.memory import SAFE_DECAY_HALF_LIFE
from spatial.memory import MapExperienceMemory, ZoneKey
from spatial.topology import MapTopology, PathLatch, PlatformNode

TOPO_DATA = {
    "map_id": "henesys",
    "nodes": [
        {"node_id": "p_bottom", "x_min": 0, "x_max": 200, "y": 0},
        {"node_id": "p_upper", "x_min": 240, "x_max": 400, "y": -50},
        {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
    ],
    "edges": [
        {
            "edge_id": "e_direct",
            "from_node": "p_bottom",
            "to_node": "p_upper",
            "action": "rope",
            "trigger_x_min": 150,
            "trigger_x_max": 160,
            "target_x": 260,
            "base_cost": 1.0,
        },
        {
            "edge_id": "e_bridge",
            "from_node": "p_bottom",
            "to_node": "p_right",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 190,
            "target_x": 460,
            "base_cost": 1.0,
        },
        {
            "edge_id": "e_up_right",
            "from_node": "p_right",
            "to_node": "p_upper",
            "action": "rope",
            "trigger_x_min": 550,
            "trigger_x_max": 560,
            "target_x": 380,
            "base_cost": 1.0,
        },
        {
            "edge_id": "e_drop",
            "from_node": "p_upper",
            "to_node": "p_bottom",
            "action": "drop",
            "trigger_x_min": 300,
            "trigger_x_max": 310,
            "target_x": 100,
            "base_cost": 1.0,
        },
    ],
}


def _topology() -> MapTopology:
    return MapTopology.from_dict(TOPO_DATA)


def _edge(topo: MapTopology, edge_id: str):
    for edge in topo.edges:
        if edge.edge_id == edge_id:
            return edge
    raise AssertionError(f"缺少边 {edge_id}")


# ---------------- 标定 ----------------

def _profile(flip_y: bool, bounds: tuple[float, float, float, float] | None = None) -> CalibrationProfile:
    return CalibrationProfile(
        map_id="henesys",
        content_width=134,
        content_height=87,
        origin_x=100.0,
        origin_y=300.0,
        scale_x=2.0,
        scale_y=1.5,
        flip_y=flip_y,
        bounds=bounds,
    )


@pytest.mark.parametrize("flip_y", [False, True])
def test_pixel_world_roundtrip(flip_y: bool):
    calibrator = MinimapCalibrator(_profile(flip_y))

    world_x, world_y = calibrator.pixel_to_world(50.0, 30.0, (134, 87))
    back = calibrator.world_to_pixel(world_x, world_y)

    assert (world_x, world_y) == pytest.approx((200.0, 300.0 + (-45.0 if flip_y else 45.0)))
    assert back == pytest.approx((50.0, 30.0))


def test_size_mismatch_raises():
    calibrator = MinimapCalibrator(_profile(False))

    with pytest.raises(ValueError):
        calibrator.pixel_to_world(10.0, 10.0, (135, 87))


def test_out_of_bounds_beyond_tolerance_raises():
    calibrator = MinimapCalibrator(_profile(False, bounds=(100.0, 200.0, 400.0, 400.0)))

    assert calibrator.pixel_to_world(10.0, 10.0, (134, 87)) == pytest.approx((120.0, 315.0))
    with pytest.raises(ValueError):
        calibrator.pixel_to_world(200.0, 10.0, (134, 87))


def test_profile_rejects_non_positive_scale():
    with pytest.raises(ValueError):
        CalibrationProfile(
            map_id="bad",
            content_width=10,
            content_height=10,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=0.0,
            scale_y=1.0,
        )


def test_fit_from_points_recovers_profile():
    truth = _profile(flip_y=True)
    calibrator = MinimapCalibrator(truth)
    points = []
    for px, py in ((10.0, 10.0), (100.0, 20.0), (60.0, 70.0), (20.0, 50.0)):
        world_x, world_y = calibrator.pixel_to_world(px, py, (134, 87))
        points.append((px, py, world_x, world_y))

    fitted = MinimapCalibrator.fit_from_points("henesys", (134, 87), points, flip_y=True)

    assert fitted.map_id == "henesys"
    assert fitted.origin_x == pytest.approx(truth.origin_x)
    assert fitted.origin_y == pytest.approx(truth.origin_y)
    assert fitted.scale_x == pytest.approx(truth.scale_x)
    assert fitted.scale_y == pytest.approx(truth.scale_y)
    assert fitted.flip_y is True
    assert MinimapCalibrator(fitted).pixel_to_world(33.0, 44.0, (134, 87)) == pytest.approx(
        calibrator.pixel_to_world(33.0, 44.0, (134, 87))
    )


def test_fit_from_points_requires_distinct_axes():
    with pytest.raises(ValueError):
        MinimapCalibrator.fit_from_points("m", (10, 10), [(1.0, 1.0, 0.0, 0.0), (1.0, 2.0, 5.0, 5.0)])


# ---------------- 拓扑与寻路 ----------------

def test_from_dict_and_json_file(tmp_path):
    path = tmp_path / "map.json"
    path.write_text(json.dumps(TOPO_DATA, ensure_ascii=False), encoding="utf-8")

    topology = MapTopology.from_json_file(str(path))

    assert topology.map_id == "henesys"
    assert len(topology.nodes) == 3
    assert len(topology.edges) == 4


def test_from_dict_rejects_unknown_node_reference():
    broken = copy.deepcopy(TOPO_DATA)
    broken["edges"][0]["to_node"] = "not_exist"

    with pytest.raises(ValueError):
        MapTopology.from_dict(broken)


def test_locate_node_snaps_and_returns_none():
    topology = _topology()

    assert topology.locate_node(30.0, 3.0).node_id == "p_bottom"
    assert topology.locate_node(205.0, 0.0).node_id == "p_bottom"  # x 容差内
    assert topology.locate_node(1000.0, 1000.0) is None
    assert topology.locate_node(30.0, 200.0) is None  # y 超容差


def test_locate_node_prefers_closest_platform_height_when_slope_ranges_overlap():
    data = {
        "map_id": "overlap",
        "nodes": [
            {
                "node_id": "p_big",
                "x_min": 0,
                "x_max": 2000,
                "y": 579.0,
                "y_min": 395.0,
                "y_max": 755.0,
            },
            {
                "node_id": "p_slope",
                "x_min": 0,
                "x_max": 800,
                "y": 532.5,
                "y_min": 437.0,
                "y_max": 677.0,
            },
        ],
        "edges": [],
    }
    topology = MapTopology.from_dict(data)

    assert topology.locate_node(300.0, 536.0).node_id == "p_slope"
    assert topology.locate_node(1500.0, 536.0).node_id == "p_big"


def test_plan_path_chooses_cheapest_route():
    topology = _topology()

    path = topology.plan_path(20.0, 0.0, 300.0, -50.0)

    assert path is not None
    assert [edge.edge_id for edge in path] == ["e_direct"]


def test_plan_path_detours_when_edge_blocked():
    topology = _topology()

    path = topology.plan_path(20.0, 0.0, 300.0, -50.0, blocked_edges=frozenset({"e_direct"}))

    assert path is not None
    assert [edge.edge_id for edge in path] == ["e_bridge", "e_up_right"]


def test_plan_path_returns_none_when_unreachable():
    topology = _topology()

    blocked = frozenset({"e_direct", "e_bridge", "e_up_right"})

    assert topology.plan_path(20.0, 0.0, 300.0, -50.0, blocked_edges=blocked) is None


def test_plan_path_empty_when_already_on_goal_platform():
    topology = _topology()

    assert topology.plan_path(30.0, 0.0, 150.0, 0.0) == []


# ---------------- 路径锁存 ----------------

def test_path_latch_holds_during_lock_window():
    topology = _topology()
    latch = PathLatch(lock_duration_sec=0.6)
    long_path = [_edge(topology, "e_bridge"), _edge(topology, "e_up_right")]
    short_path = [_edge(topology, "e_direct")]

    first = latch.update("p_upper", long_path, frozenset(), now=0.0)
    assert [edge.edge_id for edge in first] == ["e_bridge", "e_up_right"]

    held = latch.update("p_upper", short_path, frozenset(), now=0.3)
    assert [edge.edge_id for edge in held] == ["e_bridge", "e_up_right"]

    switched = latch.update("p_upper", short_path, frozenset(), now=0.7)
    assert [edge.edge_id for edge in switched] == ["e_direct"]


def test_path_latch_unlocks_immediately_when_locked_edge_blocked():
    topology = _topology()
    latch = PathLatch(lock_duration_sec=0.6)
    long_path = [_edge(topology, "e_bridge"), _edge(topology, "e_up_right")]
    short_path = [_edge(topology, "e_direct")]
    latch.update("p_upper", long_path, frozenset(), now=0.0)

    unlocked = latch.update("p_upper", short_path, frozenset({"e_bridge"}), now=0.1)

    assert [edge.edge_id for edge in unlocked] == ["e_direct"]


def test_path_latch_replans_on_goal_change_and_invalidate():
    topology = _topology()
    latch = PathLatch(lock_duration_sec=0.6)
    long_path = [_edge(topology, "e_bridge"), _edge(topology, "e_up_right")]
    drop_path = [_edge(topology, "e_drop")]
    latch.update("p_upper", long_path, frozenset(), now=0.0)

    changed = latch.update("p_bottom", drop_path, frozenset(), now=0.1)
    assert [edge.edge_id for edge in changed] == ["e_drop"]

    latch.invalidate()
    assert latch.locked_path is None
    assert latch.update("p_bottom", drop_path, frozenset(), now=0.2) is not None


def test_path_latch_keeps_path_when_candidate_missing():
    topology = _topology()
    latch = PathLatch(lock_duration_sec=0.6)
    path = [_edge(topology, "e_direct")]
    latch.update("p_upper", path, frozenset(), now=0.0)

    kept = latch.update("p_upper", None, frozenset(), now=0.1)

    assert kept is not None
    assert [edge.edge_id for edge in kept] == ["e_direct"]


# ---------------- 离线寻路沙盒 ----------------

def test_sandbox_reaches_goal_without_blocking():
    result = run_navigation_sandbox(_topology(), start=(20.0, 0.0), goal=(300.0, -50.0))

    assert result.success is True, result.reason
    assert result.used_edges == ["e_direct"]
    world_x, world_y = result.position
    assert 240.0 <= world_x <= 400.0
    assert abs(world_y + 50.0) <= 12.0


def test_sandbox_reroutes_when_midway_edge_blocked():
    result = run_navigation_sandbox(
        _topology(),
        start=(20.0, 0.0),
        goal=(300.0, -50.0),
        block_edge_at_step=5,
        edge_to_block="e_direct",
    )

    assert result.success is True, result.reason
    assert result.used_edges == ["e_bridge", "e_up_right"]
    assert "e_direct" not in result.used_edges
    assert result.replans >= 2
    world_x, world_y = result.position
    assert 240.0 <= world_x <= 400.0
    assert abs(world_y + 50.0) <= 12.0


# ---------------- 跳跃动作离线模拟 ----------------

def _jump_topology(nodes: list[dict], edges: list[dict]) -> MapTopology:
    return MapTopology.from_dict({"map_id": "jump_test", "nodes": nodes, "edges": edges})


def _jump_edge(
    edge_id: str,
    from_node: str,
    to_node: str,
    action: str,
    trigger: tuple[float, float],
    target_x: float,
    **extra,
) -> dict:
    data = {
        "edge_id": edge_id,
        "from_node": from_node,
        "to_node": to_node,
        "action": action,
        "edge_type": action,
        "trigger_x_min": trigger[0],
        "trigger_x_max": trigger[1],
        "target_x": target_x,
    }
    data.update(extra)
    return data


def test_sandbox_jump_up_simulates_ballistic_landing():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_ground", "x_min": 0, "x_max": 200, "y": 0, "spawn": True},
            {"node_id": "p_upper", "x_min": 0, "x_max": 200, "y": -60},
        ],
        edges=[
            _jump_edge(
                "e_jump_up",
                "p_ground",
                "p_upper",
                "jump_up",
                (90, 110),
                100,
                takeoff_x=100.0,
                exit_y=0.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(50.0, 0.0),
        goal=(100.0, -60.0),
    )
    assert result.success is True, result.reason
    assert result.used_edges == ["e_jump_up"]
    world_x, world_y = result.position
    assert world_x == pytest.approx(100.0, abs=8.0)
    assert world_y == pytest.approx(-60.0, abs=12.0)


def test_sandbox_jump_across_crosses_gap():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_left", "x_min": 0, "x_max": 150, "y": 0, "spawn": True},
            {"node_id": "p_right", "x_min": 180, "x_max": 300, "y": 0},
        ],
        edges=[
            _jump_edge(
                "e_jump_across",
                "p_left",
                "p_right",
                "jump_across",
                (130, 150),
                190,
                takeoff_x=140.0,
                land_x=190.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(50.0, 0.0),
        goal=(220.0, 0.0),
    )
    assert result.success is True, result.reason
    assert result.used_edges == ["e_jump_across"]
    assert result.position[0] == pytest.approx(190.0, abs=8.0)


def test_sandbox_jump_across_rejects_gap_beyond_air_distance():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_left", "x_min": 0, "x_max": 100, "y": 0, "spawn": True},
            {"node_id": "p_right", "x_min": 500, "x_max": 600, "y": 0},
        ],
        edges=[
            _jump_edge(
                "e_jump_across",
                "p_left",
                "p_right",
                "jump_across",
                (40, 60),
                520,
                takeoff_x=50.0,
                land_x=520.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(20.0, 0.0),
        goal=(550.0, 0.0),
    )
    assert result.success is False
    assert "跳跃水平距离不足" in result.reason
    assert result.used_edges == []


def test_sandbox_jump_up_rejects_height_beyond_apex():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_ground", "x_min": 0, "x_max": 200, "y": 0, "spawn": True},
            {"node_id": "p_upper", "x_min": 0, "x_max": 200, "y": -80},
        ],
        edges=[
            _jump_edge(
                "e_jump_up",
                "p_ground",
                "p_upper",
                "jump_up",
                (90, 110),
                100,
                takeoff_x=100.0,
                exit_y=0.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(50.0, 0.0),
        goal=(100.0, -80.0),
    )
    assert result.success is False
    assert "跳跃高度不足" in result.reason
    assert "最大 77.0" in result.reason


def test_sandbox_walk_off_falls_to_lower_platform():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_upper", "x_min": 0, "x_max": 200, "y": -200, "spawn": True},
            {"node_id": "p_lower", "x_min": 215, "x_max": 350, "y": 0},
        ],
        edges=[
            _jump_edge(
                "e_walk_off",
                "p_upper",
                "p_lower",
                "walk_off",
                (170, 190),
                220,
                takeoff_x=180.0,
                land_x=220.0,
                exit_y=-200.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(100.0, -200.0),
        goal=(280.0, 0.0),
    )
    assert result.success is True, result.reason
    assert result.used_edges == ["e_walk_off"]
    assert result.position[0] == pytest.approx(220.0, abs=8.0)
    assert result.position[1] == pytest.approx(0.0, abs=12.0)


def test_sandbox_jump_speed_parameter_affects_reachability():
    topology = _jump_topology(
        nodes=[
            {"node_id": "p_ground", "x_min": 0, "x_max": 200, "y": 0, "spawn": True},
            {"node_id": "p_upper", "x_min": 0, "x_max": 200, "y": -60},
        ],
        edges=[
            _jump_edge(
                "e_jump_up",
                "p_ground",
                "p_upper",
                "jump_up",
                (90, 110),
                100,
                takeoff_x=100.0,
                exit_y=0.0,
            )
        ],
    )
    result = run_navigation_sandbox(
        topology,
        start=(50.0, 0.0),
        goal=(100.0, -60.0),
        jump_speed=300.0,
        gravity=2000.0,
    )
    assert result.success is False
    assert "跳跃高度不足" in result.reason


# ---------------- 地图经验记忆 ----------------

def test_memory_separates_hotspot_and_safe_rest():
    memory = MapExperienceMemory(bin_width=100.0)
    topology = _topology()

    # 热点格子：连续 4 轮看到怪（角色站在有怪格子里 → 不加安全分）
    for cycle in range(4):
        memory.observe("p_bottom", 50.0, [55.0, 65.0], now=cycle * 10.0)
    # 安全格子：路过 6 次都不见怪
    for visit in range(6):
        memory.observe("p_right", 520.0, [], now=100.0 + visit)

    hotspots = memory.score_hotspots(140.0)

    assert hotspots, "应记录到刷怪热点"
    assert hotspots[0][0] == ZoneKey("p_bottom", 0)
    assert hotspots[0][1] > 0
    assert all(zone.node_id != "p_right" for zone, _score in hotspots)

    spot = memory.pick_safe_rest_spot(380.0, -50.0, topology, min_safe_score=3.0)

    assert spot is not None
    assert spot[0] == "p_right"
    assert 440.0 <= spot[1] <= 600.0
    assert spot[2] == pytest.approx(0.0)


def test_memory_estimates_respawn_readiness_and_score_grows():
    memory = MapExperienceMemory()
    zone = ZoneKey("p_bottom", 0)

    memory.observe("p_bottom", 50.0, [55.0], now=0.0)
    memory.observe("p_bottom", 50.0, [], now=5.0)  # 清光，开始计时
    memory.observe("p_bottom", 50.0, [55.0], now=15.0)  # 再刷 → 周期 10s

    assert memory.respawn_readiness(zone, 15.0) == pytest.approx(0.0)
    assert memory.respawn_readiness(zone, 20.0) == pytest.approx(0.5)
    assert memory.respawn_readiness(zone, 40.0) == pytest.approx(1.0)

    assert memory.score_hotspots(15.0) == []  # 刚刷完，就绪度为 0
    later = memory.score_hotspots(25.0)
    assert later[0][0] == zone
    assert later[0][1] > 0


def test_memory_penalize_rejects_unsafe_rest_spot():
    memory = MapExperienceMemory()
    topology = _topology()
    for visit in range(4):
        memory.observe("p_bottom", 50.0, [], now=float(visit))

    spot = memory.pick_safe_rest_spot(50.0, 0.0, topology, min_safe_score=3.0)
    assert spot is not None
    assert spot[0] == "p_bottom"

    memory.penalize_safe_spot("p_bottom", 50.0)  # 4 - 2 = 2 < 3

    assert memory.pick_safe_rest_spot(50.0, 0.0, topology, min_safe_score=3.0) is None


def test_memory_rejects_unknown_node_in_rest_spot():
    memory = MapExperienceMemory()
    for visit in range(4):
        memory.observe("ghost_platform", 50.0, [], now=float(visit))

    assert memory.pick_safe_rest_spot(50.0, 0.0, _topology(), min_safe_score=3.0) is None


def test_memory_visible_window_remembers_platform_spawn_count_and_interval():
    memory = MapExperienceMemory()
    topology = _topology()
    # 可见窗口覆盖 p_bottom 与 p_upper，不覆盖 p_right
    rect = (0.0, -80.0, 420.0, 20.0)

    observed = memory.observe_visible(
        topology,
        50.0,
        "p_bottom",
        rect,
        [(50.0, 0.0), (80.0, 0.0), (300.0, -50.0), (520.0, 0.0)],
        now=0.0,
    )

    assert set(observed) == {"p_bottom", "p_upper"}
    bottom = memory.platform_spawn("p_bottom")
    upper = memory.platform_spawn("p_upper")
    assert bottom is not None and bottom.last_count == 2 and bottom.max_count == 2
    assert upper is not None and upper.last_count == 1
    # VR 窗口外平台与窗口外的怪都不得写入记忆
    assert memory.platform_spawn("p_right") is None

    # 可见窗口内清光：记录清光时间
    memory.observe_visible(topology, 50.0, "p_bottom", rect, [], now=10.0)
    assert memory.platform_spawn("p_bottom").last_count == 0
    assert memory.platform_spawn("p_bottom").last_cleared_at == pytest.approx(10.0)
    assert memory.platform_spawn("p_right") is None

    # 再次可见刷怪：按清光→再刷间隔更新周期与数量
    memory.observe_visible(
        topology,
        50.0,
        "p_bottom",
        rect,
        [(50.0, 0.0), (80.0, 0.0), (300.0, -50.0)],
        now=30.0,
    )
    bottom = memory.platform_spawn("p_bottom")
    assert bottom is not None
    assert bottom.last_count == 2
    assert bottom.respawn_interval_sec == pytest.approx(20.0)
    assert bottom.spawn_events == 1
    assert bottom.avg_count == pytest.approx(2.0)
    upper = memory.platform_spawn("p_upper")
    assert upper is not None and upper.respawn_interval_sec == pytest.approx(20.0)


def test_memory_map_overview_keeps_offscreen_history_and_shared_respawn():
    memory = MapExperienceMemory()
    topology = _topology()
    both = (0.0, -80.0, 420.0, 20.0)
    right_only = (440.0, -40.0, 620.0, 40.0)

    # 可见 p_bottom(2只) + p_upper(1只)
    memory.observe_visible(
        topology,
        50.0,
        "p_bottom",
        both,
        [(50.0, 0.0), (80.0, 0.0), (300.0, -50.0)],
        now=0.0,
    )
    memory.observe_visible(topology, 50.0, "p_bottom", both, [], now=10.0)
    # 再次刷怪：两个平台都得到 20s 周期
    memory.observe_visible(
        topology,
        50.0,
        "p_bottom",
        both,
        [(50.0, 0.0), (80.0, 0.0), (300.0, -50.0)],
        now=30.0,
    )
    memory.observe_visible(topology, 50.0, "p_bottom", both, [], now=40.0)

    # 视口移动到 p_right：p_bottom / p_upper 进入窗口外
    memory.observe_visible(topology, 520.0, "p_right", right_only, [], now=42.0)
    overview = memory.map_monster_overview(topology, 50.0)
    by_id = {item.node_id: item for item in overview.platforms}

    assert overview.visible_node_ids == ("p_right",)
    assert overview.map_avg_count == pytest.approx(1.5)
    assert overview.map_respawn_interval_sec == pytest.approx(20.0)
    assert by_id["p_right"].visible is True
    assert by_id["p_right"].estimated_alive_count == 0.0

    bottom = by_id["p_bottom"]
    assert bottom.visible is False and bottom.observed is True
    assert bottom.last_count == 0
    # 清光后 10s / 20s 周期 = 0.5；预计 2 只 → 1.0 只
    assert bottom.respawn_readiness == pytest.approx(0.5)
    assert bottom.estimated_alive_count == pytest.approx(1.0)
    assert bottom.alive_source == "respawn_projection"
    assert bottom.interval_from_map is False

    upper = by_id["p_upper"]
    assert upper.visible is False and upper.observed is True
    assert upper.estimated_alive_count == pytest.approx(0.5)
    assert overview.offscreen_estimated_count == pytest.approx(1.5)


def test_memory_map_overview_uses_map_prior_for_unseen_platforms():
    memory = MapExperienceMemory()
    topology = _topology()
    memory.observe_visible(
        topology,
        50.0,
        "p_bottom",
        (0.0, -40.0, 220.0, 40.0),
        [(50.0, 0.0), (80.0, 0.0)],
        now=0.0,
    )
    overview = memory.map_monster_overview(topology, 1.0)
    by_id = {item.node_id: item for item in overview.platforms}
    unseen = by_id["p_right"]
    assert unseen.observed is False
    assert unseen.visible is False
    assert unseen.count_source == "map_prior"
    assert unseen.alive_source == "map_prior"
    assert unseen.expected_count == pytest.approx(2.0)
    assert unseen.estimated_alive_count == pytest.approx(1.0)
    assert overview.visible_monster_count == 2


def test_physics_jump_model_matches_unpacked_physics_constants():
    metrics = physical_jump_metrics()
    assert metrics.apex_height == pytest.approx(555.0 * 555.0 / 4000.0)
    assert metrics.flat_airtime == pytest.approx(2 * 555.0 / 2000.0)
    assert metrics.flat_range == pytest.approx(125.0 * 2 * 555.0 / 2000.0)
    assert metrics.safe_rise == pytest.approx(metrics.apex_height * 0.90)
    assert metrics.safe_range == pytest.approx(metrics.flat_range * 0.90)
    assert jump_airtime_for_rise(0.0) == pytest.approx(0.0)
    assert jump_airtime_for_rise(metrics.apex_height) == pytest.approx(
        metrics.flat_airtime / 2.0
    )
    with pytest.raises(ValueError):
        jump_airtime_for_rise(metrics.apex_height + 1.0)


def test_memory_persists_and_penalizes_or_decays_safe_spots(tmp_path):
    topology = _topology()
    memory = MapExperienceMemory(map_id="101000000")
    for index in range(4):
        memory.observe("p_bottom", 50.0, [], now=float(index))
    assert memory.pick_safe_rest_spot(50.0, 0.0, topology, now=3.0) is not None

    # 长时间未再确认：安全分按半衰期衰减后不再达标
    far_future = 3.0 + 2 * SAFE_DECAY_HALF_LIFE
    assert memory.pick_safe_rest_spot(50.0, 0.0, topology, now=far_future) is None

    # 受击/休息被打断惩罚：安全分清零
    memory.penalize_safe_spot("p_bottom", 50.0, now=4.0)
    assert memory.pick_safe_rest_spot(50.0, 0.0, topology, now=4.0) is None

    path = tmp_path / "101000000.json"
    memory.save(path)
    loaded = MapExperienceMemory.load(path, expected_map_id="101000000")
    assert loaded.map_id == "101000000"
    assert loaded.zone_count == memory.zone_count
    assert loaded.platform_spawn("p_bottom") is not None

    try:
        MapExperienceMemory.load(path, expected_map_id="999999999")
    except ValueError as exc:
        assert "地图不匹配" in str(exc)
    else:
        raise AssertionError("地图不匹配的经验记忆必须拒绝加载")


def test_memory_visible_empty_platform_does_not_get_safe_score_without_player():
    memory = MapExperienceMemory()
    topology = _topology()
    rect = (0.0, -80.0, 420.0, 20.0)
    for visit in range(4):
        memory.observe_visible(
            topology, 50.0, "p_bottom", rect, [], now=float(visit)
        )

    topo = _topology()
    spot = memory.pick_safe_rest_spot(50.0, 0.0, topo, min_safe_score=1.0)
    assert spot is not None
    assert spot[0] == "p_bottom", "只有玩家实际站立的平台才累积安全分"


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
                cast_lock_sec=0.0,
                can_cast_moving=True,
            ),
            BuffSkillSpec(
                skill_id="b_burst",
                key="2",
                kind=BuffKind.BURST,
                duration_sec=15.0,
                cooldown_sec=30.0,
                renew_before_sec=5.0,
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
    return PlatformNode(node_id="p_bottom", x_min=0.0, x_max=200.0, y=0.0)


def test_centered_aoe_hits_both_sides_front_aoe_only_front():
    profile = _job_profile()
    centered = profile.attack("a_centered")
    front = profile.attack("a_front_aoe")
    assert centered is not None and front is not None

    # 前 50、后 50 各一只；第三只纵向超出射程
    monsters = [(150.0, 0.0), (50.0, 0.0), (150.0, 300.0)]

    assert profile.count_hits(centered, 100.0, 0.0, 1, monsters) == 2
    assert profile.count_hits(front, 100.0, 0.0, 1, monsters) == 1
    assert profile.count_hits(centered, 100.0, 0.0, -1, monsters) == 2
    assert profile.count_hits(front, 100.0, 0.0, -1, monsters) == 1
    assert profile.count_hits(front, 100.0, 0.0, 1, []) == 0


def test_front_skill_rejects_back_range():
    with pytest.raises(ValueError):
        AttackSkillSpec(
            skill_id="bad",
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
    free = profile.dash("d_free")
    assert free is not None

    assert profile.is_dash_safe(free, 80.0, 1, platform) is True
    assert profile.is_dash_safe(free, 150.0, 1, platform) is False  # 150 + 90 越界
    assert profile.is_dash_safe(free, 50.0, -1, platform) is False  # 50 - 90 越界
    assert profile.can_trigger_dash(free, 150.0, 0.0, 1, platform, ()) is False


def test_target_and_push_dash_require_monster():
    profile = _job_profile()
    platform = _platform()
    target = profile.dash("d_target")
    push = profile.dash("d_push")
    assert target is not None and push is not None

    assert profile.can_trigger_dash(target, 80.0, 0.0, 1, platform, []) is False
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, []) is False

    assert profile.can_trigger_dash(target, 80.0, 0.0, 1, platform, [(140.0, 0.0)]) is True
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, [(40.0, 0.0)]) is False
    assert profile.can_trigger_dash(push, 80.0, 0.0, 1, platform, [(120.0, 0.0)]) is True


def test_free_blink_rejects_damage_weight():
    with pytest.raises(ValueError):
        DashSkillSpec(
            skill_id="bad",
            key="x",
            kind=DashKind.FREE_BLINK,
            dash_distance=50.0,
            min_trigger_dist=0.0,
            max_trigger_dist=0.0,
            damage_weight=1.0,
            cooldown_sec=1.0,
        )


def test_sustain_buff_requires_short_cooldown():
    sustain = BuffSkillSpec(
        skill_id="b_ok",
        key="1",
        kind=BuffKind.SUSTAIN,
        duration_sec=60.0,
        cooldown_sec=1.0,
    )
    assert sustain.duration_sec == 60.0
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


def test_burst_buff_requires_cooldown_not_shorter_than_duration():
    burst = BuffSkillSpec(
        skill_id="b_burst",
        key="2",
        kind=BuffKind.BURST,
        duration_sec=15.0,
        cooldown_sec=15.0,
    )
    assert burst.cooldown_sec >= burst.duration_sec

    with pytest.raises(ValueError):
        BuffSkillSpec(
            skill_id="b_bad",
            key="2",
            kind=BuffKind.BURST,
            duration_sec=15.0,
            cooldown_sec=14.9,
        )


def test_buff_spec_rejects_non_positive_duration():
    with pytest.raises(ValueError):
        BuffSkillSpec(
            skill_id="b_bad",
            key="1",
            kind=BuffKind.SUSTAIN,
            duration_sec=0.0,
            cooldown_sec=0.0,
        )


def test_pet_feed_spec_validates_interval_and_jitter():
    feed = PetFeedSpec(key="f1", interval_sec=600.0)
    assert feed.jitter_sec == 30.0
    assert feed.enabled is True

    with pytest.raises(ValueError):
        PetFeedSpec(key="f1", interval_sec=0.0)
    with pytest.raises(ValueError):
        PetFeedSpec(key="f1", interval_sec=600.0, jitter_sec=-1.0)


def test_sequence_combo_requires_single_stack():
    with pytest.raises(ValueError):
        ComboRuleSpec(
            rule_id="c_bad",
            kind=ComboKind.SEQUENCE,
            trigger_skill_id="a_front_aoe",
            followup_skill_id="a_front_single",
            required_stacks=2,
            window_sec=1.0,
        )


def test_job_profile_rejects_combo_with_unknown_skill():
    attack = AttackSkillSpec(
        skill_id="a_only",
        key="a",
        kind=AttackKind.FRONT_SINGLE,
        range_front=100.0,
        range_back=0.0,
        range_up=50.0,
        range_down=50.0,
        damage_weight=2.0,
        cooldown_sec=1.0,
        cast_lock_sec=0.1,
    )
    broken = ComboRuleSpec(
        rule_id="c_bad",
        kind=ComboKind.SEQUENCE,
        trigger_skill_id="a_only",
        followup_skill_id="ghost_skill",
    )

    with pytest.raises(ValueError):
        JobSkillProfile(attacks=(attack,), combos=(broken,))


def test_job_profile_rejects_duplicate_rule_id():
    profile_attacks = _job_profile().attacks
    rule = ComboRuleSpec(
        rule_id="c_dup",
        kind=ComboKind.SEQUENCE,
        trigger_skill_id="a_front_aoe",
        followup_skill_id="a_front_single",
    )

    with pytest.raises(ValueError):
        JobSkillProfile(
            attacks=profile_attacks,
            combos=(rule, rule),
            pet_feed=PetFeedSpec(key="f1", interval_sec=600.0),
        )


def test_get_skill_by_id_covers_attacks_dashes_and_buffs():
    profile = _job_profile()

    assert isinstance(profile.get_skill_by_id("a_centered"), AttackSkillSpec)
    assert isinstance(profile.get_skill_by_id("d_free"), DashSkillSpec)
    assert isinstance(profile.get_skill_by_id("b_sustain"), BuffSkillSpec)
    assert profile.get_skill_by_id("not_exist") is None

    assert profile.combo("c_stack").required_stacks == 3
    assert profile.combo("c_stack").window_sec == 8.0
    assert profile.pet_feed is not None
    assert profile.pet_feed.interval_sec == 600.0


def test_job_profile_rejects_duplicate_skill_id():
    attack = AttackSkillSpec(
        skill_id="dup",
        key="a",
        kind=AttackKind.FRONT_SINGLE,
        range_front=100.0,
        range_back=0.0,
        range_up=50.0,
        range_down=50.0,
        damage_weight=2.0,
        cooldown_sec=1.0,
        cast_lock_sec=0.1,
    )
    with pytest.raises(ValueError):
        JobSkillProfile(attacks=(attack, attack))


# ---------------- 经验记忆 + 寻路沙盒 ----------------

def test_sandbox_memory_picks_rest_spot_and_reroutes():
    result = run_memory_navigation_sandbox(
        _topology(),
        start=(20.0, 0.0),
        goal=(300.0, -50.0),
        block_edge_at_step=5,
        edge_to_block="e_direct",
    )

    assert result.success is True, result.reason
    assert result.used_edges == ["e_bridge", "e_up_right"]
    assert result.rest_spot is not None
    assert result.rest_spot[0] == "p_right"
    assert 440.0 <= result.rest_spot[1] <= 600.0

    assert result.hotspots, "应至少记录一个刷怪热点"
    assert result.hotspots[0][0] == "p_bottom"
    assert result.hotspots[0][1] == 0
    assert result.hotspots[0][2] > 0

    world_x, world_y = result.position
    assert 240.0 <= world_x <= 400.0
    assert abs(world_y + 50.0) <= 12.0
