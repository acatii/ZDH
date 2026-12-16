"""物理参数标定工具：用「画面事件 ↔ 画面事件」测出物理档案，不依赖任何游戏内存。

可复现步骤（全部只观察画面，不读内存、不注入、不解析封包）：
    1. 固定游戏窗口与 UI 缩放，录屏 30fps 或逐帧截图（建议 OBS 录屏后逐帧看时间戳）；
    2. obs_lag：按一次移动键，记下「按键动画出现帧」与「小地图黄点开始移动帧」，帧差 ÷ 帧率；
    3. feet_offset：角色静止站到 2 个以上平台，各记「黄点中心世界 y」与「平台世界 y」，取均值差；
    4. 速度：同屏已知两点的世界距离 ÷ 全速通过用时；刹车：全速 ÷ 松键到停稳用时；
    5. 跳跃/爬绳/瞬移：已知高度或绳长 ÷ 用时，瞬移另记锁定时长；
    6. 把结果写入档案：加 --write；只看不写：--dry-run（默认）。

用法示例：
    python tools/calibrate_physics.py --list
    python tools/calibrate_physics.py --obs-lag --fps 30 --event-frame 120 --move-frame 123 --write
    python tools/calibrate_physics.py --feet-offset --feet-samples "168,180;172,185" --write
    python tools/calibrate_physics.py --speed --distance 240 --seconds 1.0 --write
    python tools/calibrate_physics.py --brake --full-speed 240 --seconds 0.35 --write
    python tools/calibrate_physics.py --accel --full-speed 240 --seconds 0.5 --write
    python tools/calibrate_physics.py --climb --distance 120 --seconds 0.8 --write
    python tools/calibrate_physics.py --jump --height 90 --seconds 0.38 --write
    python tools/calibrate_physics.py --teleport --distance 260 --seconds 0.25 --write
    python tools/calibrate_physics.py --pixel-scale --world-distance 100 --pixel-distance 40 --write

本工具只做离线计算与档案写盘，不参与实时主循环，也不发任何键鼠指令。
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from pathlib import Path

# 允许按文档直接 `python tools/calibrate_physics.py` 运行（脚本目录不在 sys.path 根上）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.physics_profile import (
    DEFAULT_PHYSICS_PATH,
    PHYSICS_SCHEMA,
    SOURCE_MEASURED,
    PhysicsProfile,
    default_physics_profile,
    dump_physics_profile,
    field_spec,
    load_physics_profile,
    write_physics_profile,
)

logger = logging.getLogger("calibrate_physics")

REPRODUCIBLE_STEPS = (
    "1) 固定窗口与 UI 缩放并录屏 30fps；2) 用画面事件帧差测 obs_lag；"
    "3) 多平台静止测 feet_offset；4) 已知距离÷用时测速度，全速÷刹停用时测刹车；"
    "5) 跳跃/爬绳/瞬移按高度或绳长÷用时；6) --dry-run 核对后加 --write 落盘"
)


def _positive(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须是数字：{value!r}") from exc
    if not math.isfinite(number) or number <= 0.0:
        raise argparse.ArgumentTypeError(f"必须大于 0：{value}")
    return number


def _non_negative(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须是数字：{value!r}") from exc
    if not math.isfinite(number) or number < 0.0:
        raise argparse.ArgumentTypeError(f"不得为负：{value}")
    return number


def _frame_index(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须是整数帧号：{value!r}") from exc
    if number < 0:
        raise argparse.ArgumentTypeError(f"帧号不得为负：{number}")
    return number


def _parse_feet_samples(text: str) -> list[tuple[float, float]]:
    """解析 "dot_y,platform_y;..." 形式的静止采样点。"""
    samples: list[tuple[float, float]] = []
    for chunk in str(text).split(";"):
        item = chunk.strip()
        if not item:
            continue
        parts = [part.strip() for part in item.split(",")]
        if len(parts) != 2:
            raise ValueError(f"每个采样必须是「黄点世界y,平台世界y」：{item!r}")
        try:
            dot_y, platform_y = float(parts[0]), float(parts[1])
        except ValueError as exc:
            raise ValueError(f"采样含非数字：{item!r}") from exc
        if not (math.isfinite(dot_y) and math.isfinite(platform_y)):
            raise ValueError(f"采样必须是有限数字：{item!r}")
        samples.append((dot_y, platform_y))
    if len(samples) < 2:
        raise ValueError("feet_offset 必须至少提供 2 个平台的采样，单点无法取均值")
    return samples


def measure_obs_lag(fps: float, event_frame: int, move_frame: int) -> dict[str, float]:
    """按键画面事件与黄点移动画面事件的帧差 ÷ 帧率。"""
    if fps <= 0:
        raise ValueError(f"帧率必须为正：{fps}")
    if move_frame < event_frame:
        raise ValueError(
            f"黄点移动帧 {move_frame} 早于按键事件帧 {event_frame}，请确认帧号顺序"
        )
    return {"obs_lag": (move_frame - event_frame) / fps}


def measure_feet_offset(samples: list[tuple[float, float]]) -> dict[str, float]:
    """多平台静止采样：feet_offset = mean(平台世界y - 黄点中心世界y)。"""
    if len(samples) < 2:
        raise ValueError("feet_offset 必须至少 2 个采样点")
    offsets = [platform_y - dot_y for dot_y, platform_y in samples]
    return {"feet_offset": sum(offsets) / len(offsets)}


def measure_speed(distance: float, seconds: float) -> dict[str, float]:
    if seconds <= 0:
        raise ValueError(f"用时必须为正：{seconds}")
    return {"max_speed": distance / seconds}


def measure_brake(full_speed: float, seconds: float) -> dict[str, float]:
    if seconds <= 0:
        raise ValueError(f"刹停用时必须为正：{seconds}")
    return {"drag_accel": full_speed / seconds}


def measure_accel(full_speed: float, seconds: float) -> dict[str, float]:
    if seconds <= 0:
        raise ValueError(f"起速用时必须为正：{seconds}")
    return {"push_accel": full_speed / seconds}


def measure_jump(height: float, seconds: float) -> dict[str, float]:
    """匀减速假设：到顶用时 t、高度 h，则初速 v0 = 2h/t。"""
    if seconds <= 0:
        raise ValueError(f"到顶用时必须为正：{seconds}")
    return {"jump_speed": 2.0 * height / seconds}


def measure_climb(distance: float, seconds: float) -> dict[str, float]:
    if seconds <= 0:
        raise ValueError(f"爬绳用时必须为正：{seconds}")
    return {"climb_speed": distance / seconds}


def measure_teleport(distance: float, lock_sec: float) -> dict[str, float]:
    return {"teleport_dist": distance, "teleport_lock": lock_sec}


def measure_pixel_scale(world_distance: float, pixel_distance: float) -> dict[str, float]:
    if pixel_distance <= 0:
        raise ValueError(f"像素距离必须为正：{pixel_distance}")
    return {"pixel_scale": world_distance / pixel_distance}


def _load_base_profile(path: Path) -> PhysicsProfile:
    if path.is_file():
        return load_physics_profile(path)
    logger.warning("物理档案不存在：%s，将以内置估计为底稿新建", path)
    return default_physics_profile()


def apply_measurements(
    base: PhysicsProfile, measured: dict[str, float]
) -> PhysicsProfile:
    """把实测字段合并进档案：只改这些字段的值，并把来源标成「实测」。"""
    values = dict(base.values)
    sources = dict(base.sources)
    for name, value in measured.items():
        spec = field_spec(name)
        if not math.isfinite(value):
            raise ValueError(f"实测结果不是有限数字：{name}={value}")
        if not (spec.minimum <= value <= spec.maximum):
            raise ValueError(
                f"实测结果超出允许范围 {spec.range_text()}：{name}={value:g}"
                "（请检查输入的已知距离/时间是否合理）"
            )
        values[name] = float(value)
        sources[name] = SOURCE_MEASURED
    return PhysicsProfile(
        schema_version=base.schema_version,
        values=values,
        sources=sources,
        degraded_fields=base.degraded_fields,
    )


def _print_schema() -> None:
    print("物理档案 schema（字段 | 单位 | 范围 | 内置估计 | 说明）")
    for spec in PHYSICS_SCHEMA:
        print(
            f"- {spec.name:<13} | {spec.unit:<10} | {spec.range_text():<24} | "
            f"{spec.default:>8g} | {spec.description}"
        )
    print(f"可复现步骤：{REPRODUCIBLE_STEPS}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="物理参数标定（只读画面事件，不读游戏内存）",
        epilog=f"可复现步骤：{REPRODUCIBLE_STEPS}",
    )
    parser.add_argument("--list", action="store_true", help="打印字段 schema 与可复现步骤")
    parser.add_argument(
        "--output",
        default=str(DEFAULT_PHYSICS_PATH),
        help="物理档案路径（默认 config/physics_profile.json）",
    )
    parser.add_argument("--write", action="store_true", help="把实测结果写入档案")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只计算并打印结果，不写档案（与 --write 互斥，默认行为）",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--obs-lag", action="store_true", help="测按键到画面反应的观测延迟")
    modes.add_argument("--feet-offset", action="store_true", help="用多平台均值测黄点到脚底偏移")
    modes.add_argument("--speed", action="store_true", help="用已知距离与用时测平地位移速度")
    modes.add_argument("--brake", action="store_true", help="用全速与刹停用时测刹车减速度")
    modes.add_argument("--accel", action="store_true", help="用全速与起速用时测起步加速度")
    modes.add_argument("--jump", action="store_true", help="用跳跃高度与到顶用时测起跳初速")
    modes.add_argument("--climb", action="store_true", help="用绳长与用时测爬绳速度")
    modes.add_argument("--teleport", action="store_true", help="测瞬移距离与锁定时间")
    modes.add_argument("--pixel-scale", action="store_true", help="测世界距离/像素比例")

    parser.add_argument("--fps", type=_positive, default=30.0, help="录屏帧率（默认 30）")
    parser.add_argument("--event-frame", type=_frame_index, default=None, help="按键动画出现帧号")
    parser.add_argument("--move-frame", type=_frame_index, default=None, help="黄点开始移动帧号")
    parser.add_argument(
        "--feet-samples",
        default=None,
        help="静止采样：\"黄点世界y,平台世界y;...\"，至少 2 组",
    )
    parser.add_argument("--distance", type=_positive, default=None, help="已知世界距离")
    parser.add_argument("--seconds", type=_positive, default=None, help="画面测得的用时（秒）")
    parser.add_argument("--full-speed", type=_positive, default=None, help="已标定的全速速度")
    parser.add_argument("--height", type=_positive, default=None, help="跳跃高度（世界单位）")
    parser.add_argument("--world-distance", type=_positive, default=None, help="已知世界距离")
    parser.add_argument("--pixel-distance", type=_positive, default=None, help="画面对应像素距离")
    return parser


def _require(value, name: str, hint: str):
    if value is None:
        raise ValueError(f"缺少 --{name}：{hint}")
    return value


def _measure_from_args(args: argparse.Namespace) -> dict[str, float]:
    if args.obs_lag:
        event = _require(args.event_frame, "event-frame", "按键动画出现的帧号")
        move = _require(args.move_frame, "move-frame", "黄点开始移动的帧号")
        return measure_obs_lag(args.fps, event, move)
    if args.feet_offset:
        return measure_feet_offset(_parse_feet_samples(_require(args.feet_samples, "feet-samples", "至少 2 组「黄点世界y,平台世界y」")))
    if args.speed:
        return measure_speed(
            _require(args.distance, "distance", "全速通过的已知世界距离"),
            _require(args.seconds, "seconds", "通过该距离的用时"),
        )
    if args.brake:
        return measure_brake(
            _require(args.full_speed, "full-speed", "已标定的全速速度"),
            _require(args.seconds, "seconds", "松键到停稳的用时"),
        )
    if args.accel:
        return measure_accel(
            _require(args.full_speed, "full-speed", "已标定的全速速度"),
            _require(args.seconds, "seconds", "从静止到全速的用时"),
        )
    if args.jump:
        return measure_jump(
            _require(args.height, "height", "跳跃最高点高度"),
            _require(args.seconds, "seconds", "起跳到最高点的用时"),
        )
    if args.climb:
        return measure_climb(
            _require(args.distance, "distance", "绳子的世界长度"),
            _require(args.seconds, "seconds", "爬完绳子的用时"),
        )
    if args.teleport:
        return measure_teleport(
            _require(args.distance, "distance", "瞬移前后的画面位移"),
            _require(args.seconds, "seconds", "瞬移锁定时间（画面可再次操作的间隔）"),
        )
    if args.pixel_scale:
        return measure_pixel_scale(
            _require(args.world_distance, "world-distance", "已知世界距离"),
            _require(args.pixel_distance, "pixel-distance", "该距离在画面上对应的像素差"),
        )
    raise ValueError(
        "未指定标定模式：请选择 --obs-lag/--feet-offset/--speed/--brake/--accel/"
        "--jump/--climb/--teleport/--pixel-scale 之一，或用 --list 查看步骤"
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if args.write and args.dry_run:
        parser.error("--write 与 --dry-run 互斥：请只选一个")
    if args.list:
        _print_schema()
        return 0

    try:
        measured = _measure_from_args(args)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover - parser.error 已退出

    output = Path(args.output)
    try:
        base = _load_base_profile(output)
        profile = apply_measurements(base, measured)
    except ValueError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover - parser.error 已退出

    for name, value in measured.items():
        spec = field_spec(name)
        print(
            f"实测 {name}: {base.values[name]:g} -> {value:g} {spec.unit}"
            f"（来源：{SOURCE_MEASURED}）"
        )

    if not args.write:
        print("dry-run（未写档案）。核对无误后加 --write 落盘：")
        print(json.dumps(dump_physics_profile(profile), ensure_ascii=False, indent=2))
        return 0

    written = write_physics_profile(profile, output)
    remaining = [
        name
        for name in profile.values
        if profile.sources[name] != SOURCE_MEASURED and name not in measured
    ]
    print(f"已写入物理档案：{written}")
    if remaining:
        print(f"仍为内置估计的字段：{', '.join(sorted(remaining))}（可继续用本工具逐项实测）")
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工入口
    raise SystemExit(main())
