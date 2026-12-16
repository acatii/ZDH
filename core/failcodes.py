"""稳定失败码与分钟聚合：只做事件记账，不参与任何裁决或输入。

失败码是跨层可检索的固定标号，随 `WorldSnapshot.debug_meta` / `ActionIntent.debug_meta`
或黑匣子记录携带；本模块不依赖 contracts.py，也不改变任何数据契约。
"""

from __future__ import annotations

import threading
import time
from enum import Enum


class FailCode(str, Enum):
    """九个真实失败触发点 + 未知异常兜底码；已发布的值不得更改。"""

    STUCK = "F001_STUCK"
    WHIFF = "F002_WHIFF"
    LIE_DETECT = "F003_LIE_DETECT"
    FRAME_STALE = "F004_FRAME_STALE"
    SERIAL_DISCONNECT = "F005_SERIAL_DISCONNECT"
    PORT_COOLDOWN = "F006_PORT_COOLDOWN"
    CLIMB_RETRY_EXHAUSTED = "F007_CLIMB_RETRY_EXHAUSTED"
    POST_CAST_CONFLICT = "F008_POST_CAST_CONFLICT"
    ANCHOR_DEGRADED = "F009_ANCHOR_DEGRADED"
    UNKNOWN = "F999_UNKNOWN"


FAIL_CODE_LABELS: dict[FailCode, str] = {
    FailCode.STUCK: "卡死",
    FailCode.WHIFF: "空挥",
    FailCode.LIE_DETECT: "测谎",
    FailCode.FRAME_STALE: "帧过期",
    FailCode.SERIAL_DISCONNECT: "串口断连",
    FailCode.PORT_COOLDOWN: "端口冷却",
    FailCode.CLIMB_RETRY_EXHAUSTED: "爬绳重试耗尽",
    FailCode.POST_CAST_CONFLICT: "后摇冲突",
    FailCode.ANCHOR_DEGRADED: "玩家锚点降级",
    FailCode.UNKNOWN: "未知异常兜底",
}

MINUTE_SEC = 60.0


def as_fail_code(value: FailCode | str) -> FailCode:
    """把字符串/枚举统一成 FailCode；未知值显式落兜底码并保留原文。"""
    if isinstance(value, FailCode):
        return value
    try:
        return FailCode(str(value))
    except ValueError:
        return FailCode.UNKNOWN


class FailCodeAggregator:
    """线程安全的失败码计数：总量 + 按分钟分桶，供日志与自检读取。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._total: dict[str, int] = {}
        self._buckets: dict[int, dict[str, int]] = {}
        self._summarized: set[int] = set()

    def record(self, code: FailCode | str, now: float | None = None) -> FailCode:
        resolved = as_fail_code(code)
        timestamp = time.monotonic() if now is None else float(now)
        minute = int(timestamp // MINUTE_SEC)
        with self._lock:
            self._total[resolved.value] = self._total.get(resolved.value, 0) + 1
            bucket = self._buckets.setdefault(minute, {})
            bucket[resolved.value] = bucket.get(resolved.value, 0) + 1
        return resolved

    def counts(self) -> dict[str, int]:
        """累计计数快照（字符串键，便于 JSON 化）。"""
        with self._lock:
            return dict(self._total)

    def minute_counts(self, minute: int) -> dict[str, int]:
        with self._lock:
            return dict(self._buckets.get(int(minute), {}))

    def drain_completed_minutes(self, now: float) -> str | None:
        """取出所有已结束分钟的分桶并格式化为一行日志；无数据返回 None。"""
        current = int(float(now) // MINUTE_SEC)
        with self._lock:
            done = sorted(minute for minute in self._buckets if minute < current)
            if not done:
                return None
            parts: list[str] = []
            for minute in done:
                bucket = self._buckets.pop(minute)
                self._summarized.add(minute)
                detail = ",".join(
                    f"{code}={count}" for code, count in sorted(bucket.items())
                )
                parts.append(f"{minute * int(MINUTE_SEC)}s[{detail}]")
        return "失败码分钟聚合 " + " ".join(parts)
