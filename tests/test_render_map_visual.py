"""地图可视化工具测试：坐标映射与产出文件。"""

import json

from tools.render_map_visual import render, world_to_pixel


def test_world_to_pixel_uses_origin_and_scale():
    assert world_to_pixel(-1283.0, -4654.0, origin_x=-1283.0, origin_y=-4654.0, scale=1.0) == (
        0.0,
        0.0,
    )
    assert world_to_pixel(-1283.0, -4654.0, origin_x=-1283.0, origin_y=-4654.0, scale=0.5) == (
        0.0,
        0.0,
    )
    px, py = world_to_pixel(-783.0, -4154.0, origin_x=-1283.0, origin_y=-4654.0, scale=0.5)
    assert px == 250.0
    assert py == 250.0


def test_render_creates_overview_and_tiles(tmp_path):
    map_path = tmp_path / "100000777.json"
    map_path.write_text(
        json.dumps(
            {
                "map_id": "100000777",
                "nodes": [
                    {
                        "node_id": "p0",
                        "x_min": 0,
                        "x_max": 200,
                        "y": 0.0,
                        "segments": [[0, 0, 200, 0]],
                    },
                    {
                        "node_id": "p1",
                        "x_min": 0,
                        "x_max": 200,
                        "y": 300.0,
                        "segments": [[0, 300, 200, 300]],
                    },
                ],
                "edges": [
                    {
                        "edge_id": "climb_p0_p1_1",
                        "from_node": "p0",
                        "to_node": "p1",
                        "action": "climb_up",
                        "land_x": 100.0,
                        "exit_y": 0.0,
                        "land_y": 300.0,
                    }
                ],
                "calibration": {
                    "map_id": "100000777",
                    "bounds": [0.0, 0.0, 200.0, 400.0],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "visual"
    summary = render(map_path, out_dir, tile_world_h=250, overview_scale=0.5, mark_points=[(100.0, 150.0, "测试点")])

    assert (out_dir / "overview.png").exists()
    assert summary["segments"] == 2
    assert summary["ropes"] == 1
    assert summary["world_size"] == [200, 400]
    assert [tile["file"] for tile in summary["tiles"]] == ["tile_00.png", "tile_01.png"]
    assert all((out_dir / tile["file"]).exists() for tile in summary["tiles"])
    assert summary["minimap_base"] is None
