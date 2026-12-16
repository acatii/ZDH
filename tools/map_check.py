"""地图连通性自检 CLI：把"掉下去上不来/到不了"在开跑前查出来。

用法示例：
    python tools/map_check.py --map maps/default_map.json
    python tools/map_check.py --map maps/my_map.json --override maps/map_override.json
    python tools/map_check.py --map maps/my_map.json --json

退出码：
    0  通过（允许有 WARNING，仅打印提示）
    1  存在 ERROR（阻断，必须修图或补 override）
    2  地图/override 文件缺失或 JSON 非法（连校验都无法进行）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许按文档直接 `python tools/map_check.py` 运行（脚本目录不在 sys.path 根上）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spatial.topology import ConnectivityReport, MapTopology


def check_map(
    map_path: str | Path, override_path: str | Path | None = None
) -> tuple[MapTopology, ConnectivityReport]:
    """加载地图（可叠加 override）并返回（拓扑, 连通性报告）。"""
    topology = MapTopology.from_files(
        str(map_path), str(override_path) if override_path else None
    )
    return topology, topology.validate_connectivity()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="地图连通性自检（Tarjan SCC + 正反向可达）")
    parser.add_argument("--map", required=True, help="地图 JSON 路径，如 maps/default_map.json")
    parser.add_argument("--override", default=None, help="可选 map_override.json 路径")
    parser.add_argument("--json", action="store_true", help="以 JSON 打印结果，便于脚本消费")
    args = parser.parse_args(argv)

    try:
        topology, report = check_map(args.map, args.override)
    except FileNotFoundError as exc:
        print(f"[ERROR] 文件不存在：{exc}", file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(f"[ERROR] 地图加载失败：{exc}", file=sys.stderr)
        return 2

    if args.json:
        payload = {
            "map_id": report.map_id,
            "ok": report.ok,
            "spawn_node_id": report.spawn_node_id,
            "sccs": [list(comp) for comp in report.sccs],
            "issues": [
                {
                    "level": issue.level,
                    "code": issue.code,
                    "message": issue.message,
                    "node_ids": list(issue.node_ids),
                    "edge_ids": list(issue.edge_ids),
                }
                for issue in report.issues
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"地图 {report.map_id}：{len(topology.nodes)} 个平台 / "
            f"{len(topology.edges)} 条边 / SCC={len(report.sccs)} / "
            f"锚点={report.spawn_node_id}"
        )
        print(report.format_issues())
        if not report.issues:
            print("连通性自检通过：无 ERROR、无 WARNING。")

    if report.errors:
        print(
            f"连通性自检失败：{len(report.errors)} 个 ERROR（会阻断 run_bot 启动）",
            file=sys.stderr,
        )
        return 1
    if report.warnings:
        print(f"连通性自检通过，但有 {len(report.warnings)} 个 WARNING（请留意日志）")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工入口
    raise SystemExit(main())
