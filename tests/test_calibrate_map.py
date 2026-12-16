"""地图标定工具测试：拼图、地图数据生成与样板地图加载。"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from spatial.topology import MapTopology
from tools.calibrate_map import build_map_data, stitch_minimaps

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_stitch_minimaps_rebuilds_full_map_from_overlapping_tiles():
    rng = np.random.default_rng(3)
    full = rng.integers(0, 255, (120, 160, 3), dtype=np.uint8)
    tile_a = full[0:80, 0:100].copy()
    tile_b = full[30:110, 40:140].copy()

    stitched = stitch_minimaps([tile_a, tile_b], min_overlap_score=0.8)

    assert stitched.shape[:2] == (110, 140)
    overlap = stitched[30:80, 40:100]
    assert np.array_equal(overlap, full[30:80, 40:100]), "重叠区必须与原始大图一致"


def test_stitch_minimaps_single_image_and_invalid_input():
    rng = np.random.default_rng(4)
    single = rng.integers(0, 255, (40, 50, 3), dtype=np.uint8)

    assert np.array_equal(stitch_minimaps([single]), single)

    with pytest.raises(ValueError):
        stitch_minimaps([])

    other = rng.integers(0, 255, (40, 50, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match="重叠不足"):
        stitch_minimaps([single, other], min_overlap_score=0.95)


def test_build_map_data_emits_nodes_edges_and_calibration():
    data = build_map_data(
        "demo",
        (500, 300),
        [(0.0, 500.0, 250.0), (100.0, 200.0, 150.0)],
        [(0, 1, 150.0)],
        minimap_image="demo_minimap.png",
    )

    assert data["map_id"] == "demo"
    assert data["auto_derive_drops"] is True
    assert data["calibration"]["content_width"] == 500
    assert data["calibration"]["content_height"] == 300
    assert data["minimap_image"] == "demo_minimap.png"

    edge = data["edges"][0]
    assert edge["action"] == "climb_up", "爬绳动作必须用执行器认得的 climb_up"
    assert edge["from_node"] == "p0"
    assert edge["to_node"] == "p1"
    assert edge["trigger_x_min"] == 142.0
    assert edge["trigger_x_max"] == 158.0
    assert edge["target_x"] == 150.0

    topology = MapTopology.from_dict(data)
    assert [node.node_id for node in topology.nodes] == ["p0", "p1"]


def test_example_map_loads_and_all_nodes_reachable():
    path = PROJECT_ROOT / "maps" / "example_map.json"
    data = json.loads(path.read_text(encoding="utf-8"))

    topology = MapTopology.from_json_file(str(path))

    assert topology.map_id == "example_map"
    assert [node.node_id for node in topology.nodes] == ["p0", "p1", "p2", "p3"]
    assert sum(1 for edge in topology.edges if edge.action == "climb_up") == 2
    assert any(edge.action == "drop_down" for edge in topology.edges)
    assert data["calibration"]["content_width"] == 1000
    for node in topology.nodes:
        assert topology.min_cost("p0", node.node_id) is not None, f"{node.node_id} 不可达"
