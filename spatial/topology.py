"""地图骨架：平台/边拓扑加载、A* 寻路、路径锁存防抖。

只做图规划与坐标吸附，不调用硬件、不写打怪/喝药逻辑。
"""

from __future__ import annotations

import copy
import hashlib
import heapq
import itertools
import json
import logging
import math
import time
from collections.abc import Mapping, Sequence, Set as AbstractSet
from dataclasses import dataclass, replace
from typing import Any

logger = logging.getLogger(__name__)

PATH_LOCK_DURATION_SEC = 0.6

#: 巡游路线串联时，边动作耗时折算成等效步行像素：与水平速度同量纲，
#: 这样「爬 3 秒长绳」才会正确地比「走 100px」更贵。
TOUR_EDGE_HOP_COST_PX = 125.0
#: 已经站在当前平台上时，优先把这块平台的端点走完再离开：
#: 否则为了几十像素的触发点优势先爬走，回头还要再横穿一次这块平台。
TOUR_CURRENT_PLATFORM_BONUS_PX = 128.0
#: 当前平台到候选平台不可达时加在代价上的惩罚，保证仍能选出下一步而不是死锁。
TOUR_UNREACHABLE_COST_PX = 1.0e9

# ---- 寻路耗时模型（MAC v83 实测物理参数，与跳跃图一致）----
WALK_SPEED_PX_S = 125.0
CLIMB_SPEED_PX_S = 110.0
JUMP_LAUNCH_SPEED_PX_S = 555.0
GRAVITY_PX_S2 = 2000.0
FALL_TERMINAL_SPEED_PX_S = 670.0
#: 走位起步/刹停、跳跃停稳起跳、爬绳抓绳翻越、下跳按键等固定开销（秒）
WALK_EDGE_OVERHEAD_SEC = 0.2
JUMP_EDGE_OVERHEAD_SEC = 0.5
CLIMB_EDGE_OVERHEAD_SEC = 0.8
DROP_EDGE_OVERHEAD_SEC = 0.3
PORTAL_EDGE_TIME_SEC = 1.0
DEFAULT_EDGE_TIME_SEC = 1.0

# 历史地图/标定工具把爬绳动作写成 "climb"，而执行器只认 "climb_up"；
# 在加载边界统一归一化，避免爬绳边被当成普通走位而永远上不去。
EDGE_ACTION_ALIASES = {"climb": "climb_up"}

# 边类型（几何语义）：决定"这条边靠什么位移、需要哪些附加坐标"。
# action 是执行器认得的按键动作，edge_type 是给规划/校验用的分类；
# 旧 JSON 只写 action 时由 action 推导 edge_type，因此两者都保留。
EDGE_TYPES = frozenset(
    {
        "walk",  # 同层走位/走桥
        "climb_up",  # 向上爬绳
        "climb_down",  # 向下爬绳
        "drop_down",  # 穿透平台下跳
        "jump_up",  # 向上跳（小台阶/矮台）
        "jump_across",  # 跨空隙跳到对岸（需要 land_x）
        "walk_off",  # 走出平台边缘自然下落（需要 land_x/exit_y）
        "rope_to_rope",  # 绳与绳之间横移换绳
        "teleport",  # 传送/瞬移
        "portal",  # 地图传送门
        "other",  # 未知/自定义动作，加载时保留但不参与额外校验
    }
)
EDGE_TYPE_ALIASES = {
    "climb": "climb_up",
    "rope": "climb_up",
    "drop": "drop_down",
    "jump": "jump_up",
}
SLOPE_EDGE_TYPES = frozenset({"walk", "walk_off"})
LAND_X_REQUIRED_TYPES = frozenset({"jump_across", "walk_off"})

LEVEL_ERROR = "ERROR"
LEVEL_WARNING = "WARNING"

# map_override.json 四步合并的可写字段白名单（顺序即合并顺序）
OVERRIDE_DISABLE_KEYS = ("disable_nodes", "disable_edges")
OVERRIDE_NODE_FIELDS = frozenset(
    {"x_min", "x_max", "y", "pass_through", "spawn", "terminal", "decoration"}
)
OVERRIDE_EDGE_FIELDS = frozenset(
    {
        "from_node",
        "to_node",
        "action",
        "edge_type",
        "trigger_x_min",
        "trigger_x_max",
        "target_x",
        "base_cost",
        "takeoff_x",
        "land_x",
        "exit_y",
        "land_y",
        "y_min",
        "y_max",
    }
)


def normalize_edge_action(action: str) -> str:
    """把历史动作名归一化为执行器认得的动作名。"""
    return EDGE_ACTION_ALIASES.get(str(action), str(action))


def normalize_edge_type(edge_type: str | None, action: str) -> str:
    """把边类型归一化；未显式给出时由 action 推导，未知动作归为 other。"""
    raw = str(edge_type) if edge_type else str(action)
    resolved = EDGE_TYPE_ALIASES.get(raw, raw)
    return resolved if resolved in EDGE_TYPES else "other"


@dataclass(frozen=True, slots=True)
class PlatformNode:
    """可站立平台：x 区间 + 高度。

    spawn/terminal/decoration 只参与地图连通性自检，不影响寻路几何：
    - spawn：出生/锚点平台，连通性以它为起点做正向/反向可达性检查；
    - terminal：允许成为终点的平台（如单向 Boss 房），不因无出边报 ERROR；
    - decoration：装饰性平台（浮空摆件等），豁免孤立/汇点 ERROR。
    """

    node_id: str
    x_min: float
    x_max: float
    y: float
    pass_through: bool = True
    spawn: bool = False
    terminal: bool = False
    decoration: bool = False
    #: 斜坡/起伏平台的真实高度区间（可选）；y 仍为平台代表高度，locate_node 用区间吸附
    y_min: float | None = None
    y_max: float | None = None
    #: 原始水平段几何 (x1, y1, x2, y2)（可选）；用于按 x 求平台真实高度，避免重叠坡误吸附
    segments: tuple[tuple[float, float, float, float], ...] = ()

    def __post_init__(self) -> None:
        if self.x_max <= self.x_min:
            raise ValueError(f"平台 x 区间非法：{self.node_id} [{self.x_min}, {self.x_max}]")
        if (self.y_min is None) != (self.y_max is None):
            raise ValueError(f"平台高度区间必须成对给出：{self.node_id}")
        if self.y_min is not None and self.y_max is not None and self.y_max < self.y_min:
            raise ValueError(f"平台高度区间非法（y_max < y_min）：{self.node_id}")

    def height_at(self, x: float) -> float | None:
        """按原始段几何插值平台在 x 处的真实高度；没有段几何返回 None。"""
        if not self.segments:
            return None
        clamped = min(max(float(x), self.x_min), self.x_max)
        interior: list[float] = []
        boundary: list[float] = []
        for x1, y1, x2, y2 in self.segments:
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
        for x1, y1, x2, y2 in self.segments:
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
        return best[1] if best is not None else None

    def local_heights_near(self, x: float, radius: float = 18.0) -> tuple[float, ...]:
        """返回 x 附近（±radius，容忍小地图横向像素误差）所有原始段的可能高度。"""
        if not self.segments:
            return ()
        lo_search = float(x) - radius
        hi_search = float(x) + radius
        heights: list[float] = []
        for x1, y1, x2, y2 in self.segments:
            lo, hi = (x1, x2) if x1 <= x2 else (x2, x1)
            if hi < lo_search or lo > hi_search:
                continue
            if hi - lo <= 1e-6:
                continue
            clamped = min(max(float(x), lo), hi)
            ratio = (clamped - lo) / (hi - lo)
            ya, yb = (y1, y2) if x1 <= x2 else (y2, y1)
            heights.append(ya + ratio * (yb - ya))
        return tuple(heights)

    def y_distance(self, y: float) -> float:
        """目标高度到平台高度区间的距离；无区间时退化为到代表高度 y 的距离。"""
        if self.y_min is None or self.y_max is None:
            return abs(self.y - y)
        if y < self.y_min:
            return self.y_min - y
        if y > self.y_max:
            return y - self.y_max
        return 0.0


@dataclass(frozen=True, slots=True)
class TopologyEdge:
    """平台之间的有向移动（爬绳、下跳、走桥、跳跃、传送）。

    旧字段（edge_id/from_node/to_node/action/trigger_*/target_x/base_cost）保持不变；
    新增字段全部可选，旧 JSON 不写也能加载：
    - edge_type：几何分类，缺省由 action 推导；
    - takeoff_x / land_x：起跳点与落点 x（jump_across/walk_off 必须给 land_x）；
    - exit_y：离开平台时的 y（走出边缘/跳出平台瞬间的高度）；
    - y_min / y_max：斜坡边的可用高度区间（上坡/下坡走位段）。
    """

    edge_id: str
    from_node: str
    to_node: str
    action: str
    trigger_x_min: float
    trigger_x_max: float
    target_x: float
    base_cost: float = 1.0
    edge_type: str = ""
    takeoff_x: float | None = None
    land_x: float | None = None
    exit_y: float | None = None
    land_y: float | None = None
    y_min: float | None = None
    y_max: float | None = None
    disabled: bool = False
    disabled_reason: str = ""

    def __post_init__(self) -> None:
        if self.trigger_x_max < self.trigger_x_min:
            raise ValueError(f"边触发区间非法：{self.edge_id}")
        if self.base_cost <= 0:
            raise ValueError(f"边代价必须为正：{self.edge_id}")

        resolved_type = normalize_edge_type(self.edge_type, self.action)
        object.__setattr__(self, "edge_type", resolved_type)

        if (self.y_min is None) != (self.y_max is None):
            raise ValueError(f"斜坡边 y_min/y_max 必须成对给出：{self.edge_id}")
        if self.y_min is not None and self.y_max is not None and self.y_max < self.y_min:
            raise ValueError(
                f"斜坡边高度区间非法（y_max < y_min）：{self.edge_id}"
                f" [{self.y_min}, {self.y_max}]"
            )
        if (
            self.y_min is not None
            and resolved_type not in SLOPE_EDGE_TYPES
            and resolved_type != "other"
        ):
            logger.warning(
                "边 %s 的类型 %s 不是斜坡类型却给了 y_min/y_max，已保留但请确认配置",
                self.edge_id,
                resolved_type,
            )
        if resolved_type in LAND_X_REQUIRED_TYPES and self.land_x is None:
            raise ValueError(
                f"{resolved_type} 边必须给出 land_x（落点 x）：{self.edge_id}"
            )

    @property
    def is_slope(self) -> bool:
        """是否带高度区间的斜坡边。"""
        return self.y_min is not None and self.y_max is not None


@dataclass(frozen=True, slots=True)
class TourWaypoint:
    """全图巡游航点：按「当前位置出发代价最小」串联，一个平台只顺路走一遍。

    edge_id 非空时表示「边覆盖任务」：必须实际经过该边（绳索/同图传送门）才算完成。
    """

    node_id: str
    x: float
    y: float
    label: str
    edge_id: str | None = None


@dataclass(frozen=True, slots=True)
class MapIssue:
    """连通性自检单条问题：level 为 ERROR/WARNING，code 供日志与脚本匹配。"""

    level: str
    code: str
    message: str
    node_ids: tuple[str, ...] = ()
    edge_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ConnectivityReport:
    """地图连通性自检结果：Tarjan SCC + 正/反向 BFS 可达性。"""

    map_id: str
    issues: tuple[MapIssue, ...]
    sccs: tuple[tuple[str, ...], ...]
    spawn_node_id: str | None

    @property
    def errors(self) -> tuple[MapIssue, ...]:
        return tuple(issue for issue in self.issues if issue.level == LEVEL_ERROR)

    @property
    def warnings(self) -> tuple[MapIssue, ...]:
        return tuple(issue for issue in self.issues if issue.level == LEVEL_WARNING)

    @property
    def ok(self) -> bool:
        """无 ERROR 即视为可上线（WARNING 只记录日志，不阻断）。"""
        return not self.errors

    def format_issues(self) -> str:
        """多行中文摘要，供 CLI 与启动日志直接打印。"""
        if not self.issues:
            return f"地图 {self.map_id} 连通性自检通过（SCC={len(self.sccs)}，锚点={self.spawn_node_id}）"
        lines = [
            f"[{issue.level}] {issue.code}：{issue.message}"
            for issue in self.issues
        ]
        return "\n".join(lines)


def _optional_float(item: Mapping[str, Any], key: str) -> float | None:
    """读取可选数值字段：缺失或 null 返回 None，其余转 float（非法值抛 ValueError）。"""
    raw = item.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{key} 必须是数字：{raw!r}")
    return float(raw)


def _override_id_set(raw: Any) -> set[str]:
    """把 disable_* 统一成 id 集合（支持单个字符串或数组）。"""
    if raw is None:
        return set()
    if isinstance(raw, str):
        return {raw} if raw else set()
    if isinstance(raw, Sequence):
        return {str(value) for value in raw}
    logger.warning("map_override：disable_* 必须是字符串或数组，已忽略：%r", raw)
    return set()


def _override_items(raw: Any, label: str, key: str) -> list[dict[str, Any]]:
    """把 override 的节点/边段落统一成 list[dict]（既支持对象映射也支持数组）。"""
    if raw is None:
        return []
    if isinstance(raw, Mapping):
        items: list[dict[str, Any]] = []
        id_key = "node_id" if key == "node" else "edge_id"
        for item_id, fields in raw.items():
            if not isinstance(fields, Mapping):
                logger.warning("%s：%s %s 的覆写内容不是对象，已跳过", label, key, item_id)
                continue
            item = {id_key: str(item_id)}
            item.update({str(k): v for k, v in fields.items()})
            items.append(item)
        return items
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    logger.warning("%s：%s 段落必须是对象或数组，已跳过", label, key)
    return []


def apply_override(
    map_data: Mapping[str, Any],
    override: Mapping[str, Any],
    *,
    label: str = "map_override",
) -> dict[str, Any]:
    """按四步确定性顺序合并 map_override：禁用 → 节点覆写 → 边微调 → 手动补边。

    - 顺序固定，同样输入必得同样输出，便于 diff 复盘；
    - 引用了不存在的节点/边时打印 WARNING 并跳过（不猜、不静默新建）；
    - 禁用节点时，所有引用它的边一并删除并 WARNING；
    - 返回深拷贝后的新地图 dict，不改动入参。
    """
    data = copy.deepcopy(dict(map_data))

    known_keys = {
        "description",
        "disable_nodes",
        "disable_edges",
        "node_overrides",
        "edge_overrides",
        "extra_nodes",
        "extra_edges",
        "add_nodes",
        "add_edges",
    }
    unknown = sorted(str(key) for key in override if str(key) not in known_keys)
    if unknown:
        logger.warning("%s：忽略未知字段 %s", label, unknown)

    nodes: list[dict[str, Any]] = [dict(item) for item in data.get("nodes", [])]
    edges: list[dict[str, Any]] = [dict(item) for item in data.get("edges", [])]
    node_ids = {str(item.get("node_id")) for item in nodes}
    edge_ids = {str(item.get("edge_id")) for item in edges}

    # ---- 第 1 步：禁用节点/边 ----
    disable_nodes = _override_id_set(override.get("disable_nodes"))
    for node_id in sorted(disable_nodes):
        if node_id not in node_ids:
            logger.warning("%s：禁用节点 %s 不存在，已跳过", label, node_id)
            continue
        nodes = [item for item in nodes if str(item.get("node_id")) != node_id]
        node_ids.discard(node_id)
        dropped = [
            str(item.get("edge_id"))
            for item in edges
            if str(item.get("from_node")) == node_id or str(item.get("to_node")) == node_id
        ]
        if dropped:
            logger.warning(
                "%s：禁用节点 %s 连带删除 %d 条边 %s",
                label,
                node_id,
                len(dropped),
                dropped,
            )
        edges = [item for item in edges if str(item.get("edge_id")) not in set(dropped)]
        edge_ids.difference_update(dropped)

    disable_edges = _override_id_set(override.get("disable_edges"))
    for edge_id in sorted(disable_edges):
        if edge_id not in edge_ids:
            logger.warning("%s：禁用边 %s 不存在，已跳过", label, edge_id)
            continue
        edges = [item for item in edges if str(item.get("edge_id")) != edge_id]
        edge_ids.discard(edge_id)

    # ---- 第 2 步：节点覆写 ----
    for patch in _override_items(override.get("node_overrides"), label, "node"):
        node_id = str(patch.get("node_id"))
        if node_id not in node_ids:
            logger.warning("%s：节点覆写目标 %s 不存在，已跳过", label, node_id)
            continue
        unknown_fields = sorted(set(patch) - {"node_id"} - OVERRIDE_NODE_FIELDS)
        if unknown_fields:
            logger.warning(
                "%s：节点 %s 的覆写含未知字段 %s，已忽略", label, node_id, unknown_fields
            )
        target = next(item for item in nodes if str(item.get("node_id")) == node_id)
        for field, value in patch.items():
            if field in OVERRIDE_NODE_FIELDS:
                target[str(field)] = value

    # ---- 第 3 步：边微调 ----
    for patch in _override_items(override.get("edge_overrides"), label, "edge"):
        edge_id = str(patch.get("edge_id"))
        if edge_id not in edge_ids:
            logger.warning("%s：边微调目标 %s 不存在，已跳过", label, edge_id)
            continue
        unknown_fields = sorted(set(patch) - {"edge_id"} - OVERRIDE_EDGE_FIELDS)
        if unknown_fields:
            logger.warning(
                "%s：边 %s 的微调含未知字段 %s，已忽略", label, edge_id, unknown_fields
            )
        target = next(item for item in edges if str(item.get("edge_id")) == edge_id)
        for field, value in patch.items():
            if field in OVERRIDE_EDGE_FIELDS:
                target[str(field)] = value

    # ---- 第 4 步：手动补节点/补边 ----
    for raw_node in _override_items(
        override.get("extra_nodes", override.get("add_nodes")), label, "node"
    ):
        node_id = str(raw_node.get("node_id"))
        if not node_id:
            logger.warning("%s：补节点缺少 node_id，已跳过", label)
            continue
        if node_id in node_ids:
            logger.warning("%s：补节点 %s 与已有节点重名，已跳过", label, node_id)
            continue
        nodes.append(dict(raw_node))
        node_ids.add(node_id)

    for raw_edge in _override_items(
        override.get("extra_edges", override.get("add_edges")), label, "edge"
    ):
        edge_id = str(raw_edge.get("edge_id"))
        if not edge_id:
            logger.warning("%s：补边缺少 edge_id，已跳过", label)
            continue
        if edge_id in edge_ids:
            logger.warning("%s：补边 %s 与已有边重名，已跳过", label, edge_id)
            continue
        from_node = str(raw_edge.get("from_node"))
        to_node = str(raw_edge.get("to_node"))
        missing = [node for node in (from_node, to_node) if node not in node_ids]
        if missing:
            logger.warning(
                "%s：补边 %s 引用了不存在的平台 %s，已跳过", label, edge_id, missing
            )
            continue
        edges.append(dict(raw_edge))
        edge_ids.add(edge_id)

    data["nodes"] = nodes
    data["edges"] = edges
    return data


def _tarjan_scc(
    node_ids: Sequence[str], adjacency: Mapping[str, Sequence[str]]
) -> tuple[tuple[str, ...], ...]:
    """迭代版 Tarjan 求强连通分量（避免深图递归爆栈），分量与内部节点均按 id 排序。"""
    index_of: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = 0
    components: list[tuple[str, ...]] = []

    for root in node_ids:
        if root in index_of:
            continue
        index_of[root] = lowlink[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work: list[tuple[str, Any]] = [(root, iter(adjacency[root]))]

        while work:
            node_id, neighbours = work[-1]
            advanced = False
            for neighbour in neighbours:
                if neighbour not in index_of:
                    index_of[neighbour] = lowlink[neighbour] = counter
                    counter += 1
                    stack.append(neighbour)
                    on_stack.add(neighbour)
                    work.append((neighbour, iter(adjacency.get(neighbour, ()))))
                    advanced = True
                    break
                if neighbour in on_stack:
                    lowlink[node_id] = min(lowlink[node_id], index_of[neighbour])
            if advanced:
                continue

            work.pop()
            if work:
                parent = work[-1][0]
                lowlink[parent] = min(lowlink[parent], lowlink[node_id])
            if lowlink[node_id] != index_of[node_id]:
                continue

            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == node_id:
                    break
            components.append(tuple(sorted(component)))

    return tuple(sorted(components, key=lambda comp: comp[0]))


def _bfs(start: str, adjacency: Mapping[str, Sequence[str]]) -> set[str]:
    """从 start 出发的可达集合（含 start 本身）。"""
    seen = {start}
    queue = [start]
    while queue:
        current = queue.pop()
        for neighbour in adjacency.get(current, ()):
            if neighbour in seen:
                continue
            seen.add(neighbour)
            queue.append(neighbour)
    return seen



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

        # 每条边的估计耗时（秒）：A* 与全点对最小代价统一按真实耗时选路
        self._edge_time_cost: dict[str, float] = {
            edge.edge_id: self._estimate_edge_time(edge) for edge in self._edges.values()
        }
        # 经验惩罚（秒）：反复失败的边降权而不是一刀切拉黑，由运行时按实测成功率更新
        self._edge_penalties: dict[str, float] = {}
        # 静态全点对最小代价：Floyd-Warshall 一次算好，供选点做 O(1) 路程评估
        self._all_pairs_cost: dict[tuple[str, str], float] = self._build_all_pairs_cost()

    def tour_fingerprint(self) -> str:
        """地图内容指纹：节点/边几何与开关决定巡游路线，任何变化都应使缓存失效。

        实测校准（calibrate_edge）会改变 land_x/land_y，因此也会正确触发缓存重建。
        """
        payload = {
            "nodes": [
                {
                    "id": node.node_id,
                    "x": [node.x_min, node.x_max],
                    "y": node.y,
                    "segments": node.segments,
                    "pass_through": node.pass_through,
                    "decoration": node.decoration,
                }
                for node in sorted(self._nodes.values(), key=lambda item: item.node_id)
            ],
            "edges": [
                {
                    "id": edge.edge_id,
                    "from": edge.from_node,
                    "to": edge.to_node,
                    "action": edge.action,
                    "trigger": [edge.trigger_x_min, edge.trigger_x_max],
                    "target": edge.target_x,
                    "takeoff": edge.takeoff_x,
                    "land": [edge.land_x, edge.land_y],
                    "exit": edge.exit_y,
                    "disabled": edge.disabled,
                }
                for edge in sorted(self._edges.values(), key=lambda item: item.edge_id)
            ],
        }
        return hashlib.sha1(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    def set_edge_penalty(self, edge_id: str, penalty_sec: float) -> None:
        """给边加经验耗时惩罚（秒）；<=0 表示清除。只影响 A* 选路，不改地图数据。"""
        if penalty_sec <= 0.0:
            self._edge_penalties.pop(edge_id, None)
        else:
            self._edge_penalties[edge_id] = float(penalty_sec)

    def edge_penalty(self, edge_id: str) -> float:
        return self._edge_penalties.get(edge_id, 0.0)

    def calibrate_edge(
        self,
        edge_id: str,
        *,
        land_x: float | None = None,
        land_y: float | None = None,
    ) -> bool:
        """用实测落点/绳顶覆盖解包估计值（仅内存对象，不改地图文件）。

        解包换算的 land_y 与真实坡道落点常差十几像素，直接导致跳成功被判失败；
        用多次成功实测的 EMA 值校准后，落地判定与耗时估计都会贴合实际。
        """
        edge = self._edges.get(edge_id)
        if edge is None:
            return False
        updates: dict[str, float] = {}
        if land_x is not None and (edge.land_x is None or abs(edge.land_x - land_x) > 1.0):
            updates["land_x"] = float(land_x)
        if land_y is not None and (edge.land_y is None or abs(edge.land_y - land_y) > 1.0):
            updates["land_y"] = float(land_y)
        if not updates:
            return False
        calibrated = replace(edge, **updates)
        self._edges[edge_id] = calibrated
        self._edge_time_cost[edge_id] = self._estimate_edge_time(calibrated)
        # 全点对缓存按旧值算过，校准后必须重算，否则巡游串联仍用旧耗时
        self._all_pairs_cost = self._build_all_pairs_cost()
        logger.info("边 %s 已用实测值校准：%s", edge_id, updates)
        return True

    @staticmethod
    def _fall_time(drop: float) -> float:
        """自由落体耗时：先加速到终端速度，之后匀速（与角色下落物理一致）。"""
        if drop <= 0.0:
            return 0.0
        accel_sec = FALL_TERMINAL_SPEED_PX_S / GRAVITY_PX_S2
        accel_drop = 0.5 * GRAVITY_PX_S2 * accel_sec * accel_sec
        if drop <= accel_drop:
            return math.sqrt(2.0 * drop / GRAVITY_PX_S2)
        return accel_sec + (drop - accel_drop) / FALL_TERMINAL_SPEED_PX_S

    def _estimate_edge_time(self, edge: TopologyEdge) -> float:
        """把一条边折算成估计耗时（秒），用于 A* 选路。

        base_cost 是旧地图格式的兼容字段（walk 0.5 / drop 1.2 / jump 1.25 / climb 1.0），
        与距离无关：爬 300px 长绳和 50px 短绳同价，导致寻路偏好「便宜但实际很慢」的方案。
        这里统一改成「固定动作开销 + 距离/速度」，地图文件本身不需要改。
        """
        trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        target_x = edge.target_x if edge.target_x is not None else trigger_x
        run_x = abs(target_x - trigger_x)
        if edge.action == "jump_across" and edge.land_x is not None and edge.takeoff_x is not None:
            # 横向跳跃的耗时取决于「助跑 + 空中推进」整段，而不是触发点那一小段
            run_x = max(run_x, abs(edge.land_x - edge.takeoff_x))
        exit_y = edge.exit_y
        land_y = edge.land_y
        if land_y is None:
            node = self._nodes.get(edge.to_node)
            land_y = node.y if node is not None else exit_y
        drop = 0.0
        if exit_y is not None and land_y is not None:
            drop = land_y - exit_y
        elif exit_y is None and land_y is not None:
            node = self._nodes.get(edge.from_node)
            if node is not None:
                drop = land_y - node.y

        if edge.action == "walk":
            return WALK_EDGE_OVERHEAD_SEC + run_x / WALK_SPEED_PX_S
        if edge.action in ("climb_up", "climb_down", "rope_to_rope"):
            return CLIMB_EDGE_OVERHEAD_SEC + abs(drop) / CLIMB_SPEED_PX_S
        if edge.action in ("drop_down", "walk_off"):
            return (
                DROP_EDGE_OVERHEAD_SEC
                + self._fall_time(max(0.0, drop))
                + run_x / WALK_SPEED_PX_S
            )
        if edge.action == "jump_up":
            return (
                JUMP_EDGE_OVERHEAD_SEC
                + 2.0 * JUMP_LAUNCH_SPEED_PX_S / GRAVITY_PX_S2
                + run_x / WALK_SPEED_PX_S
            )
        if edge.action == "jump_across":
            return JUMP_EDGE_OVERHEAD_SEC + run_x / WALK_SPEED_PX_S
        if edge.action == "portal":
            return PORTAL_EDGE_TIME_SEC
        return DEFAULT_EDGE_TIME_SEC

    def _build_all_pairs_cost(self) -> dict[tuple[str, str], float]:
        node_ids = tuple(self._nodes)
        inf = float("inf")
        dist: dict[tuple[str, str], float] = {
            (src, dst): inf for src in node_ids for dst in node_ids
        }
        for node_id in node_ids:
            dist[(node_id, node_id)] = 0.0
        for edge in self._edges.values():
            if edge.disabled:
                continue
            key = (edge.from_node, edge.to_node)
            cost = self._edge_time_cost[edge.edge_id]
            if cost < dist[key]:
                dist[key] = cost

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
            nodes = [  # noqa: C416
                PlatformNode(
                    node_id=str(item["node_id"]),
                    x_min=float(item["x_min"]),
                    x_max=float(item["x_max"]),
                    y=float(item["y"]),
                    pass_through=bool(item.get("pass_through", True)),
                    spawn=bool(item.get("spawn", False)),
                    terminal=bool(item.get("terminal", False)),
                    decoration=bool(item.get("decoration", False)),
                    y_min=_optional_float(item, "y_min"),
                    y_max=_optional_float(item, "y_max"),
                    segments=tuple(
                        (float(seg[0]), float(seg[1]), float(seg[2]), float(seg[3]))
                        for seg in (item.get("segments") or ())
                    ),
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
                    edge_type=str(item.get("edge_type") or ""),
                    takeoff_x=_optional_float(item, "takeoff_x"),
                    land_x=_optional_float(item, "land_x"),
                    exit_y=_optional_float(item, "exit_y"),
                    land_y=_optional_float(item, "land_y"),
                    y_min=_optional_float(item, "y_min"),
                    y_max=_optional_float(item, "y_max"),
                    disabled=bool(item.get("disabled", False)),
                    disabled_reason=str(item.get("disabled_reason") or ""),
                )
                for item in data.get("edges", [])
            ]
        except (IndexError, KeyError, TypeError, ValueError) as exc:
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

    @classmethod
    def from_files(
        cls, map_path: str, override_path: str | None = None
    ) -> MapTopology:
        """读取地图 JSON，并可选地叠加 map_override.json 后构建拓扑。"""
        with open(map_path, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"地图骨架 JSON 顶层必须是对象：{map_path}")
        if override_path:
            with open(override_path, encoding="utf-8") as handle:
                override = json.load(handle)
            if not isinstance(override, dict):
                raise ValueError(f"map_override JSON 顶层必须是对象：{override_path}")
            data = apply_override(data, override, label=str(override_path))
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

    def edge(self, edge_id: str) -> TopologyEdge | None:
        return self._edges.get(edge_id)

    def min_cost(self, from_node_id: str, to_node_id: str) -> float | None:
        """静态全点对最小代价（估计耗时，单位秒）；同平台 0.0，未知平台或不可达返回 None。"""
        if from_node_id not in self._nodes or to_node_id not in self._nodes:
            return None
        if from_node_id == to_node_id:
            return 0.0
        return self._all_pairs_cost.get((from_node_id, to_node_id))

    def tour_required_edges(self) -> tuple[TopologyEdge, ...]:
        """巡游必须实际经过的边：所有可爬绳索（climb_up）与同图传送门（portal）。"""
        return tuple(
            sorted(
                (
                    edge
                    for edge in self._edges.values()
                    if edge.action in ("climb_up", "portal") and not edge.disabled
                ),
                key=lambda edge: edge.edge_id,
            )
        )

    def build_full_map_tour(
        self,
        margin: float = 64.0,
        start_xy: tuple[float, float] | None = None,
        start_node_id: str | None = None,
    ) -> tuple[TourWaypoint, ...]:
        """生成覆盖所有非装饰平台 + 所有绳索 + 所有同图传送门的**单条长路线**。

        与旧「按平台高度逐层横扫」不同：这里把「一个平台的两端」和「一条必须边」
        各看成一个待办单元，从 `start_xy` 所在平台出发，每一步都选「从当前位置出发
        代价最小」的单元，因此不会走完一个平台就横跨全图回头找下一个：

        - 平台单元按进入方向先走近端再穿到远端，一个平台只在顺路方向走一遍；
        - 边单元到达触发点即执行，执行完的落点平台直接成为下一步起点；
        - 代价 = 步行像素 + `TOUR_EDGE_HOP_COST_PX` × 边跳数，避免为省几十像素绕一次爬绳。

        传入 `start_xy` 时路线从该点所在平台续接，于是「上一次巡游的终点」天然成为
        「下一次巡游的起点」，且不要求先回到出生点。上层已吸附好平台时可直接传
        `start_node_id`，避免小地图纵向量化误差让起点重复吸附失败而退回最低平台。
        """
        if margin < 0.0:
            raise ValueError(f"巡游边距不得为负：{margin}")
        nodes = {node.node_id: node for node in self._nodes.values() if not node.decoration}
        if not nodes:
            return ()
        endpoints = {
            node_id: self._tour_endpoints(node, margin) for node_id, node in nodes.items()
        }

        start_node = self._nodes.get(start_node_id) if start_node_id is not None else None
        if start_node is None and start_xy is not None:
            start_node = self.locate_node(start_xy[0], start_xy[1])
        if start_xy is not None:
            cur_x, cur_y = float(start_xy[0]), float(start_xy[1])
        else:
            if start_node is None:
                start_node = min(
                    (node for node in nodes.values() if not node.decoration),
                    key=lambda node: (-node.y, node.node_id),
                )
            cur_x = (start_node.x_min + start_node.x_max) / 2.0
            cur_y = start_node.y
        cur_node_id = start_node.node_id if start_node is not None else None

        remaining_nodes = list(nodes)
        remaining_edges = list(self.tour_required_edges())
        waypoints: list[TourWaypoint] = []
        while remaining_nodes or remaining_edges:
            best: tuple[float, int, str, str, tuple[float, float]] | None = None
            for node_id in remaining_nodes:
                entry_x, entry_y, _ = min(
                    endpoints[node_id],
                    key=lambda item: math.hypot(item[0] - cur_x, item[1] - cur_y),
                )
                cost = self._tour_step_cost(
                    cur_node_id,
                    node_id,
                    math.hypot(entry_x - cur_x, entry_y - cur_y),
                    current_platform=True,
                )
                candidate = (cost, 0, node_id, "", (entry_x, entry_y))
                if best is None or candidate[:3] < best[:3]:
                    best = candidate
            for edge in remaining_edges:
                approach_x, approach_y = self._tour_edge_approach(edge)
                cost = self._tour_step_cost(
                    cur_node_id,
                    edge.from_node,
                    math.hypot(approach_x - cur_x, approach_y - cur_y),
                )
                candidate = (cost, 1, edge.edge_id, "", (approach_x, approach_y))
                if best is None or candidate[:3] < best[:3]:
                    best = candidate

            if best is None:
                break
            _, kind, ident, _, entry = best
            if kind == 0:
                remaining_nodes.remove(ident)
                block = self._tour_platform_block(nodes[ident], endpoints[ident], entry)
                waypoints.extend(block)
                cur_x, cur_y = block[-1].x, block[-1].y
                cur_node_id = ident
            else:
                edge = next(item for item in remaining_edges if item.edge_id == ident)
                remaining_edges.remove(edge)
                waypoints.append(self._tour_edge_waypoint(edge, entry))
                cur_x, cur_y = self._tour_edge_landing(edge, entry)
                cur_node_id = edge.to_node
        return tuple(waypoints)

    def _tour_endpoints(
        self, node: PlatformNode, margin: float
    ) -> tuple[tuple[float, float, str], ...]:
        """平台两端航点（x 升序）；窄平台只留中央一点，避免两端来回走位被量化误差带出边缘。"""
        width = node.x_max - node.x_min
        if width < margin * 2.0:
            center = (node.x_min + node.x_max) / 2.0
            local_y = node.height_at(center)
            return ((center, node.y if local_y is None else local_y, "中央"),)
        inner = min(float(margin), width / 4.0)
        left = node.x_min + inner
        right = node.x_max - inner
        left_y = node.height_at(left)
        right_y = node.height_at(right)
        points = [(left, node.y if left_y is None else left_y, "左端")]
        if right - left > 1.0:
            points.append((right, node.y if right_y is None else right_y, "右端"))
        return tuple(points)

    def _tour_step_cost(
        self,
        from_node_id: str | None,
        to_node_id: str,
        distance: float,
        *,
        current_platform: bool = False,
    ) -> float:
        """从当前平台到目标平台的估计代价：步行像素 + 边耗时×水平速度（量纲统一为像素）。"""
        if from_node_id is None or from_node_id == to_node_id:
            bonus = TOUR_CURRENT_PLATFORM_BONUS_PX if current_platform else 0.0
            return distance - bonus
        hops = self.min_cost(from_node_id, to_node_id)
        if hops is None:
            return distance + TOUR_UNREACHABLE_COST_PX
        return distance + TOUR_EDGE_HOP_COST_PX * hops

    def _tour_edge_approach(self, edge: TopologyEdge) -> tuple[float, float]:
        """边任务的执行点：把触发段中心夹到源平台范围内，取该处真实高度。"""
        node = self._nodes.get(edge.from_node)
        trigger_x = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        if node is None:
            return trigger_x, 0.0
        trigger_x = min(max(trigger_x, node.x_min), node.x_max)
        local_y = node.height_at(trigger_x)
        return trigger_x, node.y if local_y is None else local_y

    def _tour_edge_landing(
        self, edge: TopologyEdge, approach: tuple[float, float]
    ) -> tuple[float, float]:
        """边执行完的落点：优先用边声明的 land_x/land_y，缺失时退回目标平台高度。"""
        node = self._nodes.get(edge.to_node)
        land_x = edge.land_x if edge.land_x is not None else edge.target_x
        if land_x is None:
            land_x = approach[0]
        if edge.land_y is not None:
            return land_x, edge.land_y
        if node is None:
            return land_x, approach[1]
        local_y = node.height_at(land_x)
        return land_x, node.y if local_y is None else local_y

    def _tour_platform_block(
        self,
        node: PlatformNode,
        points: tuple[tuple[float, float, str], ...],
        entry: tuple[float, float],
    ) -> list[TourWaypoint]:
        """把一个平台的航点按「进入方向」排好：先走近端，再顺路穿到远端。"""
        entry_x = entry[0]
        if len(points) > 1 and abs(entry_x - points[-1][0]) < abs(entry_x - points[0][0]):
            ordered = tuple(reversed(points))
        else:
            ordered = points
        return [
            TourWaypoint(node.node_id, round(x, 2), round(y, 2), f"{node.node_id} {suffix}")
            for x, y, suffix in ordered
        ]

    def _tour_edge_waypoint(
        self, edge: TopologyEdge, approach: tuple[float, float]
    ) -> TourWaypoint:
        return TourWaypoint(
            edge.from_node,
            round(approach[0], 2),
            round(approach[1], 2),
            f"边 {edge.edge_id}（{edge.action}：{edge.from_node}→{edge.to_node}）",
            edge_id=edge.edge_id,
        )

    # ---------------- 连通性自检 ----------------

    def validate_connectivity(self) -> ConnectivityReport:
        """Tarjan SCC + 正向/反向 BFS：把"掉下去上不来"和"到不了"显式分级报出。

        分级规则（ERROR 阻断上线，WARNING 只留日志）：
        - ERROR MAP_EMPTY：地图没有任何平台；
        - ERROR ISOLATED_NODE：多平台地图里既无入边也无出边，且不是装饰/出生点/绳门端点；
        - ERROR SINK_SCC：汇点强连通分量（无对外出边），缺上行爬绳/传送/跳跃边；
          含出生点或被标记 terminal/decoration 的分量豁免；
        - WARNING NO_SPAWN_DECLARED：多平台地图未显式标记 spawn，已回退到最低平台做锚点；
        - WARNING MULTIPLE_SPAWN：多个 spawn，只用 id 最小的那个；
        - WARNING UNREACHABLE_NODE：从锚点正向 BFS 到不了；
        - WARNING NO_RETURN_NODE：能到但回不到锚点（反向 BFS 不可达）。
        """
        node_ids = tuple(self._nodes)
        if not node_ids:
            issue = MapIssue(LEVEL_ERROR, "MAP_EMPTY", "地图没有任何平台节点，无法寻路")
            return ConnectivityReport(self.map_id, (issue,), (), None)

        adjacency = {node_id: [] for node_id in node_ids}
        reverse: dict[str, list[str]] = {node_id: [] for node_id in node_ids}
        for edge in self._edges.values():
            if edge.disabled:
                continue
            if edge.to_node not in adjacency[edge.from_node]:
                adjacency[edge.from_node].append(edge.to_node)
            if edge.from_node not in reverse[edge.to_node]:
                reverse[edge.to_node].append(edge.from_node)
        for node_id in node_ids:
            adjacency[node_id].sort()
            reverse[node_id].sort()

        sccs = _tarjan_scc(node_ids, adjacency)
        scc_members = {node_id: index for index, comp in enumerate(sccs) for node_id in comp}

        issues: list[MapIssue] = []
        multi_node = len(node_ids) > 1

        # 锚点：显式 spawn 优先，否则回退到最低平台（y 最大）
        spawns = sorted(node_id for node_id in node_ids if self._nodes[node_id].spawn)
        if len(spawns) > 1:
            issues.append(
                MapIssue(
                    LEVEL_WARNING,
                    "MULTIPLE_SPAWN",
                    f"地图标记了多个出生点 {spawns}，只用 {spawns[0]} 做连通性锚点",
                    tuple(spawns),
                )
            )
        if spawns:
            spawn_id: str | None = spawns[0]
        else:
            spawn_id = sorted(node_ids, key=lambda nid: (-self._nodes[nid].y, nid))[0]
            if multi_node:
                issues.append(
                    MapIssue(
                        LEVEL_WARNING,
                        "NO_SPAWN_DECLARED",
                        f"地图未标记 spawn，已用最低平台 {spawn_id} 作为连通性锚点",
                        (spawn_id,),
                    )
                )

        # 孤立节点：无任何入边/出边（自环不算连接）
        isolated: set[str] = set()
        for node_id in node_ids:
            node = self._nodes[node_id]
            if adjacency[node_id] or reverse[node_id]:
                continue
            isolated.add(node_id)
            if not multi_node:
                continue
            if node.decoration:
                logger.info("孤立平台 %s 已标记 decoration，豁免 ERROR", node_id)
                continue
            if node.spawn:
                logger.warning("孤立平台 %s 是出生点：请补边，否则机器人出生后无路可走", node_id)
                continue
            issues.append(
                MapIssue(
                    LEVEL_ERROR,
                    "ISOLATED_NODE",
                    f"孤立平台 {node_id}：没有任何入边/出边，也不是装饰平台或绳门端点；"
                    "请在节点上补爬绳/跳跃/传送边，或标记 decoration",
                    (node_id,),
                )
            )

        # 汇点 SCC：无对外出边的强连通分量（掉下去上不来）
        for index, comp in enumerate(sccs):
            members = set(comp)
            if members <= isolated:
                continue  # 已在孤立节点里报过，不重复
            has_outgoing = any(
                scc_members[nxt] != index
                for node_id in comp
                for nxt in adjacency[node_id]
            )
            if has_outgoing:
                continue
            if spawn_id in members:
                continue
            if any(
                self._nodes[node_id].terminal or self._nodes[node_id].decoration
                for node_id in comp
            ):
                logger.info("汇点 SCC %s 已标记 terminal/decoration，豁免 ERROR", list(comp))
                continue
            issues.append(
                MapIssue(
                    LEVEL_ERROR,
                    "SINK_SCC",
                    f"汇点强连通分量 {list(comp)}：没有对外出边，掉进去就上不来；"
                    "请补 climb_up/jump_up/teleport 等上行边，或在终点平台标记 terminal",
                    tuple(comp),
                )
            )

        # 正向/反向可达性
        if spawn_id is not None:
            reachable = _bfs(spawn_id, adjacency)
            returnable = _bfs(spawn_id, reverse)
            for node_id in node_ids:
                if node_id == spawn_id:
                    continue
                if node_id not in reachable:
                    issues.append(
                        MapIssue(
                            LEVEL_WARNING,
                            "UNREACHABLE_NODE",
                            f"平台 {node_id} 从锚点 {spawn_id} 无法到达",
                            (node_id,),
                        )
                    )
                    continue
                if node_id not in returnable:
                    issues.append(
                        MapIssue(
                            LEVEL_WARNING,
                            "NO_RETURN_NODE",
                            f"平台 {node_id} 无法回到锚点 {spawn_id}（单向通道）",
                            (node_id,),
                        )
                    )

        return ConnectivityReport(self.map_id, tuple(issues), sccs, spawn_id)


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
            (min(edge.from_node, edge.to_node), max(edge.from_node, edge.to_node))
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
                pair_key = (
                    min(upper.node_id, lower.node_id),
                    max(upper.node_id, lower.node_id),
                )
                if pair_key in existing_drop_pairs:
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

    def floor_height(
        self,
        x: float,
        y: float,
        y_tolerance: float = 60.0,
        x_tolerance: float = 10.0,
    ) -> float | None:
        """返回 x 处最接近 y 的真实地面高度；附近没有地面段返回 None。

        小地图黄点纵轴存在数十像素偏差（点精灵底边对齐脚底 + 量化），
        直接拿观测 y 去探空会把「读数偏低」误判成「前方是空隙」；
        先用本方法取到脚下真实地面高度，再用它作为探空基准。
        """
        best: float | None = None
        for node in self._nodes.values():
            if x < node.x_min - x_tolerance or x > node.x_max + x_tolerance:
                continue
            for height in node.local_heights_near(x, radius=x_tolerance):
                distance = abs(height - y)
                if distance > y_tolerance:
                    continue
                if best is None or distance < abs(best - y):
                    best = height
        return best

    def has_floor(
        self,
        x: float,
        y: float,
        y_tolerance: float = 32.0,
        x_tolerance: float = 10.0,
    ) -> bool:
        """探空：坐标正下方是否有**真实地面段**（按原始段几何，不看节点 x 区间）。

        一个平台节点可能由多段地面拼成，节点 x 区间覆盖到的地方不一定有地面：
        多段节点内部存在空隙时，`locate_node` 会因节点高度区间命中而误判「脚下有地」，
        于是按目标 x 一路走进空隙掉到下层。走位前必须用本方法逐段探空。
        """
        for node in self._nodes.values():
            if x < node.x_min - x_tolerance or x > node.x_max + x_tolerance:
                continue
            for height in node.local_heights_near(x, radius=x_tolerance):
                if abs(height - y) <= y_tolerance:
                    return True
        return False

    def shares_surface(
        self,
        node_a: str,
        node_b: str,
        y_tolerance: float = 24.0,
        min_overlap_x: float = 16.0,
    ) -> bool:
        """两块平台是否其实是**同一块地面**（x 重叠且重叠处高度差在容差内）。

        解包数据里存在 p39/p43、p66/p68、p75/p77 这类上下重叠、高度只差几像素的
        重复平台：吸附时根本不可区分（y 读数差 16px 就能在两者间翻转），
        于是「到达对侧平台」永远判不出来。巡游到达判定按本方法把它们视为同一块地面。
        """
        if node_a == node_b:
            return False
        a = self._nodes.get(node_a)
        b = self._nodes.get(node_b)
        if a is None or b is None:
            return False
        lo = max(a.x_min, b.x_min)
        hi = min(a.x_max, b.x_max)
        if hi - lo < min_overlap_x:
            return False
        probe_x = (lo + hi) / 2.0
        height_a = a.height_at(probe_x)
        height_b = b.height_at(probe_x)
        if height_a is None:
            height_a = a.y
        if height_b is None:
            height_b = b.y
        return abs(height_a - height_b) <= y_tolerance

    def locate_node(
        self,
        x: float,
        y: float,
        y_tolerance: float = 12.0,
        x_tolerance: float = 8.0,
    ) -> PlatformNode | None:
        """把世界坐标吸附到最近的可站立平台；找不到返回 None。"""
        best: tuple[tuple[float, float, float, str], PlatformNode] | None = None
        for node in self._nodes.values():
            if x < node.x_min - x_tolerance or x > node.x_max + x_tolerance:
                continue
            near_heights = node.local_heights_near(x, radius=18.0)
            if near_heights:
                # 平台边界/台阶处小地图 x 可能偏到相邻段，取附近段中高度最接近者
                local_y = min(near_heights, key=lambda value: abs(value - y))
                y_distance = abs(local_y - y)
                reference_y = local_y
            else:
                y_distance = node.y_distance(y)
                reference_y = node.y
            if y_distance > y_tolerance:
                continue
            if node.x_min <= x <= node.x_max:
                interval_distance = 0.0
            else:
                interval_distance = min(abs(x - node.x_min), abs(x - node.x_max))
            # 有原始段几何时按 x 处真实高度吸附，避免整图大坡的 y 区间吞掉小平台；
            # 没有几何时退化为区间距离 + 标称高度接近程度打破平局。
            key = (y_distance, interval_distance, abs(reference_y - y), node.node_id)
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
        start_node_id: str | None = None,
    ) -> list[TopologyEdge] | None:
        """A* 求最低代价有向边序列；已在本平台返回空表；不可达返回 None。

        start_node_id 允许上层传入已吸附好的起点平台，避免小地图纵向误差让起点重复吸附失败。
        """
        if start_node_id is not None:
            start_node = self._nodes.get(start_node_id)
        else:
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
                if edge.disabled or edge.edge_id in blocked_edges:
                    continue
                tentative = g_score[node_id] + self._edge_time_cost.get(
                    edge.edge_id, edge.base_cost
                ) + self._edge_penalties.get(edge.edge_id, 0.0)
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
    """路径锁存防抖：锁存期内目标不变且路径未被拉黑时，不因更短候选而抖动切换。

    除锁存外还承担"局部重规划"：落地偏离目标平台时用 rebase() 只重算到原目标的
    局部路径（保留目标与任务链），而不是清空锁存从零重启。
    """

    def __init__(self, lock_duration_sec: float = PATH_LOCK_DURATION_SEC) -> None:
        if lock_duration_sec <= 0:
            raise ValueError(f"锁存时长必须为正：{lock_duration_sec}")
        self._lock_duration_sec = lock_duration_sec
        self._goal_node: str | None = None
        self._goal_xy: tuple[float, float] | None = None
        self._path: list[TopologyEdge] | None = None
        self._locked_at = 0.0

    @property
    def lock_duration_sec(self) -> float:
        return self._lock_duration_sec

    @property
    def locked_goal(self) -> str | None:
        return self._goal_node

    @property
    def locked_goal_xy(self) -> tuple[float, float] | None:
        return self._goal_xy

    @property
    def locked_path(self) -> list[TopologyEdge] | None:
        return None if self._path is None else list(self._path)

    def invalidate(self) -> None:
        """显式解锁：换图、到达后、或动作完成需重新规划时调用。"""
        self._goal_node = None
        self._goal_xy = None
        self._path = None
        self._locked_at = 0.0

    def reset(self) -> None:
        """reset() 与 invalidate() 等价，供通用复位路径调用。"""
        self.invalidate()

    def update(
        self,
        goal_node: str,
        candidate_path: list[TopologyEdge] | None,
        blocked_edges: AbstractSet[str],
        now: float | None = None,
        goal_xy: tuple[float, float] | None = None,
    ) -> list[TopologyEdge] | None:
        """返回应当执行的路径；锁存有效期内保持原路径，否则按候选重上锁。"""
        current = time.monotonic() if now is None else float(now)

        if goal_xy is not None:
            self._goal_xy = (float(goal_xy[0]), float(goal_xy[1]))
        elif self._goal_node != goal_node:
            self._goal_xy = None  # 目标换了又没给坐标：不沿用旧目标点

        if self._path is not None and self._goal_node == goal_node:
            within_lock = (current - self._locked_at) < self._lock_duration_sec
            unblocked = all(edge.edge_id not in blocked_edges for edge in self._path)
            if within_lock and unblocked:
                return list(self._path)

        self._goal_node = goal_node
        self._path = None if candidate_path is None else list(candidate_path)
        self._locked_at = current
        return self.locked_path

    def rebase(
        self,
        topology: MapTopology,
        current_x: float,
        current_y: float,
        blocked_edges: AbstractSet[str] = frozenset(),
        now: float | None = None,
        start_node_id: str | None = None,
    ) -> list[TopologyEdge] | None:
        """落地偏离/位置跳变后，只重算到原锁存目标的局部路径。

        - 目标不变（locked_goal/locked_goal_xy 保留），不重启任务链；
        - 目标点缺失时退化为目标平台中心，仍按平台吸附，不猜坐标；
        - 目标不可达返回 None 并显式告警，把"原地等待重规划"交给上层决定。
        """
        current = time.monotonic() if now is None else float(now)
        if self._goal_node is None:
            return None

        goal_node = topology.node(self._goal_node)
        goal_xy = self._goal_xy
        if goal_xy is None:
            if goal_node is None:
                logger.warning("局部重规划失败：锁存目标 %s 已不在当前地图", self._goal_node)
                self._path = None
                self._locked_at = current
                return None
            goal_xy = ((goal_node.x_min + goal_node.x_max) / 2.0, goal_node.y)

        planned = topology.plan_path(
            current_x,
            current_y,
            goal_xy[0],
            goal_xy[1],
            blocked_edges=blocked_edges,
            start_node_id=start_node_id,
        )
        self._locked_at = current
        if planned is None:
            self._path = None
            logger.warning(
                "局部重规划失败：从 (%.1f,%.1f) 到原目标 %s 无路可达（blocked=%s）",
                current_x,
                current_y,
                self._goal_node,
                sorted(blocked_edges),
            )
            return None
        self._path = planned
        return list(planned)
