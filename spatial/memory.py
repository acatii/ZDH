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

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass

from spatial.topology import MapTopology

logger = logging.getLogger(__name__)

DEFAULT_BIN_WIDTH = 100.0
HOT_GAIN = 1.0
HOT_VISIT_DECAY = 0.7
SAFE_GAIN = 1.0
SAFE_PENALTY = 2.0
EMA_ALPHA = 0.4
DEFAULT_DECAY_HALF_LIFE = 600.0
DEFAULT_MIN_SAFE_SCORE = 3.0


@dataclass(frozen=True, slots=True)
class ZoneKey:
    """平台上的一个区间格子：node_id + 全局固定步长切分出的格号。"""

    node_id: str
    bin_idx: int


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

    def __init__(self, bin_width: float = DEFAULT_BIN_WIDTH) -> None:
        if bin_width <= 0:
            raise ValueError(f"格子步长必须为正：{bin_width}")
        self._bin_width = float(bin_width)
        self._zones: dict[ZoneKey, _ZoneStats] = {}

    # ---------------- 基础查询 ----------------

    @property
    def bin_width(self) -> float:
        return self._bin_width

    @property
    def zones(self) -> tuple[ZoneKey, ...]:
        return tuple(self._zones)

    def bin_index(self, x: float) -> int:
        """世界 x 落在的格号（向下取整，负数也成立）。"""
        return int(math.floor(float(x) / self._bin_width))

    def zone_of(self, node_id: str, x: float) -> ZoneKey:
        return ZoneKey(node_id, self.bin_index(x))

    def _stats(self, zone: ZoneKey) -> _ZoneStats:
        stats = self._zones.get(zone)
        if stats is None:
            stats = _ZoneStats()
            self._zones[zone] = stats
        return stats

    # ---------------- 观测 ----------------

    def observe(
        self,
        node_id: str,
        player_x: float,
        monster_xs: Sequence[float],
        now: float,
    ) -> None:
        """一次视野观测：有怪的格子升温，角色所在的清净格子降温并加分。"""
        timestamp = float(now)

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
                        stats.respawn_interval_sec = (1.0 - EMA_ALPHA) * (
                            stats.respawn_interval_sec
                        ) + EMA_ALPHA * interval
                # 再度刷怪：无怪计时归零
                stats.last_cleared_time = None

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
        decay_half_life: float = DEFAULT_DECAY_HALF_LIFE,
    ) -> list[tuple[ZoneKey, float]]:
        """候选刷怪点：时间衰减后的热度 × 刷新就绪度，按分数降序。"""
        if decay_half_life <= 0:
            raise ValueError(f"热度半衰期必须为正：{decay_half_life}")
        timestamp = float(current_time)
        scored: list[tuple[ZoneKey, float]] = []
        for zone, stats in self._zones.items():
            if stats.hot_score <= 0:
                continue
            last_seen = stats.last_visited_time if stats.last_visited_time is not None else timestamp
            elapsed = max(0.0, timestamp - last_seen)
            decayed = stats.hot_score * (0.5 ** (elapsed / decay_half_life))
            score = decayed * self.respawn_readiness(zone, timestamp)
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
    ) -> tuple[str, float, float] | None:
        """挑最合适的安全平台坐标 (node_id, x, y)；无达标格子返回 None。"""
        best_key: tuple[float, float, str, int] | None = None
        best_spot: tuple[str, float, float] | None = None
        for zone, stats in self._zones.items():
            if stats.safe_score < min_safe_score:
                continue
            node = topology.node(zone.node_id)
            if node is None:
                logger.warning("安全点记忆引用了未知平台：%s（忽略该格子）", zone.node_id)
                continue
            center = (zone.bin_idx + 0.5) * self._bin_width
            spot_x = min(max(center, node.x_min), node.x_max)
            distance = abs(spot_x - current_x) + abs(node.y - current_y)
            key = (distance, -stats.safe_score, node.node_id, zone.bin_idx)
            if best_key is None or key < best_key:
                best_key = key
                best_spot = (node.node_id, spot_x, node.y)
        return best_spot

    def penalize_safe_spot(self, node_id: str, x: float, penalty: float = SAFE_PENALTY) -> None:
        """受击惩罚：扣减该格子安全清净分，避免反复在危险处休息。"""
        if penalty <= 0:
            raise ValueError(f"惩罚分必须为正：{penalty}")
        stats = self._stats(ZoneKey(node_id, self.bin_index(x)))
        stats.safe_score = max(0.0, stats.safe_score - penalty)
