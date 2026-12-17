"""解包地图导入（spatial.ws_map_import）单元测试：用合成 WZ 结构验证转换规则。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from spatial.ws_map_import import (
    convert_ws_map,
    import_ws_map,
    iter_all_map_ids,
    normalize_map_id,
)


def _node(name: str, value, *, kind: str = "int") -> dict:
    return {"name": name, "type": kind, "value": value}


def _sub(name: str, *children: dict) -> dict:
    return {"name": name, "type": "sub", "properties": list(children)}


def _segment(name: int, x1: int, y1: int, x2: int, y2: int, prev: int, nxt: int) -> dict:
    return _sub(
        str(name),
        _node("x1", x1),
        _node("y1", y1),
        _node("x2", x2),
        _node("y2", y2),
        _node("prev", prev),
        _node("next", nxt),
    )


def _make_ws_root(tmp_path: Path, *, png_size: tuple[int, int] = (20, 10)) -> Path:
    root = tmp_path / "ws"
    map_dir = root / "json" / "Map" / "Map1"
    map_dir.mkdir(parents=True)
    minimap_dir = root / "minimap"
    minimap_dir.mkdir(parents=True)

    foothold = _sub(
        "foothold",
        _sub(
            "0",
            _sub(
                "1",
                # 主地面：多段首尾相接 + 两端竖墙（链合并成一段 y=100）
                _segment(1, 0, 100, 0, 0, 0, 2),
                _segment(2, 0, 0, 100, 0, 1, 3),
                _segment(3, 100, 0, 200, 0, 2, 4),
                _segment(4, 200, 0, 200, 100, 3, 0),
                # 上层小平台
                _segment(5, 60, -100, 140, -100, 0, 0),
            ),
        ),
    )
    ladder = _sub(
        "ladderRope",
        _sub(
            "1",
            _node("x", 100),
            _node("y1", -100),
            _node("y2", 50),
            _node("l", 0),
        ),
    )
    portal = _sub(
        "portal",
        _sub("0", _node("x", 20, kind="int"), _node("y", 0), _node("pn", "sp", kind="string")),
    )
    mini_map = _sub(
        "miniMap",
        {"name": "canvas", "type": "canvas", "width": 20, "height": 10},
        _node("width", 400),
        _node("height", 200),
        _node("centerX", 100),
        _node("centerY", 100),
        _node("mag", 4),
    )
    info = _sub(
        "info",
        _node("VRLeft", -20),
        _node("VRTop", -30),
        _node("VRRight", 250),
        _node("VRBottom", 150),
    )
    life = _sub(
        "life",
        _sub("0", _node("type", "m"), _node("id", "0100101")),
        _sub("1", _node("type", "m"), _node("id", "130101")),
        _sub("2", _node("type", "n"), _node("id", "2000")),
    )
    raw = {
        "name": "100000001.img",
        "type": "sub",
        "properties": [
            _node("version", 10),
            info,
            foothold,
            ladder,
            portal,
            mini_map,
            life,
        ],
    }
    (map_dir / "100000001.img.json").write_text(
        json.dumps(raw, ensure_ascii=False), encoding="utf-8"
    )
    image = np.zeros((png_size[1], png_size[0], 3), dtype=np.uint8)
    assert cv2.imwrite(str(minimap_dir / "100000001.png"), image)
    return root


def test_normalize_map_id_pads_to_nine_digits():
    assert normalize_map_id(104040000) == "104040000"
    assert normalize_map_id("50000") == "000050000"
    with pytest.raises(ValueError):
        normalize_map_id("abc")
    with pytest.raises(ValueError):
        normalize_map_id("")


def test_convert_merges_foothold_chain_and_builds_rope_edge(tmp_path):
    root = _make_ws_root(tmp_path)
    data = convert_ws_map(root, "100000001", minimap_image="minimap/100000001.png")

    nodes = data["nodes"]
    assert len(nodes) == 2
    ground = nodes[0]
    assert ground["node_id"] == "p0"
    assert ground["x_min"] == 0.0
    assert ground["x_max"] == 200.0
    assert ground["y"] == 0.0
    assert ground.get("spawn") is True

    upper = nodes[1]
    assert upper["y"] == -100.0
    assert upper.get("spawn") is None

    # 绳子从地面(下)连到上层平台(上)，同时自动补出可穿透下跳边
    climb_edges = [edge for edge in data["edges"] if edge["action"] == "climb_up"]
    assert len(climb_edges) == 1
    edge = climb_edges[0]
    assert edge["action"] == "climb_up"
    assert edge["from_node"] == "p0"
    assert edge["to_node"] == "p1"
    assert edge["target_x"] == 100.0
    assert edge["trigger_x_min"] == 92.0
    assert edge["trigger_x_max"] == 108.0
    assert edge["exit_y"] == 0.0
    assert edge["land_y"] == -100.0
    drop_edges = [edge for edge in data["edges"] if edge["action"] == "drop_down"]
    assert len(drop_edges) == 1
    assert drop_edges[0]["from_node"] == "p1"
    assert drop_edges[0]["to_node"] == "p0"
    assert drop_edges[0]["land_y"] == 0.0
    # 高度差 100 > 跳跃上限 70，不应生成跳跃边
    assert not any(edge["action"] == "jump_up" for edge in data["edges"])


def test_convert_builds_calibration_from_minimap_fields(tmp_path):
    root = _make_ws_root(tmp_path)
    data = convert_ws_map(root, "100000001", minimap_image="minimap/100000001.png")

    calib = data["calibration"]
    assert calib["map_id"] == "100000001"
    assert calib["content_width"] == 20
    assert calib["content_height"] == 10
    assert calib["origin_x"] == -100.0
    assert calib["origin_y"] == -100.0
    assert calib["scale_x"] == pytest.approx(400.0 / 20.0)
    assert calib["scale_y"] == pytest.approx(200.0 / 10.0)
    assert calib["flip_y"] is False
    # 边界在标定矩形基础上外扩到覆盖所有平台（上层平台 y=-100 外扩 24）
    assert calib["bounds"] == [-100.0, -124.0, 300.0, 100.0]
    assert data["minimap_image"] == "minimap/100000001.png"
    # 镜头夹取边界来自 info 的 VR 字段，与 miniMap 世界范围是两套数据
    assert data["camera_bounds"] == [-20.0, -30.0, 250.0, 150.0]
    # life 只收集怪物（type=m），NPC 不进入 mobs
    assert data["mobs"] == ["100101", "130101"]


def test_convert_skips_calibration_when_minimap_size_mismatches(tmp_path):
    root = _make_ws_root(tmp_path, png_size=(30, 10))
    data = convert_ws_map(root, "100000001")
    assert "calibration" not in data


def test_import_ws_map_writes_json_and_copies_minimap(tmp_path):
    root = _make_ws_root(tmp_path)
    out_dir = tmp_path / "out"
    path = import_ws_map(root, "100000001", out_dir)

    assert path == out_dir / "100000001.json"
    assert path.is_file()
    assert (out_dir / "minimap" / "100000001.png").is_file()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["map_id"] == "100000001"
    assert saved["minimap_image"] == "minimap/100000001.png"
    assert saved["auto_derive_drops"] is True


def test_iter_all_map_ids_lists_padded_ids(tmp_path):
    root = _make_ws_root(tmp_path)
    assert iter_all_map_ids(root) == ["100000001"]


def test_missing_map_raises_file_not_found(tmp_path):
    root = _make_ws_root(tmp_path)
    with pytest.raises(FileNotFoundError):
        convert_ws_map(root, "999999999")


def _write_custom_map(
    root: Path,
    *,
    map_id: str = "100000002",
    segments: list[dict],
    ropes: list[tuple[int, int, int]] = (),
) -> None:
    map_dir = root / "json" / "Map" / "Map2"
    map_dir.mkdir(parents=True, exist_ok=True)
    foothold = _sub("foothold", _sub("0", _sub("1", *segments)))
    ladder = _sub(
        "ladderRope",
        *(
            _sub(
                str(index + 1),
                _node("x", x),
                _node("y1", y1),
                _node("y2", y2),
                _node("l", 0),
            )
            for index, (x, y1, y2) in enumerate(ropes)
        ),
    )
    raw = {
        "name": f"{map_id}.img",
        "type": "sub",
        "properties": [_node("version", 10), _sub("info"), foothold, ladder, _sub("portal")],
    }
    (map_dir / f"{map_id}.img.json").write_text(
        json.dumps(raw, ensure_ascii=False), encoding="utf-8"
    )


def test_slope_chain_keeps_single_walkable_node_with_y_range(tmp_path):
    root = tmp_path / "ws"
    _write_custom_map(
        root,
        segments=[
            _segment(1, 0, 0, 40, 0, 0, 2),  # 水平段
            _segment(2, 40, 0, 120, 80, 1, 0),  # 80px 斜坡
        ],
    )
    data = convert_ws_map(root, "100000002")
    nodes = data["nodes"]
    assert len(nodes) == 1  # 斜坡保持为一个可连续行走的平台节点
    node = nodes[0]
    assert node["y_min"] == 0.0
    assert node["y_max"] == 80.0
    # 通过 y_min/y_max，斜坡上任意位置都能被 locate_node 吸附
    from spatial.topology import MapTopology

    topo = MapTopology.from_dict(data)
    for x, expected_y in ((10, 0), (60, 20), (80, 40), (110, 70)):
        located = topo.locate_node(x, expected_y)
        assert located is not None, (x, expected_y)
        assert located.y_distance(expected_y) == 0.0


def test_rope_endpoint_matches_with_relaxed_margin_and_tolerance(tmp_path):
    root = tmp_path / "ws"
    _write_custom_map(
        root,
        segments=[
            _segment(1, 0, 0, 100, 0, 0, 0),  # 下层平台
            _segment(2, 0, -300, 100, -300, 0, 0),  # 上层平台
        ],
        # 绳子在平台右侧 20px 外，下端比平台低 150px：需要放宽档位才能匹配
        ropes=[(120, -300, 150)],
    )
    data = convert_ws_map(root, "100000002")
    edges = [edge for edge in data["edges"] if edge["action"] == "climb_up"]
    assert len(edges) == 1
    assert edges[0]["from_node"] != edges[0]["to_node"]


def test_rope_endpoint_uses_local_height_when_platform_ranges_overlap(tmp_path):
    """两条坡的 y 区间互相包含时，绳索端点必须按 x 处真实高度匹配而不是按区间猜。"""
    root = tmp_path / "ws"
    _write_custom_map(
        root,
        segments=[
            # 平台 A：y 区间 0..150，x=250 处真实高度 150
            _segment(1, 0, 0, 100, 0, 0, 2),
            _segment(2, 100, 0, 200, 150, 1, 3),
            _segment(3, 200, 150, 300, 150, 2, 0),
            # 平台 B：y 区间 50..250，x=250 处真实高度 50
            _segment(4, 0, 250, 100, 250, 0, 5),
            _segment(5, 100, 250, 200, 50, 4, 6),
            _segment(6, 200, 50, 300, 50, 5, 0),
        ],
        ropes=[(250, 50, 150)],
    )
    data = convert_ws_map(root, "100000002")
    climb = [edge for edge in data["edges"] if edge["action"] == "climb_up"]
    assert len(climb) == 1
    nodes = {node["node_id"]: node for node in data["nodes"]}
    bottom = nodes[climb[0]["from_node"]]
    top = nodes[climb[0]["to_node"]]
    assert bottom["y_max"] == 150.0
    assert top["y_min"] == 50.0
    assert climb[0]["exit_y"] == 150.0
    assert climb[0]["land_y"] == 50.0


def test_jump_up_and_drop_edges_use_local_geometry(tmp_path):
    root = tmp_path / "ws"
    _write_custom_map(
        root,
        segments=[
            _segment(1, 0, 100, 200, 100, 0, 0),  # 下层平台 y=100
            _segment(2, 60, 50, 140, 50, 0, 0),  # 上层平台 y=50（高度差 50）
        ],
    )
    data = convert_ws_map(root, "100000002")
    jumps = [edge for edge in data["edges"] if edge["action"] == "jump_up"]
    drops = [edge for edge in data["edges"] if edge["action"] == "drop_down"]
    assert len(jumps) == 1
    assert jumps[0]["from_node"] == "p0" and jumps[0]["to_node"] == "p1"
    assert jumps[0]["land_y"] == 50.0
    assert jumps[0]["trigger_x_min"] == 60.0
    assert jumps[0]["trigger_x_max"] == 140.0
    assert len(drops) == 1
    assert drops[0]["from_node"] == "p1" and drops[0]["to_node"] == "p0"
    assert drops[0]["land_y"] == 100.0
