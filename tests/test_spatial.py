"""空间层验证：标定拟合与校验、拓扑寻路与绕路、路径锁存、离线寻路沙盒。"""

from __future__ import annotations

import copy
import json

import pytest

from sandbox import run_navigation_sandbox
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.topology import MapTopology, PathLatch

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
