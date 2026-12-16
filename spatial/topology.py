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

# 历史地图/标定工具把爬绳动作写成 "climb"，而执行器只认 "climb_up"；
# 在加载边界统一归一化，避免爬绳边被当成普通走位而永远上不去。
EDGE_ACTION_ALIASES = {"climb": "climb_up"}


def normalize_edge_action(action: str) -> str:
    """把历史动作名归一化为执行器认得的动作名。"""
    return EDGE_ACTION_ALIASES.get(str(action), str(action))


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
    """地图骨架图：节点吸附 + A* 最短路 + 全点对静态代价缓存。"""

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

        # 静态全点对最小代价：Floyd-Warshall 一次算好，供选点做 O(1) 路程评估
        self._all_pairs_cost: dict[tuple[str, str], float] = self._build_all_pairs_cost()

    def _build_all_pairs_cost(self) -> dict[tuple[str, str], float]:
        node_ids = tuple(self._nodes)
        inf = float("inf")
        dist: dict[tuple[str, str], float] = {
            (src, dst): inf for src in node_ids for dst in node_ids
        }
        for node_id in node_ids:
            dist[(node_id, node_id)] = 0.0
        for edge in self._edges.values():
            key = (edge.from_node, edge.to_node)
            if edge.base_cost < dist[key]:
                dist[key] = edge.base_cost

        for mid in node_ids:
            for src in node_ids:
                src_mid = dist[(src, mid)]
                if src_mid == inf:
                    continue
                for dst in node_ids:
                    mid_dst = dist[(mid, dst)]
                    if mid_dst == inf:
                        continue
                    candidate = src_mid + mid_dst
                    if candidate < dist[(src, dst)]:
                        dist[(src, dst)] = candidate

        return {
            key: value
            for key, value in dist.items()
            if value < inf and key[0] != key[1]
        }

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
                    action=normalize_edge_action(str(item["action"])),
                    trigger_x_min=float(item["trigger_x_min"]),
                    trigger_x_max=float(item["trigger_x_max"]),
                    target_x=float(item["target_x"]),
                    base_cost=float(item.get("base_cost", 1.0)),
                )
                for item in data.get("edges", [])
            ]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"地图骨架 JSON 非法：{exc}") from exc

        base = cls(nodes, edges, map_id=str(data.get("map_id", "")))
        if not bool(data.get("auto_derive_drops", False)):
            return base
        derived = base.derive_drop_edges()
        if not derived:
            return base
        return cls(nodes, [*edges, *derived], map_id=base.map_id)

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

    def min_cost(self, from_node_id: str, to_node_id: str) -> float | None:
        """静态全点对最小代价；同平台 0.0，未知平台或不可达返回 None。"""
        if from_node_id not in self._nodes or to_node_id not in self._nodes:
            return None
        if from_node_id == to_node_id:
            return 0.0
        return self._all_pairs_cost.get((from_node_id, to_node_id))

    # ---------------- 自动下跳推导 ----------------

    def derive_drop_edges(
        self,
        max_drop_dy: float = 220.0,
        min_overlap_x: float = 20.0,
        base_cost: float = 1.2,
    ) -> list[TopologyEdge]:
        """由平台几何自动推导可穿透下跳边（action="drop_down"），不改动当前图。

        条件：上层平台 pass_through=True；下方平台落差 0 < dy <= max_drop_dy；
        x 区间重叠宽度 >= min_overlap_x；且 A -> B 尚无现成下跳边。
        触发区间取重叠区间，落点取重叠区间中点。
        """
        if max_drop_dy <= 0:
            raise ValueError(f"最大下跳落差必须为正：{max_drop_dy}")
        if min_overlap_x <= 0:
            raise ValueError(f"最小重叠宽度必须为正：{min_overlap_x}")
        if base_cost <= 0:
            raise ValueError(f"下跳边代价必须为正：{base_cost}")

        existing_drop_pairs = {
            (edge.from_node, edge.to_node)
            for edge in self._edges.values()
            if edge.action == "drop_down"
        }
        used_ids = set(self._edges)
        derived: list[TopologyEdge] = []

        for upper in self._nodes.values():
            if not upper.pass_through:
                continue
            for lower in self._nodes.values():
                if upper.node_id == lower.node_id:
                    continue
                drop_dy = lower.y - upper.y
                if not 0.0 < drop_dy <= max_drop_dy:
                    continue
                overlap_lo = max(upper.x_min, lower.x_min)
                overlap_hi = min(upper.x_max, lower.x_max)
                if overlap_hi - overlap_lo < min_overlap_x:
                    continue
                if (upper.node_id, lower.node_id) in existing_drop_pairs:
                    continue

                edge_id = f"auto_drop_{upper.node_id}_{lower.node_id}"
                suffix = 2
                while edge_id in used_ids:
                    edge_id = f"auto_drop_{upper.node_id}_{lower.node_id}_{suffix}"
                    suffix += 1
                used_ids.add(edge_id)
                derived.append(
                    TopologyEdge(
                        edge_id=edge_id,
                        from_node=upper.node_id,
                        to_node=lower.node_id,
                        action="drop_down",
                        trigger_x_min=overlap_lo,
                        trigger_x_max=overlap_hi,
                        target_x=(overlap_lo + overlap_hi) / 2.0,
                        base_cost=base_cost,
                    )
                )

        derived.sort(key=lambda edge: edge.edge_id)
        return derived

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
