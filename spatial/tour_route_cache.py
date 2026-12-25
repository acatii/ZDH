"""基准巡游路线缓存：让多次短测走同一条长路线，结果可复现、可对比。

只负责「序列化 + 指纹校验 + 读写」，不做路线规划（规划在 MapTopology）。
缓存命中时由调用方按当前位置旋转续接，因此既保证可复现，又不要求每次回出生点。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path

from spatial.topology import MapTopology, TourWaypoint

logger = logging.getLogger(__name__)

ROUTE_CACHE_VERSION = 1


def rotate_tour(
    waypoints: tuple[TourWaypoint, ...], start_x: float, start_node_id: str | None
) -> tuple[TourWaypoint, ...]:
    """基准路线按当前平台旋转续接：不重排路线，也不要求先回出生点。

    同平台可能有多个航点（左端/右端/边触发点），取横向距离最近的那个作为起点。
    """
    if start_node_id is None:
        return waypoints
    best_index: int | None = None
    best_distance: float | None = None
    for index, waypoint in enumerate(waypoints):
        if waypoint.node_id != start_node_id:
            continue
        distance = abs(waypoint.x - start_x)
        if best_distance is None or distance < best_distance:
            best_distance = distance
            best_index = index
    if best_index is None or best_index == 0:
        return waypoints
    return waypoints[best_index:] + waypoints[:best_index]


def save_tour_cache(
    path: Path, topology: MapTopology, waypoints: tuple[TourWaypoint, ...]
) -> None:
    """把基准路线写入缓存；指纹随地图内容变化，旧缓存自动作废。"""
    payload = {
        "version": ROUTE_CACHE_VERSION,
        "map_id": topology.map_id,
        "fingerprint": topology.tour_fingerprint(),
        "waypoints": [
            {
                "node_id": wp.node_id,
                "x": wp.x,
                "y": wp.y,
                "label": wp.label,
                "edge_id": wp.edge_id,
            }
            for wp in waypoints
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    logger.info("基准巡游路线已缓存：%s（%d 个航点）", path, len(waypoints))


def load_tour_cache(
    path: Path, topology: MapTopology
) -> tuple[TourWaypoint, ...] | None:
    """读取基准路线；缺失/损坏/地图或指纹不匹配时显式返回 None 由调用方重建。"""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("巡游路线缓存读取失败：%s（%s），重新生成", path, exc)
        return None
    if data.get("map_id") != topology.map_id:
        logger.warning(
            "巡游路线缓存地图不匹配：文件=%s 当前=%s，忽略缓存",
            data.get("map_id"),
            topology.map_id,
        )
        return None
    if data.get("fingerprint") != topology.tour_fingerprint():
        logger.info("地图内容已变化（含实测校准），巡游路线缓存作废并重建")
        return None
    waypoints = tuple(
        TourWaypoint(
            str(item["node_id"]),
            float(item["x"]),
            float(item["y"]),
            str(item.get("label", "")),
            edge_id=item.get("edge_id"),
        )
        for item in data.get("waypoints", [])
    )
    if not waypoints:
        return None
    logger.info("已加载基准巡游路线：%s（%d 个航点）", path, len(waypoints))
    return waypoints


class TourRouteCache:
    """基准巡游路线的磁盘缓存：命中即按当前位置旋转续接，缺失则生成后落盘。

    把「路径 + JSON + 指纹校验 + 写盘失败处理」全部收在这一层，
    裁决层只向它要一条可用路线，不再关心缓存存在哪种介质上。
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def resolve(
        self,
        topology: MapTopology,
        builder: Callable[[], tuple[TourWaypoint, ...]],
        *,
        start_x: float,
        start_node_id: str | None,
    ) -> tuple[TourWaypoint, ...]:
        """返回可用路线：缓存命中就复用并旋转，否则调用 builder 现场生成并写盘。"""
        cached = load_tour_cache(self._path, topology)
        if cached is not None:
            return rotate_tour(cached, start_x, start_node_id)
        waypoints = builder()
        if waypoints:
            try:
                save_tour_cache(self._path, topology, waypoints)
            except OSError as exc:
                logger.error("基准巡游路线缓存写入失败：%s（%s）", self._path, exc)
        return waypoints
