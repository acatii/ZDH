"""把地图渲染成可视化图片，便于人工比对"识别到的平台"与"真实小地图纹理"。

用法：
    python tools/render_map_visual.py --map maps/ws/101000000.json

输出（默认 reports/map_visual/<map_id>/）：
- overview.png   全图总览
- tile_XX.png    按纵向分块的原分辨率细节图（含坐标网格与要素标注）
- missing_report.json  底图有纹理但附近没有平台段的候选缺失区域（粗略提示）
"""

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FONT_PATH = r"C:\Windows\Fonts\msyh.ttc"
COLOR_BG = (16, 20, 26)
COLOR_PLATFORM = (0, 255, 120)
COLOR_NODE_TEXT = (255, 235, 60)
COLOR_ROPE = (255, 140, 0)
COLOR_PORTAL = (60, 190, 255)
COLOR_GRID_MINOR = (52, 60, 70)
COLOR_GRID_MAJOR = (96, 108, 124)
COLOR_GRID_TEXT = (170, 180, 190)
COLOR_MARK = (255, 60, 60)


def world_to_pixel(wx: float, wy: float, *, origin_x: float, origin_y: float, scale: float):
    """世界坐标 → 图像像素坐标（y 轴同向向下）。"""
    return ((wx - origin_x) * scale, (wy - origin_y) * scale)


def load_minimap_base(minimap_path: Path, world_w: int, world_h: int) -> Image.Image:
    """把小地图 PNG 放大到世界尺寸，作为对照底图。"""
    raw = cv2.imread(str(minimap_path), cv2.IMREAD_UNCHANGED)
    if raw is None:
        return Image.new("RGB", (world_w, world_h), COLOR_BG)
    if raw.ndim == 2:
        raw = cv2.cvtColor(raw, cv2.COLOR_GRAY2BGR)
    if raw.shape[2] == 4:
        alpha = raw[:, :, 3:4].astype("float32") / 255.0
        raw = (raw[:, :, :3].astype("float32") * alpha + 10.0 * (1 - alpha)).astype("uint8")
    # 提高对比度，方便与绿色平台线区分
    raw = cv2.convertScaleAbs(raw, alpha=1.25, beta=10)
    resized = cv2.resize(raw, (world_w, world_h), interpolation=cv2.INTER_NEAREST)
    return Image.fromarray(cv2.cvtColor(resized, cv2.COLOR_BGR2RGB))


def _draw_grid(draw: ImageDraw.ImageDraw, font, origin_x, origin_y, world_w, world_h,
               step=500, major=1000):
    for wx in range(int(origin_x // step * step), int(origin_x + world_w) + step, step):
        px = wx - origin_x
        is_major = wx % major == 0
        draw.line([(px, 0), (px, world_h)], fill=COLOR_GRID_MAJOR if is_major else COLOR_GRID_MINOR, width=2 if is_major else 1)
        if is_major:
            draw.text((px + 3, 3), f"x={wx}", font=font, fill=COLOR_GRID_TEXT)
    for wy in range(int(origin_y // step * step), int(origin_y + world_h) + step, step):
        py = wy - origin_y
        is_major = wy % major == 0
        draw.line([(0, py), (world_w, py)], fill=COLOR_GRID_MAJOR if is_major else COLOR_GRID_MINOR, width=2 if is_major else 1)
        if is_major:
            draw.text((3, py + 2), f"y={wy}", font=font, fill=COLOR_GRID_TEXT)


def render(map_path: Path, out_dir: Path, tile_world_h: int = 1200, overview_scale: float = 0.28,
           mark_points: list[tuple[float, float, str]] | None = None) -> dict:
    data = json.loads(map_path.read_text(encoding="utf-8"))
    cal = data["calibration"]
    x0, y0, x1, y1 = (float(v) for v in cal["bounds"])
    world_w, world_h = int(round(x1 - x0)), int(round(y1 - y0))
    map_id = str(data.get("map_id", map_path.stem))

    minimap_path = map_path.parent / "minimap" / f"{map_id}.png"
    canvas = load_minimap_base(minimap_path, world_w, world_h).convert("RGB")
    draw = ImageDraw.Draw(canvas)
    font_node = ImageFont.truetype(FONT_PATH, 18)
    font_small = ImageFont.truetype(FONT_PATH, 15)
    font_grid = ImageFont.truetype(FONT_PATH, 14)

    _draw_grid(draw, font_grid, x0, y0, world_w, world_h)

    nodes = data.get("nodes", [])
    # 平台段
    for node in nodes:
        pts = []
        for seg in node.get("segments", []):
            sx1, sy1, sx2, sy2 = (float(v) for v in seg)
            a = world_to_pixel(sx1, sy1, origin_x=x0, origin_y=y0, scale=1.0)
            b = world_to_pixel(sx2, sy2, origin_x=x0, origin_y=y0, scale=1.0)
            draw.line([a, b], fill=COLOR_PLATFORM, width=4)
            pts.append(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
        if pts:
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            draw.text((cx + 4, cy - 20), node["node_id"], font=font_node, fill=COLOR_NODE_TEXT)

    # 绳索与传送门
    for edge in data.get("edges", []):
        action = edge.get("action")
        rope_x = edge.get("land_x")
        if action == "climb_up" and rope_x is not None:
            top = world_to_pixel(float(rope_x), float(edge.get("exit_y") or 0.0), origin_x=x0, origin_y=y0, scale=1.0)
            bottom = world_to_pixel(float(rope_x), float(edge.get("land_y") or 0.0), origin_x=x0, origin_y=y0, scale=1.0)
            draw.line([top, bottom], fill=COLOR_ROPE, width=3)
            label = str(edge.get("edge_id", ""))[-2:]
            draw.text((top[0] + 3, min(top[1], bottom[1]) + 2), f"绳{label}", font=font_small, fill=COLOR_ROPE)
        elif action == "portal":
            tx = edge.get("target_x")
            ty = edge.get("exit_y")
            if tx is not None and ty is not None:
                p = world_to_pixel(float(tx), float(ty), origin_x=x0, origin_y=y0, scale=1.0)
                draw.ellipse([p[0] - 9, p[1] - 9, p[0] + 9, p[1] + 9], outline=COLOR_PORTAL, width=3)
                draw.text((p[0] + 11, p[1] - 8), str(edge.get("edge_id", ""))[7:20], font=font_small, fill=COLOR_PORTAL)

    for wx, wy, text in mark_points or []:
        p = world_to_pixel(wx, wy, origin_x=x0, origin_y=y0, scale=1.0)
        draw.ellipse([p[0] - 22, p[1] - 22, p[0] + 22, p[1] + 22], outline=COLOR_MARK, width=4)
        draw.text((p[0] + 26, p[1] - 10), text, font=font_node, fill=COLOR_MARK)

    out_dir.mkdir(parents=True, exist_ok=True)
    overview = canvas.resize(
        (max(1, int(world_w * overview_scale)), max(1, int(world_h * overview_scale))),
        Image.LANCZOS,
    )
    overview.save(out_dir / "overview.png")

    tiles = []
    index = 0
    for top in range(0, world_h, tile_world_h):
        bottom = min(world_h, top + tile_world_h)
        tile = canvas.crop((0, top, world_w, bottom))
        tile_draw = ImageDraw.Draw(tile)
        tile_draw.rectangle([0, 0, world_w, 30], fill=(0, 0, 0))
        tile_draw.text(
            (8, 5),
            f"tile_{index:02d}  y={int(y0) + top} .. {int(y0) + bottom}",
            font=font_node,
            fill=(255, 255, 255),
        )
        name = f"tile_{index:02d}.png"
        tile.save(out_dir / name)
        tiles.append(
            {
                "file": name,
                "y_from": round(y0 + top, 1),
                "y_to": round(y0 + bottom, 1),
            }
        )
        index += 1

    summary = {
        "map_id": map_id,
        "bounds": [x0, y0, x1, y1],
        "world_size": [world_w, world_h],
        "nodes": len(nodes),
        "segments": sum(len(n.get("segments", [])) for n in nodes),
        "ropes": sum(1 for e in data.get("edges", []) if e.get("action") == "climb_up"),
        "portals": sum(1 for e in data.get("edges", []) if e.get("action") == "portal"),
        "tiles": tiles,
        "minimap_base": str(minimap_path) if minimap_path.exists() else None,
    }
    (out_dir / "render_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="地图可视化渲染")
    parser.add_argument("--map", required=True)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--tile-height", type=int, default=1200)
    parser.add_argument("--overview-scale", type=float, default=0.28)
    parser.add_argument(
        "--mark",
        action="append",
        default=[],
        help="标点：x,y,文字（可重复）",
    )
    args = parser.parse_args()

    map_path = Path(args.map)
    out_dir = Path(args.out_dir) if args.out_dir else Path("reports/map_visual") / map_path.stem
    marks = []
    for item in args.mark:
        item = item.lstrip("=")
        parts = item.split(",", 2)
        if len(parts) == 3:
            marks.append((float(parts[0]), float(parts[1]), parts[2]))
    summary = render(
        map_path,
        out_dir,
        tile_world_h=args.tile_height,
        overview_scale=args.overview_scale,
        mark_points=marks,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"输出目录：{out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
