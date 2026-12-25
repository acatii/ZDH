"""跳跃可达图工具测试：可达判定、遮挡与现有边校验。"""

import pytest

from spatial.topology import MapTopology
from tools.build_jump_graph import (
    MAX_RISE,
    build_jump_graph,
    horizontal_reach,
    jump_airtime,
    verify_existing_edges,
)


def _topology(segments_a, segments_b, y_a=0.0, y_b=0.0):
    return MapTopology.from_dict(
        {
            "map_id": "100000900",
            "nodes": [
                {
                    "node_id": "p0",
                    "x_min": min(s[0] for s in segments_a),
                    "x_max": max(s[2] for s in segments_a),
                    "y": y_a,
                    "segments": segments_a,
                },
                {
                    "node_id": "p1",
                    "x_min": min(s[0] for s in segments_b),
                    "x_max": max(s[2] for s in segments_b),
                    "y": y_b,
                    "segments": segments_b,
                },
            ],
            "edges": [],
        }
    )


def test_jump_airtime_and_reach_follow_physics_model():
    assert jump_airtime(0.0) == pytest.approx(0.555, abs=0.01)
    assert jump_airtime(-MAX_RISE + 1.0) < jump_airtime(0.0)
    assert horizontal_reach(0.0) > 0.0
    assert horizontal_reach(-100.0) == pytest.approx(0.0, abs=1e-6)


def test_build_jump_graph_marks_short_gap_reachable_and_wide_gap_unreachable():
    topology = _topology(
        [[0.0, 0.0, 100.0, 0.0]],
        [[130.0, 0.0, 230.0, 0.0], [900.0, 0.0, 1000.0, 0.0]],
    )
    graph = build_jump_graph(topology)
    pairs = {(j["from_node"], j["to_node"], j["to_x"]): j for j in graph["jumps"]}
    near = pairs[("p0", "p1", 130.0)]
    assert near["reachable"] is True
    assert near["dy"] == pytest.approx(0.0)
    assert graph["summary"]["reachable"] >= 1

    far = [j for j in graph["jumps"] if j["to_x"] >= 900.0]
    assert far == []


def test_build_jump_graph_rejects_rise_above_max():
    topology = _topology(
        [[0.0, 0.0, 100.0, 0.0]],
        [[40.0, -MAX_RISE - 30.0, 140.0, -MAX_RISE - 30.0]],
    )
    graph = build_jump_graph(topology)
    upward = [j for j in graph["jumps"] if j["from_node"] == "p0"]
    assert upward == [], "超过最大跳跃高度的上升方向不应产生候选"


def test_build_jump_graph_marks_overhead_blocked_landing():
    topology = MapTopology.from_dict(
        {
            "map_id": "100000901",
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0.0, "segments": [[0, 0, 100, 0]]},
                {"node_id": "p1", "x_min": 140, "x_max": 240, "y": -20.0, "segments": [[140, -20, 240, -20]]},
                {"node_id": "p2", "x_min": 130, "x_max": 250, "y": -60.0, "segments": [[130, -60, 250, -60]]},
            ],
            "edges": [],
        }
    )
    graph = build_jump_graph(topology)
    blocked = [j for j in graph["jumps"] if j["to_node"] == "p1" and j["blocked_by"] == "p2"]
    assert blocked
    assert all(j["reachable"] is False for j in blocked)


def test_verify_existing_edges_reports_unreachable_edge():
    topology = MapTopology.from_dict(
        {
            "map_id": "100000902",
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0.0, "segments": [[0, 0, 100, 0]]},
                {"node_id": "p1", "x_min": 300, "x_max": 400, "y": 0.0, "segments": [[300, 0, 400, 0]]},
            ],
            "edges": [
                {
                    "edge_id": "across_p0_p1_right",
                    "from_node": "p0",
                    "to_node": "p1",
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": 96,
                    "trigger_x_max": 104,
                    "target_x": 100,
                    "takeoff_x": 100,
                    "land_x": 300,
                    "exit_y": 0.0,
                    "land_y": 0.0,
                }
            ],
        }
    )
    graph = build_jump_graph(topology, max_dx=400.0)
    assert graph["summary"]["candidates"] >= 1
    problems = verify_existing_edges(topology)
    assert any(item["edge_id"] == "across_p0_p1_right" for item in problems)
