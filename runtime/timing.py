"""高精度等待定时器：让主循环的毫秒级步长真正落地。

Windows 默认定时器分辨率约 15.6ms：`Event.wait(0.001)` 实际会睡 15.6ms。
实测后果是 16.7ms 的目标步长被拆成两次等待、整周期变成 31ms（33fps 封顶），
所以 60fps 档必须先把这个进程级分辨率提到 1ms。

只做定时器精度的开关，不改变任何业务逻辑；非 Windows 平台直接返回 False。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading

logger = logging.getLogger(__name__)

DEFAULT_PERIOD_MS = 1

_lock = threading.Lock()
_depth = 0
_supported = sys.platform == "win32"


def begin_high_resolution_timer(period_ms: int = DEFAULT_PERIOD_MS) -> bool:
    """提高当前进程的等待精度；可嵌套调用，返回是否成功生效。"""
    global _depth
    if not _supported:
        return False
    if period_ms <= 0:
        raise ValueError(f"定时器精度必须为正：{period_ms}")
    with _lock:
        if _depth == 0:
            try:
                result = ctypes.windll.winmm.timeBeginPeriod(period_ms)
            except OSError as exc:
                logger.warning("提高定时器精度失败（仍按系统默认 15.6ms 运行）：%s", exc)
                return False
            if result != 0:
                logger.warning("timeBeginPeriod(%d) 返回 %d，未生效", period_ms, result)
                return False
            _depth = 1
            logger.info("定时器精度已提高到 %dms（主循环毫秒级节流生效）", period_ms)
            return True
        _depth += 1
        return True


def end_high_resolution_timer(period_ms: int = DEFAULT_PERIOD_MS) -> None:
    """与 begin 成对调用；计数归零才真正恢复系统设置。"""
    global _depth
    if not _supported:
        return
    with _lock:
        if _depth == 0:
            return
        _depth -= 1
        if _depth > 0:
            return
        try:
            ctypes.windll.winmm.timeEndPeriod(period_ms)
        except OSError as exc:
            logger.warning("恢复定时器精度失败：%s", exc)


def high_resolution_active() -> bool:
    """当前进程是否已处于高精度定时器模式（供自检与日志判断）。"""
    return _depth > 0
