"""100 倍速离线寻路沙盒：不启线程、不 sleep，固定虚拟 dt=0.02 步进。

串联 KinematicsFusionLocator + MapTopology + PathLatch（+ 可选 MapExperienceMemory），
验证"走到触发区间 → 执行动作 → 改道 → 抵达目标平台"以及"经验记忆挑安全休息点"的闭环。
仅用于离线验证，不接触真实硬件，也不产生任何真实输入。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field

from perception.kinematics_fusion import KinematicsFusionLocator
from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology, PathLatch, PlatformNode, TopologyEdge

DT = 0.02
TRIGGER_TOLERANCE_X = 2.0
MAX_STEPS = 1500
#: 跳跃动作模拟参数：对齐 MAC 交接的 v83 实测模型
#: （v_y0=-555 px/s、g=2000 px/s²、最大跳高 77px、v_x=125 px/s、空中水平推进上限 0.5s、
#: 下落限速 670 px/s；见 E:\MAC_交接_20261210 知识库 T16_15 / T16_21）
DEFAULT_JUMP_SPEED = 555.0
DEFAULT_JUMP_GRAVITY = 2000.0
DEFAULT_JUMP_VX = 125.0
DEFAULT_MAX_FALL_SPEED = 670.0
JUMP_AIR_TIME_CAP = 0.5
JUMP_EDGE_TYPES = frozenset({"jump_up", "jump_across", "walk_off"})
LANDING_X_TOLERANCE = 8.0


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


@dataclass
class MemorySandboxResult:
    """带经验记忆的沙盒结果：额外带上热点排序与安全休息点。"""

    success: bool
    steps: int
    position: tuple[float, float]
    used_edges: list[str] = field(default_factory=list)
    replans: int = 0
    blocked_edges: list[str] = field(default_factory=list)
    hotspots: list[tuple[str, int, float]] = field(default_factory=list)
    rest_spot: tuple[str, float, float] | None = None
    reason: str = ""


StepObserver = Callable[[int, float, PlatformNode | None, float], None]


def _execute_jump(
    edge: TopologyEdge,
    target_node: PlatformNode,
    locator: KinematicsFusionLocator,
    jump_vx: float,
    jump_speed: float,
    gravity: float,
    max_fall_speed: float,
) -> str | None:
    """按 MAC v83 抛体模型模拟一次跳跃/走落；成功返回 None，失败返回显式原因。

    - jump_up / jump_across：起跳垂直初速 jump_speed、重力 gravity，最大跳高 jump_speed²/(2g)；
      空中水平速度 jump_vx，水平推进时间上限 JUMP_AIR_TIME_CAP（超过后只下落不再横移）；
    - walk_off：无向上初速，从平台边缘自然下落，下落速度封顶 max_fall_speed；
    - 落点必须落在目标平台水平范围内；轨迹不可达都显式返回失败原因。
    """
    edge_type = edge.edge_type or edge.action
    start_x, start_y = locator.world_x, locator.world_y
    land_x = edge.land_x if edge.land_x is not None else edge.target_x
    target_y = target_node.y
    if not (
        target_node.x_min - LANDING_X_TOLERANCE
        <= land_x
        <= target_node.x_max + LANDING_X_TOLERANCE
    ):
        return f"跳跃落点 {land_x:.1f} 不在目标平台 {target_node.node_id} 上"

    terminal_t = 0.0
    terminal_y = 0.0
    if edge_type == "walk_off":
        drop = target_y - start_y
        if drop <= 0.0:
            return "走落目标不在下方，无法自然下落"
        terminal_t = max_fall_speed / gravity
        terminal_y = 0.5 * gravity * terminal_t * terminal_t
        if drop <= terminal_y:
            air_time = math.sqrt(2.0 * drop / gravity)
        else:
            air_time = terminal_t + (drop - terminal_y) / max_fall_speed
        horizontal_time = air_time
        vertical_velocity = 0.0
    else:
        rise = start_y - target_y
        max_height = jump_speed * jump_speed / (2.0 * gravity)
        if rise > max_height + 1e-6:
            return f"跳跃高度不足（需要 {rise:.1f}，最大 {max_height:.1f}）"
        discriminant = max(0.0, jump_speed * jump_speed - 2.0 * gravity * rise)
        vertical_velocity = jump_speed
        air_time = (jump_speed + math.sqrt(discriminant)) / gravity
        horizontal_time = min(air_time, JUMP_AIR_TIME_CAP)

    required_dx = land_x - start_x
    max_dx = jump_vx * horizontal_time
    if abs(required_dx) > max_dx + 1e-6:
        return f"跳跃水平距离不足（需要 {abs(required_dx):.1f}，最多 {max_dx:.1f}）"

    steps = max(1, int(math.ceil(air_time / DT)))
    for index in range(1, steps + 1):
        moment = air_time * index / steps
        if horizontal_time > 1e-9 and moment <= horizontal_time:
            x = start_x + required_dx * (moment / horizontal_time)
        else:
            x = land_x
        if edge_type == "walk_off":
            if moment <= terminal_t:
                y = start_y + 0.5 * gravity * moment * moment
            else:
                y = start_y + terminal_y + max_fall_speed * (moment - terminal_t)
        else:
            y = start_y - vertical_velocity * moment + 0.5 * gravity * moment * moment
        locator.reanchor(x, y)
    locator.reanchor(land_x, target_y)
    return None


def _navigate(
    topology: MapTopology,
    locator: KinematicsFusionLocator,
    latch: PathLatch,
    goal: tuple[float, float],
    block_edge_at_step: int | None,
    edge_to_block: str | None,
    max_steps: int,
    on_step: StepObserver | None = None,
    walk_speed: float = 80.0,
    jump_speed: float = DEFAULT_JUMP_SPEED,
    gravity: float = DEFAULT_JUMP_GRAVITY,
    jump_vx: float = DEFAULT_JUMP_VX,
    max_fall_speed: float = DEFAULT_MAX_FALL_SPEED,
) -> SandboxResult:
    """核心步进循环：规划 → 锁存 → 走向触发点 → 执行动作；不改动 locator/latch 之外的状态。"""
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

        if on_step is not None:
            node = topology.locate_node(locator.world_x, locator.world_y)
            on_step(step, step * DT, node, locator.world_x)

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
                False,
                step,
                locator.position,
                used_edges,
                replans,
                sorted(blocked),
                reason=f"边 {edge.edge_id} 指向未知平台",
            )

        trigger_center = (
            edge.takeoff_x
            if edge.takeoff_x is not None
            else (edge.trigger_x_min + edge.trigger_x_max) / 2.0
        )
        if abs(locator.world_x - trigger_center) <= TRIGGER_TOLERANCE_X:
            edge_type = edge.edge_type or edge.action
            if edge_type in JUMP_EDGE_TYPES:
                failure = _execute_jump(
                    edge,
                    target_node,
                    locator,
                    jump_vx=jump_vx,
                    jump_speed=jump_speed,
                    gravity=gravity,
                    max_fall_speed=max_fall_speed,
                )
                if failure is not None:
                    return SandboxResult(
                        False,
                        step,
                        locator.position,
                        used_edges,
                        replans,
                        sorted(blocked),
                        reason=failure,
                    )
            else:
                # 爬绳/下跳/传送：瞬间位移到目标平台（速度清零，等同落地）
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


def run_navigation_sandbox(
    topology: MapTopology,
    start: tuple[float, float],
    goal: tuple[float, float],
    block_edge_at_step: int | None = None,
    edge_to_block: str | None = None,
    max_steps: int = MAX_STEPS,
    walk_speed: float = 80.0,
    accel: float = 800.0,
    jump_speed: float = DEFAULT_JUMP_SPEED,
    gravity: float = DEFAULT_JUMP_GRAVITY,
    jump_vx: float = DEFAULT_JUMP_VX,
    max_fall_speed: float = DEFAULT_MAX_FALL_SPEED,
) -> SandboxResult:
    """离线跑一次导航：返回是否抵达目标平台及使用过的边序列。"""
    locator = KinematicsFusionLocator(walk_speed=walk_speed, accel=accel)
    locator.reanchor(start[0], start[1])
    latch = PathLatch()
    return _navigate(
        topology,
        locator,
        latch,
        goal,
        block_edge_at_step,
        edge_to_block,
        max_steps,
        walk_speed=walk_speed,
        jump_speed=jump_speed,
        gravity=gravity,
        jump_vx=jump_vx,
        max_fall_speed=max_fall_speed,
    )


def _warmup_memory(
    memory: MapExperienceMemory,
    hot_node_id: str,
    hot_bin_x: float,
    quiet_node_id: str,
    quiet_x: float,
    cycles: int,
) -> float:
    """模拟若干轮"清完一格的怪 → 路过另一格"的观测，返回虚拟时间戳。"""
    now = 0.0
    for _ in range(cycles):
        memory.observe(
            hot_node_id,
            hot_bin_x,
            (hot_bin_x + 10.0, hot_bin_x + 20.0),
            now=now,
        )
        now += 5.0
        for _ in range(2):
            memory.observe(quiet_node_id, quiet_x, (), now=now)
            now += 1.0
    return now


def run_memory_navigation_sandbox(
    topology: MapTopology,
    start: tuple[float, float],
    goal: tuple[float, float],
    block_edge_at_step: int | None = None,
    edge_to_block: str | None = None,
    max_steps: int = MAX_STEPS,
    walk_speed: float = 80.0,
    accel: float = 800.0,
    jump_speed: float = DEFAULT_JUMP_SPEED,
    gravity: float = DEFAULT_JUMP_GRAVITY,
    jump_vx: float = DEFAULT_JUMP_VX,
    max_fall_speed: float = DEFAULT_MAX_FALL_SPEED,
    hot_node_id: str = "p_bottom",
    hot_bin_x: float = 60.0,
    quiet_node_id: str = "p_right",
    quiet_x: float = 520.0,
    warmup_cycles: int = 4,
    min_safe_score: float = 3.0,
) -> MemorySandboxResult:
    """经验记忆 → 热点排序 + 安全休息点 → 实跑寻路（可中途拉黑某条边）。"""
    memory = MapExperienceMemory()
    warmup_end = _warmup_memory(
        memory, hot_node_id, hot_bin_x, quiet_node_id, quiet_x, warmup_cycles
    )
    hotspots = memory.score_hotspots(warmup_end)
    rest_spot = memory.pick_safe_rest_spot(start[0], start[1], topology, min_safe_score)

    locator = KinematicsFusionLocator(walk_speed=walk_speed, accel=accel)
    locator.reanchor(start[0], start[1])
    latch = PathLatch()

    def observe_step(step: int, virtual_now: float, node: PlatformNode | None, x: float) -> None:
        if node is not None:
            memory.observe(node.node_id, x, (), now=warmup_end + virtual_now)

    result = _navigate(
        topology,
        locator,
        latch,
        goal,
        block_edge_at_step,
        edge_to_block,
        max_steps,
        on_step=observe_step,
        walk_speed=walk_speed,
        jump_speed=jump_speed,
        gravity=gravity,
        jump_vx=jump_vx,
        max_fall_speed=max_fall_speed,
    )

    return MemorySandboxResult(
        success=result.success,
        steps=result.steps,
        position=result.position,
        used_edges=result.used_edges,
        replans=result.replans,
        blocked_edges=result.blocked_edges,
        hotspots=[(zone.node_id, zone.bin_idx, score) for zone, score in hotspots],
        rest_spot=rest_spot,
        reason=result.reason,
    )
