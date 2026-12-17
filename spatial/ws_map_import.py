"""把 WingsMS 解包地图数据（json/Map + minimap PNG）转换成项目地图 JSON。

只做离线数据转换：不参与实时主循环，不发任何键鼠指令。
解包来源目录结构（默认 E:\\AI\\WS解包）：
    json/Map/Map*/<9位地图ID>.img.json   地图原始节点（foothold/ladderRope/portal/miniMap）
    minimap/<9位地图ID>.png              完整小地图美术资源

坐标换算（与 MapleStory 客户端一致）：
    world_x = minimap_x * (miniMap.width / canvas_width)  - miniMap.centerX
    world_y = minimap_y * (miniMap.height / canvas_height) - miniMap.centerY
对应项目 calibration：origin=(-centerX, -centerY)、scale=(width/cw, height/ch)、flip_y=False。

任何缺失/异常数据都显式报错或跳过，不猜测坐标。
"""

from __future__ import annotations

import json
import logging
import shutil
import struct
from pathlib import Path
from typing import Any

DEFAULT_WS_ROOT = Path(r"E:\AI\WS解包")
DEFAULT_IMPORT_DIR = Path("maps/ws")
DEFAULT_MINIMAP_SUBDIR = "minimap"
MIN_PLATFORM_WIDTH = 8.0
MERGE_Y_TOLERANCE = 3.0
MERGE_X_GAP = 10.0
#: 绳索匹配依次放宽的 (x 外扩, y 容差) 档位，先严后宽，避免一上来就乱配
ROPE_MATCH_ATTEMPTS: tuple[tuple[float, float], ...] = (
    (8.0, 100.0),
    (32.0, 180.0),
    (64.0, 260.0),
)
CALIBRATION_SOURCE = "解包数据自动换算"


def normalize_map_id(map_id: str | int) -> str:
    """把地图 ID 统一成 9 位补零字符串（解包文件名格式）。"""
    text = str(map_id).strip()
    if not text:
        raise ValueError("地图 ID 不得为空")
    if not text.isdigit():
        raise ValueError(f"地图 ID 必须是数字：{map_id!r}")
    if len(text) > 9:
        raise ValueError(f"地图 ID 超过 9 位：{map_id!r}")
    return text.zfill(9)


def find_map_source(ws_root: str | Path, map_id: str | int) -> Path:
    """在解包目录里定位地图原始 JSON；找不到时显式报错。"""
    root = Path(ws_root)
    mid = normalize_map_id(map_id)
    map_root = root / "json" / "Map"
    if not map_root.is_dir():
        raise FileNotFoundError(f"解包地图目录不存在：{map_root}")
    matches = sorted(map_root.glob(f"Map*/{mid}.img.json"))
    if not matches:
        raise FileNotFoundError(f"解包数据里找不到地图 {mid}（查找 {map_root}\\Map*\\{mid}.img.json）")
    return matches[0]


def find_minimap_source(ws_root: str | Path, map_id: str | int) -> Path | None:
    """返回解包小地图 PNG 路径；不存在返回 None（调用方需显式说明）。"""
    mid = normalize_map_id(map_id)
    candidate = Path(ws_root) / "minimap" / f"{mid}.png"
    return candidate if candidate.is_file() else None


def _png_size(path: Path) -> tuple[int, int] | None:
    """只读 PNG 头拿宽高，不依赖 OpenCV。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(24)
    except OSError:
        return None
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    width, height = struct.unpack(">II", head[16:24])
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def _children(node: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for child in node.get("properties", []) or []:
        if isinstance(child, dict) and "name" in child:
            result[str(child["name"])] = child
    return result


def _value(node: dict[str, Any] | None, default: Any = None) -> Any:
    if not isinstance(node, dict):
        return default
    value = node.get("value")
    return default if value is None else value


def _sub_values(node: dict[str, Any]) -> dict[str, Any]:
    return {name: child.get("value") for name, child in _children(node).items()}


def _extract_platforms(props: dict[str, Any]) -> list[dict[str, float]]:
    """按 foothold 链合并出平台线段，返回 [{x_min, x_max, y}]。"""
    foothold = props.get("foothold")
    if not isinstance(foothold, dict):
        return []
    chains: list[dict[str, float]] = []
    for group in foothold.get("properties", []) or []:
        for layer in group.get("properties", []) or []:
            segments: dict[int, dict[str, Any]] = {}
            for segment in layer.get("properties", []) or []:
                values = _sub_values(segment)
                if values.get("x1") is None:
                    continue
                try:
                    seg_id = int(segment.get("name"))
                except (TypeError, ValueError):
                    continue
                segments[seg_id] = values
            visited: set[int] = set()
            starts = [
                seg_id
                for seg_id, values in segments.items()
                if int(values.get("prev") or 0) not in segments
            ]
            for start in [*starts, *segments]:
                if start in visited or start not in segments:
                    continue
                chain: list[dict[str, Any]] = []
                cursor = start
                while cursor in segments and cursor not in visited:
                    visited.add(cursor)
                    values = segments[cursor]
                    chain.append(values)
                    cursor = int(values.get("next") or 0)
                span = _chain_span(chain)
                if span is not None:
                    chains.append(span)
    return _merge_platforms(chains)


def _chain_span(chain: list[dict[str, Any]]) -> dict[str, float] | None:
    """把一条 foothold 链合并成一个平台，并记录真实高度区间 y_min/y_max。

    斜坡/起伏地面仍保持为一个可连续行走的平台节点（拆成多个孤立节点会走不过去），
    但通过 y_min/y_max 让 locate_node 在该链任意 x 处都能按真实高度吸附。
    """
    xs: list[float] = []
    weighted_y: list[tuple[float, float]] = []
    y_values: list[float] = []
    for values in chain:
        x1 = float(values["x1"])
        y1 = float(values["y1"])
        x2 = float(values["x2"])
        y2 = float(values["y2"])
        xs.extend((x1, x2))
        dx = abs(x2 - x1)
        if dx >= 2.0:
            weighted_y.append(((y1 + y2) / 2.0, dx))
            y_values.extend((y1, y2))
    if not xs or not weighted_y:
        return None
    x_min, x_max = min(xs), max(xs)
    if x_max - x_min < MIN_PLATFORM_WIDTH:
        return None
    total = sum(weight for _, weight in weighted_y)
    y = sum(value * weight for value, weight in weighted_y) / total
    return {
        "x_min": x_min,
        "x_max": x_max,
        "y": y,
        "y_min": min(y_values),
        "y_max": max(y_values),
    }


def _merge_platforms(platforms: list[dict[str, float]]) -> list[dict[str, float]]:
    """把同一高度且首尾相接（含小斜坡缝隙）的平台合并成一段。"""
    merged: list[dict[str, float]] = []
    for item in sorted(platforms, key=lambda p: (p["y"], p["x_min"], p["x_max"])):
        target = None
        for existing in merged:
            if abs(existing["y"] - item["y"]) > MERGE_Y_TOLERANCE:
                continue
            gap = max(existing["x_min"] - item["x_max"], item["x_min"] - existing["x_max"])
            if gap <= MERGE_X_GAP:
                target = existing
                break
        if target is None:
            merged.append(dict(item))
            continue
        width_a = max(target["x_max"] - target["x_min"], 1e-6)
        width_b = max(item["x_max"] - item["x_min"], 1e-6)
        target["y"] = (target["y"] * width_a + item["y"] * width_b) / (width_a + width_b)
        target["x_min"] = min(target["x_min"], item["x_min"])
        target["x_max"] = max(target["x_max"], item["x_max"])
        target["y_min"] = min(target["y_min"], item["y_min"])
        target["y_max"] = max(target["y_max"], item["y_max"])
    return sorted(merged, key=lambda p: (-p["y"], p["x_min"]))


def _extract_ropes(props: dict[str, Any]) -> list[tuple[float, float, float]]:
    ladder = props.get("ladderRope")
    if not isinstance(ladder, dict):
        return []
    ropes: list[tuple[float, float, float]] = []
    for item in ladder.get("properties", []) or []:
        values = _sub_values(item)
        if values.get("x") is None:
            continue
        x = float(values["x"])
        y1 = float(values.get("y1", 0.0))
        y2 = float(values.get("y2", 0.0))
        ropes.append((x, min(y1, y2), max(y1, y2)))
    return ropes


def _node_y_distance(node: dict[str, Any], target_y: float) -> float:
    y_min = float(node.get("y_min", node["y"]))
    y_max = float(node.get("y_max", node["y"]))
    if y_min > y_max:
        y_min, y_max = y_max, y_min
    if target_y < y_min:
        return y_min - target_y
    if target_y > y_max:
        return target_y - y_max
    return 0.0


def _nearest_node(
    nodes: list[dict[str, Any]], x: float, target_y: float
) -> dict[str, Any] | None:
    """按 x 外扩 + y 容差由严到宽匹配绳索端点平台，优先高度最接近者。"""
    for margin, y_tolerance in ROPE_MATCH_ATTEMPTS:
        candidates = [
            node
            for node in nodes
            if node["x_min"] - margin <= x <= node["x_max"] + margin
            and _node_y_distance(node, target_y) <= y_tolerance
        ]
        if candidates:
            return min(
                candidates,
                key=lambda node: (
                    _node_y_distance(node, target_y),
                    max(node["x_min"] - x, x - node["x_max"], 0.0),
                    node["node_id"],
                ),
            )
    return None


def _build_edges(
    nodes: list[dict[str, Any]], ropes: list[tuple[float, float, float]]
) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()
    for index, (x, y_top, y_bottom) in enumerate(ropes):
        bottom = _nearest_node(nodes, x, y_bottom)
        top = _nearest_node(nodes, x, y_top)
        if bottom is None or top is None or bottom is top:
            continue
        pair = (bottom["node_id"], top["node_id"])
        if pair in used_pairs:
            continue
        used_pairs.add(pair)
        edges.append(
            {
                "edge_id": f"climb_{bottom['node_id']}_{top['node_id']}_{index}",
                "from_node": bottom["node_id"],
                "to_node": top["node_id"],
                "action": "climb_up",
                "edge_type": "climb_up",
                "trigger_x_min": x - 8.0,
                "trigger_x_max": x + 8.0,
                "target_x": x,
                "base_cost": 1.0,
                "takeoff_x": x,
                "land_x": x,
            }
        )
    return edges


def _mark_disconnected_as_decoration(data: dict[str, Any]) -> None:
    """用项目自带连通性规则，把孤立/汇点平台显式标成 decoration，避免启动被 ERROR 阻断。

    只标记真实连不上的平台（无绳、无自动下跳、掉进去上不来），不隐藏连通性问题。
    """
    from spatial.topology import MapTopology

    if len(data["nodes"]) <= 1:
        return
    spawn_ids = {node["node_id"] for node in data["nodes"] if node.get("spawn")}
    topology_logger = logging.getLogger("spatial.topology")
    previous_level = topology_logger.level
    topology_logger.setLevel(logging.ERROR)  # 离线转换时屏蔽逐条连通性日志
    try:
        for _ in range(len(data["nodes"]) + 1):
            topology = MapTopology.from_dict(data)
            report = topology.validate_connectivity()
            bad: set[str] = set()
            for issue in report.errors:
                if issue.code in ("ISOLATED_NODE", "SINK_SCC"):
                    bad.update(issue.node_ids)
            bad -= spawn_ids
            if not bad:
                return
            changed = False
            for node in data["nodes"]:
                if node["node_id"] in bad and not node.get("decoration"):
                    node["decoration"] = True
                    changed = True
            if not changed:
                return
    finally:
        topology_logger.setLevel(previous_level)


def convert_ws_map(
    ws_root: str | Path,
    map_id: str | int,
    *,
    minimap_image: str | None = None,
) -> dict[str, Any]:
    """读取解包地图并转换成项目地图 JSON 数据（不落盘）。"""
    mid = normalize_map_id(map_id)
    source = find_map_source(ws_root, mid)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"解包地图 JSON 解析失败：{source}（{exc}）") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"解包地图 JSON 顶层必须是对象：{source}")
    props = _children(raw)

    platforms = _extract_platforms(props)
    if not platforms:
        raise ValueError(f"地图 {mid} 没有可用平台（foothold 为空或全为竖墙）：{source}")

    nodes: list[dict[str, Any]] = []
    for index, item in enumerate(platforms):
        node: dict[str, Any] = {
            "node_id": f"p{index}",
            "x_min": round(item["x_min"], 2),
            "x_max": round(item["x_max"], 2),
            "y": round(item["y"], 2),
            "pass_through": True,
        }
        if item["y_max"] - item["y_min"] > 1.0:
            node["y_min"] = round(item["y_min"], 2)
            node["y_max"] = round(item["y_max"], 2)
        nodes.append(node)
    # 最低平台（y 最大）作为出生/连通性锚点，与 tools/calibrate_map.py 一致
    spawn_index = max(range(len(nodes)), key=lambda idx: (nodes[idx]["y"], -idx))
    nodes[spawn_index]["spawn"] = True

    ropes = _extract_ropes(props)
    edges = _build_edges(nodes, ropes)

    data: dict[str, Any] = {
        "schema_version": 1,
        "map_id": mid,
        "description": f"由 WingsMS 解包地图 {mid} 自动生成（来源：{source.name}）",
        "calibration_source": CALIBRATION_SOURCE,
        "auto_derive_drops": True,
        "nodes": nodes,
        "edges": edges,
    }
    if minimap_image:
        data["minimap_image"] = minimap_image

    camera_bounds = _extract_camera_bounds(props)
    if camera_bounds is not None:
        data["camera_bounds"] = camera_bounds

    minimap_source = find_minimap_source(ws_root, mid)
    if minimap_source is not None:
        calibration = _build_calibration(props, minimap_source, mid)
        if calibration is not None:
            calibration["bounds"] = _expand_bounds(calibration["bounds"], nodes)
            data["calibration"] = calibration

    _mark_disconnected_as_decoration(data)
    return data


def _expand_bounds(
    bounds: list[float], nodes: list[dict[str, Any]], margin: float = 24.0
) -> list[float]:
    """标定边界至少覆盖所有平台（外扩 margin），避免平台贴边时被判越界脱图。"""
    min_x, min_y, max_x, max_y = bounds
    for node in nodes:
        min_x = min(min_x, node["x_min"] - margin)
        max_x = max(max_x, node["x_max"] + margin)
        min_y = min(min_y, node["y"] - margin)
        max_y = max(max_y, node["y"] + margin)
    return [round(min_x, 4), round(min_y, 4), round(max_x, 4), round(max_y, 4)]


def _extract_camera_bounds(props: dict[str, Any]) -> list[float] | None:
    """从 info 的 VRLeft/VRTop/VRRight/VRBottom 提取镜头夹取边界（世界坐标）。

    这是客户端真正用于限制镜头移动的地图边界，和 miniMap.width/height 算出的
    小地图世界范围不一定一致；缺失或非法时返回 None，由调用方回退旧逻辑。
    """
    info = props.get("info")
    if not isinstance(info, dict):
        return None
    values = _sub_values(info)
    try:
        left = float(values["VRLeft"])
        top = float(values["VRTop"])
        right = float(values["VRRight"])
        bottom = float(values["VRBottom"])
    except (KeyError, TypeError, ValueError):
        return None
    if right <= left or bottom <= top:
        return None
    return [round(left, 4), round(top, 4), round(right, 4), round(bottom, 4)]


def _build_calibration(
    props: dict[str, Any], minimap_source: Path, map_id: str
) -> dict[str, Any] | None:
    mini_map = props.get("miniMap")
    if not isinstance(mini_map, dict):
        return None
    children = _children(mini_map)
    canvas = children.get("canvas")
    if not isinstance(canvas, dict):
        return None
    canvas_w = int(canvas.get("width") or 0)
    canvas_h = int(canvas.get("height") or 0)
    world_w = float(_value(children.get("width"), 0.0) or 0.0)
    world_h = float(_value(children.get("height"), 0.0) or 0.0)
    center_x = float(_value(children.get("centerX"), 0.0) or 0.0)
    center_y = float(_value(children.get("centerY"), 0.0) or 0.0)
    if canvas_w <= 0 or canvas_h <= 0 or world_w <= 0 or world_h <= 0:
        return None
    png_size = _png_size(minimap_source)
    if png_size != (canvas_w, canvas_h):
        # 图片与 miniMap.canvas 尺寸不一致时绝不硬套错误标定
        return None
    scale_x = world_w / canvas_w
    scale_y = world_h / canvas_h
    origin_x = -center_x
    origin_y = -center_y
    return {
        "map_id": map_id,
        "content_width": canvas_w,
        "content_height": canvas_h,
        "origin_x": round(origin_x, 4),
        "origin_y": round(origin_y, 4),
        "scale_x": round(scale_x, 6),
        "scale_y": round(scale_y, 6),
        "flip_y": False,
        "bounds": [
            round(origin_x, 4),
            round(origin_y, 4),
            round(origin_x + world_w, 4),
            round(origin_y + world_h, 4),
        ],
    }


def import_ws_map(
    ws_root: str | Path,
    map_id: str | int,
    output_dir: str | Path = DEFAULT_IMPORT_DIR,
    *,
    minimap_subdir: str = DEFAULT_MINIMAP_SUBDIR,
) -> Path:
    """转换单张地图并写入 maps/ws/<id>.json，同时复制小地图 PNG。"""
    mid = normalize_map_id(map_id)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    minimap_source = find_minimap_source(ws_root, mid)
    minimap_ref: str | None = None
    if minimap_source is not None:
        minimap_dir = out_dir / minimap_subdir
        minimap_dir.mkdir(parents=True, exist_ok=True)
        target = minimap_dir / f"{mid}.png"
        if not target.is_file() or target.stat().st_size != minimap_source.stat().st_size:
            shutil.copyfile(minimap_source, target)
        minimap_ref = f"{minimap_subdir}/{mid}.png"
    data = convert_ws_map(ws_root, mid, minimap_image=minimap_ref)
    output_path = out_dir / f"{mid}.json"
    output_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return output_path


def iter_all_map_ids(ws_root: str | Path) -> list[str]:
    """列出解包目录里所有地图 ID（9 位补零，已排序）。"""
    map_root = Path(ws_root) / "json" / "Map"
    if not map_root.is_dir():
        raise FileNotFoundError(f"解包地图目录不存在：{map_root}")
    ids: list[str] = []
    for path in map_root.glob("Map*/*.img.json"):
        stem = path.name[: -len(".img.json")]
        if stem.isdigit():
            ids.append(stem.zfill(9))
    return sorted(set(ids))
