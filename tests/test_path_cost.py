"""寻路代价：A* 按估计耗时（秒）选路，而不是写死的 base_cost 常数。

覆盖：爬绳耗时随绳长增长、走位随距离增长、下跳随落差增长、
跳台比长绳更快时优先跳台、不可达仍显式返回 None。
"""

from __future__ import annotations

import pytest

from spatial.topology import MapTopology


def _rope_map(rise: float) -> MapTopology:
    return MapTopology.from_dict(
        {
            "map_id": "cost",
            "nodes": [
                {"node_id": "low", "x_min": 0, "x_max": 100, "y": 0},
                {"node_id": "high", "x_min": 0, "x_max": 100, "y": -rise},
            ],
            "edges": [
                {
                    "edge_id": "rope",
                    "from_node": "low",
                    "to_node": "high",
                    "action": "climb_up",
                    "trigger_x_min": 40,
                    "trigger_x_max": 60,
                    "target_x": 50,
                    "exit_y": 0.0,
                    "land_y": -rise,
                }
            ],
        }
    )


def _walk_map(distance: float) -> MapTopology:
    return MapTopology.from_dict(
        {
            "map_id": "cost",
            "nodes": [
                {"node_id": "a", "x_min": 0, "x_max": 100, "y": 0},
                {"node_id": "b", "x_min": 200, "x_max": 300, "y": 0},
            ],
            "edges": [
                {
                    "edge_id": "walk_ab",
                    "from_node": "a",
                    "to_node": "b",
                    "action": "walk",
                    "trigger_x_min": 0,
                    "trigger_x_max": 10,
                    "target_x": 5.0 + distance,
                }
            ],
        }
    )


def test_climb_cost_grows_with_rope_length():
    short = _rope_map(100.0).min_cost("low", "high")
    long = _rope_map(400.0).min_cost("low", "high")

    assert short == pytest.approx(0.8 + 100.0 / 110.0)
    assert long == pytest.approx(0.8 + 400.0 / 110.0)
    assert long > short, "长绳必须比短绳贵，否则寻路会偏爱绕远爬长绳"


def test_walk_cost_grows_with_distance():
    near = _walk_map(50.0).min_cost("a", "b")
    far = _walk_map(500.0).min_cost("a", "b")

    assert near == pytest.approx(0.2 + 50.0 / 125.0)
    assert far > near


def test_jump_up_beats_long_rope_when_it_is_faster():
    data = {
        "map_id": "cost",
        "nodes": [
            {"node_id": "low", "x_min": 0, "x_max": 100, "y": 0},
            {"node_id": "high", "x_min": 0, "x_max": 100, "y": -300},
        ],
        "edges": [
            {
                "edge_id": "rope",
                "from_node": "low",
                "to_node": "high",
                "action": "climb_up",
                "trigger_x_min": 40,
                "trigger_x_max": 60,
                "target_x": 50,
                "exit_y": 0.0,
                "land_y": -300.0,
            },
            {
                "edge_id": "hop",
                "from_node": "low",
                "to_node": "high",
                "action": "jump_up",
                "trigger_x_min": 40,
                "trigger_x_max": 60,
                "target_x": 50,
                "takeoff_x": 50,
                "land_x": 50,
                "exit_y": 0.0,
                "land_y": -300.0,
            },
        ],
    }
    topology = MapTopology.from_dict(data)

    path = topology.plan_path(50.0, 0.0, 50.0, -300.0)

    assert path is not None
    assert [edge.edge_id for edge in path] == ["hop"], "跳台更快时应优先跳台"


def test_long_rope_beats_short_rope():
    data = {
        "map_id": "cost",
        "nodes": [
            {"node_id": "low", "x_min": 0, "x_max": 100, "y": 0},
            {"node_id": "high", "x_min": 0, "x_max": 100, "y": -300},
        ],
        "edges": [
            {
                "edge_id": "long_rope",
                "from_node": "low",
                "to_node": "high",
                "action": "climb_up",
                "trigger_x_min": 40,
                "trigger_x_max": 60,
                "target_x": 50,
                "exit_y": 0.0,
                "land_y": -300.0,
            },
            {
                "edge_id": "short_rope",
                "from_node": "low",
                "to_node": "high",
                "action": "climb_up",
                "trigger_x_min": 40,
                "trigger_x_max": 60,
                "target_x": 50,
                "exit_y": 0.0,
                "land_y": -100.0,
            },
        ],
    }
    topology = MapTopology.from_dict(data)

    path = topology.plan_path(50.0, 0.0, 50.0, -300.0)

    assert path is not None
    assert [edge.edge_id for edge in path] == ["short_rope"]


def test_drop_cost_grows_with_fall_height():
    def drop_map(height: float) -> MapTopology:
        return MapTopology.from_dict(
            {
                "map_id": "cost",
                "nodes": [
                    {"node_id": "top", "x_min": 0, "x_max": 100, "y": 0},
                    {"node_id": "bottom", "x_min": 0, "x_max": 100, "y": height},
                ],
                "edges": [
                    {
                        "edge_id": "drop",
                        "from_node": "top",
                        "to_node": "bottom",
                        "action": "drop_down",
                        "trigger_x_min": 0,
                        "trigger_x_max": 10,
                        "target_x": 5,
                        "exit_y": 0.0,
                        "land_y": height,
                    }
                ],
            }
        )

    assert drop_map(600.0).min_cost("top", "bottom") > drop_map(60.0).min_cost("top", "bottom")


def test_unreachable_cost_still_none():
    topology = MapTopology.from_dict(
        {
            "map_id": "cost",
            "nodes": [
                {"node_id": "a", "x_min": 0, "x_max": 100, "y": 0},
                {"node_id": "b", "x_min": 200, "x_max": 300, "y": 0},
            ],
            "edges": [],
        }
    )

    assert topology.min_cost("a", "b") is None
    assert topology.min_cost("a", "a") == 0.0
