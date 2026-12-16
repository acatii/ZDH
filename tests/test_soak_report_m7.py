"""M7 长跑分析：日志/黑匣子解析、指标判定、进程指标降级与报告落盘。

全部用合成日志验证，不依赖真实 Windows 命令或真实长跑数据。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import soak_report
from tools.soak_report import (
    LogScan,
    MetricRow,
    ProcessMetrics,
    build_report,
    classify_estop,
    collect_log_files,
    collect_process_metrics,
    parse_stats,
    percentile,
    scan_blackbox,
    scan_log_files,
)

STATS_LINE = (
    "2026-12-15 10:00:{second:02d},000 INFO runtime.runner: "
    "运行统计 1.0s frames={frames} fps={fps} "
    "step_ms(avg={avg} p95={p95} max={mx}) targets(avg=1.0 max=3) intents[attack=2,hold=1]"
)


def _stats(second: int = 0, frames: int = 30, fps: float = 30.0, avg: float = 12.0,
           p95: float = 15.0, mx: float = 20.0) -> str:
    return STATS_LINE.format(second=second, frames=frames, fps=fps, avg=avg, p95=p95, mx=mx)


def _write_log(directory: Path, lines: list[str], name: str = "bot.log") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_blackbox(directory: Path, records: list[dict], name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------- 解析 ----------------


def test_parse_stats_line_extracts_all_fields():
    window = parse_stats(_stats(second=0))
    assert window is not None
    assert window.elapsed_sec == 1.0
    assert window.frames == 30
    assert window.fps == 30.0
    assert window.avg_ms == 12.0 and window.p95_ms == 15.0 and window.max_ms == 20.0
    assert window.intents == (("attack", 2), ("hold", 1))


def test_parse_stats_ignores_non_stats_line():
    assert parse_stats("2026-12-15 10:00:00,000 INFO run_bot: 主循环开始") is None
    assert parse_stats("运行统计 格式被截断") is None


def test_percentile_interpolates_and_handles_empty():
    assert percentile([], 0.95) is None
    assert percentile([42.0], 0.95) == 42.0
    assert percentile([10, 20, 30], 0.5) == 20.0
    assert percentile([10, 20, 30, 40, 50], 0.95) == pytest.approx(48.0)


def test_scan_log_collects_events_and_metrics(tmp_path):
    log_dir = tmp_path / "logs"
    _write_log(
        log_dir,
        [
            "2026-12-15 10:00:00,000 INFO run_bot: 主循环开始",
            _stats(second=1, frames=30, fps=30.0, avg=10.0, p95=12.0, mx=20.0),
            _stats(second=2, frames=20, fps=20.0, avg=20.0, p95=30.0, mx=60.0),
            "2026-12-15 10:00:03,000 WARNING runtime.runner: 失败码触发 fail_code=F001_STUCK,F002_WHIFF",
            "2026-12-15 10:00:04,000 WARNING runtime.runner: 失败码事件 fail_code=F005_SERIAL_DISCONNECT detail=串口链路断开",
            "2026-12-15 10:00:05,000 ERROR runtime.watchdog: 急停已锁存：心跳超时 0.5s",
            "2026-12-15 10:00:06,000 ERROR runtime.watchdog: 急停已锁存：F12 瞬时急停",
            "2026-12-15 10:00:07,000 WARNING runtime.runner: 急停已解除（F9 恢复热键），下一帧清理瞬态并恢复挂机",
            "2026-12-15 10:00:08,000 WARNING runtime.runner: 串口链路断开，进入自动重连窗口（持续喂狗防误报）",
            "2026-12-15 10:00:08,200 INFO hardware.leonardo_serial: 串口重连成功：COM3，已发送全释放",
            "2026-12-15 10:00:09,000 INFO runtime.runner: 串口已自动重连，继续主循环",
            "2026-12-15 10:00:10,000 WARNING runtime.runner: 测谎/让权进入：已静音、清理瞬态并重锚定位",
            "2026-12-15 10:00:11,000 WARNING runtime.runner: 游戏窗口或画面丢失，已全部松手并进入等待状态",
            "2026-12-15 10:00:12,000 INFO runtime.runner: 游戏窗口或画面已恢复，退出等待状态继续运行",
            "2026-12-15 10:00:13,000 INFO runtime.runner: 黑匣子已异步落盘：logs/blackbox/x.jsonl（30 条，原因：periodic）",
        ],
    )

    scan = scan_log_files(collect_log_files(log_dir))

    assert scan.lines == 15 and scan.unparsed_lines == 0
    assert len(scan.stats) == 2
    assert scan.frames_total == 50
    assert scan.fps_avg == pytest.approx(25.0), "帧率口径：frames 总和 ÷ 统计窗口时长"
    assert scan.fps_min == 20.0 and scan.fps_max == 30.0
    assert scan.step_p95_median_ms == pytest.approx(21.0)
    assert scan.step_p95_worst_ms == 30.0
    assert scan.fail_codes == {"F001_STUCK": 1, "F002_WHIFF": 1, "F005_SERIAL_DISCONNECT": 1}
    assert len(scan.estop_events) == 2
    assert [event.category for event in scan.estop_events] == ["suspected_false", "human"]
    assert len(scan.suspected_false_estops) == 1
    assert scan.estop_clear_count == 1
    assert scan.reconnect["link_down"] == 1
    assert scan.reconnect_success == 2, "底层重连成功 + 运行器确认各计一次"
    assert scan.lie_entries == 1
    assert scan.window_lost_events == 1 and scan.window_recovered == 1
    assert scan.blackbox_written == 1
    assert scan.duration_sec == pytest.approx(13.0)


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("F12 瞬时急停", "human"),
        ("物理急停按钮触发", "human"),
        ("验收注入：故障注入-拔串口", "human"),
        ("主循环异常：RuntimeError: boom", "crash"),
        ("心跳超时 0.5s", "suspected_false"),
        ("慢帧持续 2.0s", "suspected_false"),
    ],
)
def test_classify_estop(reason, expected):
    assert classify_estop(reason) == expected


def test_scan_log_empty_directory_returns_empty_scan(tmp_path):
    scan = scan_log_files(collect_log_files(tmp_path / "absent"))
    assert scan.files == () and scan.stats == ()
    assert scan.fps_avg is None and scan.duration_sec == 0.0


def test_partial_or_unparsable_lines_are_counted_not_dropped(tmp_path):
    log_dir = tmp_path / "logs"
    _write_log(log_dir, ["Traceback (most recent call last):", "  File \"x.py\", line 1", _stats()])
    scan = scan_log_files(collect_log_files(log_dir))
    assert scan.lines == 3
    assert scan.unparsed_lines == 2
    assert len(scan.stats) == 1


# ---------------- 黑匣子 ----------------


def test_scan_blackbox_aggregates_records(tmp_path):
    box_dir = tmp_path / "blackbox"
    records = [
        {"timestamp": 100.0, "step_ms": 10.0, "intent_type": "attack", "fail_code": "", "fail_codes": [], "release_all": False},
        {"timestamp": 101.0, "step_ms": 20.0, "intent_type": "attack", "fail_code": "F002_WHIFF", "fail_codes": ["F002_WHIFF"], "release_all": False},
        {"timestamp": 102.0, "step_ms": 30.0, "intent_type": "emergency_stop", "fail_code": "F004_FRAME_STALE", "fail_codes": ["F004_FRAME_STALE"], "release_all": True},
        {"timestamp": 103.0, "step_ms": 40.0, "intent_type": "yield", "fail_code": "", "fail_codes": [], "release_all": True},
        {"timestamp": 104.0, "step_ms": 50.0, "intent_type": "hold", "fail_code": "", "fail_codes": [], "release_all": False},
    ]
    path = _write_blackbox(box_dir, records, "blackbox_periodic_20261215T100000_123456_0001.jsonl")
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{broken json\n")
    _write_blackbox(box_dir, records[:1], "blackbox_physical_estop_20261215T110000_000001_0002.jsonl")

    scan = scan_blackbox(box_dir)

    assert len(scan.files) == 2
    assert scan.records == 6
    assert scan.invalid_lines == 1
    assert scan.reasons == {"periodic": 1, "physical_estop": 1}
    assert scan.intent_types["emergency_stop"] == 1
    assert scan.emergency_records == 1
    assert scan.release_all_records == 2
    assert scan.fail_codes == {"F002_WHIFF": 1, "F004_FRAME_STALE": 1}
    assert scan.step_ms_p95 == pytest.approx(47.5)
    assert scan.step_ms_max == 50.0
    assert scan.first_ts == 100.0 and scan.last_ts == 104.0


def test_scan_blackbox_missing_dir_is_empty(tmp_path):
    scan = scan_blackbox(tmp_path / "absent")
    assert scan.files == () and scan.records == 0
    assert scan.step_ms_p95 is None


@pytest.mark.parametrize(
    "name, expected",
    [
        ("blackbox_periodic_20261215T100000_123456_0001.jsonl", "periodic"),
        ("blackbox_physical_estop_20261215T100000_123456_0001.jsonl", "physical_estop"),
        ("blackbox_serial_disconnect_20261215T100000_123456_0001.jsonl", "serial_disconnect"),
        ("other.jsonl", ""),
    ],
)
def test_reason_from_filename(name, expected):
    assert soak_report._reason_from_filename(name) == expected


# ---------------- 进程指标 ----------------


class _Result:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_process_metrics_without_pid_marks_not_collected():
    metrics = collect_process_metrics(None)
    assert metrics.available is False
    assert "未提供 --pid" in metrics.note


def test_process_metrics_non_windows_marks_pending():
    metrics = collect_process_metrics(1234, platform_name="linux")
    assert metrics.available is False
    assert "Windows" in metrics.note
    assert "待实机确认" in metrics.note


def test_process_metrics_powershell_values_parsed():
    calls: list[list[str]] = []

    def _runner(command, **_kwargs):
        calls.append(command)
        return _Result(0, "104857600;12;345\n")

    metrics = collect_process_metrics(1234, platform_name="win32", runner=_runner)
    assert metrics.available is True
    assert metrics.source == "powershell"
    assert metrics.rss_mb == pytest.approx(100.0)
    assert metrics.threads == 12 and metrics.handles == 345
    assert calls[0][0] == "powershell"


def test_process_metrics_tasklist_fallback_reports_missing_threads():
    def _runner(command, **_kwargs):
        if command[0] == "powershell":
            return _Result(1, "", "not found")
        return _Result(0, '"ZDH.exe","1234","Console","1","204,800 K"\n')

    metrics = collect_process_metrics(1234, platform_name="win32", runner=_runner)
    assert metrics.available is True
    assert metrics.source == "tasklist"
    assert metrics.rss_mb == pytest.approx(200.0)
    assert metrics.threads is None and metrics.handles is None
    assert "待实机确认" in metrics.note


def test_process_metrics_both_commands_fail_marks_pending():
    def _runner(_command, **_kwargs):
        raise FileNotFoundError("命令不存在")

    metrics = collect_process_metrics(1234, platform_name="win32", runner=_runner)
    assert metrics.available is False
    assert "采集失败" in metrics.note


# ---------------- 判定与报告 ----------------


def test_build_report_without_data_blocks_pass_conclusion(tmp_path):
    scan = scan_log_files([])
    box = scan_blackbox(tmp_path / "absent")
    report = build_report(scan, box, ProcessMetrics(False, "未提供 --pid"), require_hours=8)

    assert report.blockers
    assert "不能给出通过结论" in report.verdict
    assert "日志中没有「运行统计」行" in " ".join(report.blockers)
    markdown = report.to_markdown()
    assert "数据不足" in markdown or "不能给出通过结论" in markdown
    assert "待实机确认" in markdown


def _eight_hour_log(tmp_path: Path) -> LogScan:
    log_dir = tmp_path / "logs"
    lines = ["2026-12-15 00:00:00,000 INFO run_bot: 主循环开始"]
    for hour in range(8):
        for minute in range(0, 60, 10):
            lines.append(
                f"2026-12-15 {hour:02d}:{minute:02d}:01,000 INFO runtime.runner: "
                "运行统计 1.0s frames=30 fps=30.0 "
                "step_ms(avg=12.0 p95=15.0 max=25.0) targets(avg=1.0 max=2) "
                "intents[attack=20,hold=10]"
            )
    lines.append("2026-12-15 08:00:00,000 INFO run_bot: 主循环已退出")
    _write_log(log_dir, lines)
    return scan_log_files(collect_log_files(log_dir))


def test_build_report_with_full_data_marks_metrics_ok(tmp_path):
    scan = _eight_hour_log(tmp_path)
    records = [
        {"timestamp": 1.0 + i, "step_ms": 12.0, "intent_type": "attack", "fail_code": "", "fail_codes": [], "release_all": False}
        for i in range(20)
    ]
    box_dir = tmp_path / "logs" / "blackbox"
    _write_blackbox(box_dir, records, "blackbox_periodic_20261215T000000_100000_0001.jsonl")
    box = scan_blackbox(box_dir)
    process = ProcessMetrics(True, "已采集", source="powershell", rss_mb=300.0, threads=20, handles=500)

    report = build_report(scan, box, process, require_hours=8)

    assert report.blockers == ()
    assert "达标" in report.verdict
    row_names = {row.name for row in report.rows}
    assert {"运行时长", "平均帧率", "step_ms p95", "误急停", "串口重连", "进程资源"} <= row_names
    assert "已采集" in report.to_markdown()


def test_suspected_false_estop_blocks_conclusion(tmp_path):
    log_dir = tmp_path / "logs"
    _write_log(
        log_dir,
        [
            "2026-12-15 00:00:00,000 INFO run_bot: 启动",
            _stats(),
            "2026-12-15 00:00:05,000 ERROR runtime.watchdog: 急停已锁存：心跳超时 0.5s",
        ],
    )
    scan = scan_log_files(collect_log_files(log_dir))
    report = build_report(scan, scan_blackbox(tmp_path / "absent"), ProcessMetrics(True, "已采集"), require_hours=0)
    assert any("疑似误急停" in blocker for blocker in report.blockers)
    assert "需人工确认" in report.to_markdown()


# ---------------- CLI ----------------


def test_main_writes_reports_and_returns_failure_when_short(tmp_path, capsys):
    log_dir = tmp_path / "logs"
    _write_log(log_dir, ["2026-12-15 00:00:00,000 INFO run_bot: 启动", _stats()])
    out = tmp_path / "reports" / "soak.md"
    js = tmp_path / "reports" / "soak.json"

    code = soak_report.main(
        ["--log-dir", str(log_dir), "--require-hours", "8", "--out", str(out), "--json", str(js), "--quiet"]
    )

    assert code == 1, "时长不足时必须返回非零"
    assert out.is_file() and js.is_file()
    assert json.loads(js.read_text(encoding="utf-8"))["blockers"]
    assert "Markdown 报告" in capsys.readouterr().out


def test_main_returns_two_for_missing_log_directory(tmp_path):
    assert soak_report.main(["--log-dir", str(tmp_path / "absent"), "--quiet"]) == 2


def test_metric_row_defaults_are_stable():
    row = MetricRow("指标", "值", "判定", "依据")
    assert row.name == "指标" and row.basis == "依据"
