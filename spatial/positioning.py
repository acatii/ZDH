"""AOE 站位选择：怪堆聚类 + 技能命中框几何评估，只输出目标点。

只做几何计算（不读画面、不寻路、不发任何键鼠指令）：
- 把同一平台的怪物按 y 分行、按 x 间距聚成"怪堆"；
- 用技能档案里的真实命中框（range_front/back/up/down）评估候选站位的命中数；
- 近战短射程与远程长射程走同一套几何，天然都支持；
- 输出 (goal_x, goal_y, 技能, 朝向, 预计命中数)，供 Arbiter 决定"走到哪打"。
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from config.skill_profile import AttackSkillSpec, JobSkillProfile
from spatial.topology import PlatformNode

logger = logging.getLogger(__name__)

DEFAULT_CLUSTER_GAP = 90.0
DEFAULT_CLUSTER_Y_TOLERANCE = 40.0
DEFAULT_EDGE_MARGIN = 15.0
DEFAULT_TRAVEL_WEIGHT = 0.02
# 候选站位相对怪堆中心的横向比例（乘以技能射程），0 表示正对怪堆中心
_CANDIDATE_FRACTIONS = (-1.0, -0.65, -0.35, 0.0, 0.35, 0.65, 1.0)


@dataclass(frozen=True, slots=True)
class MonsterCluster:
    """同一平台上的一个怪堆：x 相邻、y 同层。"""

    monster_xs: tuple[float, ...]
    y: float

    @property
    def size(self) -> int:
        return len(self.monster_xs)

    @property
    def left_x(self) -> float:
        return self.monster_xs[0]

    @property
    def right_x(self) -> float:
        return self.monster_xs[-1]

    @property
    def center_x(self) -> float:
        return (self.left_x + self.right_x) / 2.0

    @property
    def span(self) -> float:
        return self.right_x - self.left_x


@dataclass(frozen=True, slots=True)
class AoeStation:
    """一个可执行的 AOE 站位方案（只描述目标点与预期收益）。"""

    node_id: str
    goal_x: float
    goal_y: float
    skill_id: str
    facing: int
    expected_hits: int
    cluster_size: int
    travel_distance: float
    score: float


def cluster_monsters(
    monsters: Sequence[tuple[float, float]],
    *,
    gap: float = DEFAULT_CLUSTER_GAP,
    y_tolerance: float = DEFAULT_CLUSTER_Y_TOLERANCE,
) -> tuple[MonsterCluster, ...]:
    """把怪物按 y 分行（容差内同层）、再按 x 间距切分成怪堆。

    输出按 (最左 x, y) 升序，保证同样输入得到同样顺序（可复现）。
    """
    if gap <= 0:
        raise ValueError(f"怪堆聚类间距必须为正：{gap}")
    if y_tolerance < 0:
        raise ValueError(f"同层容差不得为负：{y_tolerance}")

    points = sorted(((float(x), float(y)) for x, y in monsters), key=lambda item: (item[1], item[0]))
    clusters: list[MonsterCluster] = []
    band: list[tuple[float, float]] = []

    def flush(current_band: list[tuple[float, float]]) -> None:
        if not current_band:
            return
        current_band.sort(key=lambda item: item[0])
        run: list[float] = []
        for x, y in current_band:
            if run and x - run[-1] > gap:
                clusters.append(MonsterCluster(tuple(run), y))
                run = []
            run.append(x)
        if run:
            clusters.append(MonsterCluster(tuple(run), current_band[-1][1]))

    for point in points:
        if band and point[1] - band[0][1] > y_tolerance:
            flush(band)
            band = []
        band.append(point)
    flush(band)
    clusters.sort(key=lambda cluster: (cluster.left_x, cluster.y))
    return tuple(clusters)


def select_aoe_station(
    skills: JobSkillProfile,
    node: PlatformNode,
    monsters: Sequence[tuple[float, float]],
    current_x: float,
    *,
    edge_margin: float = DEFAULT_EDGE_MARGIN,
    travel_weight: float = DEFAULT_TRAVEL_WEIGHT,
    cluster_gap: float = DEFAULT_CLUSTER_GAP,
    y_tolerance: float = DEFAULT_CLUSTER_Y_TOLERANCE,
    min_hits: int = 1,
) -> AoeStation | None:
    """在本平台上挑一个能覆盖最多怪物的站位；没有可行站位返回 None。

    评分顺序：命中数优先，其次伤害权重×命中数扣赶路成本，最后按距离/x/技能 id
    确定性打破平局（同样输入必得同样结果）。
    """
    if edge_margin < 0:
        raise ValueError(f"边缘余量不得为负：{edge_margin}")
    if travel_weight < 0:
        raise ValueError(f"赶路权重不得为负：{travel_weight}")
    if min_hits < 1:
        raise ValueError(f"最小命中数必须 >= 1：{min_hits}")
    if not skills.attacks or not monsters:
        return None

    window = max(edge_margin, cluster_gap)
    local = [
        (float(x), float(y))
        for x, y in monsters
        if node.y_distance(float(y)) <= y_tolerance
        and node.x_min - window <= float(x) <= node.x_max + window
    ]
    clusters = cluster_monsters(local, gap=cluster_gap, y_tolerance=y_tolerance)
    if not clusters:
        return None

    width = node.x_max - node.x_min
    margin = min(edge_margin, width / 4.0)
    lo = node.x_min + margin
    hi = node.x_max - margin

    best: AoeStation | None = None
    best_key: tuple[float, ...] | None = None
    for cluster in clusters:
        for skill in skills.attacks:
            reach = max(skill.range_front, skill.range_back, 1.0)
            candidates: set[float] = set()
            for fraction in _CANDIDATE_FRACTIONS:
                raw_x = cluster.center_x + fraction * reach
                candidates.add(min(max(raw_x, lo), hi))
            for goal_x in sorted(candidates):
                for facing in (1, -1):
                    # 斜坡平台的怪高度随 x 变化，用怪堆自身高度评估命中比用平台标称高度更准
                    hits = skills.count_hits(skill, goal_x, cluster.y, facing, local)
                    if hits < min_hits:
                        continue
                    travel = abs(goal_x - current_x)
                    score = _score(skill, hits, travel, travel_weight)
                    key = (float(hits), score, -travel, -goal_x, skill.skill_id, float(facing))
                    if best_key is not None and key <= best_key:
                        continue
                    best_key = key
                    best = AoeStation(
                        node_id=node.node_id,
                        goal_x=goal_x,
                        goal_y=node.y,
                        skill_id=skill.skill_id,
                        facing=facing,
                        expected_hits=hits,
                        cluster_size=cluster.size,
                        travel_distance=travel,
                        score=score,
                    )
    if best is None:
        logger.debug("平台 %s 上找不到命中 >= %d 的 AOE 站位", node.node_id, min_hits)
    return best


def _score(
    skill: AttackSkillSpec, hits: int, travel: float, travel_weight: float
) -> float:
    """收益分：伤害权重×命中数 − 赶路成本。"""
    return skill.damage_weight * hits - travel_weight * travel
