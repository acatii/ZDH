"""把 WingsMS 解包地图转换成项目地图 JSON（离线工具，不参与实时主循环）。

用法示例：
    python tools/import_ws_map.py --map-id 104040000
    python tools/import_ws_map.py --map-id 104040000 --ws-root "E:\\AI\\WS解包"
    python tools/import_ws_map.py --all
    python tools/import_ws_map.py --all --only-with-minimap

生成结果：
    maps/ws/<9位地图ID>.json
    maps/ws/minimap/<9位地图ID>.png

转换规则：
    - foothold 链合并成平台节点（x_min/x_max/y），最低平台标 spawn；
    - ladderRope 生成 climb_up 边；auto_derive_drops 自动补下跳边；
    - 仍连不上的平台显式标 decoration，避免启动时被连通性 ERROR 阻断；
    - miniMap 字段 + 解包小地图 PNG 生成 calibration（小地图像素 → 世界坐标）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许按文档直接 `python tools/import_ws_map.py` 运行（脚本目录不在 sys.path 根上）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from spatial.ws_map_import import (  # noqa: E402
    DEFAULT_IMPORT_DIR,
    DEFAULT_WS_ROOT,
    find_minimap_source,
    import_ws_map,
    iter_all_map_ids,
    normalize_map_id,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把 WingsMS 解包地图转换成项目地图 JSON（maps/ws/<地图ID>.json）"
    )
    parser.add_argument("--map-id", default=None, help="单张地图 ID（数字，自动补零到 9 位）")
    parser.add_argument("--all", action="store_true", help="批量转换解包目录里的全部地图")
    parser.add_argument(
        "--only-with-minimap",
        action="store_true",
        help="与 --all 搭配：只转换有解包小地图 PNG 的地图",
    )
    parser.add_argument(
        "--ws-root",
        default=str(DEFAULT_WS_ROOT),
        help=f"解包根目录（默认 {DEFAULT_WS_ROOT}）",
    )
    parser.add_argument(
        "--output-dir",
        default=str(DEFAULT_IMPORT_DIR),
        help=f"输出目录（默认 {DEFAULT_IMPORT_DIR}）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if bool(args.map_id) == bool(args.all):
        parser.error("必须且只能指定 --map-id 或 --all 之一")
    ws_root = Path(args.ws_root)
    output_dir = Path(args.output_dir)
    if not ws_root.is_dir():
        print(f"解包目录不存在：{ws_root}", file=sys.stderr)
        return 2

    if args.map_id:
        try:
            path = import_ws_map(ws_root, args.map_id, output_dir)
        except (FileNotFoundError, ValueError) as exc:
            print(f"转换失败：{exc}", file=sys.stderr)
            return 1
        print(f"已生成：{path}")
        return 0

    try:
        map_ids = iter_all_map_ids(ws_root)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.only_with_minimap:
        map_ids = [mid for mid in map_ids if find_minimap_source(ws_root, mid) is not None]
    total = len(map_ids)
    converted = 0
    failed: list[tuple[str, str]] = []
    for index, mid in enumerate(map_ids, start=1):
        try:
            import_ws_map(ws_root, mid, output_dir)
            converted += 1
        except (FileNotFoundError, ValueError, OSError) as exc:
            failed.append((mid, str(exc)))
        if index % 200 == 0 or index == total:
            print(f"进度 {index}/{total}：成功 {converted}，失败 {len(failed)}", flush=True)
    if failed:
        print(f"失败 {len(failed)} 张，前 20 条：")
        for mid, reason in failed[:20]:
            print(f"  {mid}: {reason}")
    print(f"完成：成功 {converted} 张，输出目录 {output_dir}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
