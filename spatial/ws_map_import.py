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

logger = logging.getLogger(__name__)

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
#: 跳跃/下跳边自动推导参数（世界单位；角色最大跳跃高度约 77）
from spatial.jump_model import physical_jump_metrics

_JUMP_METRICS = physical_jump_metrics()
#: 由 Physics.img 的 jumpSpeed=555 / gravityAcc=2000 与安全系数 0.90 现算
MAX_JUMP_RISE = _JUMP_METRICS.safe_rise
MIN_JUMP_WIDTH = 16.0
MAX_DROP_RISE = 400.0
MIN_DROP_WIDTH = 20.0
EDGE_SAMPLE_STEP = 8.0
CLIMB_EDGE_COST = 1.0
DROP_EDGE_COST = 1.2
JUMP_EDGE_COST = 1.25
#: 相邻平台（水平间隔或极小重叠）之间的横向跨越参数
#: 由 Physics.img 的 walkSpeed=125 与 jumpSpeed/gravity 推导的满速横向距离 × 0.90
MAX_ACROSS_GAP = _JUMP_METRICS.safe_range
MAX_ACROSS_DROP = 900.0
MIN_OVERLAP_FOR_JUMP = 16.0
#: jump_across 物理跨距兜底容差（px）：起落点横向距离不得超过安全可达距离 + 该容差
MAX_ACROSS_SPAN_TOL_PX = 32.0
WALK_GAP_TOL = 8.0
WALK_Y_TOL = 12.0
ACROSS_EDGE_COST = 1.3
WALK_EDGE_COST = 0.5
MIN_ROPE_LENGTH = 10.0
#: 小地图黄点相对角色实际脚底点的偏移（实机截图网格量测：横向无偏差，纵向黄点偏上约46px）
PLAYER_MARKER_OFFSET_X = 0.0
PLAYER_MARKER_OFFSET_Y = 46.0
#: 下跳触发点尽量远离绳索，避免按 down 时误抓绳索挂住
DROP_ROPE_CLEARANCE = 40.0
DROP_TRIGGER_HALF_WIDTH = 6.0
#: 上爬绳索一律采用「助跑起跳抓绳」：先走到助跑起点，再朝绳方向跑，跑到距绳
#: ROPE_JUMP_TRIGGER_DIST（≈弧顶档）处起跳并按住方向+上，保证空中穿过绳索时高度足够。
ROPE_JUMP_TRIGGER_DIST = 34.0
ROPE_RUNWAY_PX = 40.0
ROPE_JUMP_MAX_DIST = 56.0
ROPE_STANDOFF_EDGE_MARGIN = 4.0
ROPE_TRIGGER_HALF_WIDTH = 8.0
#: 横向跨空隙跳跃：起跳点/落点距平台边缘的内缩余量（上限），避免惯性滑出平台坠落
ACROSS_TAKEOFF_MARGIN = 16.0
ACROSS_LAND_MARGIN = 10.0
#: 横向跳跃前的助跑距离：从平台内侧助跑点起跑到起跳点，保证起跳时已有满速水平动量
ACROSS_RUNWAY_PX = 40.0
ACROSS_RUNWAY_EDGE_MARGIN = 26.0
PORTAL_MATCH_MARGIN = 30.0
PORTAL_MATCH_Y_TOL = 80.0
PORTAL_EDGE_COST = 1.5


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
    segments: list[tuple[float, float, float, float]] = []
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
            segments.append((x1, y1, x2, y2))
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
        "segments": segments,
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
            merged.append(dict(item, segments=list(item.get("segments") or [])))
            continue
        width_a = max(target["x_max"] - target["x_min"], 1e-6)
        width_b = max(item["x_max"] - item["x_min"], 1e-6)
        target["y"] = (target["y"] * width_a + item["y"] * width_b) / (width_a + width_b)
        target["x_min"] = min(target["x_min"], item["x_min"])
        target["x_max"] = max(target["x_max"], item["x_max"])
        target["y_min"] = min(target["y_min"], item["y_min"])
        target["y_max"] = max(target["y_max"], item["y_max"])
        target["segments"] = list(target.get("segments") or []) + list(item.get("segments") or [])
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


def _platform_y_at(node: dict[str, Any], x: float) -> float:
    """平台在指定 x 处的真实高度（用原始水平段插值，不拿整条链的 y 区间猜）。"""
    segments = node.get("segments") or []
    if not segments:
        return float(node.get("y", 0.0))
    clamped = min(max(float(x), float(node["x_min"])), float(node["x_max"]))
    interior: list[float] = []
    boundary: list[float] = []
    for x1, y1, x2, y2 in segments:
        lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
        if lo - 1e-6 <= clamped <= hi + 1e-6:
            if hi - lo <= 1e-6:
                continue
            ratio = (clamped - lo) / (hi - lo)
            ya, yb = (y1, y2) if x1 <= x2 else (y2, y1)
            y = ya + ratio * (yb - ya)
            if lo + 1e-6 < clamped < hi - 1e-6:
                interior.append(y)
            else:
                boundary.append(y)
    if interior:
        return sum(interior) / len(interior)
    if boundary:
        return min(boundary)
    best: tuple[float, float] | None = None
    for x1, y1, x2, y2 in segments:
        lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
        if clamped < lo:
            distance = lo - clamped
            y = y1 if x1 <= x2 else y2
        elif clamped > hi:
            distance = clamped - hi
            y = y2 if x1 <= x2 else y1
        else:
            continue
        if best is None or (distance, y) < best:
            best = (distance, y)
    return best[1] if best is not None else float(node.get("y", 0.0))


def _nearest_node(
    nodes: list[dict[str, Any]], x: float, target_y: float
) -> dict[str, Any] | None:
    """按 x 外扩 + 端点处真实高度匹配绳索端点平台，避免被整条坡的 y 区间误导。"""
    for margin, y_tolerance in ROPE_MATCH_ATTEMPTS:
        candidates: list[tuple[float, float, str, dict[str, Any]]] = []
        for node in nodes:
            if not (node["x_min"] - margin <= x <= node["x_max"] + margin):
                continue
            local_y = _platform_y_at(node, x)
            distance = abs(local_y - target_y)
            if distance <= y_tolerance:
                horizontal = max(node["x_min"] - x, x - node["x_max"], 0.0)
                candidates.append((distance, horizontal, str(node["node_id"]), node))
        if candidates:
            candidates.sort(key=lambda item: item[:3])
            return candidates[0][3]
    return None


def _build_edges(
    nodes: list[dict[str, Any]], ropes: list[tuple[float, float, float]]
) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    for index, (x, y_top, y_bottom) in enumerate(ropes):
        # 零长度/悬空绳索没有可站立端点，显式跳过（不猜测落点）
        if y_bottom - y_top < MIN_ROPE_LENGTH:
            continue
        bottom = _nearest_node(nodes, x, y_bottom)
        top = _nearest_node(nodes, x, y_top)
        if bottom is None or top is None or bottom is top:
            continue
        bottom_y = _platform_y_at(bottom, x)
        top_y = _platform_y_at(top, x)
        edges.append(
            {
                "edge_id": f"climb_{bottom['node_id']}_{top['node_id']}_{index}",
                "from_node": bottom["node_id"],
                "to_node": top["node_id"],
                "action": "climb_up",
                "edge_type": "climb_up",
                "trigger_x_min": round(x - 8.0, 2),
                "trigger_x_max": round(x + 8.0, 2),
                "target_x": round(x, 2),
                "base_cost": CLIMB_EDGE_COST,
                "takeoff_x": round(x, 2),
                "land_x": round(x, 2),
                "exit_y": round(bottom_y, 2),
                "land_y": round(top_y, 2),
            }
        )
    return edges


def _sample_xs(a: dict[str, Any], b: dict[str, Any]) -> list[float]:
    """在两平台 x 交集内取采样点：端点 + 段端点 + 等距加密。"""
    lo = max(float(a["x_min"]), float(b["x_min"]))
    hi = min(float(a["x_max"]), float(b["x_max"]))
    if hi - lo < 1.0:
        return []
    points: set[float] = {lo, hi}
    for node in (a, b):
        for x1, _y1, x2, _y2 in node.get("segments") or []:
            for x in (float(x1), float(x2)):
                if lo < x < hi:
                    points.add(x)
    ordered = sorted(points)
    dense = set(ordered)
    for i in range(len(ordered) - 1):
        x0, x1 = ordered[i], ordered[i + 1]
        if x1 - x0 > EDGE_SAMPLE_STEP:
            count = int((x1 - x0) // EDGE_SAMPLE_STEP)
            for k in range(1, count + 1):
                dense.add(x0 + (x1 - x0) * k / (count + 1))
    return sorted(dense)


def _valid_runs(xs: list[float], flags: list[bool]) -> list[tuple[float, float]]:
    runs: list[tuple[float, float]] = []
    start: float | None = None
    end: float | None = None
    for x, ok in zip(xs, flags):
        if ok:
            if start is None:
                start = x
            end = x
        elif start is not None:
            runs.append((start, float(end)))
            start = None
            end = None
    if start is not None:
        runs.append((start, float(end)))
    return runs


def _build_jump_edges(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """自动推导向上跳跃边（jump_up）：低平台跳到高平台，高度差在跳跃能力内。"""
    edges: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for lower in nodes:
        for upper in nodes:
            if lower is upper or not upper.get("pass_through", True):
                continue
            xs = _sample_xs(lower, upper)
            if not xs:
                continue
            flags: list[bool] = []
            for x in xs:
                rise = _platform_y_at(lower, x) - _platform_y_at(upper, x)
                flags.append(0.0 < rise <= MAX_JUMP_RISE)
            for run_lo, run_hi in _valid_runs(xs, flags):
                if run_hi - run_lo < MIN_JUMP_WIDTH:
                    continue
                # 跳跃区间贴着下层平台边缘时，把起跳点往平台内侧收（仍在重叠区间内），
                # 避免接近触发点时因黄点量化/惯性滑出平台边缘坠落
                edge_inset = min(12.0, (run_hi - run_lo) / 3.0)
                if run_lo <= float(lower["x_min"]) + 1.0:
                    target_x = run_hi - edge_inset
                elif run_hi >= float(lower["x_max"]) - 1.0:
                    target_x = run_lo + edge_inset
                else:
                    target_x = (run_lo + run_hi) / 2.0
                lower_y = _platform_y_at(lower, target_x)
                upper_y = _platform_y_at(upper, target_x)
                base_id = f"jump_{lower['node_id']}_{upper['node_id']}"
                counts[base_id] = counts.get(base_id, 0) + 1
                edge_id = base_id if counts[base_id] == 1 else f"{base_id}_{counts[base_id]}"
                edges.append(
                    {
                        "edge_id": edge_id,
                        "from_node": lower["node_id"],
                        "to_node": upper["node_id"],
                        "action": "jump_up",
                        "edge_type": "jump_up",
                        "trigger_x_min": round(max(run_lo, target_x - 4.0), 2),
                        "trigger_x_max": round(min(run_hi, target_x + 4.0), 2),
                        "target_x": round(target_x, 2),
                        "base_cost": JUMP_EDGE_COST,
                        "takeoff_x": round(target_x, 2),
                        "land_x": round(target_x, 2),
                        "exit_y": round(lower_y, 2),
                        "land_y": round(upper_y, 2),
                    }
                )
    edges.sort(key=lambda item: item["edge_id"])
    return edges


def _build_drop_edges(
    nodes: list[dict[str, Any]], ropes: list[tuple[float, float, float]] | None = None
) -> list[dict[str, Any]]:
    """自动推导穿透下跳边（drop_down）：只连到当前 x 正下方最近的平台。

    触发点会在可达区间内尽量避开绳索 x：站在绳索正下方按 down 会误抓绳索；
    区间内找不到远离绳索的点时退化为离绳索最远的点。
    """
    rope_xs = [float(x) for x, _yt, _yb in (ropes or [])]
    edges: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for upper in nodes:
        if not upper.get("pass_through", True):
            continue
        lo = float(upper["x_min"])
        hi = float(upper["x_max"])
        points: set[float] = {lo, hi}
        for node in nodes:
            for x1, _y1, x2, _y2 in node.get("segments") or []:
                for x in (float(x1), float(x2)):
                    if lo < x < hi:
                        points.add(x)
        ordered = sorted(points)
        dense = set(ordered)
        for i in range(len(ordered) - 1):
            x0, x1 = ordered[i], ordered[i + 1]
            if x1 - x0 > EDGE_SAMPLE_STEP:
                count = int((x1 - x0) // EDGE_SAMPLE_STEP)
                for k in range(1, count + 1):
                    dense.add(x0 + (x1 - x0) * k / (count + 1))
        xs = sorted(dense)
        chosen: list[tuple[dict[str, Any], float, float] | None] = []
        for x in xs:
            upper_y = _platform_y_at(upper, x)
            best: tuple[tuple[float, str], dict[str, Any], float, float] | None = None
            for lower in nodes:
                if lower is upper:
                    continue
                if x < lower["x_min"] or x > lower["x_max"]:
                    continue
                lower_y = _platform_y_at(lower, x)
                drop = lower_y - upper_y
                if drop <= 0.0 or drop > MAX_DROP_RISE:
                    continue
                key = (drop, str(lower["node_id"]))
                if best is None or key < best[0]:
                    best = (key, lower, lower_y, drop)
            chosen.append(None if best is None else (best[1], best[2], best[3]))
        index = 0
        while index < len(xs):
            current = chosen[index]
            if current is None:
                index += 1
                continue
            lower = current[0]
            start_index = index
            end_index = index
            while index + 1 < len(xs):
                nxt = chosen[index + 1]
                if nxt is None or nxt[0] is not lower:
                    break
                index += 1
                end_index = index
            run_lo = xs[start_index]
            run_hi = xs[end_index]
            if run_hi - run_lo >= MIN_DROP_WIDTH:
                center = (run_lo + run_hi) / 2.0
                target_x = center
                if rope_xs:
                    candidates = [run_lo + (run_hi - run_lo) * k / 16.0 for k in range(17)]
                    scored = [
                        (min(abs(x - rope_x) for rope_x in rope_xs), -abs(x - center), x)
                        for x in candidates
                    ]
                    best_clearance, _, best_x = max(scored)
                    if best_clearance < DROP_ROPE_CLEARANCE:
                        target_x = best_x
                    else:
                        # 清除区间内绳索影响：优先取离中心最近且满足净空要求的位置
                        safe = [item for item in scored if item[0] >= DROP_ROPE_CLEARANCE]
                        target_x = max(safe, key=lambda item: (item[1], item[0]))[2]
                upper_y = _platform_y_at(upper, target_x)
                lower_y = _platform_y_at(lower, target_x)
                half = min(DROP_TRIGGER_HALF_WIDTH, max(0.0, (run_hi - run_lo) / 2.0))
                trigger_lo = max(run_lo, target_x - half)
                trigger_hi = min(run_hi, target_x + half)
                base_id = f"drop_{upper['node_id']}_{lower['node_id']}"
                counts[base_id] = counts.get(base_id, 0) + 1
                edge_id = base_id if counts[base_id] == 1 else f"{base_id}_{counts[base_id]}"
                edges.append(
                    {
                        "edge_id": edge_id,
                        "from_node": upper["node_id"],
                        "to_node": lower["node_id"],
                        "action": "drop_down",
                        "edge_type": "drop_down",
                        "trigger_x_min": round(trigger_lo, 2),
                        "trigger_x_max": round(trigger_hi, 2),
                        "target_x": round(target_x, 2),
                        "base_cost": DROP_EDGE_COST,
                        "takeoff_x": round(target_x, 2),
                        "land_x": round(target_x, 2),
                        "exit_y": round(upper_y, 2),
                        "land_y": round(lower_y, 2),
                    }
                )
            index += 1
    edges.sort(key=lambda item: item["edge_id"])
    return edges


def _jump_safe_horizontal_reach(rise: float) -> float:
    """给定落点相对起跳点的高度差 rise，按物理模型估算安全横向跳跃距离。"""
    import math

    metrics = _JUMP_METRICS
    apex = metrics.apex_height
    if rise > apex:
        return 0.0
    discriminant = metrics.jump_speed * metrics.jump_speed - 2.0 * metrics.gravity * rise
    if discriminant < 0.0:
        return 0.0
    airtime = (metrics.jump_speed + math.sqrt(discriminant)) / metrics.gravity
    # 0.75 安全系数：实测起跳/落点存在约一格读数滞后与加速过程，理论极限距离不可直接用满
    return metrics.move_speed * airtime * 0.75


def _build_across_edges(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """推导相邻平台之间的横向移动边：连续边界走边（walk）+ 跨空隙跳跃边（jump_across）。

    仅处理水平间隔 ≤ MAX_ACROSS_GAP 或重叠宽度 < MIN_OVERLAP_FOR_JUMP 的相邻平台；
    重叠较宽的平台交给 _build_jump_edges / _build_drop_edges，避免重复建边。
    """
    edges: list[dict[str, Any]] = []
    for a in nodes:
        for b in nodes:
            if a is b:
                continue
            overlap_tiny = False
            if a["x_max"] < b["x_min"]:
                gap = b["x_min"] - a["x_max"]
                direction = "right"
                boundary_a = a["x_max"]
                boundary_b = b["x_min"]
            elif b["x_max"] < a["x_min"]:
                gap = a["x_min"] - b["x_max"]
                direction = "left"
                boundary_a = a["x_min"]
                boundary_b = b["x_max"]
            else:
                overlap = min(a["x_max"], b["x_max"]) - max(a["x_min"], b["x_min"])
                # 一方被另一方横向完全包含：两者之间没有真实跨越，交给 jump/drop 建边。
                # 之前这里照样按 a.x_max / b.x_min 硬拉起落点，窄平台落在大平台内部时会
                # 生成 -1648 / -2768px 这类假大跨距 jump_across。
                if (b["x_min"] >= a["x_min"] and b["x_max"] <= a["x_max"]) or (
                    a["x_min"] >= b["x_min"] and a["x_max"] <= b["x_max"]
                ):
                    continue
                if overlap >= MIN_OVERLAP_FOR_JUMP:
                    continue
                gap = 0.0
                direction = "right" if b["x_min"] >= a["x_min"] else "left"
                boundary_a = boundary_b = (max(a["x_min"], b["x_min"]) + min(a["x_max"], b["x_max"])) / 2.0
                overlap_tiny = True
            if gap > MAX_ACROSS_GAP:
                continue
            ya = _platform_y_at(a, boundary_a)
            yb = _platform_y_at(b, boundary_b)
            rise = ya - yb
            if gap <= WALK_GAP_TOL and abs(rise) <= WALK_Y_TOL:
                edges.append(
                    {
                        "edge_id": f"walk_{a['node_id']}_{b['node_id']}",
                        "from_node": a["node_id"],
                        "to_node": b["node_id"],
                        "action": "walk",
                        "edge_type": "walk",
                        "trigger_x_min": round(boundary_a - 6.0, 2),
                        "trigger_x_max": round(boundary_a + 6.0, 2),
                        "target_x": round(boundary_b, 2),
                        "base_cost": WALK_EDGE_COST,
                        "takeoff_x": round(boundary_a, 2),
                        "land_x": round(boundary_b, 2),
                        "exit_y": round(ya, 2),
                        "land_y": round(yb, 2),
                    }
                )
                continue
            if rise > MAX_JUMP_RISE or rise < -MAX_ACROSS_DROP:
                continue
            width_a = float(a["x_max"]) - float(a["x_min"])
            width_b = float(b["x_max"]) - float(b["x_min"])
            margin_a = min(ACROSS_TAKEOFF_MARGIN, width_a / 4.0)
            margin_b = min(ACROSS_LAND_MARGIN, width_b / 4.0)
            reach = _jump_safe_horizontal_reach(rise)
            avail = max(0.0, reach - gap)
            if margin_a + margin_b > avail:
                half = avail / 2.0
                margin_a = min(margin_a, half)
                margin_b = min(margin_b, half)
            if direction == "right":
                takeoff_x = min(float(a["x_max"]), float(a["x_max"]) - margin_a)
                land_x = max(float(b["x_min"]), float(b["x_min"]) + margin_b)
                runway_start = max(
                    float(a["x_min"]) + ACROSS_RUNWAY_EDGE_MARGIN,
                    takeoff_x - ACROSS_RUNWAY_PX,
                )
                runway_start = min(runway_start, takeoff_x - 4.0)
            else:
                takeoff_x = max(float(a["x_min"]), float(a["x_min"]) + margin_a)
                land_x = min(float(b["x_max"]), float(b["x_max"]) - margin_b)
                runway_start = min(
                    float(a["x_max"]) - ACROSS_RUNWAY_EDGE_MARGIN,
                    takeoff_x + ACROSS_RUNWAY_PX,
                )
                runway_start = max(runway_start, takeoff_x + 4.0)
            if overlap_tiny:
                # 仅有少量重叠：起跳/落点必须落在重叠边界上，不能拉到两块平台远端
                takeoff_x = float(boundary_a)
                land_x = float(boundary_b)
                if direction == "right":
                    runway_start = max(
                        float(a["x_min"]) + ACROSS_RUNWAY_EDGE_MARGIN,
                        min(float(a["x_max"]), takeoff_x - ACROSS_RUNWAY_PX),
                    )
                    runway_start = min(runway_start, takeoff_x - 4.0)
                else:
                    runway_start = min(
                        float(a["x_max"]) - ACROSS_RUNWAY_EDGE_MARGIN,
                        max(float(a["x_min"]), takeoff_x + ACROSS_RUNWAY_PX),
                    )
                    runway_start = max(runway_start, takeoff_x + 4.0)
            # 物理跨距护栏：起跳点到落点的横向距离不得超过该落差下的安全可达距离
            span = abs(float(land_x) - float(takeoff_x))
            span_limit = max(reach, MAX_ACROSS_GAP) + MAX_ACROSS_SPAN_TOL_PX
            if span > span_limit:
                logger.debug(
                    "跳过超物理跨距的 jump_across：%s→%s span=%.1f > %.1f（rise=%.1f）",
                    a["node_id"],
                    b["node_id"],
                    span,
                    span_limit,
                    rise,
                )
                continue
            trigger_lo = max(float(a["x_min"]), runway_start - ROPE_TRIGGER_HALF_WIDTH)
            trigger_hi = min(float(a["x_max"]), runway_start + ROPE_TRIGGER_HALF_WIDTH)
            edges.append(
                {
                    "edge_id": f"across_{a['node_id']}_{b['node_id']}_{direction}",
                    "from_node": a["node_id"],
                    "to_node": b["node_id"],
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": round(trigger_lo, 2),
                    "trigger_x_max": round(trigger_hi, 2),
                    "target_x": round(takeoff_x, 2),
                    "base_cost": ACROSS_EDGE_COST,
                    "takeoff_x": round(takeoff_x, 2),
                    "land_x": round(land_x, 2),
                    "exit_y": round(ya, 2),
                    "land_y": round(yb, 2),
                }
            )
    edges.sort(key=lambda item: item["edge_id"])
    return edges


def _nearest_portal_node(
    nodes: list[dict[str, Any]], x: float, y: float
) -> tuple[dict[str, Any], float] | None:
    """按小地图同源坐标匹配传送门所在平台；超容差返回 None，不猜坐标。"""
    best: tuple[float, str, dict[str, Any], float] | None = None
    for node in nodes:
        if not (node["x_min"] - PORTAL_MATCH_MARGIN <= x <= node["x_max"] + PORTAL_MATCH_MARGIN):
            continue
        local_y = _platform_y_at(node, x)
        distance = abs(local_y - y)
        if distance > PORTAL_MATCH_Y_TOL:
            continue
        key = (distance, str(node["node_id"]))
        if best is None or key < best[:2]:
            best = (distance, str(node["node_id"]), node, local_y)
    if best is None:
        return None
    return best[2], best[3]


def _build_portal_edges(
    props: dict[str, Any], nodes: list[dict[str, Any]], map_id: str
) -> list[dict[str, Any]]:
    """提取同地图传送门（pt=10 且 tm 指向本图），为每个门生成 portal 边。

    不跨地图传送门（tm != 本图）、脚本门、pt=1/2/6/7 一律不建边。
    """
    portal_node = props.get("portal")
    if not isinstance(portal_node, dict):
        return []
    portals: dict[str, dict[str, Any]] = {}
    for item in portal_node.get("properties", []) or []:
        values = _sub_values(item)
        if values.get("x") is None or values.get("y") is None:
            continue
        if values.get("pt") != 10:
            continue
        if str(values.get("tm")) != str(map_id):
            continue
        name = str(values.get("pn") or "").strip()
        if not name:
            continue
        portals[name] = values
    edges: list[dict[str, Any]] = []
    for name, values in sorted(portals.items()):
        target_name = str(values.get("tn") or "").strip()
        target = portals.get(target_name)
        if target is None:
            logger.warning("传送门 %s 的目标 %s 不在本图 pt10 列表中，跳过建边", name, target_name)
            continue
        x = float(values["x"])
        y = float(values["y"])
        tx = float(target["x"])
        ty = float(target["y"])
        source_match = _nearest_portal_node(nodes, x, y)
        target_match = _nearest_portal_node(nodes, tx, ty)
        if source_match is None or target_match is None:
            logger.warning("传送门 %s→%s 未能匹配到平台，跳过建边", name, target_name)
            continue
        source_node, source_y = source_match
        target_node, target_y = target_match
        edges.append(
            {
                "edge_id": f"portal_{name}_{target_name}",
                "from_node": source_node["node_id"],
                "to_node": target_node["node_id"],
                "action": "portal",
                "edge_type": "portal",
                "trigger_x_min": round(x - 10.0, 2),
                "trigger_x_max": round(x + 10.0, 2),
                "target_x": round(x, 2),
                "base_cost": PORTAL_EDGE_COST,
                "takeoff_x": round(x, 2),
                "land_x": round(tx, 2),
                "exit_y": round(source_y, 2),
                "land_y": round(target_y, 2),
            }
        )
    edges.sort(key=lambda item: item["edge_id"])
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
        # 原始水平段几何：供离线推导边和运行时 locate_node 按 x 精确吸附高度
        node["segments"] = [
            [round(float(x1), 2), round(float(y1), 2), round(float(x2), 2), round(float(y2), 2)]
            for x1, y1, x2, y2 in (item.get("segments") or [])
        ]
        nodes.append(node)
    # 最低平台（y 最大）作为出生/连通性锚点，与 tools/calibrate_map.py 一致
    spawn_index = max(range(len(nodes)), key=lambda idx: (nodes[idx]["y"], -idx))
    nodes[spawn_index]["spawn"] = True

    ropes = _extract_ropes(props)
    edges = (
        _build_edges(nodes, ropes)
        + _build_jump_edges(nodes)
        + _build_drop_edges(nodes, ropes)
        + _build_across_edges(nodes)
        + _build_portal_edges(props, nodes, mid)
    )
    # 上爬绳索一律采用「先走到平台上的侧向起跳点，再朝绳索跑跳抓绳」：
    # 起跳点尽量取距绳 ROPE_JUMP_STANDOFF_PX（弧顶档 + 一格读数滞后），
    # 且必须落在出发平台内；平台太窄或绳索在平台外侧时，夹到平台内侧最近可用点。
    # target_x / land_x 仍保留绳索真实 x，供执行层判断起跳方向、抓绳横向容差与爬绳完成。
    node_by_id = {str(node["node_id"]): node for node in nodes}
    for edge in edges:
        if edge.get("action") != "climb_up":
            continue
        from_node = node_by_id.get(str(edge.get("from_node")))
        if from_node is None:
            continue
        rope_x = float(edge["target_x"])
        x_min = float(from_node["x_min"])
        x_max = float(from_node["x_max"])
        width = x_max - x_min
        margin = min(ROPE_STANDOFF_EDGE_MARGIN, max(0.0, width / 4.0))
        lo = x_min + margin
        hi = x_max - margin
        safety = min(2.0, max(0.0, width / 4.0))
        jump_lo = x_min + safety
        jump_hi = x_max - safety
        if rope_x < x_min or rope_x > x_max:
            # 越界绳索：起跳点必须离平台边缘足够远，避免提前走出平台坠落；
            # 绳索离得越远，起跳点越贴近边缘以限制横向跳跃跨度。
            gap_out = x_min - rope_x if rope_x < x_min else rope_x - x_max
            edge_margin = min(16.0, max(4.0, 50.0 - gap_out))
            if rope_x < x_min:
                jump_lo = x_min + edge_margin
            else:
                jump_hi = x_max - edge_margin
        chosen: tuple[float, float, str] | None = None
        for jump_dir in ("right", "left"):
            sign = 1.0 if jump_dir == "right" else -1.0
            ideal_jump_x = rope_x - sign * ROPE_JUMP_TRIGGER_DIST
            jump_x = max(jump_lo, min(jump_hi, ideal_jump_x))
            start_x = max(lo, min(hi, jump_x - sign * ROPE_RUNWAY_PX))
            if jump_dir == "right":
                ok = start_x < jump_x and jump_x < rope_x - 1.0
            else:
                ok = start_x > jump_x and jump_x > rope_x + 1.0
            if ok and abs(rope_x - jump_x) <= ROPE_JUMP_MAX_DIST:
                chosen = (start_x, jump_x, jump_dir)
                break
        if chosen is None:
            jump_dir = "right" if rope_x >= (x_min + x_max) / 2.0 else "left"
            sign = 1.0 if jump_dir == "right" else -1.0
            jump_x = max(jump_lo, min(jump_hi, rope_x - sign * ROPE_JUMP_TRIGGER_DIST))
            start_x = max(lo, min(hi, jump_x - sign * ROPE_RUNWAY_PX))
            chosen = (start_x, jump_x, jump_dir)
        stand_x, jump_x, jump_dir = chosen
        edge["trigger_x_min"] = round(max(x_min, stand_x - ROPE_TRIGGER_HALF_WIDTH), 2)
        edge["trigger_x_max"] = round(min(x_max, stand_x + ROPE_TRIGGER_HALF_WIDTH), 2)
        edge["takeoff_x"] = round(jump_x, 2)
        edge["land_x"] = round(rope_x, 2)
        if rope_x < x_min or rope_x > x_max:
            logger.info(
                "边 %s 的绳索 x=%.1f 位于出发平台 %s [%.1f, %.1f] 外侧：助跑点 %.1f、起跳点 %.1f，朝 %s 跑跳抓绳",
                edge["edge_id"],
                rope_x,
                edge["from_node"],
                x_min,
                x_max,
                stand_x,
                jump_x,
                jump_dir,
            )
    edges.sort(key=lambda item: item["edge_id"])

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

    mob_ids = _extract_mob_ids(props)
    if mob_ids:
        data["mobs"] = mob_ids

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


def _extract_mob_ids(props: dict[str, Any]) -> list[str]:
    """从 life 节点提取本地图会出现的怪物 ID（去前导零，去重排序）。"""
    life = props.get("life")
    if not isinstance(life, dict):
        return []
    ids: set[str] = set()
    for entry in _children(life).values():
        values = _sub_values(entry)
        if str(values.get("type") or "").strip() != "m":
            continue
        raw_id = str(values.get("id") or "").strip()
        if not raw_id:
            continue
        try:
            ids.add(str(int(raw_id)))
        except ValueError:
            ids.add(raw_id)
    return sorted(ids)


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
        "marker_offset_x": PLAYER_MARKER_OFFSET_X,
        "marker_offset_y": PLAYER_MARKER_OFFSET_Y,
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
