"""全量解包地图驱动的跨图动作先验离线预训练。

流程（纯标准库、离线、不碰主循环与硬件）：
1. 扫描 `--ws-root` 下所有 `json/Map/Map*/*.img.json`，用 `spatial.ws_map_import`
   解析出平台与边，只保留 `climb_up` / `jump_up` / `jump_across`；
2. 用 `spatial.motion_memory.edge_geometry_key` 把边折叠成地图无关的几何桶，
   统计出现次数并保留少量真实样本（平台宽度、绳底距边缘、真实高度差/空隙宽）；
3. 对每个几何桶做 2D 刚体仿真扫参（`dt=0.01s` + 域随机化），选出稳健参数；
4. 把结果以 `source="sim_prior"` 合并进 `logs/memory/global_motion_memory.json`
   （默认不覆盖实机实测桶），并输出可读报告 `logs/sim_priors/sim_prior_summary.md`。

仿真只是**软先验**：所有输出都落在与实机一致的硬限幅内，实机几轮实测即可覆盖。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.physics_profile import DEFAULT_OBS_LAG_SEC, PhysicsProfile, load_physics_profile  # noqa: E402
from spatial.jump_model import DEFAULT_GRID_ERROR_PX  # noqa: E402
from spatial.memory import EDGE_RELEASE_LEAD_LIMIT, EDGE_TRIGGER_X_OFFSET_LIMIT  # noqa: E402
from spatial.motion_memory import (  # noqa: E402
    DEFAULT_MOTION_MEMORY_PATH,
    MotionPriorMemory,
    edge_geometry_key,
)
from spatial.topology import MapTopology  # noqa: E402
from spatial.ws_map_import import DEFAULT_WS_ROOT, convert_ws_map, iter_all_map_ids  # noqa: E402

logger = logging.getLogger(__name__)

PRETRAIN_ACTIONS = ("climb_up", "jump_up", "jump_across")
SIM_DT = 0.01
#: 抓绳/落点的横向容差（px）
GRAB_X_TOL = 10.0
LAND_X_TOL = 20.0
#: 每个几何桶最多保留多少条真实样本用于抽样仿真（防内存膨胀）
MAX_SAMPLES_PER_BUCKET = 20
#: 仿真先验的等效样本量：3 次即可参与决策，实机两次实测（>=2）就能压过它
SIM_PRIOR_ATTEMPTS = 3
#: 域随机化幅度
OBS_LAG_MINUS = 0.02
OBS_LAG_PLUS = 0.04
RELEASE_JITTER_SEC = 0.015
SPEED_PERTURB = 0.03
#: 空中横向控制保守系数：实机空中修正不如地面满速，按此折扣估成功率（避免 off_far 乐观估成 100%）
DEFAULT_AIR_CONTROL_FACTOR = 0.85
#: 扫参网格
OFFSET_GRID = tuple(range(-48, 49, 8))
LEAD_GRID = tuple(range(0, 33, 4))
DEFAULT_REPORT_PATH = Path("logs") / "sim_priors" / "sim_prior_summary.md"


@dataclass(frozen=True, slots=True)
class EdgeSample:
    """一条真实边在仿真里需要的几何（全部来自解包地图，不做任何猜测）。"""

    kind: str
    trigger_x: float
    rope_x: float
    takeoff_x: float
    land_x: float
    base_y: float
    top_y: float
    x_min: float
    x_max: float
    target_x_min: float
    target_x_max: float


def _edge_sample(
    edge, from_node, to_node
) -> EdgeSample | None:
    trigger_x = (float(edge.trigger_x_min) + float(edge.trigger_x_max)) / 2.0
    rope_x = float(edge.land_x) if edge.land_x is not None else float(edge.target_x)
    takeoff_x = float(edge.takeoff_x) if edge.takeoff_x is not None else trigger_x
    land_x = float(edge.land_x) if edge.land_x is not None else float(edge.target_x)
    base_y = None
    if edge.exit_y is not None:
        base_y = float(edge.exit_y)
    elif from_node is not None:
        base_y = from_node.height_at(rope_x)
        if base_y is None:
            base_y = float(from_node.y)
    top_y = None
    if edge.land_y is not None:
        top_y = float(edge.land_y)
    elif to_node is not None:
        top_y = float(to_node.y)
    if base_y is None or top_y is None or from_node is None:
        return None
    return EdgeSample(
        kind=str(edge.action),
        trigger_x=trigger_x,
        rope_x=rope_x,
        takeoff_x=takeoff_x,
        land_x=land_x,
        base_y=base_y,
        top_y=top_y,
        x_min=float(from_node.x_min),
        x_max=float(from_node.x_max),
        target_x_min=float(to_node.x_min) if to_node is not None else float("nan"),
        target_x_max=float(to_node.x_max) if to_node is not None else float("nan"),
    )


# ---------------- 第一阶段：扫描与去重 ----------------


def scan_buckets(
    ws_root: str | Path,
    *,
    max_maps: int | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """扫描解包地图，返回几何桶字典与统计信息（不做任何仿真）。"""
    map_ids = iter_all_map_ids(ws_root)
    if max_maps is not None:
        map_ids = map_ids[: max(0, int(max_maps))]
    buckets: dict[str, dict[str, Any]] = {}
    stats: dict[str, Any] = {
        "maps_total": len(map_ids),
        "maps_scanned": 0,
        "maps_skipped": 0,
        "skip_reasons": {},
        "edges_total": 0,
        "edges_kept": 0,
        "maps_with_edges": 0,
    }
    for map_id in map_ids:
        try:
            data = convert_ws_map(ws_root, map_id)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            stats["maps_skipped"] += 1
            reason = type(exc).__name__
            stats["skip_reasons"][reason] = stats["skip_reasons"].get(reason, 0) + 1
            logger.warning("跳过解包地图 %s：%s", map_id, exc)
            continue
        stats["maps_scanned"] += 1
        try:
            topology = MapTopology.from_dict(data)
        except (ValueError, KeyError, TypeError) as exc:
            stats["maps_skipped"] += 1
            stats["skip_reasons"]["TopologyError"] = (
                stats["skip_reasons"].get("TopologyError", 0) + 1
            )
            logger.warning("地图 %s 拓扑解析失败，跳过：%s", map_id, exc)
            continue
        kept_here = 0
        for edge in topology.edges:
            stats["edges_total"] += 1
            if edge.action not in PRETRAIN_ACTIONS:
                continue
            from_node = topology.node(edge.from_node)
            to_node = topology.node(edge.to_node)
            sample = _edge_sample(edge, from_node, to_node)
            if sample is None:
                continue
            key = edge_geometry_key(edge, from_node, to_node)
            bucket = buckets.get(key)
            if bucket is None:
                bucket = {
                    "geom_key": key,
                    "kind": sample.kind,
                    "count": 0,
                    "samples": [],
                    "maps": set(),
                }
                buckets[key] = bucket
            bucket["count"] += 1
            bucket["maps"].add(map_id)
            if len(bucket["samples"]) < MAX_SAMPLES_PER_BUCKET:
                bucket["samples"].append(sample)
            stats["edges_kept"] += 1
            kept_here += 1
        if kept_here:
            stats["maps_with_edges"] += 1
    return buckets, stats


# ---------------- 第二阶段：2D 刚体仿真扫参 ----------------


def _clip_offset(value: float) -> float:
    return min(EDGE_TRIGGER_X_OFFSET_LIMIT, max(-EDGE_TRIGGER_X_OFFSET_LIMIT, value))


def _clip_lead(value: float) -> float:
    return min(EDGE_RELEASE_LEAD_LIMIT, max(0.0, value))


def simulate_climb(
    sample: EdgeSample,
    offset: float,
    lead: float,
    rng: random.Random,
    physics: dict[str, float],
) -> bool:
    """助跑 → 到绳前 `lead` 处松键 → 惯性滑到绳上；跑出平台边沿即判失败。"""
    speed = physics["max_speed"] * rng.uniform(1.0 - SPEED_PERTURB, 1.0 + SPEED_PERTURB)
    push = max(1.0, physics["push_accel"])
    drag = max(1.0, physics["drag_accel"])
    lag = rng.uniform(max(0.0, DEFAULT_OBS_LAG_SEC - OBS_LAG_MINUS), DEFAULT_OBS_LAG_SEC + OBS_LAG_PLUS)
    x = sample.trigger_x + offset + rng.uniform(-DEFAULT_GRID_ERROR_PX, DEFAULT_GRID_ERROR_PX)
    if not (sample.x_min <= x <= sample.x_max):
        return False
    direction = 1.0 if sample.rope_x >= x else -1.0
    release_x = sample.rope_x - direction * max(0.0, lead)
    vx = 0.0
    steps = 0
    # 阶段 A：按住方向冲向松键点
    while steps < 300:
        if direction * (x - release_x) >= 0.0:
            break
        vx = min(speed, vx + push * SIM_DT)
        x += direction * vx * SIM_DT
        if x < sample.x_min - 1.0 or x > sample.x_max + 1.0:
            return False
        steps += 1
    # 观测延迟 + 松键抖动：实际比判定更晚松手
    extra = max(0.0, lag + rng.uniform(-RELEASE_JITTER_SEC, RELEASE_JITTER_SEC))
    for _ in range(int(round(extra / SIM_DT))):
        vx = min(speed, vx + push * SIM_DT)
        x += direction * vx * SIM_DT
        if x < sample.x_min - 1.0 or x > sample.x_max + 1.0:
            return False
    # 阶段 B：松键后刹车滑行
    while vx > 1e-6 and steps < 600:
        vx = max(0.0, vx - drag * SIM_DT)
        x += direction * vx * SIM_DT
        if x < sample.x_min - 1.0 or x > sample.x_max + 1.0:
            return False
        steps += 1
    return abs(x - sample.rope_x) <= GRAB_X_TOL


def is_air_grab(sample: EdgeSample) -> bool:
    """绳底悬在平台外侧时只能空中抓绳（地面走过去会直接掉层）。"""
    return sample.rope_x < sample.x_min or sample.rope_x > sample.x_max


def simulate_climb_air_grab(
    sample: EdgeSample,
    offset: float,
    lead: float,
    rng: random.Random,
    physics: dict[str, float],
    air_control: float = DEFAULT_AIR_CONTROL_FACTOR,
) -> bool:
    """助跑 → 平台边缘前起跳 → 空中横移 → 上升段进入抓绳窗口。

    `lead` 是起跳点相对平台边缘的提前量：留小了会被观测延迟推着继续跑、跑出平台掉层，
    留大了空中横移距离不够抓不到绳，所以必须扫参而不是取固定值。
    `air_control` 是空中横向控制折扣：实机空中修正不如地面满速，按此系数压低以保持保守。
    """
    speed = physics["max_speed"] * rng.uniform(1.0 - SPEED_PERTURB, 1.0 + SPEED_PERTURB)
    jump_speed = physics["jump_speed"] * rng.uniform(1.0 - SPEED_PERTURB, 1.0 + SPEED_PERTURB)
    push = max(1.0, physics["push_accel"])
    gravity = max(1.0, physics["gravity"])
    lag = rng.uniform(
        max(0.0, DEFAULT_OBS_LAG_SEC - OBS_LAG_MINUS), DEFAULT_OBS_LAG_SEC + OBS_LAG_PLUS
    ) + rng.uniform(-RELEASE_JITTER_SEC, RELEASE_JITTER_SEC)
    x = sample.trigger_x + offset + rng.uniform(-DEFAULT_GRID_ERROR_PX, DEFAULT_GRID_ERROR_PX)
    if not (sample.x_min <= x <= sample.x_max):
        return False
    direction = 1.0 if sample.rope_x >= x else -1.0
    edge_x = sample.x_max if direction > 0 else sample.x_min
    jump_x = edge_x - direction * max(lead, 2.0)
    rope_height = abs(sample.top_y - sample.base_y)
    # 阶段 A：地面助跑，越过起跳点后再叠加观测延迟才真正起跳
    vx = 0.0
    t = 0.0
    jump_at: float | None = None
    while t < 2.0:
        vx = min(speed, vx + push * SIM_DT)
        x += direction * vx * SIM_DT
        t += SIM_DT
        if jump_at is None and direction * (x - jump_x) >= 0.0:
            jump_at = t + max(0.0, lag)
        if jump_at is not None and t >= jump_at:
            break
        if x < sample.x_min or x > sample.x_max:
            return False  # 延迟期间跑出平台边沿，掉层
    else:
        return False
    # 阶段 B：空中横移，上升段/弧顶附近进窗即算抓绳成功
    # 空中控制打折：横速上限与加速度同时收缩，起跳瞬间的初速也一并限幅
    factor = min(1.0, max(0.01, float(air_control)))
    air_speed = speed * factor
    vx = min(vx, air_speed)
    vy = jump_speed
    y_up = 0.0
    while t < 3.0:
        vx = min(air_speed, vx + push * factor * SIM_DT)
        x += direction * vx * SIM_DT
        vy -= gravity * SIM_DT
        y_up += vy * SIM_DT
        t += SIM_DT
        if abs(x - sample.rope_x) <= GRAB_X_TOL and 0.0 <= y_up <= rope_height:
            return True
        if vy < 0.0 and y_up <= 0.0:
            return False
    return False


def simulate_jump(
    sample: EdgeSample,
    offset: float,
    rng: random.Random,
    physics: dict[str, float],
) -> bool:
    """起跳 → 空中按方向横移 → 落到目标平台高度时检查横向是否落在目标范围内。"""
    speed = physics["max_speed"] * rng.uniform(1.0 - SPEED_PERTURB, 1.0 + SPEED_PERTURB)
    jump_speed = physics["jump_speed"] * rng.uniform(1.0 - SPEED_PERTURB, 1.0 + SPEED_PERTURB)
    push = max(1.0, physics["push_accel"])
    drag = max(1.0, physics["drag_accel"])
    gravity = max(1.0, physics["gravity"])
    rise = sample.base_y - sample.top_y
    apex = jump_speed * jump_speed / (2.0 * gravity)
    if rise > 0.0 and apex < rise * 1.02:
        return False
    x = sample.takeoff_x + offset + rng.uniform(-DEFAULT_GRID_ERROR_PX, DEFAULT_GRID_ERROR_PX)
    if not (sample.x_min <= x <= sample.x_max):
        return False
    direction = 1.0 if sample.land_x >= x else -1.0
    lag = rng.uniform(max(0.0, DEFAULT_OBS_LAG_SEC - OBS_LAG_MINUS), DEFAULT_OBS_LAG_SEC + OBS_LAG_PLUS)
    vx = min(speed, speed * 0.8 + push * lag)
    vy = jump_speed
    y_up = 0.0
    t = 0.0
    while t < 3.0:
        if direction * (sample.land_x - x) > 0.0:
            vx = min(speed, vx + push * SIM_DT)
        else:
            vx = max(0.0, vx - drag * SIM_DT)
        x += direction * vx * SIM_DT
        vy -= gravity * SIM_DT
        y_up += vy * SIM_DT
        t += SIM_DT
        if vy < 0.0 and y_up <= rise:
            break
    else:
        return False
    if not math.isfinite(sample.target_x_min) or sample.target_x_min >= sample.target_x_max:
        return abs(x - sample.land_x) <= LAND_X_TOL * 2.0
    return (
        abs(x - sample.land_x) <= LAND_X_TOL
        and sample.target_x_min - LAND_X_TOL <= x <= sample.target_x_max + LAND_X_TOL
    )


def optimize_bucket(
    kind: str,
    samples: list[EdgeSample],
    physics: dict[str, float],
    *,
    trials: int,
    seed: int,
    air_control: float = DEFAULT_AIR_CONTROL_FACTOR,
) -> dict[str, float]:
    """扫参选优：成功率最高 → 邻域更稳（抗抖动）→ 偏移绝对值更小。"""
    rng = random.Random(seed)
    trials = max(1, int(trials))
    rate: dict[tuple[int, int], float] = {}
    if kind == "climb_up":
        grid = [(o, l) for o in OFFSET_GRID for l in LEAD_GRID]
    else:
        grid = [(o, 0) for o in OFFSET_GRID]
    for offset, lead in grid:
        ok = 0
        for index in range(trials):
            sample = samples[index % len(samples)]
            if kind == "climb_up":
                if is_air_grab(sample):
                    ok += (
                        1
                        if simulate_climb_air_grab(
                            sample,
                            float(offset),
                            float(lead),
                            rng,
                            physics,
                            air_control=air_control,
                        )
                        else 0
                    )
                else:
                    ok += 1 if simulate_climb(sample, float(offset), float(lead), rng, physics) else 0
            else:
                ok += 1 if simulate_jump(sample, float(offset), rng, physics) else 0
        rate[(offset, lead)] = ok / trials

    best: tuple[tuple[float, float, float], tuple[int, int], float] | None = None
    for offset, lead in grid:
        neighbors = [
            rate[(o2, l2)]
            for (o2, l2) in rate
            if abs(o2 - offset) <= 8 and abs(l2 - lead) <= 4
        ]
        smooth = sum(neighbors) / len(neighbors) if neighbors else rate[(offset, lead)]
        score = (rate[(offset, lead)], smooth, -abs(offset))
        if best is None or score > best[0]:
            best = (score, (offset, lead), rate[(offset, lead)])
    assert best is not None
    _, (offset, lead), best_rate = best
    return {
        "trigger_x_offset": _clip_offset(float(offset)),
        "release_lead": _clip_lead(float(lead)),
        "rate": float(best_rate),
    }


def pretrain(
    ws_root: str | Path,
    *,
    max_maps: int | None = None,
    min_count: int = 1,
    trials: int = 24,
    seed: int = 42,
    air_control: float = DEFAULT_AIR_CONTROL_FACTOR,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """完整跑一遍扫描 + 仿真，返回 (结果字典, 桶统计, 扫描统计)。"""
    physics_profile: PhysicsProfile = load_physics_profile(warn=logger.warning)
    physics = dict(physics_profile.values)
    buckets, stats = scan_buckets(ws_root, max_maps=max_maps)
    results: dict[str, dict[str, Any]] = {}
    started = time.perf_counter()
    for index, (key, bucket) in enumerate(sorted(buckets.items())):
        if bucket["count"] < max(1, int(min_count)):
            continue
        kind = str(bucket["kind"])
        if kind not in PRETRAIN_ACTIONS:
            continue
        params = optimize_bucket(
            kind,
            bucket["samples"],
            physics,
            trials=trials,
            seed=seed + index,
            air_control=air_control,
        )
        params["kind"] = kind
        params["count"] = int(bucket["count"])
        params["maps"] = len(bucket["maps"])
        if kind == "climb_up":
            samples = bucket["samples"]
            air = sum(1 for sample in samples if is_air_grab(sample))
            if air == len(samples) and air > 0:
                params["grab_mode"] = "air_grab"
            elif air == 0:
                params["grab_mode"] = "ground_grab"
            else:
                # 桶内混了悬空绳与平台内绳：如实标 mixed，宁可多要求一次实机复核
                params["grab_mode"] = "mixed"
            params["requires_air_grab"] = air > 0
        results[key] = params
    stats["elapsed_sec"] = round(time.perf_counter() - started, 2)
    stats["buckets"] = len(buckets)
    stats["buckets_optimized"] = len(results)
    return results, buckets, stats


# ---------------- 第三阶段：安全导出与报告 ----------------


def build_memory(
    results: dict[str, dict[str, Any]],
    existing: MotionPriorMemory | None = None,
    *,
    force: bool = False,
) -> tuple[MotionPriorMemory, dict[str, int]]:
    """把仿真结果合并进记忆：默认保留实机桶，只有 --force 才覆盖。"""
    memory = existing if existing is not None else MotionPriorMemory()
    data = memory.to_dict()
    buckets: dict[str, dict[str, Any]] = data["buckets"]
    merged = {"written": 0, "kept_real": 0}
    for key, result in results.items():
        current = buckets.get(key)
        if current is not None and not force:
            if str(current.get("source", "real")) != "sim_prior":
                merged["kept_real"] += 1
                continue
        attempts = SIM_PRIOR_ATTEMPTS
        rate = float(result["rate"])
        buckets[key] = {
            "attempts": attempts,
            "success": int(round(attempts * rate)),
            "fail": attempts - int(round(attempts * rate)),
            "trigger_x_offset_ema": _clip_offset(float(result["trigger_x_offset"])),
            "release_lead_ema": _clip_lead(float(result["release_lead"])),
            "updated_at": 0.0,
            "source": "sim_prior",
            "sim_success_rate": round(rate, 4),
            "map_edge_count": int(result.get("count", 0)),
            "grab_mode": str(result.get("grab_mode", "n/a")),
            "requires_air_grab": bool(result.get("requires_air_grab", False)),
        }
        merged["written"] += 1
    # 清理过期仿真桶：上一版几何/仿真产出的桶如果这次没再生成，说明它已不代表当前几何
    # （例如修掉假大跨距后旧桶不再出现），必须删掉，否则会一直残留并污染先验。
    stale = [
        key
        for key, item in buckets.items()
        if key not in results and str(item.get("source", "real")) == "sim_prior"
    ]
    for key in stale:
        del buckets[key]
    merged["pruned"] = len(stale)
    return MotionPriorMemory.from_dict(data), merged


def _top_buckets(results: dict[str, dict[str, Any]], limit: int = 20):
    return sorted(
        results.items(),
        key=lambda item: (-int(item[1].get("count", 0)), item[0]),
    )[:limit]


def render_report(
    results: dict[str, dict[str, Any]],
    stats: dict[str, Any],
    merged: dict[str, int],
    *,
    out_path: Path,
    command: str,
) -> str:
    lines: list[str] = []
    lines.append("# 跨图动作先验预训练报告")
    lines.append("")
    lines.append(f"- 命令：`{command}`")
    lines.append(f"- 解包根目录：`{stats.get('ws_root', '')}`")
    lines.append(f"- 扫描地图：{stats.get('maps_scanned', 0)} / {stats.get('maps_total', 0)}"
                 f"（跳过异常图 {stats.get('maps_skipped', 0)}）")
    reasons = stats.get("skip_reasons") or {}
    if reasons:
        detail = "，".join(f"{key}×{value}" for key, value in sorted(reasons.items()))
        lines.append(f"- 跳过原因：{detail}")
    lines.append(
        f"- 边：去重前 {stats.get('edges_kept', 0)} 条（含全部动作共 {stats.get('edges_total', 0)} 条）"
        f" → 去重后 {stats.get('buckets', 0)} 个几何桶，参与仿真 {stats.get('buckets_optimized', 0)} 个"
    )
    lines.append(
        f"- 合并结果：写入 {merged.get('written', 0)} 个桶，保留实机桶 {merged.get('kept_real', 0)} 个，"
        f"清理过期仿真桶 {merged.get('pruned', 0)} 个"
    )
    lines.append(f"- 仿真耗时：{stats.get('elapsed_sec', 0)}s（不含扫描/写入）")
    if stats.get("air_control") is not None:
        lines.append(f"- 空中横向控制系数：{float(stats['air_control']):.2f}（越小越保守）")
    lines.append(f"- 输出文件：`{out_path}`")
    lines.append("")
    lines.append("## 高频桶 Top 20")
    lines.append("")
    lines.append("| 几何桶键 | 出现次数 | 覆盖地图 | 成功率 | 触发点偏移 | 提前收键 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for key, item in _top_buckets(results):
        lines.append(
            f"| `{key}` | {item.get('count', 0)} | {item.get('maps', 0)} | "
            f"{item.get('rate', 0.0):.0%} | {item.get('trigger_x_offset', 0.0):+.0f} | "
            f"{item.get('release_lead', 0.0):.0f} |"
        )
    danger = [
        (key, item)
        for key, item in sorted(results.items())
        if float(item.get("rate", 0.0)) < 0.5
    ]
    lines.append("")
    lines.append("## 爬绳几何分类与抓绳模式")
    lines.append("")
    lines.append("| 分类 | 桶数 | 出现次数 | 加权成功率 | 抓绳模式 |")
    lines.append("| --- | --- | --- | --- | --- |")
    for edge_class in ("tight", "mid", "safe", "off_near", "off_far", "unk"):
        items = [
            item
            for key, item in results.items()
            if key.startswith("climb_up|") and f"|edge={edge_class}|" in key
        ]
        if not items:
            continue
        total = sum(int(item.get("count", 0)) for item in items)
        weighted = (
            sum(float(item.get("rate", 0.0)) * int(item.get("count", 0)) for item in items) / total
            if total
            else 0.0
        )
        modes = sorted({str(item.get("grab_mode", "ground_grab")) for item in items})
        lines.append(
            f"| {edge_class} | {len(items)} | {total} | {weighted:.0%} | {'/'.join(modes)} |"
        )
    air_buckets = [item for item in results.values() if item.get("requires_air_grab")]
    if air_buckets:
        air_total = sum(int(item.get("count", 0)) for item in air_buckets)
        air_rate = (
            sum(float(item.get("rate", 0.0)) * int(item.get("count", 0)) for item in air_buckets)
            / air_total
        )
        lines.append("")
        lines.append(
            f"- 空中跳抓桶：**{len(air_buckets)}** 个（覆盖 {air_total} 条边），"
            f"加权成功率 {air_rate:.0%}"
        )
    lines.append("")
    lines.append("## 低成功率危险桶（<50%，冷启动降权用）")
    lines.append("")
    if danger:
        lines.append("| 几何桶键 | 出现次数 | 成功率 | 触发点偏移 | 提前收键 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for key, item in danger[:30]:
            lines.append(
                f"| `{key}` | {item.get('count', 0)} | {item.get('rate', 0.0):.0%} | "
                f"{item.get('trigger_x_offset', 0.0):+.0f} | {item.get('release_lead', 0.0):.0f} |"
            )
    else:
        lines.append("无（所有桶仿真成功率均 >= 50%）")
    lines.append("")
    lines.append("> 仿真桶统一 `attempts=3`，实机两次实测即可覆盖；")
    lines.append("> 所有参数均已按硬限幅裁剪：触发点偏移 ∈ [-48, 48]，提前收键 ∈ [0, 32]。")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="基于全量解包地图预训练跨图动作先验")
    parser.add_argument("--ws-root", default=str(DEFAULT_WS_ROOT), help="解包地图根目录")
    parser.add_argument("--max-maps", type=int, default=None, help="只扫前 N 张图（快速调试）")
    parser.add_argument("--min-count", type=int, default=1, help="只训练出现次数 >= N 的桶")
    parser.add_argument("--trials", type=int, default=24, help="每组参数采样次数")
    parser.add_argument("--seed", type=int, default=42, help="随机种子（固定后可复现）")
    parser.add_argument(
        "--air-control",
        type=float,
        default=DEFAULT_AIR_CONTROL_FACTOR,
        help="空中横向控制保守系数（0~1]，默认 0.85",
    )
    parser.add_argument(
        "--out", default=str(DEFAULT_MOTION_MEMORY_PATH), help="输出记忆 JSON 路径"
    )
    parser.add_argument("--report", default=str(DEFAULT_REPORT_PATH), help="输出报告路径")
    parser.add_argument(
        "--force", action="store_true", help="覆盖已有的实机桶记录（默认保留）"
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    out_path = Path(args.out)
    started = time.perf_counter()
    air_control = float(args.air_control)
    if not 0.0 < air_control <= 1.0:
        parser.error("--air-control 必须落在 (0, 1] 区间")
    results, _buckets, stats = pretrain(
        args.ws_root,
        max_maps=args.max_maps,
        min_count=args.min_count,
        trials=args.trials,
        seed=args.seed,
        air_control=air_control,
    )
    stats["ws_root"] = str(args.ws_root)
    stats["air_control"] = air_control
    existing = MotionPriorMemory.load_or_empty(out_path) if out_path.is_file() else None
    memory, merged = build_memory(results, existing, force=args.force)
    memory.save(out_path)
    command = "python tools/pretrain_motion_priors.py " + " ".join(
        argv if argv is not None else sys.argv[1:]
    )
    report_path = Path(args.report)
    _atomic_write(
        report_path,
        render_report(results, stats, merged, out_path=out_path, command=command.strip()),
    )
    total = round(time.perf_counter() - started, 2)
    logger.info(
        "预训练完成：地图 %d/%d，几何桶 %d（仿真 %d），写入 %d，保留实机 %d，总耗时 %.2fs",
        stats.get("maps_scanned", 0),
        stats.get("maps_total", 0),
        stats.get("buckets", 0),
        stats.get("buckets_optimized", 0),
        merged.get("written", 0),
        merged.get("kept_real", 0),
        total,
    )
    print(json.dumps({"memory": str(out_path), "report": str(report_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
