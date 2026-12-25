"""地图经验记忆：空间热度、刷新节拍与安全休息点。

轻量统计式强化学习（非神经网络、无外部依赖）：
- 把每个平台按固定步长切分为区间格子 ZoneKey(node_id, bin_idx)；
- 看到怪物 → 该格子累加「刷怪热度分」并重置无怪计时；
- 角色经过但该格子无怪 → 热度衰减并累加「安全清净分」；
- 用「上次清光 → 再次刷怪」的时间差做指数滑动平均，估计刷新周期；
- 输出候选刷怪点评分（衰减热度 × 刷新就绪度）与安全休息点。

本模块只做统计与打分，不寻路、不发任何键鼠指令。
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from spatial.topology import MapTopology, PlatformNode

logger = logging.getLogger(__name__)

MEMORY_SCHEMA_VERSION = 2
#: 兼容读取的旧版 schema：v1 没有 action/trigger_x_offset/release_lead/geom_key/updated_at
MEMORY_SCHEMA_VERSION_LEGACY = 1

DEFAULT_BIN_WIDTH = 100.0
DEFAULT_EMA_ALPHA = 0.3
#: 边参数（触发点偏移 / 提前收键）的 EMA 平滑系数
EDGE_PARAM_EMA_ALPHA = 0.3
#: 单图实测参数生效门槛：样本数不足时不得当作先验
EDGE_PARAM_MIN_SAMPLES = 2
#: 触发点偏移硬限幅（px）
EDGE_TRIGGER_X_OFFSET_LIMIT = 48.0
#: 空中提前收键补偿硬限幅（px）
EDGE_RELEASE_LEAD_LIMIT = 32.0
HOT_GAIN = 1.0
HOT_VISIT_DECAY = 0.7
SAFE_GAIN = 1.0
SAFE_PENALTY = 5.0
DEFAULT_DECAY_HALF_LIFE = 600.0
DEFAULT_MIN_SAFE_SCORE = 3.0
DEFAULT_TRAVEL_COST_WEIGHT = 0.15
DEFAULT_VISIBLE_FLOOR_TOLERANCE = 60.0
DEFAULT_VISIBILITY_X_MARGIN = 16.0
#: 边失败率惩罚上限（秒）：失败率刚过半为 0，全部失败时封顶 5 秒
DEFAULT_EDGE_PENALTY_MAX_SEC = 5.0
PLATFORM_COUNT_WEIGHT_CAP = 3.0
UNSEEN_ALIVE_PRIOR = 0.5
SAFE_DECAY_HALF_LIFE = 3600.0


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


@dataclass(frozen=True, slots=True)
class ZoneKey:
    """平台上的一个区间格子：node_id + 全局固定步长切分出的格号。"""

    node_id: str
    bin_idx: int


@dataclass(frozen=True, slots=True)
class PlatformSpawnMemory:
    """决策层可读的平台刷怪记忆：数量 + 刷新间隔 + 最近观测时间。"""

    node_id: str
    last_count: int
    avg_count: float
    max_count: int
    respawn_interval_sec: float | None
    last_seen_at: float | None
    last_cleared_at: float | None
    sightings: int
    spawn_events: int
    observed: bool = False
    last_visible_at: float | None = None


@dataclass(frozen=True, slots=True)
class PlatformMonsterEstimate:
    """单个平台在当前时刻的怪物数量估计（区分可见/窗口外与数据来源）。"""

    node_id: str
    visible: bool
    observed: bool
    last_count: int
    expected_count: float
    estimated_alive_count: float
    respawn_interval_sec: float | None
    respawn_readiness: float | None
    interval_from_map: bool
    count_source: str
    alive_source: str
    last_seen_at: float | None
    last_cleared_at: float | None


@dataclass(frozen=True, slots=True)
class MapMonsterOverview:
    """整张地图的平台怪物估计汇总，供决策层判断可见/窗口外怪物分布。"""

    visible_node_ids: tuple[str, ...]
    platforms: tuple[PlatformMonsterEstimate, ...]
    visible_monster_count: int
    offscreen_estimated_count: float
    map_avg_count: float
    map_respawn_interval_sec: float | None


class _PlatformStats:
    """单个平台的刷怪观测统计（仅本模块内部使用）。"""

    __slots__ = (
        "last_count",
        "avg_count",
        "max_count",
        "respawn_interval_sec",
        "last_seen_at",
        "last_cleared_at",
        "last_visible_at",
        "sightings",
        "spawn_events",
        "observed",
    )

    def __init__(self) -> None:
        self.last_count = 0
        self.avg_count = 0.0
        self.max_count = 0
        self.respawn_interval_sec: float | None = None
        self.last_seen_at: float | None = None
        self.last_cleared_at: float | None = None
        self.last_visible_at: float | None = None
        self.sightings = 0
        self.spawn_events = 0
        self.observed = False


class _ZoneStats:
    """单个格子的可变统计量（仅本模块内部使用，不跨层传递）。"""

    __slots__ = (
        "hot_score",
        "safe_score",
        "last_cleared_time",
        "last_respawn_time",
        "last_visited_time",
        "respawn_interval_sec",
    )

    def __init__(self) -> None:
        self.hot_score = 0.0
        self.safe_score = 0.0
        self.last_cleared_time: float | None = None
        self.last_respawn_time: float | None = None
        self.last_visited_time: float | None = None
        self.respawn_interval_sec: float | None = None


class MapExperienceMemory:
    """按平台格子累积刷怪热度/安全清净分，并估计刷新周期的经验记忆。"""

    def __init__(
        self,
        bin_width: float = DEFAULT_BIN_WIDTH,
        ema_alpha: float = DEFAULT_EMA_ALPHA,
        map_id: str = "",
    ) -> None:
        if bin_width <= 0:
            raise ValueError(f"格子步长必须为正：{bin_width}")
        if not 0.0 < ema_alpha <= 1.0:
            raise ValueError(f"EMA 平滑系数必须落在 (0, 1]：{ema_alpha}")
        self._bin_width = float(bin_width)
        self._ema_alpha = float(ema_alpha)
        self._map_id = str(map_id)
        self._zones: dict[ZoneKey, _ZoneStats] = {}
        self._platforms: dict[str, _PlatformStats] = {}
        # 每条边的实测执行经验：成功率用于寻路降权，实测落点/绳顶用于校准解包估计值
        self._edges: dict[str, dict[str, Any]] = {}
        self._last_visible_nodes: frozenset[str] = frozenset()

    # ---------------- 边执行经验（绳索/跳跃/传送门） ----------------

    def record_edge_event(self, event: dict[str, Any]) -> None:
        """累计一条边的执行结果；成功时用 EMA 平滑实测落点，失败时记原因。

        除成功率外还维护「在线微调」参数（动作类型 / 触发点偏移 / 提前收键 / 几何桶键），
        供裁决层下次同边执行时直接带入，避免反复踩同一个坑。
        """
        edge_id = str(event.get("edge_id", "") or "")
        if not edge_id:
            return
        stats = self._edges.setdefault(edge_id, {"success": 0, "fail": 0})
        if event.get("result") == "success":
            stats["success"] = int(stats.get("success", 0)) + 1
            for field, key in (("land_x", "measured_land_x"), ("land_y", "measured_land_y")):
                value = event.get(field)
                if isinstance(value, (int, float)):
                    previous = stats.get(key)
                    stats[key] = (
                        float(value)
                        if previous is None
                        else 0.7 * float(previous) + 0.3 * float(value)
                    )
        else:
            stats["fail"] = int(stats.get("fail", 0)) + 1
            if event.get("reason"):
                stats["last_fail_reason"] = str(event["reason"])
        action = event.get("action")
        if isinstance(action, str) and action:
            stats["action"] = action
        geom_key = event.get("geom_key")
        if isinstance(geom_key, str) and geom_key:
            stats["geom_key"] = geom_key
        if stats.get("param_prior_missing") and (
            isinstance(event.get("trigger_x_offset"), (int, float))
            or isinstance(event.get("release_lead"), (int, float))
        ):
            # 首次拿到真实实测参数：丢掉 v1 补出来的 0.0 占位，直接取本次值
            stats.pop("param_prior_missing", None)
            stats.pop("trigger_x_offset", None)
            stats.pop("release_lead", None)
        self._update_edge_param(
            stats,
            "trigger_x_offset",
            event.get("trigger_x_offset"),
            EDGE_TRIGGER_X_OFFSET_LIMIT,
            symmetric=True,
        )
        self._update_edge_param(
            stats, "release_lead", event.get("release_lead"), EDGE_RELEASE_LEAD_LIMIT
        )
        updated_at = event.get("updated_at")
        stats["updated_at"] = (
            float(updated_at) if isinstance(updated_at, (int, float)) else time.time()
        )

    @staticmethod
    def _update_edge_param(
        stats: dict[str, Any],
        key: str,
        value: Any,
        limit: float,
        *,
        symmetric: bool = False,
    ) -> None:
        """带硬限幅的 EMA 更新：单次脏数据不得把参数推到危险区。"""
        if not isinstance(value, (int, float)):
            return
        low = -limit if symmetric else 0.0
        clipped = min(limit, max(low, float(value)))
        previous = stats.get(key)
        stats[key] = (
            clipped
            if previous is None
            else (1.0 - EDGE_PARAM_EMA_ALPHA) * float(previous) + EDGE_PARAM_EMA_ALPHA * clipped
        )

    def edge_param_prior(self, edge_id: str) -> dict[str, float] | None:
        """该边是否真的学到过参数：v1 老记录只有成败计数时返回 None。

        只在「确实记录过实测参数」时返回参数，避免老记录补出来的 0.0 占位值
        把优先级更高的跨图几何先验整套盖住。
        """
        stats = self._edges.get(edge_id) or {}
        if not stats or stats.get("param_prior_missing"):
            return None
        return self.edge_params(edge_id)

    def edge_params(self, edge_id: str) -> dict[str, float]:
        """该边可用的在线微调参数（只读）：偏移/提前收键/实测落点。"""
        stats = self._edges.get(edge_id) or {}
        params: dict[str, float] = {
            "trigger_x_offset": float(stats.get("trigger_x_offset", 0.0)),
            "release_lead": max(
                0.0, min(EDGE_RELEASE_LEAD_LIMIT, float(stats.get("release_lead", 0.0)))
            ),
        }
        for key in ("measured_land_x", "measured_land_y"):
            if key in stats:
                params[key] = float(stats[key])
        return params

    def edge_samples(self, edge_id: str) -> int:
        stats = self._edges.get(edge_id) or {}
        return int(stats.get("success", 0)) + int(stats.get("fail", 0))

    def edge_success_rate(self, edge_id: str) -> float | None:
        """单边成功率；样本不足 EDGE_PARAM_MIN_SAMPLES 时返回 None（不拿 1 次当结论）。"""
        stats = self._edges.get(edge_id) or {}
        total = int(stats.get("success", 0)) + int(stats.get("fail", 0))
        if total < EDGE_PARAM_MIN_SAMPLES:
            return None
        return int(stats.get("success", 0)) / total

    def edge_penalty(self, edge_id: str) -> float:
        """失败率惩罚（秒）：样本 <2 或失败率 <=50% 不罚，之后线性到封顶 5 秒。"""
        stats = self._edges.get(edge_id)
        if not stats:
            return 0.0
        total = int(stats.get("success", 0)) + int(stats.get("fail", 0))
        if total < 2:
            return 0.0
        ratio = int(stats.get("fail", 0)) / total
        if ratio <= 0.5:
            return 0.0
        return min(
            DEFAULT_EDGE_PENALTY_MAX_SEC, (ratio - 0.5) * 2.0 * DEFAULT_EDGE_PENALTY_MAX_SEC
        )

    def edge_measurement(self, edge_id: str) -> dict[str, float]:
        """该边的实测落点（EMA 平滑后），供校准解包估计值。"""
        stats = self._edges.get(edge_id) or {}
        return {
            key: float(stats[key])
            for key in ("measured_land_x", "measured_land_y")
            if key in stats
        }

    def edge_successes(self, edge_id: str) -> int:
        return int((self._edges.get(edge_id) or {}).get("success", 0))

    @property
    def map_id(self) -> str:
        return self._map_id

    @property
    def zone_count(self) -> int:
        return len(self._zones)

    # ---------------- 持久化 ----------------

    def to_dict(self) -> dict[str, Any]:
        zones: list[dict[str, Any]] = []
        for key, stats in self._zones.items():
            zones.append(
                {
                    "node_id": key.node_id,
                    "bin_idx": key.bin_idx,
                    "hot_score": stats.hot_score,
                    "safe_score": stats.safe_score,
                    "last_cleared_time": stats.last_cleared_time,
                    "last_respawn_time": stats.last_respawn_time,
                    "last_visited_time": stats.last_visited_time,
                    "respawn_interval_sec": stats.respawn_interval_sec,
                }
            )
        platforms: dict[str, dict[str, Any]] = {}
        for node_id, stats in self._platforms.items():
            platforms[node_id] = {
                "last_count": stats.last_count,
                "avg_count": stats.avg_count,
                "max_count": stats.max_count,
                "respawn_interval_sec": stats.respawn_interval_sec,
                "last_seen_at": stats.last_seen_at,
                "last_cleared_at": stats.last_cleared_at,
                "last_visible_at": stats.last_visible_at,
                "sightings": stats.sightings,
                "spawn_events": stats.spawn_events,
                "observed": stats.observed,
            }
        return {
            "schema_version": MEMORY_SCHEMA_VERSION,
            "map_id": self._map_id,
            "bin_width": self._bin_width,
            "ema_alpha": self._ema_alpha,
            "zones": zones,
            "platforms": platforms,
            "edges": self._edges,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MapExperienceMemory":
        if not isinstance(data, dict):
            raise ValueError("地图经验记忆 JSON 顶层必须为对象")
        version = data.get("schema_version")
        if version not in (MEMORY_SCHEMA_VERSION, MEMORY_SCHEMA_VERSION_LEGACY):
            raise ValueError(f"不支持的地图经验记忆版本：{version!r}")
        if version == MEMORY_SCHEMA_VERSION_LEGACY:
            logger.info(
                "地图经验记忆为旧版 schema v1，已按 v2 兼容加载（缺失的边参数取默认值）"
            )
        memory = cls(
            bin_width=float(data.get("bin_width", DEFAULT_BIN_WIDTH)),
            ema_alpha=float(data.get("ema_alpha", DEFAULT_EMA_ALPHA)),
            map_id=str(data.get("map_id", "")),
        )
        zones = data.get("zones")
        if zones is not None and not isinstance(zones, list):
            raise ValueError("地图经验记忆 zones 必须为列表")
        for item in zones or []:
            if not isinstance(item, dict):
                raise ValueError("地图经验记忆 zone 条目非法")
            key = ZoneKey(str(item["node_id"]), int(item["bin_idx"]))
            stats = _ZoneStats()
            stats.hot_score = float(item.get("hot_score", 0.0))
            stats.safe_score = float(item.get("safe_score", 0.0))
            stats.last_cleared_time = _optional_float(item.get("last_cleared_time"))
            stats.last_respawn_time = _optional_float(item.get("last_respawn_time"))
            stats.last_visited_time = _optional_float(item.get("last_visited_time"))
            stats.respawn_interval_sec = _optional_float(item.get("respawn_interval_sec"))
            memory._zones[key] = stats
        platforms = data.get("platforms")
        if platforms is not None and not isinstance(platforms, dict):
            raise ValueError("地图经验记忆 platforms 必须为对象")
        for node_id, item in (platforms or {}).items():
            if not isinstance(item, dict):
                raise ValueError("地图经验记忆 platform 条目非法")
            stats = _PlatformStats()
            stats.last_count = int(item.get("last_count", 0))
            stats.avg_count = float(item.get("avg_count", 0.0))
            stats.max_count = int(item.get("max_count", 0))
            stats.respawn_interval_sec = _optional_float(item.get("respawn_interval_sec"))
            stats.last_seen_at = _optional_float(item.get("last_seen_at"))
            stats.last_cleared_at = _optional_float(item.get("last_cleared_at"))
            stats.last_visible_at = _optional_float(item.get("last_visible_at"))
            stats.sightings = int(item.get("sightings", 0))
            stats.spawn_events = int(item.get("spawn_events", 0))
            stats.observed = bool(item.get("observed", False))
            memory._platforms[str(node_id)] = stats
        edges = data.get("edges")
        if edges is not None and not isinstance(edges, dict):
            raise ValueError("地图经验记忆 edges 必须为对象")
        for edge_id, item in (edges or {}).items():
            if not isinstance(item, dict):
                raise ValueError("地图经验记忆 edge 条目非法")
            stats = dict(item)
            # v1 没有这些字段：补齐默认值，保证下游读到的形状一致
            legacy_params = (
                "trigger_x_offset" not in stats and "release_lead" not in stats
            )
            stats.setdefault("action", "")
            stats.setdefault("trigger_x_offset", 0.0)
            stats.setdefault("release_lead", 0.0)
            stats.setdefault("geom_key", "")
            stats.setdefault("updated_at", 0.0)
            if legacy_params:
                # v1 老记录只有成败计数，没有任何实测参数：这里补的 0.0 只是占位，
                # 不能当成本边"学会的参数"，否则会把跨图几何先验整个盖掉
                stats["param_prior_missing"] = True
            memory._edges[str(edge_id)] = stats
        return memory

    def save(self, path: str | os.PathLike[str]) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temp, target)

    @classmethod
    def load(
        cls,
        path: str | os.PathLike[str],
        expected_map_id: str | None = None,
    ) -> "MapExperienceMemory":
        target = Path(path)
        payload = json.loads(target.read_text(encoding="utf-8"))
        memory = cls.from_dict(payload)
        if expected_map_id is not None and memory.map_id and memory.map_id != expected_map_id:
            raise ValueError(
                f"地图经验记忆地图不匹配：期望 {expected_map_id}，文件为 {memory.map_id}"
            )
        return memory

    # ---------------- 基础查询 ----------------

    @property
    def bin_width(self) -> float:
        return self._bin_width

    @property
    def ema_alpha(self) -> float:
        return self._ema_alpha

    @property
    def zones(self) -> tuple[ZoneKey, ...]:
        return tuple(self._zones)

    def bin_index(self, x: float) -> int:
        """世界 x 落在的格号：int(x // bin_width)，负数也向下取整。"""
        return int(float(x) // self._bin_width)

    def zone_of(self, node_id: str, x: float) -> ZoneKey:
        return ZoneKey(node_id, self.bin_index(x))

    def respawn_interval_sec(self, node_id: str, x: float) -> float | None:
        """该格子当前的刷新周期估计；从未观测到"清光→再刷"则返回 None。"""
        stats = self._zones.get(ZoneKey(node_id, self.bin_index(x)))
        return None if stats is None else stats.respawn_interval_sec

    def _stats(self, zone: ZoneKey) -> _ZoneStats:
        stats = self._zones.get(zone)
        if stats is None:
            stats = _ZoneStats()
            self._zones[zone] = stats
        return stats

    def _platform_stats(self, node_id: str) -> _PlatformStats:
        stats = self._platforms.get(node_id)
        if stats is None:
            stats = _PlatformStats()
            self._platforms[node_id] = stats
        return stats

    def platform_spawn(self, node_id: str) -> PlatformSpawnMemory | None:
        """查询某平台的刷怪数量/刷新间隔记忆；未在可见范围内观测过返回 None。"""
        stats = self._platforms.get(node_id)
        if stats is None:
            return None
        return PlatformSpawnMemory(
            node_id=node_id,
            last_count=stats.last_count,
            avg_count=stats.avg_count,
            max_count=stats.max_count,
            respawn_interval_sec=stats.respawn_interval_sec,
            last_seen_at=stats.last_seen_at,
            last_cleared_at=stats.last_cleared_at,
            sightings=stats.sightings,
            spawn_events=stats.spawn_events,
            observed=stats.observed,
            last_visible_at=stats.last_visible_at,
        )

    def platform_spawns(self) -> tuple[PlatformSpawnMemory, ...]:
        result: list[PlatformSpawnMemory] = []
        for node_id in self._platforms:
            memory = self.platform_spawn(node_id)
            if memory is not None:
                result.append(memory)
        return tuple(result)

    def _map_avg_count(self) -> float:
        """全图平均单平台怪物数量（只用真实见过怪的平台统计）。"""
        samples = [
            stats.avg_count
            for stats in self._platforms.values()
            if stats.max_count > 0 and stats.avg_count > 0.0
        ]
        if not samples:
            return 0.0
        return sum(samples) / len(samples)

    def _map_respawn_interval(self) -> float | None:
        """全图共享刷新周期估计：优先平台周期，其次格子周期。"""
        intervals = [
            stats.respawn_interval_sec
            for stats in self._platforms.values()
            if stats.respawn_interval_sec is not None and stats.respawn_interval_sec > 0
        ]
        if not intervals:
            intervals = [
                stats.respawn_interval_sec
                for stats in self._zones.values()
                if stats.respawn_interval_sec is not None and stats.respawn_interval_sec > 0
            ]
        if not intervals:
            return None
        return sum(intervals) / len(intervals)

    def map_monster_overview(
        self,
        topology: MapTopology,
        current_time: float,
        visible_node_ids: Sequence[str] | None = None,
    ) -> MapMonsterOverview:
        """汇总全图每个平台的怪物估计，包含可见窗口外平台和未探索平台先验。

        窗口外估计规则（结合“同图刷新节奏相近”的假设）：
        - 曾观测的平台：保留上次数量/平均数量，并用平台周期或全图共享周期推进刷新进度；
        - 从未观测的平台：数量用全图平均先验，按未观测先验 0.5 折算当前存活期望；
        - 所有来源都显式写入 count_source / alive_source，决策层可区分置信度。
        """
        timestamp = float(current_time)
        visible_set = set(
            self._last_visible_nodes if visible_node_ids is None else visible_node_ids
        )
        map_avg = self._map_avg_count()
        map_interval = self._map_respawn_interval()
        estimates: list[PlatformMonsterEstimate] = []
        visible_total = 0
        offscreen_total = 0.0

        for node in topology.nodes:
            node_id = node.node_id
            visible = node_id in visible_set
            stats = self._platforms.get(node_id)
            observed = bool(stats is not None and stats.observed)
            expected_count = map_avg
            count_source = "map_prior" if map_avg > 0.0 else "unknown"
            interval = map_interval
            interval_from_map = True
            readiness: float | None = None
            alive = 0.0
            alive_source = "map_prior" if map_avg > 0.0 else "unknown"
            last_count = 0 if stats is None else stats.last_count
            last_seen_at = None if stats is None else stats.last_seen_at
            last_cleared_at = None if stats is None else stats.last_cleared_at

            if stats is not None and stats.observed:
                own_count = stats.avg_count if stats.avg_count > 0 else float(stats.last_count)
                if own_count > 0.0:
                    expected_count = own_count
                    count_source = "observed_history"
                own_interval = stats.respawn_interval_sec
                if own_interval is not None and own_interval > 0:
                    interval = own_interval
                    interval_from_map = False
                if visible:
                    alive = float(stats.last_count)
                    alive_source = "visible_count"
                elif stats.last_count > 0:
                    alive = float(stats.last_count)
                    alive_source = "observed_offscreen"
                elif stats.last_cleared_at is not None and interval is not None and interval > 0:
                    elapsed = max(0.0, timestamp - stats.last_cleared_at)
                    readiness = min(1.0, elapsed / interval)
                    alive = expected_count * readiness
                    alive_source = "respawn_projection"
                elif stats.last_cleared_at is not None:
                    readiness = None
                    alive = 0.0
                    alive_source = "cleared_unknown_interval"
                elif map_avg > 0.0:
                    alive = expected_count * UNSEEN_ALIVE_PRIOR
                    alive_source = "map_prior"
                else:
                    alive = 0.0
                    alive_source = "observed_empty"
            elif not visible and map_avg > 0.0:
                # 从未进入过 VR 可见窗口的平台：以全图平均刷怪记忆作先验
                expected_count = map_avg
                alive = map_avg * UNSEEN_ALIVE_PRIOR
                alive_source = "map_prior"
            elif visible:
                alive = 0.0
                alive_source = "visible_count"

            estimates.append(
                PlatformMonsterEstimate(
                    node_id=node_id,
                    visible=visible,
                    observed=observed,
                    last_count=last_count,
                    expected_count=expected_count,
                    estimated_alive_count=alive,
                    respawn_interval_sec=interval,
                    respawn_readiness=readiness,
                    interval_from_map=interval_from_map,
                    count_source=count_source,
                    alive_source=alive_source,
                    last_seen_at=last_seen_at,
                    last_cleared_at=last_cleared_at,
                )
            )
            if visible:
                visible_total += last_count
            else:
                offscreen_total += alive

        return MapMonsterOverview(
            visible_node_ids=tuple(sorted(visible_set)),
            platforms=tuple(estimates),
            visible_monster_count=visible_total,
            offscreen_estimated_count=offscreen_total,
            map_avg_count=map_avg,
            map_respawn_interval_sec=map_interval,
        )

    # ---------------- 观测 ----------------

    def observe(
        self,
        node_id: str,
        player_x: float,
        monster_xs: Sequence[float],
        now: float,
    ) -> None:
        """单平台直接观测（兼容旧调用）：角色站本平台，有怪升温，清净格加安全分。"""
        self._last_visible_nodes = frozenset({node_id})
        self._observe_platform(
            node_id,
            player_x,
            monster_xs,
            float(now),
            include_player_zone=True,
        )

    def _observe_platform(
        self,
        node_id: str,
        player_x: float | None,
        monster_xs: Sequence[float],
        timestamp: float,
        *,
        include_player_zone: bool,
    ) -> None:
        """记录一个**当前可见**平台的怪物数量/刷新间隔与格子热度。"""
        count = len(monster_xs)
        pstats = self._platform_stats(node_id)
        pstats.observed = True
        pstats.last_visible_at = timestamp
        if count > 0:
            if count != pstats.last_count:
                if pstats.sightings == 0:
                    pstats.avg_count = float(count)
                else:
                    pstats.avg_count = (1.0 - self._ema_alpha) * pstats.avg_count + (
                        self._ema_alpha * count
                    )
                pstats.max_count = max(pstats.max_count, count)
                pstats.last_count = count
                pstats.sightings += 1
            pstats.last_seen_at = timestamp
            if pstats.last_cleared_at is not None:
                interval = timestamp - pstats.last_cleared_at
                if interval > 0:
                    if pstats.respawn_interval_sec is None:
                        pstats.respawn_interval_sec = interval
                    else:
                        pstats.respawn_interval_sec = (1.0 - self._ema_alpha) * (
                            pstats.respawn_interval_sec
                        ) + self._ema_alpha * interval
                pstats.spawn_events += 1
                pstats.last_cleared_at = None
        elif pstats.last_count > 0:
            pstats.last_count = 0
            if pstats.last_cleared_at is None:
                pstats.last_cleared_at = timestamp

        monster_bins: set[int] = set()
        for monster_x in monster_xs:
            bin_idx = self.bin_index(monster_x)
            if bin_idx in monster_bins:
                continue  # 同一格子多只怪不重复加权
            monster_bins.add(bin_idx)

            zone = ZoneKey(node_id, bin_idx)
            stats = self._stats(zone)
            stats.hot_score += HOT_GAIN
            stats.last_visited_time = timestamp
            stats.last_respawn_time = timestamp
            if stats.last_cleared_time is not None:
                interval = timestamp - stats.last_cleared_time
                if interval > 0:
                    if stats.respawn_interval_sec is None:
                        stats.respawn_interval_sec = interval
                    else:
                        stats.respawn_interval_sec = (1.0 - self._ema_alpha) * (
                            stats.respawn_interval_sec
                        ) + self._ema_alpha * interval
                # 再度刷怪：无怪计时归零
                stats.last_cleared_time = None

        if not include_player_zone or player_x is None:
            return
        player_zone = ZoneKey(node_id, self.bin_index(player_x))
        if player_zone.bin_idx in monster_bins:
            return
        stats = self._stats(player_zone)
        stats.hot_score *= HOT_VISIT_DECAY
        stats.last_visited_time = timestamp
        stats.safe_score += SAFE_GAIN
        if stats.last_cleared_time is None:
            # 记录"上次清光"起点，用于估算下一次刷怪间隔
            stats.last_cleared_time = timestamp

    def observe_visible(
        self,
        topology: MapTopology,
        player_x: float,
        player_node_id: str | None,
        visible_rect: tuple[float, float, float, float],
        monsters: Sequence[tuple[float, float]],
        now: float,
        *,
        floor_tolerance: float = DEFAULT_VISIBLE_FLOOR_TOLERANCE,
        x_margin: float = DEFAULT_VISIBILITY_X_MARGIN,
    ) -> tuple[str, ...]:
        """按 VR/滚动窗口只观测当前真实可见的平台与怪物。

        - VR 窗口外的平台不更新：不能被误记成“已清光/安全”；
        - 窗口内每个平台都能记录怪物数量与刷新间隔，而不仅是角色脚下平台；
        - 返回本次实际观测到的平台 node_id 元组。
        """
        timestamp = float(now)
        left, top, right, bottom = (float(v) for v in visible_rect)
        if right <= left or bottom <= top:
            raise ValueError(f"可见世界矩形非法：{visible_rect}")
        nodes = tuple(topology.nodes)
        visible_nodes = [
            node
            for node in nodes
            if not (
                node.x_max < left - x_margin
                or node.x_min > right + x_margin
                or (node.y_max if node.y_max is not None else node.y)
                < top - floor_tolerance
                or (node.y_min if node.y_min is not None else node.y)
                > bottom + floor_tolerance
            )
        ]
        if player_node_id is not None and not any(
            node.node_id == player_node_id for node in visible_nodes
        ):
            player_node = topology.node(player_node_id)
            if player_node is not None:
                visible_nodes.append(player_node)

        self._last_visible_nodes = frozenset(node.node_id for node in visible_nodes)
        grouped: dict[str, list[float]] = {node.node_id: [] for node in visible_nodes}
        for monster_x, monster_y in monsters:
            mx, my = float(monster_x), float(monster_y)
            if mx < left - x_margin or mx > right + x_margin:
                continue
            if my < top - floor_tolerance or my > bottom + floor_tolerance:
                continue
            best_id: str | None = None
            best_dist = floor_tolerance
            for node in visible_nodes:
                if mx < node.x_min - x_margin or mx > node.x_max + x_margin:
                    continue
                surface_y = node.height_at(mx)
                if surface_y is None:
                    surface_y = node.y
                dist = abs(my - surface_y)
                if dist <= best_dist:
                    best_dist = dist
                    best_id = node.node_id
            if best_id is not None:
                grouped[best_id].append(mx)

        observed: list[str] = []
        for node in visible_nodes:
            node_id = node.node_id
            is_player_node = player_node_id is not None and node_id == player_node_id
            self._observe_platform(
                node_id,
                float(player_x) if is_player_node else None,
                grouped[node_id],
                timestamp,
                include_player_zone=is_player_node,
            )
            observed.append(node_id)
        return tuple(observed)

    # ---------------- 打分 ----------------

    # ---------------- 打分 ----------------

    def respawn_readiness(self, zone: ZoneKey, current_time: float) -> float:
        """刷新就绪度 0.0~1.0：距上次清光/刷怪已过去多久占估计周期的比例。"""
        stats = self._zones.get(zone)
        if stats is None:
            return 0.0
        if stats.respawn_interval_sec is None or stats.respawn_interval_sec <= 0:
            return 1.0  # 周期未知：不做压制
        reference = (
            stats.last_cleared_time
            if stats.last_cleared_time is not None
            else stats.last_respawn_time
        )
        if reference is None:
            return 1.0
        elapsed = max(0.0, float(current_time) - reference)
        return min(1.0, elapsed / stats.respawn_interval_sec)

    def score_hotspots(
        self,
        current_time: float,
        current_node_id: str | None = None,
        topology: MapTopology | None = None,
        travel_cost_weight: float = DEFAULT_TRAVEL_COST_WEIGHT,
        decay_half_life: float = DEFAULT_DECAY_HALF_LIFE,
    ) -> list[tuple[ZoneKey, float]]:
        """候选刷怪点：半衰期衰减热度 × 刷新就绪度，扣除跨层赶路成本后降序。

        传入 current_node_id 与 topology 时，用 topology.min_cost 做 O(1) 路程评估；
        不可达的候选直接剔除（显式跳过，不做猜测）。
        """
        if decay_half_life <= 0:
            raise ValueError(f"热度半衰期必须为正：{decay_half_life}")
        if travel_cost_weight < 0:
            raise ValueError(f"赶路成本权重不得为负：{travel_cost_weight}")
        timestamp = float(current_time)
        scored: list[tuple[ZoneKey, float]] = []
        for zone, stats in self._zones.items():
            if stats.hot_score <= 0:
                continue
            last_seen = stats.last_visited_time if stats.last_visited_time is not None else timestamp
            elapsed = max(0.0, timestamp - last_seen)
            decayed = stats.hot_score * (0.5 ** (elapsed / decay_half_life))
            score = decayed * self.respawn_readiness(zone, timestamp)
            platform_stats = self._platforms.get(zone.node_id)
            if platform_stats is not None and platform_stats.avg_count > 1.0:
                # 刷怪数量记忆参与热点权重：同平台平均怪越多，优先级越高（封顶防失真）
                score *= min(PLATFORM_COUNT_WEIGHT_CAP, platform_stats.avg_count)
            if current_node_id is not None and topology is not None:
                travel_cost = topology.min_cost(current_node_id, zone.node_id)
                if travel_cost is None:
                    logger.debug("热点 %s 从 %s 不可达，跳过", zone, current_node_id)
                    continue
                score -= travel_cost_weight * travel_cost
            if score > 0:
                scored.append((zone, score))
        scored.sort(key=lambda item: (-item[1], item[0].node_id, item[0].bin_idx))
        return scored

    # ---------------- 安全休息点 ----------------

    def pick_safe_rest_spot(
        self,
        current_x: float,
        current_y: float,
        topology: MapTopology,
        min_safe_score: float = DEFAULT_MIN_SAFE_SCORE,
        now: float | None = None,
        decay_half_life: float = SAFE_DECAY_HALF_LIFE,
    ) -> tuple[str, float, float] | None:
        """挑最合适的安全平台坐标 (node_id, x, y)；无达标/可达格子返回 None。

        安全分按最后观测时间做指数衰减；优先综合「安全分 - 赶路成本」排序；
        若当前坐标吸附不到平台，退化为按距离挑选并显式告警（避免静默猜测）。
        """
        candidates: list[tuple[ZoneKey, float, PlatformNode]] = []
        for zone, stats in self._zones.items():
            effective_safe = stats.safe_score
            if (
                now is not None
                and decay_half_life > 0
                and stats.last_visited_time is not None
            ):
                elapsed = max(0.0, float(now) - stats.last_visited_time)
                effective_safe *= 0.5 ** (elapsed / decay_half_life)
            if effective_safe < min_safe_score:
                continue
            node = topology.node(zone.node_id)
            if node is None:
                logger.warning("安全点记忆引用了未知平台：%s（忽略该格子）", zone.node_id)
                continue
            candidates.append((zone, effective_safe, node))
        if not candidates:
            return None

        current_node = topology.locate_node(current_x, current_y)
        if current_node is None:
            logger.warning(
                "当前坐标 (%.1f, %.1f) 吸附不到任何平台：休息点退化为纯距离选择",
                current_x,
                current_y,
            )
            best: tuple[tuple[float, float], tuple[str, float, float]] | None = None
            for zone, safe_score, node in candidates:
                spot_x = self._spot_x(zone, node)
                distance = abs(spot_x - current_x) + abs(node.y - current_y)
                key = (distance, -safe_score)
                if best is None or key < best[0]:
                    best = (key, (node.node_id, spot_x, node.y))
            return None if best is None else best[1]

        best_key: tuple[float, float, str, int] | None = None
        best_spot: tuple[str, float, float] | None = None
        for zone, safe_score, node in candidates:
            travel_cost = topology.min_cost(current_node.node_id, node.node_id)
            if travel_cost is None:
                logger.debug("安全点 %s 从 %s 不可达，跳过", zone, current_node.node_id)
                continue
            spot_x = self._spot_x(zone, node)
            distance = abs(spot_x - current_x) + abs(node.y - current_y)
            net_score = safe_score - DEFAULT_TRAVEL_COST_WEIGHT * travel_cost
            key = (-net_score, distance, node.node_id, zone.bin_idx)
            if best_key is None or key < best_key:
                best_key = key
                best_spot = (node.node_id, spot_x, node.y)

        if best_spot is None:
            logger.warning("所有达标安全休息点均不可达：current=%s", current_node.node_id)
        return best_spot

    def _spot_x(self, zone: ZoneKey, node: PlatformNode) -> float:
        """格子中心投影到平台区间内，保证落点可站立。"""
        center = (zone.bin_idx + 0.5) * self._bin_width
        return min(max(center, node.x_min), node.x_max)

    def penalize_safe_spot(
        self,
        node_id: str,
        x: float,
        penalty: float = SAFE_PENALTY,
        now: float | None = None,
    ) -> None:
        """受击/休息被打断惩罚：扣减该格子安全清净分，避免反复在危险处休息。"""
        if penalty <= 0:
            raise ValueError(f"惩罚分必须为正：{penalty}")
        stats = self._stats(ZoneKey(node_id, self.bin_index(x)))
        stats.safe_score = max(0.0, stats.safe_score - penalty)
        if now is not None:
            stats.last_visited_time = float(now)
