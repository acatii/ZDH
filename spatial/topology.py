"""地图骨架：平台/边拓扑加载、A* 寻路、路径锁存防抖。

只做图规划与坐标吸附，不调用硬件、不写打怪/喝药逻辑。
"""

from __future__ import annotations

import heapq
import itertools
import json
import logging
import time
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

PATH_LOCK_DURATION_SEC = 0.6


@dataclass(frozen=True, slots=True)
class PlatformNode:
    """可站立平台：x 区间 + 高度。"""

    node_id: str
    x_min: float
    x_max: float
    y: float
    pass_through: bool = True

    def __post_init__(self) -> None:
        if self.x_max <= self.x_min:
            raise ValueError(f"平台 x 区间非法：{self.node_id} [{self.x_min}, {self.x_max}]")


@dataclass(frozen=True, slots=True)
class TopologyEdge:
    """平台之间的有向移动（爬绳、下跳、走桥）。"""

    edge_id: str
    from_node: str
    to_node: str
    action: str
    trigger_x_min: float
    trigger_x_max: float
    target_x: float
    base_cost: float = 1.0

    def __post_init__(self) -> None:
        if self.trigger_x_max < self.trigger_x_min:
            raise ValueError(f"边触发区间非法：{self.edge_id}")
        if self.base_cost <= 0:
            raise ValueError(f"边代价必须为正：{self.edge_id}")


class MapTopology:
    """地图骨架图：节点吸附 + A* 最短路。"""

    def __init__(
        self,
        nodes: list[PlatformNode],
        edges: list[TopologyEdge],
        map_id: str = "",
    ) -> None:
        self.map_id = map_id
        self._nodes: dict[str, PlatformNode] = {}
        for node in nodes:
            if node.node_id in self._nodes:
                raise ValueError(f"平台 ID 重复：{node.node_id}")
            self._nodes[node.node_id] = node

        self._edges: dict[str, TopologyEdge] = {}
        self._outgoing: dict[str, list[TopologyEdge]] = {node_id: [] for node_id in self._nodes}
        for edge in edges:
            if edge.edge_id in self._edges:
                raise ValueError(f"边 ID 重复：{edge.edge_id}")
            if edge.from_node not in self._nodes or edge.to_node not in self._nodes:
                raise ValueError(f"边引用了未知平台：{edge.edge_id}")
            self._edges[edge.edge_id] = edge
            self._outgoing[edge.from_node].append(edge)

    # ---------------- 加载 ----------------

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MapTopology:
        try:
            nodes = [
                PlatformNode(
                    node_id=str(item["node_id"]),
                    x_min=float(item["x_min"]),
                    x_max=float(item["x_max"]),
                    y=float(item["y"]),
                    pass_through=bool(item.get("pass_through", True)),
                )
                for item in data.get("nodes", [])
            ]
            edges = [
                TopologyEdge(
                    edge_id=str(item["edge_id"]),
                    from_node=str(item["from_node"]),
                    to_node=str(item["to_node"]),
                    action=str(item["action"]),
                    trigger_x_min=float(item["trigger_x_min"]),
                    trigger_x_max=float(item["trigger_x_max"]),
                    target_x=float(item["target_x"]),
                    base_cost=float(item.get("base_cost", 1.0)),
                )
                for item in data.get("edges", [])
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"地图骨架 JSON 非法：{exc}") from exc
        return cls(nodes, edges, map_id=str(data.get("map_id", "")))

    @classmethod
    def from_json_file(cls, path: str) -> MapTopology:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"地图骨架 JSON 顶层必须是对象：{path}")
        return cls.from_dict(data)

    # ---------------- 查询 ----------------

    @property
    def nodes(self) -> tuple[PlatformNode, ...]:
        return tuple(self._nodes.values())

    @property
    def edges(self) -> tuple[TopologyEdge, ...]:
        return tuple(self._edges.values())

    def node(self, node_id: str) -> PlatformNode | None:
        return self._nodes.get(node_id)

    def locate_node(
        self,
        x: float,
        y: float,
        y_tolerance: float = 12.0,
        x_tolerance: float = 8.0,
    ) -> PlatformNode | None:
        """把世界坐标吸附到最近的可站立平台；找不到返回 None。"""
        best: tuple[tuple[float, float, str], PlatformNode] | None = None
        for node in self._nodes.values():
            if abs(node.y - y) > y_tolerance:
                continue
            if x < node.x_min - x_tolerance or x > node.x_max + x_tolerance:
                continue
            if node.x_min <= x <= node.x_max:
                interval_distance = 0.0
            else:
                interval_distance = min(abs(x - node.x_min), abs(x - node.x_max))
            key = (abs(node.y - y), interval_distance, node.node_id)
            if best is None or key < best[0]:
                best = (key, node)
        return best[1] if best is not None else None

    # ---------------- 寻路 ----------------

    def plan_path(
        self,
        start_x: float,
        start_y: float,
        goal_x: float,
        goal_y: float,
        blocked_edges: AbstractSet[str] = frozenset(),
    ) -> list[TopologyEdge] | None:
        """A* 求最低代价有向边序列；已在本平台返回空表；不可达返回 None。"""
        start_node = self.locate_node(start_x, start_y)
        goal_node = self.locate_node(goal_x, goal_y)
        if start_node is None or goal_node is None:
            logger.warning(
                "寻路失败：坐标未吸附到平台 start=(%.1f,%.1f) goal=(%.1f,%.1f)",
                start_x,
                start_y,
                goal_x,
                goal_y,
            )
            return None
        if start_node.node_id == goal_node.node_id:
            return []

        counter = itertools.count()
        open_heap: list[tuple[float, int, str]] = [(0.0, next(counter), start_node.node_id)]
        g_score: dict[str, float] = {start_node.node_id: 0.0}
        came_from: dict[str, TopologyEdge] = {}
        closed: set[str] = set()

        while open_heap:
            _f, _seq, node_id = heapq.heappop(open_heap)
            if node_id in closed:
                continue
            closed.add(node_id)
            if node_id == goal_node.node_id:
                return self._reconstruct(came_from, node_id)

            for edge in self._outgoing.get(node_id, ()):
                if edge.edge_id in blocked_edges:
                    continue
                tentative = g_score[node_id] + edge.base_cost
                if tentative < g_score.get(edge.to_node, float("inf")):
                    g_score[edge.to_node] = tentative
                    came_from[edge.to_node] = edge
                    # 零启发即可采纳（退化为 Dijkstra），保证代价最低
                    heapq.heappush(open_heap, (tentative, next(counter), edge.to_node))

        logger.warning(
            "A* 无路可达：%s -> %s（blocked=%s）",
            start_node.node_id,
            goal_node.node_id,
            sorted(blocked_edges),
        )
        return None

    def _reconstruct(self, came_from: dict[str, TopologyEdge], node_id: str) -> list[TopologyEdge]:
        path: list[TopologyEdge] = []
        current = node_id
        while current in came_from:
            edge = came_from[current]
            path.append(edge)
            current = edge.from_node
        path.reverse()
        return path


class PathLatch:
    """路径锁存防抖：锁存期内目标不变且路径未被拉黑时，不因更短候选而抖动切换。"""

    def __init__(self, lock_duration_sec: float = PATH_LOCK_DURATION_SEC) -> None:
        if lock_duration_sec <= 0:
            raise ValueError(f"锁存时长必须为正：{lock_duration_sec}")
        self._lock_duration_sec = lock_duration_sec
        self._goal_node: str | None = None
        self._path: list[TopologyEdge] | None = None
        self._locked_at = 0.0

    @property
    def locked_goal(self) -> str | None:
        return self._goal_node

    @property
    def locked_path(self) -> list[TopologyEdge] | None:
        return None if self._path is None else list(self._path)

    def invalidate(self) -> None:
        """显式解锁：换图、到达后、或动作完成需重新规划时调用。"""
        self._goal_node = None
        self._path = None
        self._locked_at = 0.0

    def update(
        self,
        goal_node: str,
        candidate_path: list[TopologyEdge] | None,
        blocked_edges: AbstractSet[str],
        now: float | None = None,
    ) -> list[TopologyEdge] | None:
        """返回应当执行的路径；锁存有效期内保持原路径，否则按候选重上锁。"""
        current = time.monotonic() if now is None else float(now)

        if self._path is not None and self._goal_node == goal_node:
            within_lock = (current - self._locked_at) < self._lock_duration_sec
            unblocked = all(edge.edge_id not in blocked_edges for edge in self._path)
            if within_lock and unblocked:
                return list(self._path)

        self._goal_node = goal_node
        self._path = None if candidate_path is None else list(candidate_path)
        self._locked_at = current
        return self.locked_path
