"""全图巡游长跑测试（默认 8 小时）：实机闭环 + 覆盖/精力采样 + 自动报告。

用法示例：
    python tools/tour_soak.py --map maps/ws/101000000.json --serial-port COM6 \
        --duration-hours 8 --report-dir reports

终止条件（任一满足即停止并落盘完整报告）：
    1. 到达指定时长（默认 8 小时）；
    2. 裁决层出现 P0 急停（脱图/断线/定位丢失/画面冻结/喝药无效等）；
    3. 运行器急停锁存（含看门狗/串口断链等）；
    4. 主循环异常退出 / 人工 Ctrl+C。

主循环必须跑在创建抓屏资源的同一线程（mss 的 thread-local），因此 runner.run()
在主线程执行，监控/采样/窗口保持在后台守护线程完成；退出后统一落盘报告。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from arbiter.state import FatigueMode  # noqa: E402
from run_bot import (  # noqa: E402
    build_runner,
    configure_logging,
    resolve_launch_options,
)

SAMPLE_INTERVAL_SEC = 15.0
MEMORY_SAVE_INTERVAL_SEC = 60.0
REPORT_FORMAT_VERSION = 1

logger = logging.getLogger(__name__)


class _CaptureHandler(logging.Handler):
    """线程安全收集告警/错误日志，供报告汇总问题清单。"""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._lock = threading.Lock()
        self.warning_count = 0
        self.error_count = 0
        self.samples: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
        except Exception:
            message = str(record.msg)
        with self._lock:
            if record.levelno >= logging.ERROR:
                self.error_count += 1
            else:
                self.warning_count += 1
            if len(self.samples) < 300:
                self.samples.append(
                    {
                        "time": datetime.fromtimestamp(record.created).isoformat(timespec="seconds"),
                        "level": record.levelname,
                        "logger": record.name,
                        "message": message,
                    }
                )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "warning_count": self.warning_count,
                "error_count": self.error_count,
                "samples": list(self.samples),
            }


def _keep_game_window_active(title_keyword: str) -> str:
    """尽量把游戏窗口提到前台（不置顶常驻），返回本次动作描述。"""
    if sys.platform != "win32":
        return "skip-non-windows"
    user32 = ctypes.windll.user32
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_int, ctypes.c_int)
    def _enum(h: int, _lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(h)
        if length > 0:
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(h, buffer, length + 1)
            if title_keyword.lower() in buffer.value.lower() and user32.IsWindowVisible(h):
                found.append(h)
        return True

    user32.EnumWindows(_enum, 0)
    if not found:
        return f"未找到标题包含 {title_keyword!r} 的可见窗口"
    target = found[0]
    if user32.GetForegroundWindow() == target:
        return "已是前台"
    HWND_TOPMOST = -1
    HWND_NOTOPMOST = -2
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_SHOWWINDOW = 0x0040
    user32.SetWindowPos(target, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.SetWindowPos(target, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW)
    user32.SetForegroundWindow(target)
    return "已重新提到前台"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def tour_progress_path(map_path: str) -> Path:
    """巡游覆盖进度的持久化位置：与地图经验记忆同目录，按地图 ID 分文件。"""
    return ROOT / "data" / "map_memory" / f"{Path(map_path).stem}.tour.json"


def load_tour_progress(path: Path, map_id: str) -> dict[str, Any]:
    """读取历史巡游进度；缺失返回空，损坏/地图不匹配显式报错并拒绝套用。"""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.error("巡游进度读取失败：%s（%s），本轮按全新进度开始", path, exc)
        return {}
    if data.get("map_id") != map_id:
        logger.error(
            "巡游进度地图不匹配：文件=%s 当前=%s，拒绝加载（不静默套用他图进度）",
            data.get("map_id"),
            map_id,
        )
        return {}
    return data


def save_tour_progress(path: Path, map_id: str, progress: dict[str, Any]) -> None:
    """落盘覆盖进度：已覆盖平台/边 + 保存时间，供下次启动续跑。"""
    payload = {
        "map_id": map_id,
        "saved_at": datetime.now().isoformat(timespec="seconds"),
        **progress,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(path, payload)


def _build_markdown(report: dict[str, Any]) -> str:
    coverage = report["coverage"]
    energy = report["energy"]
    lines = [
        "# 101000000 全图巡游长跑测试报告",
        "",
        "## 运行概况",
        f"- 地图：`{report['meta']['map_path']}`",
        f"- 模式：{'dry-run' if report['meta']['dry_run'] else '实机'}（窗口标题关键词 `{report['meta']['window_title']}`，串口 `{report['meta']['serial_port']}`）",
        f"- 开始：{report['meta']['started_at']}",
        f"- 结束：{report['meta']['ended_at']}",
        f"- 实际时长：{report['meta']['duration_sec'] / 3600.0:.2f} 小时（请求 {report['meta']['requested_hours']} 小时）",
        f"- 终止原因：{report['termination']['reason']}",
        f"- 终止分类：{report['termination']['category']}",
        "",
        "## 覆盖结果",
        f"- 全图巡游完成标记：{coverage.get('complete')}",
        f"- 平台：{len(coverage.get('nodes_covered', []))}/{len(coverage.get('nodes_total', []))}，未覆盖：{coverage.get('nodes_missing') or '无'}",
        f"- 绳索：{len(coverage.get('ropes_covered', []))}/{len(coverage.get('ropes_total', []))}，未覆盖：{coverage.get('ropes_missing') or '无'}",
        f"- 同图传送门：{len(coverage.get('portals_covered', []))}/{len(coverage.get('portals_total', []))}，未覆盖：{coverage.get('portals_missing') or '无'}",
        f"- 当前目标：{coverage.get('goal')}（active={coverage.get('active_action')}/{coverage.get('active_edge_id')}）",
        f"- 放弃航点：{len(coverage.get('deferred', []))} 个待回补（回补已完成={coverage.get('requeue_done')}）；放弃原因：{coverage.get('abandon_reasons', {})}",
        "",
        "## 精力条节奏",
        f"- 采样次数：{energy['samples']}",
        f"- 精力最小值/最大值/结束值：{energy['min']} / {energy['max']} / {energy['final']}",
        f"- 进入休息次数：{energy['rest_episodes']}，休息采样占比：{energy['rest_ratio']:.1%}",
        "",
        "## 问题与告警",
        f"- 告警日志：{report['issues']['warning_count']} 条",
        f"- 错误日志：{report['issues']['error_count']} 条",
        f"- 失败码统计：{report['failure_counts'] or '无'}",
    ]
    if report["issues"]["samples"]:
        lines.append("")
        lines.append("### 日志摘录（最多 40 条）")
        for item in report["issues"]["samples"][-40:]:
            lines.append(f"- [{item['time']}] {item['level']} {item['logger']}: {item['message']}")
    lines.extend(
        [
            "",
            "## 附件",
            f"- JSON 报告：`{report['meta']['report_json']}`",
            f"- 运行日志：`{report['meta']['log_dir']}`",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="全图巡游长跑测试与报告")
    parser.add_argument("--map", default=str(ROOT / "maps" / "ws" / "101000000.json"))
    parser.add_argument("--serial-port", default=None)
    parser.add_argument("--window-title", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--mode", default="standard")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--duration-hours", type=float, default=8.0)
    parser.add_argument("--report-dir", default=str(ROOT / "reports"))
    parser.add_argument("--log-dir", default=str(ROOT / "logs"))
    parser.add_argument("--blackbox-dir", default=str(ROOT / "blackbox"))
    parser.add_argument(
        "--step-interval",
        type=float,
        default=None,
        help="手动覆盖主循环步长（秒）；缺省用配置页帧率档（30/60）",
    )
    parser.add_argument("--keep-window-sec", type=float, default=10.0)
    parser.add_argument(
        "--energy-drain",
        type=float,
        default=None,
        help="可选：覆盖巡游测试的精力消耗速率（每秒），不传则用项目默认值",
    )
    args = parser.parse_args(argv)

    if args.duration_hours <= 0.0:
        parser.error("--duration-hours 必须为正")

    configure_logging(args.log_dir, 30)
    logger = logging.getLogger("tools.tour_soak")
    capture = _CaptureHandler()
    capture.setFormatter(logging.Formatter("%(message)s"))
    logging.getLogger().addHandler(capture)

    options = resolve_launch_options(
        window_title=args.window_title,
        serial_port=args.serial_port,
        map_path=args.map,
        config_path=args.config,
    )
    if not args.dry_run and not options.serial_port:
        parser.error("实机模式必须提供 --serial-port")

    overrides = dict(options.safety_overrides or {})
    if args.energy_drain is not None:
        if args.energy_drain < 0.0:
            parser.error("--energy-drain 不得为负")
        overrides["fatigue.energy_drain_per_sec"] = float(args.energy_drain)

    # build_runner 在当前主线程创建抓屏资源，runner.run 也必须留在主线程
    runner = build_runner(
        window_title=options.window_title,
        serial_port=options.serial_port,
        map_path=options.map_path,
        blackbox_dir=args.blackbox_dir,
        log_dir=args.log_dir,
        mode=args.mode,
        dry_run=args.dry_run,
        config_path=options.config_path,
        hp_roi=options.hp_roi,
        hp_hsv_range=options.hp_hsv_range,
        mp_roi=options.mp_roi,
        mp_hsv_range=options.mp_hsv_range,
        vitals=options.vitals,
        detect_interval=options.detect_interval,
        skill_path=options.skill_path,
        config_overrides=overrides,
        tour_mode=True,
    )

    report_dir = Path(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    map_stem = Path(options.map_path).stem
    json_path = report_dir / f"tour_{map_stem}_{stamp}.json"
    md_path = report_dir / f"tour_{map_stem}_{stamp}.md"
    status_path = report_dir / f"tour_{map_stem}_{stamp}.status.json"
    result_path = report_dir / f"tour_{map_stem}_latest.txt"

    started_at = datetime.now()
    start_mono = time.monotonic()
    duration_sec = args.duration_hours * 3600.0
    progress_path = tour_progress_path(options.map_path)
    runner.arbiter.restore_tour_progress(load_tour_progress(progress_path, map_stem))
    samples: list[dict[str, Any]] = []
    rest_episodes = 0
    last_mode: FatigueMode | None = None
    energy_min = 1.0
    energy_max = 0.0
    monitor_error: list[str] = []
    outcome: dict[str, str] = {"category": "unknown", "reason": "未知原因"}
    stop_monitor = threading.Event()
    runner_error: list[str] = []
    memory_state = getattr(runner, "_map_memory", None)
    memory_path = getattr(runner, "_map_memory_path", None)
    last_memory_save = [time.monotonic()]

    last_tour_save = [time.monotonic()]

    def _save_tour(force: bool = False) -> None:
        now_mono = time.monotonic()
        if not force and now_mono - last_tour_save[0] < MEMORY_SAVE_INTERVAL_SEC:
            return
        last_tour_save[0] = now_mono
        try:
            save_tour_progress(progress_path, map_stem, runner.arbiter.tour_progress())
        except (OSError, ValueError, TypeError) as exc:
            logger.error("巡游进度保存失败：%s（%s）", progress_path, exc)

    def _save_memory(force: bool = False) -> None:
        _save_tour(force)
        motion_state = getattr(runner, "_motion_memory", None)
        motion_path = getattr(runner, "_motion_memory_path", None)
        if motion_state is not None and motion_path is not None:
            now_motion = time.monotonic()
            if force or now_motion - last_memory_save[0] >= MEMORY_SAVE_INTERVAL_SEC:
                try:
                    motion_state.save(motion_path)
                    logger.info("跨图动作记忆已保存：%s", motion_path)
                except (OSError, ValueError, TypeError) as exc:
                    logger.error("跨图动作记忆保存失败：%s（%s）", motion_path, exc)
        if memory_state is None or memory_path is None:
            return
        now_mono = time.monotonic()
        if not force and now_mono - last_memory_save[0] < MEMORY_SAVE_INTERVAL_SEC:
            return
        last_memory_save[0] = now_mono
        try:
            memory_state.save(memory_path)
            logger.info("地图经验记忆已保存：%s", memory_path)
        except (OSError, ValueError, TypeError) as exc:
            logger.error("地图经验记忆保存失败：%s（%s）", memory_path, exc)

    def _handle_signal(signum, _frame) -> None:
        logger.warning("收到信号 %s，准备结束巡游并落盘报告", signum)
        outcome["category"] = "manual_stop"
        outcome["reason"] = f"收到人工停止信号（{signum}）"
        try:
            runner.stop()
        except Exception:
            logger.exception("信号停止 runner 失败")

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    def _monitor_loop() -> None:
        nonlocal rest_episodes, last_mode, energy_min, energy_max
        last_sample_at = 0.0
        last_window_check = 0.0
        while not stop_monitor.is_set():
            now_mono = time.monotonic()
            elapsed = now_mono - start_mono
            if elapsed >= duration_sec:
                outcome["category"] = "duration_reached"
                outcome["reason"] = f"到达测试时长（{args.duration_hours:g} 小时）"
                runner.stop()
                return
            if outcome["category"] == "unknown":
                if runner.is_estopped:
                    outcome["category"] = "estop_latched"
                    outcome["reason"] = f"运行器急停锁存：{runner.estop_reason}"
                    runner.stop()
                    return
                intent = runner.last_intent
                if intent is not None and intent.intent_type == "emergency_stop":
                    reason = str(intent.reason)
                    if "脱图" in reason:
                        outcome["category"] = "map_mismatch"
                    elif "断线" in reason or "失联" in reason or "链路" in reason:
                        outcome["category"] = "disconnect"
                    else:
                        outcome["category"] = "emergency_stop"
                    outcome["reason"] = f"裁决层 P0 急停：{reason}"
                    runner.stop()
                    return

            try:
                arbiter = runner.arbiter
                state = arbiter.state
                if last_sample_at == 0.0 or now_mono - last_sample_at >= SAMPLE_INTERVAL_SEC:
                    last_sample_at = now_mono
                    mode = state.mode
                    if mode is FatigueMode.RESTING and last_mode is not FatigueMode.RESTING:
                        rest_episodes += 1
                    last_mode = mode
                    energy = float(state.energy)
                    energy_min = min(energy_min, energy)
                    energy_max = max(energy_max, energy)
                    coverage = arbiter.tour_coverage()
                    sample = {
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "elapsed_sec": round(elapsed, 1),
                        "energy": round(energy, 4),
                        "mode": mode.value if hasattr(mode, "value") else str(mode),
                        "nodes_covered": len(coverage["nodes_covered"]),
                        "nodes_total": len(coverage["nodes_total"]),
                        "ropes_covered": len(coverage["ropes_covered"]),
                        "ropes_total": len(coverage["ropes_total"]),
                        "portals_covered": len(coverage["portals_covered"]),
                        "portals_total": len(coverage["portals_total"]),
                        "complete": coverage["complete"],
                        "goal": coverage["goal"],
                        "active_edge": coverage["active_edge_id"],
                    }
                    samples.append(sample)
                    _write_json_atomic(
                        status_path,
                        {
                            "started_at": started_at.isoformat(timespec="seconds"),
                            "elapsed_sec": round(elapsed, 1),
                            "last_sample": sample,
                            "coverage": coverage,
                        },
                    )
                    logger.info(
                        "巡游进度 %.1f/%.1fh 平台 %d/%d 绳索 %d/%d 传送门 %d/%d 精力 %.2f 模式 %s 目标 %s",
                        elapsed / 3600.0,
                        args.duration_hours,
                        sample["nodes_covered"],
                        sample["nodes_total"],
                        sample["ropes_covered"],
                        sample["ropes_total"],
                        sample["portals_covered"],
                        sample["portals_total"],
                        energy,
                        sample["mode"],
                        sample["goal"],
                    )
                if now_mono - last_window_check >= args.keep_window_sec:
                    last_window_check = now_mono
                    try:
                        _keep_game_window_active(options.window_title)
                    except Exception as exc:
                        logger.warning("窗口保持失败：%s", exc)
                _save_memory()
            except Exception as exc:  # 监控异常不中断主循环，但记录进报告
                if not monitor_error:
                    monitor_error.append(f"{type(exc).__name__}: {exc}")
                    logger.warning("巡游监控采样异常：%s", exc)
            time.sleep(0.2)

    logger.info(
        "巡游长跑开始：地图=%s 时长=%.2fh 实机=%s 报告=%s",
        options.map_path,
        args.duration_hours,
        not args.dry_run,
        json_path,
    )
    monitor = threading.Thread(target=_monitor_loop, name="tour-soak-monitor", daemon=True)
    monitor.start()

    try:
        if args.step_interval is None:
            runner.run()
        else:
            logger.info("已按 --step-interval 覆盖主循环步长：%.3fs", args.step_interval)
            runner.run(step_interval_sec=args.step_interval)
    except BaseException as exc:  # 运行器异常退出也要形成报告
        runner_error.append(f"{type(exc).__name__}: {exc}")
        logger.exception("巡游主循环异常退出")
    finally:
        stop_monitor.set()
        monitor.join(timeout=3.0)
        try:
            runner.stop()
        except Exception:
            logger.exception("停止 runner 失败")
        _save_memory(force=True)

    ended_at = datetime.now()
    elapsed_sec = time.monotonic() - start_mono
    if runner_error and outcome["category"] == "unknown":
        outcome["category"] = "runner_exception"
        outcome["reason"] = f"主循环异常退出：{runner_error[0]}"
    if outcome["category"] == "unknown":
        if elapsed_sec >= duration_sec:
            outcome["category"] = "duration_reached"
            outcome["reason"] = f"到达测试时长（{args.duration_hours:g} 小时）"
        else:
            outcome["category"] = "runner_stopped"
            outcome["reason"] = "主循环提前退出（未识别到急停原因）"

    arbiter = runner.arbiter
    try:
        coverage = arbiter.tour_coverage()
    except Exception as exc:
        coverage = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        state = arbiter.state
        final_energy = float(state.energy)
        energy_min = min(energy_min, final_energy)
        energy_max = max(energy_max, final_energy)
    except Exception:
        final_energy = 0.0
    rest_ratio = (
        sum(1 for item in samples if item["mode"] == "resting") / len(samples)
        if samples
        else 0.0
    )
    try:
        fail_counts = {k: int(v) for k, v in sorted(runner.failure_counts.items())}
    except Exception as exc:
        fail_counts = {"error": f"{type(exc).__name__}: {exc}"}
    coverage_out = dict(coverage)
    if "nodes_total" in coverage_out:
        coverage_out["nodes_missing"] = sorted(
            set(coverage_out["nodes_total"]) - set(coverage_out["nodes_covered"])
        )
        coverage_out["ropes_missing"] = sorted(
            set(coverage_out["ropes_total"]) - set(coverage_out["ropes_covered"])
        )
        coverage_out["portals_missing"] = sorted(
            set(coverage_out["portals_total"]) - set(coverage_out["portals_covered"])
        )
    report = {
        "format_version": REPORT_FORMAT_VERSION,
        "meta": {
            "map_path": str(options.map_path),
            "window_title": options.window_title,
            "serial_port": options.serial_port,
            "dry_run": bool(args.dry_run),
            "started_at": started_at.isoformat(timespec="seconds"),
            "ended_at": ended_at.isoformat(timespec="seconds"),
            "duration_sec": round(elapsed_sec, 1),
            "requested_hours": args.duration_hours,
            "log_dir": str(args.log_dir),
            "report_json": str(json_path),
            "report_markdown": str(md_path),
        },
        "termination": {
            "category": outcome["category"],
            "reason": outcome["reason"],
            "runner_errors": runner_error,
            "monitor_errors": monitor_error,
        },
        "coverage": coverage_out,
        "energy": {
            "samples": len(samples),
            "min": round(energy_min, 4),
            "max": round(energy_max, 4),
            "final": round(final_energy, 4),
            "rest_episodes": rest_episodes,
            "rest_ratio": round(rest_ratio, 4),
        },
        "issues": capture.snapshot(),
        "failure_counts": fail_counts,
        "timeline": samples,
    }
    _write_json_atomic(json_path, report)
    md_path.write_text(_build_markdown(report), encoding="utf-8")
    result_path.write_text(f"{json_path}\n{md_path}\n", encoding="utf-8")
    logger.info("巡游报告已落盘：%s / %s", json_path, md_path)

    print(f"REPORT_JSON={json_path}")
    print(f"REPORT_MD={md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
