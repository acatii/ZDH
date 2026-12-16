"""地图标定工具：截图拼图 + 可视化点选平台/爬绳，生成可直接加载的地图 JSON。

用法示例：
    python tools/calibrate_map.py --images 左上.png 右下.png --map-id my_map --output maps/my_map.json
    python tools/calibrate_map.py --raw-minimap --images 小地图.png --map-id my_map

交互按键（窗口内）：
    p  平台模式：点左端、点右端 → 生成一段绿色平台
    e  爬绳模式：点绳子下端平台、点上方平台 → 生成一条黄色爬绳
    z  撤销上一次操作
    s  保存 JSON 并打印可直接运行的命令
    q / ESC  退出且不保存

本工具只做离线标定与数据生成，不参与实时主循环，也不发任何键鼠指令。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

import cv2
import numpy as np

# 允许按文档直接 `python tools/calibrate_map.py` 运行（脚本目录不在 sys.path 根上）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.contracts import FramePacket
from perception.minimap import WhiteFrameDetector, suppress_highlight_dots

logger = logging.getLogger("calibrate_map")

STITCH_PATCH_MAX = 48
STITCH_PATCH_MIN = 8
DISPLAY_MAX_WIDTH = 1280
DISPLAY_MAX_SCALE = 4.0


# ---------------- 拼图 ----------------

def stitch_minimaps(
    images: Sequence[np.ndarray], min_overlap_score: float = 0.6
) -> np.ndarray:
    """把多张重叠截图按顺序拼接成一张完整小地图（单张直接返回）。"""
    if not 0.0 < min_overlap_score <= 1.0:
        raise ValueError(f"重叠置信度阈值必须落在 (0, 1]：{min_overlap_score}")
    valid = [
        np.asarray(image)
        for image in images
        if image is not None and np.asarray(image).ndim == 3 and np.asarray(image).size > 0
    ]
    if not valid:
        raise ValueError("拼图至少需要 1 张有效彩色截图")

    canvas = valid[0].copy()
    for index, image in enumerate(valid[1:], start=2):
        canvas = _place_next(canvas, image, min_overlap_score, index)
    return canvas


def _place_next(
    canvas: np.ndarray, image: np.ndarray, min_score: float, index: int
) -> np.ndarray:
    """在已拼画布上定位新截图，取最高分偏移扩展画布。"""
    base = suppress_highlight_dots(canvas)
    target = suppress_highlight_dots(image)
    best: tuple[float, int, int] | None = None

    for haystack, source in ((target, base), (base, target)):
        for origin_x, origin_y, size in _patch_origins(source):
            patch = source[origin_y:origin_y + size, origin_x:origin_x + size]
            if patch.size == 0:
                continue
            if patch.shape[0] > haystack.shape[0] or patch.shape[1] > haystack.shape[1]:
                continue
            result = cv2.matchTemplate(haystack, patch, cv2.TM_CCOEFF_NORMED)
            result = np.nan_to_num(result, nan=-1.0, posinf=-1.0, neginf=-1.0)
            _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(result)
            if best is None or float(max_val) > best[0]:
                best = (
                    float(max_val),
                    int(max_loc[0]) - origin_x,
                    int(max_loc[1]) - origin_y,
                )

    if best is None or best[0] < min_score:
        score = -1.0 if best is None else best[0]
        raise ValueError(f"第 {index} 张截图与已拼接区域重叠不足或内容不匹配（score={score:.2f}）")

    _score, dx, dy = best
    height, width = image.shape[:2]
    canvas_h, canvas_w = canvas.shape[:2]
    min_x = min(0, dx)
    min_y = min(0, dy)
    max_x = max(canvas_w, dx + width)
    max_y = max(canvas_h, dy + height)

    output = np.zeros((max_y - min_y, max_x - min_x, 3), np.uint8)
    output[-min_y:-min_y + canvas_h, -min_x:-min_x + canvas_w] = canvas
    output[dy - min_y:dy - min_y + height, dx - min_x:dx - min_x + width] = image
    return output


def _patch_origins(image: np.ndarray) -> list[tuple[int, int, int]]:
    """给出四角 + 中心的候选小块，用于在另一张图中定位。"""
    height, width = image.shape[:2]
    size = min(STITCH_PATCH_MAX, height // 3, width // 3)
    size = max(STITCH_PATCH_MIN, size)
    if size > height or size > width:
        return []
    xs = (0, width - size)
    ys = (0, height - size)
    candidates = [
        (xs[0], ys[0], size),
        (xs[1], ys[0], size),
        (xs[0], ys[1], size),
        (xs[1], ys[1], size),
        ((width - size) // 2, (height - size) // 2, size),
    ]
    unique: list[tuple[int, int, int]] = []
    for candidate in candidates:
        if candidate not in unique:
            unique.append(candidate)
    return unique


# ---------------- 地图数据生成 ----------------

def build_map_data(
    map_id: str,
    content_size: tuple[int, int],
    platform_segments: list[tuple[float, float, float]],
    climb_links: list[tuple[int, int, float]] | None = None,
    minimap_image: str | None = None,
) -> dict:
    """由平台线段与爬绳连边生成完整地图 JSON 数据（含 1:1 像素标定）。

    输出 schema_version=1：最低平台自动标记 spawn（连通性锚点），爬绳边带
    edge_type/takeoff_x/land_x；斜坡、跳跃、传送等边请在生成的 JSON 上手补，
    或用 maps/map_override.json 叠加（见 docs/map_schema.md）。
    """
    if not map_id:
        raise ValueError("map_id 不得为空")
    if not platform_segments:
        raise ValueError("至少需要 1 段平台")
    width, height = int(content_size[0]), int(content_size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"小地图尺寸必须为正：{content_size}")

    nodes: list[dict] = []
    for index, (x_min, x_max, y) in enumerate(platform_segments):
        lo, hi = float(x_min), float(x_max)
        if hi <= lo:
            raise ValueError(f"第 {index} 段平台左右端非法：[{lo}, {hi}]")
        nodes.append(
            {
                "node_id": f"p{index}",
                "x_min": lo,
                "x_max": hi,
                "y": float(y),
                "pass_through": True,
            }
        )
    # 最低的平台作为出生/连通性锚点（y 越大越靠下）
    ground_index = max(range(len(nodes)), key=lambda idx: (nodes[idx]["y"], -idx))
    nodes[ground_index]["spawn"] = True

    edges: list[dict] = []
    for link_index, (from_index, to_index, rope_x) in enumerate(climb_links or ()):
        if not 0 <= from_index < len(nodes) or not 0 <= to_index < len(nodes):
            raise ValueError(f"第 {link_index} 条爬绳引用了不存在的平台：{from_index}->{to_index}")
        if from_index == to_index:
            raise ValueError(f"第 {link_index} 条爬绳首尾平台相同：{from_index}")
        rope = float(rope_x)
        edges.append(
            {
                "edge_id": f"climb_{from_index}_{to_index}_{link_index}",
                "from_node": f"p{from_index}",
                "to_node": f"p{to_index}",
                "action": "climb_up",
                "edge_type": "climb_up",
                "trigger_x_min": rope - 8.0,
                "trigger_x_max": rope + 8.0,
                "target_x": rope,
                "base_cost": 1.0,
                "takeoff_x": rope,
                "land_x": rope,
            }
        )

    data: dict = {
        "schema_version": 1,
        "map_id": map_id,
        "auto_derive_drops": True,
        "calibration_source": "实测",
        "nodes": nodes,
        "edges": edges,
        "calibration": {
            "map_id": map_id,
            "content_width": width,
            "content_height": height,
            "origin_x": 0.0,
            "origin_y": 0.0,
            "scale_x": 1.0,
            "scale_y": 1.0,
            "flip_y": False,
            "bounds": [0.0, 0.0, float(width), float(height)],
        },
    }
    if minimap_image:
        data["minimap_image"] = str(minimap_image)
    return data


# ---------------- 交互式点选 ----------------

def _read_image(path: str | Path) -> np.ndarray:
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise SystemExit(f"图片读取失败：{path}")
    return image


def _frame(image: np.ndarray) -> FramePacket:
    height, width = image.shape[:2]
    return FramePacket(
        frame_seq=0, captured_at=0.0, image=image, width=width, height=height
    )


def _extract_minimaps(paths: Sequence[str], raw: bool) -> list[np.ndarray]:
    images: list[np.ndarray] = []
    for path in paths:
        screenshot = _read_image(path)
        if raw:
            images.append(screenshot)
            continue
        box = WhiteFrameDetector().detect(_frame(screenshot))
        if box is None:
            raise SystemExit(f"未在截图中找到小地图白框：{path}")
        images.append(screenshot[box.y1:box.y2, box.x1:box.x2])
    return images


def _platform_at(
    platforms: list[tuple[float, float, float]], x: float, y: float
) -> int | None:
    candidates = [
        index
        for index, (lo, hi, _py) in enumerate(platforms)
        if lo <= x <= hi
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda index: abs(platforms[index][2] - y))


def _interactive_click(
    minimap: np.ndarray,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, float]]] | None:
    """显示放大图并采集平台/爬绳；返回 (平台线段, 爬绳连边)，取消时返回 None。"""
    height, width = minimap.shape[:2]
    scale = min(DISPLAY_MAX_SCALE, DISPLAY_MAX_WIDTH / float(width))
    scale = max(0.2, scale)
    display_size = (max(1, int(width * scale)), max(1, int(height * scale)))

    platforms: list[tuple[float, float, float]] = []
    climbs: list[tuple[int, int, float]] = []
    pending: list[tuple[float, float]] = []
    mode = {"value": "platform"}

    window = f"标定 {width}x{height} - p 平台 / e 爬绳 / z 撤销 / s 保存 / q 退出"

    def draw() -> np.ndarray:
        canvas = cv2.resize(minimap, display_size, interpolation=cv2.INTER_NEAREST)
        for lo, hi, y in platforms:
            cv2.line(
                canvas,
                (int(lo * scale), int(y * scale)),
                (int(hi * scale), int(y * scale)),
                (0, 255, 0),
                2,
            )
        for from_index, to_index, rope_x in climbs:
            source = platforms[from_index]
            target = platforms[to_index]
            cv2.line(
                canvas,
                (int(rope_x * scale), int(source[2] * scale)),
                (int(rope_x * scale), int(target[2] * scale)),
                (0, 255, 255),
                2,
            )
        for point in pending:
            cv2.circle(canvas, (int(point[0] * scale), int(point[1] * scale)), 4, (0, 0, 255), -1)
        cv2.putText(
            canvas,
            f"mode={mode['value']}  platforms={len(platforms)}  climbs={len(climbs)}",
            (8, 20),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.5,
            (255, 255, 255),
            1,
            cv2.LINE_AA,
        )
        return canvas

    def on_mouse(event: int, x: int, y: int, _flags: int, _param: object) -> None:
        if event != cv2.EVENT_LBUTTONDOWN:
            return
        point = (x / scale, y / scale)
        pending.append(point)
        if len(pending) < 2:
            return
        first, second = pending[0], pending[1]
        pending.clear()
        if mode["value"] == "platform":
            lo, hi = sorted((first[0], second[0]))
            if hi - lo < 4:
                logger.warning("平台太短（<4px），已忽略")
                return
            platforms.append((lo, hi, (first[1] + second[1]) / 2.0))
            return

        from_index = _platform_at(platforms, first[0], first[1])
        to_index = _platform_at(platforms, second[0], second[1])
        if from_index is None or to_index is None:
            logger.warning("爬绳两端必须点在同一平台附近，请先标好平台")
            return
        climbs.append((from_index, to_index, first[0]))

    cv2.namedWindow(window, cv2.WINDOW_AUTOSIZE)
    cv2.setMouseCallback(window, on_mouse)

    while True:
        cv2.imshow(window, draw())
        key = cv2.waitKey(30) & 0xFF
        if key in (ord("q"), 27):
            cv2.destroyWindow(window)
            return None
        if key == ord("p"):
            mode["value"] = "platform"
            pending.clear()
        elif key == ord("e"):
            mode["value"] = "climb"
            pending.clear()
        elif key == ord("z"):
            pending.clear()
            if climbs:
                climbs.pop()
            elif platforms:
                platforms.pop()
        elif key == ord("s"):
            cv2.destroyWindow(window)
            return platforms, climbs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="截图拼图 + 点选标定大地图")
    parser.add_argument("--images", nargs="+", required=True, help="1 张或多张游戏截图路径")
    parser.add_argument("--raw-minimap", action="store_true", help="图片本身就是小地图，跳过白框抠图")
    parser.add_argument("--map-id", default="my_map", help="地图 ID（写入 JSON）")
    parser.add_argument("--output", default=None, help="输出 JSON 路径，默认 maps/<map_id>.json")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    images = _extract_minimaps(args.images, args.raw_minimap)
    minimap = stitch_minimaps(images)
    output = Path(args.output) if args.output else Path("maps") / f"{args.map_id}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    minimap_path = output.parent / f"{args.map_id}_minimap.png"
    if not cv2.imwrite(str(minimap_path), minimap):
        raise SystemExit(f"小地图保存失败：{minimap_path}")

    result = _interactive_click(minimap)
    if result is None:
        print("已取消，未保存地图。")
        return 1
    platforms, climbs = result
    if not platforms:
        print("未标定任何平台，未保存。")
        return 1

    data = build_map_data(
        args.map_id,
        (minimap.shape[1], minimap.shape[0]),
        platforms,
        climbs,
        minimap_image=minimap_path.name,
    )
    output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已保存地图：{output}")
    print(f"小地图图片：{minimap_path}")
    print(f"直接运行：python run_bot.py --dry-run --map {output}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工交互入口
    raise SystemExit(main())
