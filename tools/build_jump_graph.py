"""离线计算地图跳跃可达图：起点/落点/顶点/跨度/可达性/遮挡。

用途：
1. 为巡游与后续多地图的可达性判断提供统一数据源；
2. 校验现有 jump_up / jump_across 边是否落在物理可达范围内；
3. 发现"地图几何与真实平台不符"的疑似缺段（例如平台上方悬空的索桥）。

输出示例：maps/ws/<map_id>_jump_graph.json
"""

import argparse
import json
import math
import sys
from pathlib import Path

#: 允许直接以脚本方式运行（python tools/build_jump_graph.py）
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from spatial.jump_model import (
    DEFAULT_GRAVITY,
    DEFAULT_JUMP_SAFETY,
    DEFAULT_JUMP_SPEED,
    DEFAULT_WALK_SPEED,
)
from spatial.topology import MapTopology

#: 上升上限：v0^2 / (2g)
MAX_RISE = DEFAULT_JUMP_SPEED**2 / (2.0 * DEFAULT_GRAVITY)
#: 落点上方多高范围内出现平台即视为"顶头遮挡"
OVERHEAD_CHECK_RISE = 80.0
OVERHEAD_CLEARANCE = 6.0


def jump_airtime(rise: float) -> float:
    """给定竖直位移（向下为正、向上为负）计算滞空时间。"""
    disc = DEFAULT_JUMP_SPEED**2 + 2.0 * DEFAULT_GRAVITY * rise
    if disc < 0.0:
        return 0.0
    return (DEFAULT_JUMP_SPEED + math.sqrt(disc)) / DEFAULT_GRAVITY


def horizontal_reach(rise: float) -> float:
    """给定竖直位移计算安全水平可达距离。"""
    return DEFAULT_WALK_SPEED * jump_airtime(rise) * DEFAULT_JUMP_SAFETY


def _collect_segments(topology: MapTopology):
    segments = []
    for node in topology.nodes:
        for x1, y1, x2, y2 in node.segments:
            segments.append(
                {
                    "node_id": node.node_id,
                    "x1": float(x1),
                    "y1": float(y1),
                    "x2": float(x2),
                    "y2": float(y2),
                    "left": min(float(x1), float(x2)),
                    "right": max(float(x1), float(x2)),
                }
            )
    return segments


def _overhead_blocked(segments, land_x: float, land_y: float):
    """落点上方是否被其它平台挡住（挡住则跳不上去）。"""
    for seg in segments:
        if not (seg["left"] - 4.0 <= land_x <= seg["right"] + 4.0):
            continue
        seg_y = min(seg["y1"], seg["y2"])
        if land_y - OVERHEAD_CHECK_RISE <= seg_y <= land_y - OVERHEAD_CLEARANCE:
            return seg["node_id"]
    return None


def _evaluate(segments, source, land_x: float, land_y: float, max_dy: float = 1100.0):
    """评估从 source 段端点跳到 (land_x, land_y) 是否可行。

    上升受最大跳跃高度限制；下落只受滞空/安全水平距离限制。
    """
    rise = land_y - source["y_ref"]
    dx = abs(land_x - source["x_ref"])
    if rise < 0.0 and -rise > MAX_RISE:
        return None
    if rise > max_dy:
        return None
    airtime = jump_airtime(rise)
    reach = horizontal_reach(rise)
    # 只有明显向上跳时才可能被上方平台顶住；同高/下落跨跳不受头顶平台影响
    blocked = _overhead_blocked(segments, land_x, land_y) if rise < -16.0 else None
    return {
        "dx": round(dx, 1),
        "dy": round(rise, 1),
        "airtime": round(airtime, 3),
        "max_reach": round(reach, 1),
        "reachable": dx <= reach,
        "apex_y": round(source["y_ref"] - MAX_RISE, 1),
        "blocked_by": blocked,
    }


def build_jump_graph(
    topology: MapTopology,
    *,
    max_dx: float = 420.0,
    max_dy: float = 1100.0,
) -> dict:
    """计算全图跳跃可达图。

    对每个平台段的两端各尝试左右两方向，只评估 max_dx/max_dy 邻域内的目标段，
    避免 O(n^2) 爆炸。
    """
    segments = _collect_segments(topology)
    best: dict[tuple[str, str, str], dict] = {}
    for source in segments:
        for direction, start_x in (("left", source["left"]), ("right", source["right"])):
            source_point = {
                "x_ref": start_x,
                "y_ref": source["y1"] if direction == "left" else source["y2"],
            }
            for target in segments:
                if target is source:
                    continue
                if target["node_id"] == source["node_id"]:
                    continue
                land_x = target["left"] if direction == "right" else target["right"]
                land_y = target["y1"] if direction == "right" else target["y2"]
                if abs(land_x - start_x) > max_dx:
                    continue
                if abs(land_y - source_point["y_ref"]) > max_dy:
                    continue
                result = _evaluate(segments, source_point, land_x, land_y)
                if result is None:
                    continue
                if result["blocked_by"] is not None:
                    result["reachable"] = False
                record = {
                    "from_node": source["node_id"],
                    "from_x": round(start_x, 1),
                    "from_y": round(source_point["y_ref"], 1),
                    "to_node": target["node_id"],
                    "to_x": round(land_x, 1),
                    "to_y": round(land_y, 1),
                    "direction": direction,
                    **result,
                }
                # 同一 (起点节点, 方向, 落点节点) 只保留最优候选，控制文件体积
                key = (source["node_id"], direction, target["node_id"])
                prev = best.get(key)
                if prev is None or (record["reachable"], -record["dx"]) > (
                    prev["reachable"],
                    -prev["dx"],
                ):
                    best[key] = record
    jumps = list(best.values())
    reachable_count = sum(1 for jump in jumps if jump["reachable"])
    return {
        "map_id": topology.map_id,
        "metrics": {
            "walk_speed": DEFAULT_WALK_SPEED,
            "jump_speed": DEFAULT_JUMP_SPEED,
            "gravity": DEFAULT_GRAVITY,
            "safety": DEFAULT_JUMP_SAFETY,
            "max_rise": round(MAX_RISE, 1),
        },
        "summary": {
            "segments": len(segments),
            "candidates": len(jumps),
            "reachable": reachable_count,
        },
        "jumps": jumps,
    }


def verify_existing_edges(topology: MapTopology) -> list[dict]:
    """按边自身的起跳点/落点校验物理可达性，输出疑似几何错误的边。"""
    segments = _collect_segments(topology)
    problems = []
    for edge in topology.edges:
        if edge.action not in ("jump_up", "jump_across"):
            continue
        takeoff_x = edge.takeoff_x if edge.takeoff_x is not None else edge.target_x
        land_x = edge.land_x if edge.land_x is not None else edge.target_x
        if takeoff_x is None or land_x is None:
            continue
        if edge.exit_y is None or edge.land_y is None:
            continue
        source_point = {"x_ref": float(takeoff_x), "y_ref": float(edge.exit_y)}
        result = _evaluate(segments, source_point, float(land_x), float(edge.land_y))
        if result is None:
            problems.append(
                {
                    "edge_id": edge.edge_id,
                    "reason": "out_of_model_range",
                    "dy": round(float(edge.land_y) - float(edge.exit_y), 1),
                }
            )
        elif result["blocked_by"] is not None:
            problems.append(
                {
                    "edge_id": edge.edge_id,
                    "reason": "overhead_blocked",
                    "blocked_by": result["blocked_by"],
                }
            )
        elif not result["reachable"]:
            problems.append(
                {
                    "edge_id": edge.edge_id,
                    "reason": "unreachable",
                    "dx": result["dx"],
                    "max_reach": result["max_reach"],
                }
            )
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description="计算地图跳跃可达图")
    parser.add_argument("--map", required=True, help="地图 JSON 路径")
    parser.add_argument("--output", default=None, help="输出 JSON 路径")
    parser.add_argument("--verify-edges", action="store_true", help="校验现有跳跃边")
    args = parser.parse_args()

    map_path = Path(args.map)
    topology = MapTopology.from_json_file(map_path)
    graph = build_jump_graph(topology)
    output = Path(args.output) if args.output else map_path.with_name(
        f"{map_path.stem}_jump_graph.json"
    )
    output.write_text(json.dumps(graph, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = graph["summary"]
    print(
        f"跳跃可达图已生成：{output}（段={summary['segments']} "
        f"候选={summary['candidates']} 可达={summary['reachable']}）"
    )
    if args.verify_edges:
        problems = verify_existing_edges(topology)
        print(f"现有跳跃边校验：{len(problems)} 条异常")
        for item in problems[:20]:
            print("  ", item)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
