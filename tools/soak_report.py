"""长跑（8h/24h）日志与黑匣子分析：把「跑了多久、稳不稳、有没有误急停」变成一张表。

只读日志与黑匣子文件，**不启动主循环、不连接硬件、不修改任何日志**。

用法：
    python tools/soak_report.py --log-dir logs
    python tools/soak_report.py --log-dir logs --blackbox-dir logs/blackbox --pid 12345
    python tools/soak_report.py --log-dir logs --require-hours 8 --out reports/soak_8h.md
    python tools/soak_report.py --log-dir logs --json reports/soak_8h.json

数据来源与口径：
    - 帧率 / step_ms：来自主循环每秒一行的「运行统计」日志；
      若黑匣子存在，step_ms 的 p95 用黑匣子逐帧记录精确计算（更可信）。
    - 内存 / 线程 / 句柄：Windows 上通过 tasklist / PowerShell 采集；未提供 --pid、
      非 Windows 或缺命令时**明确标注「待实机确认」**，绝不填猜测值。
    - 误急停：从「急停已锁存：<原因>」里按原因分类；人为/注入类不计入疑似误急停，
      其余列为「疑似误急停（需人工确认）」——本工具不做自动「通过」判定。

退出码：
    0  关键数据齐全且指标达标
    1  报告已生成，但数据不足或存在未达标指标
    2  目录不存在 / 无法读取等工具级错误
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: 验收阈值（与 runtime/runner.py 的 SLOW_STEP_MS=35 对齐）
FPS_MIN = 20.0
STEP_P95_MAX_MS = 35.0
RECONNECT_MAX = 3
LOG_WARN_BYTES = 500 * 1024 * 1024
BLACKBOX_WARN_FILES = 200

STATS_RE = re.compile(
    r"运行统计\s+(?P<elapsed>[\d.]+)s\s+frames=(?P<frames>\d+)\s+fps=(?P<fps>[\d.]+)\s+"
    r"step_ms\(avg=(?P<avg>[\d.]+)\s+p95=(?P<p95>[\d.]+)\s+max=(?P<max>[\d.]+)\)"
    r"(?:\s+targets\(avg=(?P<target_avg>[\d.]+)\s+max=(?P<target_max>\d+)\))?"
    r"(?:\s+intents\[(?P<intents>[^\]]*)\])?"
)
LINE_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+"
    r"(?P<level>[A-Z]+)\s+(?P<logger>[^:]+):\s(?P<message>.*)$"
)
TS_FORMAT = "%Y-%m-%d %H:%M:%S,%f"

#: 急停锁存日志中的「人为/注入」关键字：命中即不算疑似误急停
HUMAN_ESTOP_KEYWORDS = ("F12", "物理急停", "故障注入", "验收注入", "人工")
#: 程序异常类原因：属故障注入矩阵中的「进程崩溃」项，单独归类
CRASH_ESTOP_KEYWORDS = ("主循环异常",)

RECONNECT_PATTERNS = {
    "link_down": "串口链路断开，进入自动重连窗口",
    "reconnect_success": "串口重连成功",
    "runner_reconnected": "串口已自动重连",
    "reconnect_failed": "本次重连未成功",
    "reconnect_exhausted": "串口重连次数已耗尽",
    "unreconnectable": "串口不支持重连",
    "reconnect_error": "串口重连失败",
}
#: 窗口丢失/恢复的实际日志措辞（含「窗口或画面丢失」变体）
WINDOW_LOST_NEEDLES = ("游戏窗口或画面丢失", "窗口丢失", "游戏窗口丢失")
WINDOW_RECOVERED_NEEDLES = ("游戏窗口或画面已恢复", "游戏窗口已恢复", "窗口或画面已恢复")


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class StatsWindow:
    """主循环每秒一行的运行统计窗口。"""

    elapsed_sec: float
    frames: int
    fps: float
    avg_ms: float
    p95_ms: float
    max_ms: float
    target_avg: float | None = None
    target_max: int | None = None
    intents: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class LogEvent:
    timestamp: str
    level: str
    message: str


@dataclass(frozen=True, slots=True)
class EstopEvent:
    """一次急停锁存：原因 + 分类（人为/异常/疑似误急停）。"""

    timestamp: str
    reason: str
    category: str  # human / crash / suspected_false


@dataclass(frozen=True, slots=True)
class LogScan:
    files: tuple[str, ...]
    bytes_total: int
    lines: int
    unparsed_lines: int
    first_ts: str
    last_ts: str
    duration_sec: float
    stats: tuple[StatsWindow, ...]
    fps_avg: float | None
    fps_min: float | None
    fps_max: float | None
    step_avg_ms: float | None
    step_p95_median_ms: float | None
    step_p95_worst_ms: float | None
    step_max_ms: float | None
    frames_total: int
    fail_codes: dict[str, int] = field(default_factory=dict)
    estop_events: tuple[EstopEvent, ...] = ()
    estop_clear_count: int = 0
    reconnect: dict[str, int] = field(default_factory=dict)
    lie_entries: int = 0
    window_lost_events: int = 0
    window_recovered: int = 0
    blackbox_written: int = 0
    error_lines: int = 0
    warning_lines: int = 0

    @property
    def suspected_false_estops(self) -> tuple[EstopEvent, ...]:
        return tuple(e for e in self.estop_events if e.category == "suspected_false")

    @property
    def human_estops(self) -> tuple[EstopEvent, ...]:
        return tuple(e for e in self.estop_events if e.category == "human")

    @property
    def crash_estops(self) -> tuple[EstopEvent, ...]:
        return tuple(e for e in self.estop_events if e.category == "crash")

    @property
    def reconnect_success(self) -> int:
        return self.reconnect.get("reconnect_success", 0) + self.reconnect.get(
            "runner_reconnected", 0
        )


@dataclass(frozen=True, slots=True)
class BlackboxScan:
    directory: str
    files: tuple[str, ...]
    bytes_total: int
    records: int
    invalid_lines: int
    reasons: dict[str, int] = field(default_factory=dict)
    intent_types: dict[str, int] = field(default_factory=dict)
    fail_codes: dict[str, int] = field(default_factory=dict)
    step_ms_p95: float | None = None
    step_ms_max: float | None = None
    emergency_records: int = 0
    release_all_records: int = 0
    first_ts: float | None = None
    last_ts: float | None = None


@dataclass(frozen=True, slots=True)
class ProcessMetrics:
    """进程资源指标；Windows 命令不可用时 available=False 并给出中文原因。"""

    available: bool
    note: str
    source: str = ""
    rss_mb: float | None = None
    threads: int | None = None
    handles: int | None = None


@dataclass(frozen=True, slots=True)
class MetricRow:
    """报告中的一行指标判定：实测值 + 判定 + 依据。"""

    name: str
    value: str
    verdict: str
    basis: str


@dataclass(frozen=True, slots=True)
class SoakReport:
    generated_at: str
    log: LogScan
    blackbox: BlackboxScan
    process: ProcessMetrics
    require_hours: float
    rows: tuple[MetricRow, ...]
    blockers: tuple[str, ...]
    notes: tuple[str, ...]

    @property
    def verdict(self) -> str:
        if self.blockers:
            return "数据不足或存在风险，不能给出通过结论"
        return "关键指标达标（事件合理性仍需人工确认）"

    def to_mapping(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "verdict": self.verdict,
            "require_hours": self.require_hours,
            "blockers": list(self.blockers),
            "notes": list(self.notes),
            "metrics": [
                {
                    "name": row.name,
                    "value": row.value,
                    "verdict": row.verdict,
                    "basis": row.basis,
                }
                for row in self.rows
            ],
            "log": {
                "files": list(self.log.files),
                "bytes_total": self.log.bytes_total,
                "lines": self.log.lines,
                "unparsed_lines": self.log.unparsed_lines,
                "first_ts": self.log.first_ts,
                "last_ts": self.log.last_ts,
                "duration_sec": round(self.log.duration_sec, 3),
                "stats_windows": len(self.log.stats),
                "fps_avg": self.log.fps_avg,
                "fps_min": self.log.fps_min,
                "fps_max": self.log.fps_max,
                "step_avg_ms": self.log.step_avg_ms,
                "step_p95_median_ms": self.log.step_p95_median_ms,
                "step_p95_worst_ms": self.log.step_p95_worst_ms,
                "step_max_ms": self.log.step_max_ms,
                "fail_codes": self.log.fail_codes,
                "estop_events": [
                    {"timestamp": e.timestamp, "reason": e.reason, "category": e.category}
                    for e in self.log.estop_events
                ],
                "estop_clear_count": self.log.estop_clear_count,
                "reconnect": self.log.reconnect,
                "lie_entries": self.log.lie_entries,
                "error_lines": self.log.error_lines,
                "warning_lines": self.log.warning_lines,
            },
            "blackbox": {
                "directory": self.blackbox.directory,
                "files": list(self.blackbox.files),
                "bytes_total": self.blackbox.bytes_total,
                "records": self.blackbox.records,
                "invalid_lines": self.blackbox.invalid_lines,
                "reasons": self.blackbox.reasons,
                "intent_types": self.blackbox.intent_types,
                "fail_codes": self.blackbox.fail_codes,
                "step_ms_p95": self.blackbox.step_ms_p95,
                "step_ms_max": self.blackbox.step_ms_max,
            },
            "process": {
                "available": self.process.available,
                "note": self.process.note,
                "source": self.process.source,
                "rss_mb": self.process.rss_mb,
                "threads": self.process.threads,
                "handles": self.process.handles,
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_mapping(), ensure_ascii=False, indent=2)

    def to_markdown(self) -> str:
        log = self.log
        box = self.blackbox
        lines = [
            "# ZDH 长跑分析报告",
            "",
            f"- 生成时间：{self.generated_at}",
            f"- 日志目录：{', '.join(log.files) if log.files else '（未找到日志文件）'}",
            f"- 黑匣子目录：{box.directory}（{len(box.files)} 个文件）",
            f"- 日志时间跨度：{log.first_ts or '未知'} → {log.last_ts or '未知'}"
            f"（约 {log.duration_sec / 3600:.2f} 小时）",
            f"- 结论：**{self.verdict}**",
            "",
            "## 指标与判定",
            "",
            "| 指标 | 实测 | 判定 | 依据 |",
            "| --- | --- | --- | --- |",
        ]
        for row in self.rows:
            lines.append(
                f"| {_escape(row.name)} | {_escape(row.value)} | {_escape(row.verdict)} | "
                f"{_escape(row.basis)} |"
            )

        lines.extend(["", "## 阻塞与待确认项", ""])
        if self.blockers:
            for item in self.blockers:
                lines.append(f"- {item}")
        else:
            lines.append("- 无。")

        lines.extend(["", "## 事件明细", ""])
        lines.append(
            f"- 急停锁存：{len(log.estop_events)} 次"
            f"（人为/注入 {len(log.human_estops)}，程序异常 {len(log.crash_estops)}，"
            f"疑似误急停 {len(log.suspected_false_estops)}）"
        )
        if log.estop_events:
            lines.append("")
            lines.append("| 时间 | 原因 | 分类 |")
            lines.append("| --- | --- | --- |")
            for event in log.estop_events[:50]:
                lines.append(
                    f"| {event.timestamp} | {_escape(event.reason)} | {_escape(event.category)} |"
                )
            if len(log.estop_events) > 50:
                lines.append(f"| … | 其余 {len(log.estop_events) - 50} 条见 JSON 报告 | |")
        reconnect = log.reconnect
        lines.extend(
            [
                "",
                f"- 串口断链：{reconnect.get('link_down', 0)} 次；"
                f"重连成功：{log.reconnect_success} 次；"
                f"重连失败：{reconnect.get('reconnect_failed', 0)} 次；"
                f"重连耗尽：{reconnect.get('reconnect_exhausted', 0)} 次",
                f"- 测谎/让权进入：{log.lie_entries} 次；"
                f"窗口丢失：{log.window_lost_events} 次；窗口恢复：{log.window_recovered} 次",
                f"- 黑匣子异步落盘：{log.blackbox_written} 次；"
                f"黑匣子记录 {box.records} 条（{box.bytes_total / 1024:.1f} KB）",
                f"- 日志体积：{log.bytes_total / 1024 / 1024:.2f} MB；"
                f"ERROR {log.error_lines} 行 / WARNING {log.warning_lines} 行",
            ]
        )

        lines.extend(["", "## 数据口径与缺失说明", ""])
        for note in self.notes:
            lines.append(f"- {note}")
        if not self.notes:
            lines.append("- 无。")

        lines.extend(
            [
                "",
                "## 使用提醒",
                "",
                "- 本报告只做统计与初判；「疑似误急停」必须由验收人结合黑匣子逐条确认，",
                "  不能仅凭本报告判定通过。",
                "- 8h/24h 长跑流程、记录表与判定标准见 `acceptance/soak_test.md`。",
                "",
            ]
        )
        return "\n".join(lines)


# ---------------------------------------------------------------- 解析


def parse_stats(message: str) -> StatsWindow | None:
    """解析一行「运行统计」；不是统计行返回 None（不猜）。"""
    match = STATS_RE.search(message)
    if match is None:
        return None
    intents: list[tuple[str, int]] = []
    raw_intents = match.group("intents") or ""
    for part in raw_intents.split(","):
        key, _, value = part.partition("=")
        if key and value.strip().isdigit():
            intents.append((key.strip(), int(value.strip())))
    target_avg = match.group("target_avg")
    target_max = match.group("target_max")
    return StatsWindow(
        elapsed_sec=float(match.group("elapsed")),
        frames=int(match.group("frames")),
        fps=float(match.group("fps")),
        avg_ms=float(match.group("avg")),
        p95_ms=float(match.group("p95")),
        max_ms=float(match.group("max")),
        target_avg=float(target_avg) if target_avg is not None else None,
        target_max=int(target_max) if target_max is not None else None,
        intents=tuple(intents),
    )


def parse_timestamp(text: str) -> float | None:
    """把日志时间戳转成 epoch 秒；格式不符返回 None。"""
    try:
        return time.mktime(time.strptime(text, TS_FORMAT))
    except (ValueError, OverflowError):
        return None


def collect_log_files(log_dir: Path) -> list[Path]:
    """收集 bot.log 及按小时切分的轮转文件，按名字排序（旧 → 新）。"""
    directory = Path(log_dir)
    if not directory.is_dir():
        return []
    return sorted(
        (path for path in directory.glob("bot.log*") if path.is_file()),
        key=lambda path: path.name,
    )


def classify_estop(reason: str) -> str:
    """把急停原因归类：human / crash / suspected_false。"""
    text = str(reason)
    if any(keyword in text for keyword in HUMAN_ESTOP_KEYWORDS):
        return "human"
    if any(keyword in text for keyword in CRASH_ESTOP_KEYWORDS):
        return "crash"
    return "suspected_false"


def scan_log_files(paths: list[Path] | tuple[Path, ...]) -> LogScan:
    """扫描日志文件并汇总全部指标；无法解析的行只计数，不丢弃文件。"""
    files: list[str] = []
    bytes_total = 0
    lines = 0
    unparsed = 0
    stats: list[StatsWindow] = []
    fail_codes: dict[str, int] = {}
    estops: list[EstopEvent] = []
    values = {
        "estop_clear": 0,
        "lie_entries": 0,
        "window_lost": 0,
        "window_recovered": 0,
        "blackbox_written": 0,
        "error_lines": 0,
        "warning_lines": 0,
    }
    reconnect: dict[str, int] = {}
    timestamps: list[float] = []

    for path in paths:
        path = Path(path)
        if not path.is_file():
            continue
        files.append(str(path))
        bytes_total += path.stat().st_size
        text = path.read_text(encoding="utf-8", errors="replace")
        for raw_line in text.splitlines():
            if not raw_line.strip():
                continue
            lines += 1
            match = LINE_RE.match(raw_line)
            if match is None:
                unparsed += 1
                continue
            ts_text = match.group("ts")
            level = match.group("level")
            message = match.group("message")
            parsed_ts = parse_timestamp(ts_text)
            if parsed_ts is not None:
                timestamps.append(parsed_ts)
            if level == "ERROR":
                values["error_lines"] += 1
            elif level == "WARNING":
                values["warning_lines"] += 1

            window = parse_stats(message)
            if window is not None:
                stats.append(window)

            for code in _fail_codes_from(message):
                fail_codes[code] = fail_codes.get(code, 0) + 1

            if "急停已锁存" in message:
                reason = message.split("急停已锁存", 1)[1].lstrip("：: ")
                estops.append(EstopEvent(ts_text, reason or "未提供原因", classify_estop(reason)))
            if "急停已解除" in message or "看门狗急停锁存已解除" in message:
                values["estop_clear"] += 1
            if "测谎/让权进入" in message:
                values["lie_entries"] += 1
            if any(needle in message for needle in WINDOW_LOST_NEEDLES):
                values["window_lost"] += 1
            if any(needle in message for needle in WINDOW_RECOVERED_NEEDLES):
                values["window_recovered"] += 1
            if "黑匣子已" in message and "落盘" in message:
                values["blackbox_written"] += 1
            for key, needle in RECONNECT_PATTERNS.items():
                if needle in message:
                    reconnect[key] = reconnect.get(key, 0) + 1

    duration_sec = 0.0
    first_ts = last_ts = ""
    if timestamps:
        duration_sec = max(0.0, max(timestamps) - min(timestamps))
        first_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(min(timestamps)))
        last_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(timestamps)))
    stats_elapsed = sum(window.elapsed_sec for window in stats)
    if duration_sec <= 0.0 and stats_elapsed > 0.0:
        # 日志时间戳不可用时退化为统计窗口累计时长
        duration_sec = stats_elapsed

    frames_total = sum(window.frames for window in stats)
    fps_values = [window.fps for window in stats]
    p95_values = [window.p95_ms for window in stats]
    avg_values = [window.avg_ms for window in stats]
    max_values = [window.max_ms for window in stats]

    return LogScan(
        files=tuple(files),
        bytes_total=bytes_total,
        lines=lines,
        unparsed_lines=unparsed,
        first_ts=first_ts,
        last_ts=last_ts,
        duration_sec=duration_sec,
        stats=tuple(stats),
        fps_avg=(frames_total / stats_elapsed) if stats_elapsed > 0 else None,
        fps_min=min(fps_values) if fps_values else None,
        fps_max=max(fps_values) if fps_values else None,
        step_avg_ms=(sum(avg_values) / len(avg_values)) if avg_values else None,
        step_p95_median_ms=percentile(p95_values, 0.5) if p95_values else None,
        step_p95_worst_ms=max(p95_values) if p95_values else None,
        step_max_ms=max(max_values) if max_values else None,
        frames_total=frames_total,
        fail_codes=dict(sorted(fail_codes.items())),
        estop_events=tuple(estops),
        estop_clear_count=values["estop_clear"],
        reconnect=dict(sorted(reconnect.items())),
        lie_entries=values["lie_entries"],
        window_lost_events=values["window_lost"],
        window_recovered=values["window_recovered"],
        blackbox_written=values["blackbox_written"],
        error_lines=values["error_lines"],
        warning_lines=values["warning_lines"],
    )


def _fail_codes_from(message: str) -> list[str]:
    """提取失败码：支持「失败码触发 fail_code=A,B」与「失败码事件 fail_code=A」。"""
    if "fail_code=" not in message:
        return []
    raw = message.split("fail_code=", 1)[1].split(" ", 1)[0]
    return [part.strip().strip("，,。") for part in raw.split(",") if part.strip().strip("，,。")]


def percentile(values: list[float] | tuple[float, ...], q: float) -> float | None:
    """线性插值分位数（与日志口径一致，避免引入 numpy 依赖）。"""
    data = sorted(float(value) for value in values)
    if not data:
        return None
    if len(data) == 1:
        return data[0]
    position = max(0.0, min(1.0, float(q))) * (len(data) - 1)
    lower = int(position)
    upper = min(len(data) - 1, lower + 1)
    if lower == upper:
        return data[lower]
    return data[lower] + (data[upper] - data[lower]) * (position - lower)


def scan_blackbox(blackbox_dir: Path) -> BlackboxScan:
    """扫描黑匣子 JSONL：统计文件体积、记录数、失败码与逐帧 step_ms。"""
    directory = Path(blackbox_dir)
    files: list[str] = []
    bytes_total = 0
    records = 0
    invalid = 0
    reasons: dict[str, int] = {}
    intents: dict[str, int] = {}
    fail_codes: dict[str, int] = {}
    step_values: list[float] = []
    emergency = 0
    release_all = 0
    first_ts: float | None = None
    last_ts: float | None = None

    if directory.is_dir():
        for path in sorted(directory.glob("*.jsonl")):
            if not path.is_file():
                continue
            files.append(str(path))
            bytes_total += path.stat().st_size
            reason = _reason_from_filename(path.name)
            if reason:
                reasons[reason] = reasons.get(reason, 0) + 1
            for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not raw_line.strip():
                    continue
                try:
                    record = json.loads(raw_line)
                except json.JSONDecodeError:
                    invalid += 1
                    continue
                if not isinstance(record, dict):
                    invalid += 1
                    continue
                records += 1
                intent = str(record.get("intent_type") or "unknown")
                intents[intent] = intents.get(intent, 0) + 1
                if intent == "emergency_stop":
                    emergency += 1
                if bool(record.get("release_all")):
                    release_all += 1
                timestamp = record.get("timestamp")
                if isinstance(timestamp, (int, float)):
                    value = float(timestamp)
                    first_ts = value if first_ts is None else min(first_ts, value)
                    last_ts = value if last_ts is None else max(last_ts, value)
                step_ms = record.get("step_ms")
                if isinstance(step_ms, (int, float)) and float(step_ms) > 0:
                    step_values.append(float(step_ms))
                for code in _record_fail_codes(record):
                    fail_codes[code] = fail_codes.get(code, 0) + 1

    return BlackboxScan(
        directory=str(directory),
        files=tuple(files),
        bytes_total=bytes_total,
        records=records,
        invalid_lines=invalid,
        reasons=dict(sorted(reasons.items())),
        intent_types=dict(sorted(intents.items())),
        fail_codes=dict(sorted(fail_codes.items())),
        step_ms_p95=percentile(step_values, 0.95),
        step_ms_max=max(step_values) if step_values else None,
        emergency_records=emergency,
        release_all_records=release_all,
        first_ts=first_ts,
        last_ts=last_ts,
    )


def _record_fail_codes(record: dict[str, Any]) -> list[str]:
    raw = record.get("fail_codes")
    codes: list[str] = []
    if isinstance(raw, (list, tuple)):
        codes.extend(str(item) for item in raw if item)
    single = record.get("fail_code")
    if single and str(single) not in codes:
        codes.append(str(single))
    return codes


def _reason_from_filename(name: str) -> str:
    """blackbox_<reason>_<stamp>_<seq>.jsonl → reason。"""
    stem = name
    if stem.endswith(".jsonl"):
        stem = stem[: -len(".jsonl")]
    if not stem.startswith("blackbox_"):
        return ""
    # blackbox_<原因>_<YYYYmmddTHHMMSS>_<微秒>_<序号>.jsonl：去掉前缀与最后 3 段
    parts = stem.split("_")
    if len(parts) < 5:
        return ""
    return "_".join(parts[1:-3])


# ---------------------------------------------------------------- 进程指标


def collect_process_metrics(
    pid: int | None,
    *,
    platform_name: str | None = None,
    runner: Any | None = None,
) -> ProcessMetrics:
    """采集进程内存/线程/句柄；不可用时明确说明原因，绝不填猜测值。

    Windows 优先用 PowerShell（一次性取三项）；PowerShell 不可用时退回 tasklist
    （只能取到内存），此时线程/句柄标注为未采集。
    """
    current = sys.platform if platform_name is None else platform_name
    if pid is None:
        return ProcessMetrics(
            available=False,
            note="未提供 --pid，未采集内存/线程/句柄（实机长跑时请在启动后加 --pid）",
        )
    if current != "win32":
        return ProcessMetrics(
            available=False,
            note=(
                "当前系统不是 Windows：内存/线程/句柄需在 Windows 实机用 tasklist/PowerShell "
                "采集（待实机确认）"
            ),
        )

    invoke = runner or subprocess.run
    power_shell = [
        "powershell",
        "-NoProfile",
        "-Command",
        (
            f"$p = Get-Process -Id {int(pid)} -ErrorAction Stop; "
            f'"$($p.WorkingSet64);$($p.Threads.Count);$($p.HandleCount)"'
        ),
    ]
    try:
        result = invoke(
            power_shell, capture_output=True, text=True, timeout=20, check=False
        )
    except Exception as exc:  # 命令不存在/超时等属系统边界，退回 tasklist
        result = None
        power_error = f"{type(exc).__name__}: {exc}"
    else:
        power_error = ""

    if result is not None and getattr(result, "returncode", 1) == 0:
        text = str(getattr(result, "stdout", "")).strip().strip('"')
        parts = [part.strip() for part in text.split(";")]
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            working_set, threads, handles = (int(part) for part in parts)
            return ProcessMetrics(
                available=True,
                note="已采集（PowerShell Get-Process）",
                source="powershell",
                rss_mb=round(working_set / 1024 / 1024, 1),
                threads=threads,
                handles=handles,
            )
        power_error = f"PowerShell 输出无法解析：{text!r}"

    tasklist = ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"]
    try:
        fallback = invoke(tasklist, capture_output=True, text=True, timeout=20, check=False)
    except Exception as exc:
        return ProcessMetrics(
            available=False,
            note=(
                f"采集失败：PowerShell 不可用（{power_error or '无输出'}），"
                f"tasklist 也不可用（{type(exc).__name__}: {exc}）；"
                "请在实机手动记录到长跑记录表（待实机确认）"
            ),
        )
    if getattr(fallback, "returncode", 1) == 0:
        rss = _parse_tasklist_memory(str(getattr(fallback, "stdout", "")))
        if rss is not None:
            return ProcessMetrics(
                available=True,
                note="仅采集到内存（PowerShell 不可用，线程/句柄未采集，待实机确认）",
                source="tasklist",
                rss_mb=rss,
            )
    return ProcessMetrics(
        available=False,
        note=(
            f"采集失败：PowerShell（{power_error or '无输出'}）与 tasklist 均未返回可解析数据；"
            "请在实机手动记录到长跑记录表（待实机确认）"
        ),
    )


def _parse_tasklist_memory(stdout: str) -> float | None:
    """tasklist CSV 行里形如 "123,456 K" 的内存转 MB。"""
    import csv
    import io

    for row in csv.reader(io.StringIO(stdout)):
        for cell in row:
            text = cell.strip()
            if text.upper().endswith(" K"):
                number = text[:-2].replace(",", "").replace(".", "").strip()
                if number.isdigit():
                    return round(int(number) / 1024, 1)
    return None


# ---------------------------------------------------------------- 报告构建


def build_report(
    log: LogScan,
    blackbox: BlackboxScan,
    process: ProcessMetrics,
    *,
    require_hours: float = 0.0,
) -> SoakReport:
    """把扫描结果组装成带判定与阻塞项的报告（纯函数）。"""
    rows: list[MetricRow] = []
    blockers: list[str] = []
    notes: list[str] = []

    duration_hours = log.duration_sec / 3600 if log.duration_sec > 0 else 0.0
    if require_hours > 0:
        if log.duration_sec <= 0:
            rows.append(
                MetricRow(
                    "运行时长",
                    "未获取",
                    "无法判定",
                    f"日志中没有可解析的时间戳；要求 ≥ {require_hours:g}h",
                )
            )
            blockers.append("日志中没有可解析的时间戳，无法确认运行时长")
        elif duration_hours + 1e-9 < require_hours:
            rows.append(
                MetricRow(
                    "运行时长",
                    f"{duration_hours:.2f}h",
                    "未达标",
                    f"要求 ≥ {require_hours:g}h（以日志首末时间戳计）",
                )
            )
            blockers.append(
                f"日志覆盖时长 {duration_hours:.2f}h，少于验收要求 {require_hours:g}h"
            )
        else:
            rows.append(
                MetricRow(
                    "运行时长",
                    f"{duration_hours:.2f}h",
                    "达标",
                    f"要求 ≥ {require_hours:g}h（以日志首末时间戳计）",
                )
            )
    else:
        rows.append(
            MetricRow(
                "运行时长",
                f"{duration_hours:.2f}h" if log.duration_sec > 0 else "未获取",
                "仅统计",
                "未指定 --require-hours，不做时长判定",
            )
        )

    if log.fps_avg is None:
        rows.append(MetricRow("平均帧率", "未获取", "无法判定", "日志中没有「运行统计」行"))
        blockers.append("日志中没有「运行统计」行：无法计算帧率与 step_ms")
    else:
        verdict = "达标" if log.fps_avg >= FPS_MIN else "未达标"
        rows.append(
            MetricRow(
                "平均帧率",
                f"{log.fps_avg:.1f} fps（窗口区间 {log.fps_min:.1f}~{log.fps_max:.1f}）",
                verdict,
                f"要求 ≥ {FPS_MIN:g} fps（frames 总和 ÷ 统计窗口时长）；口径见模块说明",
            )
        )
        if verdict == "未达标":
            blockers.append(f"平均帧率 {log.fps_avg:.1f} fps 低于 {FPS_MIN:g} fps")

    if blackbox.step_ms_p95 is not None:
        value = blackbox.step_ms_p95
        source = f"黑匣子逐帧精确计算（{blackbox.records} 条记录）"
    elif log.step_p95_median_ms is not None:
        value = log.step_p95_median_ms
        source = (
            f"日志窗口 p95 的中位数（{len(log.stats)} 个窗口，最差窗口 "
            f"{log.step_p95_worst_ms:.1f}ms）"
        )
    else:
        value = None
        source = ""
    if value is None:
        rows.append(MetricRow("step_ms p95", "未获取", "无法判定", "日志与黑匣子都没有耗时数据"))
    else:
        verdict = "达标" if value <= STEP_P95_MAX_MS else "未达标"
        rows.append(MetricRow("step_ms p95", f"{value:.1f} ms", verdict, f"{source}；要求 ≤ {STEP_P95_MAX_MS:g} ms"))
        if verdict == "未达标":
            blockers.append(f"step_ms p95 {value:.1f}ms 超过 {STEP_P95_MAX_MS:g}ms")

    suspected = log.suspected_false_estops
    if log.estop_events:
        verdict = "需人工确认" if suspected else "达标"
        rows.append(
            MetricRow(
                "误急停",
                f"急停锁存 {len(log.estop_events)} 次，其中疑似误急停 {len(suspected)} 次",
                verdict,
                "按「急停已锁存：原因」分类：含 F12/物理急停/注入关键字视为人为；"
                "含「主循环异常」视为崩溃；其余列为疑似误急停",
            )
        )
    else:
        rows.append(MetricRow("误急停", "0 次", "达标", "日志中没有「急停已锁存」记录"))
    if suspected:
        blockers.append(
            f"存在 {len(suspected)} 次疑似误急停，需逐条对照黑匣子人工确认"
        )

    reconnect_success = log.reconnect_success
    reconnect_verdict = "达标" if reconnect_success <= RECONNECT_MAX else "未达标"
    rows.append(
        MetricRow(
            "串口重连",
            f"断链 {log.reconnect.get('link_down', 0)} 次 / 成功 {reconnect_success} 次",
            reconnect_verdict,
            f"要求成功重连 ≤ {RECONNECT_MAX} 次；断链本身由故障注入项单独验收",
        )
    )
    if reconnect_verdict == "未达标":
        blockers.append(f"串口成功重连 {reconnect_success} 次，超过阈值 {RECONNECT_MAX}")

    if process.available:
        rows.append(
            MetricRow(
                "进程资源",
                f"内存 {process.rss_mb} MB / 线程 {process.threads} / 句柄 {process.handles}",
                "已采集",
                process.note,
            )
        )
    else:
        rows.append(MetricRow("进程资源", "未采集", "待实机确认", process.note))
        blockers.append("未采集进程内存/线程/句柄：需在 Windows 实机补采")

    rows.append(
        MetricRow(
            "日志体积",
            f"{log.bytes_total / 1024 / 1024:.2f} MB（{len(log.files)} 个文件）",
            "仅统计" if log.bytes_total < LOG_WARN_BYTES else "偏大",
            f"超过 {LOG_WARN_BYTES / 1024 / 1024:.0f}MB 提示检查日志级别或保留天数",
        )
    )
    rows.append(
        MetricRow(
            "黑匣子体积",
            f"{blackbox.bytes_total / 1024:.1f} KB（{len(blackbox.files)} 个文件）",
            "仅统计" if len(blackbox.files) <= BLACKBOX_WARN_FILES else "偏多",
            f"文件数超过 {BLACKBOX_WARN_FILES} 提示检查是否频繁触发落盘",
        )
    )
    if log.fail_codes:
        rows.append(
            MetricRow(
                "失败码",
                "、".join(f"{code}={count}" for code, count in log.fail_codes.items()),
                "仅统计",
                "失败码含义见 core/failcodes.py；触发次数需结合事件解释",
            )
        )
    if log.fail_codes and "F005_SERIAL_DISCONNECT" not in log.fail_codes:
        notes.append("未出现 F005 串口断连失败码：说明本次长跑未触发串口断链。")
    if blackbox.invalid_lines:
        notes.append(f"黑匣子有 {blackbox.invalid_lines} 行无法解析，已跳过（文件可能被截断）。")
    if log.unparsed_lines:
        notes.append(f"日志有 {log.unparsed_lines} 行非标准格式（多为 traceback 续行），未参与统计。")
    if blackbox.records == 0:
        notes.append("黑匣子没有记录：可能未启用定时落盘或长跑期间未触发落盘条件。")
    notes.append(
        "帧率口径：所有「运行统计」窗口的 frames 总和 ÷ 窗口时长总和；"
        "日志被截断或轮转删除时该值会偏低。"
    )
    notes.append("进程内存/线程/句柄为采样值，长跑请每 2 小时记录一次到记录表。")

    return SoakReport(
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        log=log,
        blackbox=blackbox,
        process=process,
        require_hours=require_hours,
        rows=tuple(rows),
        blockers=tuple(blockers),
        notes=tuple(notes),
    )


def _escape(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


# ---------------------------------------------------------------- CLI


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ZDH 长跑分析：统计帧率、step_ms p95、进程资源、日志/黑匣子体积、急停与重连",
        epilog=(
            "退出码：0=关键指标达标；1=数据不足或存在未达标指标；2=目录/IO 错误。"
            "本工具不做验收签收，疑似误急停必须人工确认。"
        ),
    )
    parser.add_argument("--log-dir", default="logs", help="日志目录（默认 logs）")
    parser.add_argument("--blackbox-dir", default=None, help="黑匣子目录（默认 <log-dir>/blackbox）")
    parser.add_argument("--pid", type=int, default=None, help="运行中 ZDH 的进程号（Windows 采集内存/线程/句柄）")
    parser.add_argument(
        "--require-hours",
        type=float,
        default=0.0,
        help="要求的最短运行时长（小时），如 8 或 24；0 表示只统计不判定",
    )
    parser.add_argument("--out", default=None, help="Markdown 输出路径（默认打印到屏幕）")
    parser.add_argument("--json", default=None, help="JSON 输出路径（可选）")
    parser.add_argument("--quiet", action="store_true", help="不打印 Markdown（仅写文件）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    log_dir = Path(args.log_dir)
    if not log_dir.is_dir():
        print(f"[长跑分析无法开始] 日志目录不存在：{log_dir}", file=sys.stderr)
        print("请先确认 --log-dir，默认是程序同目录下的 logs/", file=sys.stderr)
        return 2
    blackbox_dir = Path(args.blackbox_dir) if args.blackbox_dir else log_dir / "blackbox"

    log_files = collect_log_files(log_dir)
    if not log_files:
        print(
            f"[提示] 日志目录 {log_dir} 下没有 bot.log* 文件：报告会标注「数据不足」。",
            file=sys.stderr,
        )
    log = scan_log_files(log_files)
    blackbox = scan_blackbox(blackbox_dir)
    process = collect_process_metrics(args.pid)
    report = build_report(log, blackbox, process, require_hours=max(0.0, float(args.require_hours)))

    markdown = report.to_markdown()
    if not args.quiet:
        print(markdown)

    try:
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(markdown + "\n", encoding="utf-8")
            print(f"\nMarkdown 报告：{out_path}")
        if args.json:
            json_path = Path(args.json)
            json_path.parent.mkdir(parents=True, exist_ok=True)
            json_path.write_text(report.to_json() + "\n", encoding="utf-8")
            print(f"JSON 报告：{json_path}")
    except OSError as exc:
        print(f"[报告落盘失败] {exc}；结果已打印到屏幕", file=sys.stderr)
        return 2

    return 0 if not report.blockers else 1


if __name__ == "__main__":  # pragma: no cover - 手工入口
    raise SystemExit(main())
