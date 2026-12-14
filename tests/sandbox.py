"""100 倍速离线寻路沙盒：不启线程、不 sleep，固定虚拟 dt=0.02 步进。

串联 KinematicsFusionLocator + MapTopology + PathLatch，验证"走到触发区间 → 执行动作
→ 改道 → 抵达目标平台"的完整闭环。仅用于离线验证，不接触真实硬件。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from perception.kinematics_fusion import KinematicsFusionLocator
from spatial.topology import MapTopology, PathLatch

DT = 0.02
TRIGGER_TOLERANCE_X = 2.0
MAX_STEPS = 1500


@dataclass
class SandboxResult:
    """沙盒运行结果（测试用，非跨层契约）。"""

    success: bool
    steps: int
    position: tuple[float, float]
    used_edges: list[str] = field(default_factory=list)
    replans: int = 0
    blocked_edges: list[str] = field(default_factory=list)
    reason: str = ""


def run_navigation_sandbox(
    topology: MapTopology,
    start: tuple[float, float],
    goal: tuple[float, float],
    block_edge_at_step: int | None = None,
    edge_to_block: str | None = None,
    max_steps: int = MAX_STEPS,
    walk_speed: float = 80.0,
    accel: float = 800.0,
) -> SandboxResult:
    """离线跑一次导航：返回是否抵达目标平台及使用过的边序列。"""
    locator = KinematicsFusionLocator(walk_speed=walk_speed, accel=accel)
    locator.reanchor(start[0], start[1])
    latch = PathLatch()

    goal_node = topology.locate_node(goal[0], goal[1])
    if goal_node is None:
        return SandboxResult(False, 0, locator.position, reason="目标点不在任何平台上")

    blocked: set[str] = set()
    used_edges: list[str] = []
    replans = 0
    last_signature: tuple[str, ...] = ()

    for step in range(max_steps):
        if (
            block_edge_at_step is not None
            and edge_to_block is not None
            and step >= block_edge_at_step
        ):
            blocked.add(edge_to_block)

        planned = topology.plan_path(
            locator.world_x, locator.world_y, goal[0], goal[1], blocked_edges=frozenset(blocked)
        )
        path = latch.update(goal_node.node_id, planned, frozenset(blocked), now=step * DT)
        if path is None:
            return SandboxResult(
                False,
                step,
                locator.position,
                used_edges,
                replans,
                sorted(blocked),
                reason="无路可达",
            )

        signature = tuple(edge.edge_id for edge in path)
        if signature != last_signature:
            last_signature = signature
            replans += 1

        if not path:
            return SandboxResult(
                True,
                step,
                locator.position,
                used_edges,
                replans,
                sorted(blocked),
                reason="已抵达目标平台",
            )

        edge = path[0]
        target_node = topology.node(edge.to_node)
        if target_node is None:
            return SandboxResult(
                False, step, locator.position, used_edges, replans, sorted(blocked),
                reason=f"边 {edge.edge_id} 指向未知平台",
            )

        trigger_center = (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        if abs(locator.world_x - trigger_center) <= TRIGGER_TOLERANCE_X:
            # 执行绳/跳：瞬间位移到目标平台（速度清零，等同落地）
            locator.reanchor(edge.target_x, target_node.y)
            used_edges.append(edge.edge_id)
            latch.invalidate()
            last_signature = ()
            continue

        direction = "right" if trigger_center > locator.world_x else "left"
        locator.update(DT, {direction}, None, None)

    return SandboxResult(
        False,
        max_steps,
        locator.position,
        used_edges,
        replans,
        sorted(blocked),
        reason="超出最大步数",
    )
