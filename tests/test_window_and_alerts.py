"""capture：窗口客户区抓屏源（注入后端）与桌面提醒非阻塞冷却验证。"""

from __future__ import annotations

import logging
import time

import numpy as np
import pytest

from capture.window_source import WindowFocusGuard, WindowFrameSource, should_refocus
from runtime.alerts import DesktopAlertNotifier


def test_should_refocus_only_when_game_window_is_not_foreground():
    """游戏窗口不在前台必须判定为「需要拉回」：HID 按键只会送给前台窗口。

    实测长跑 21:38~21:45 卡死 7 分钟，就是别的窗口抢走了前台焦点，机器人发出的
    方向/跳全部落到别的程序上，日志里只有「长时间无位移」，看不出根因。
    """
    assert should_refocus(3212276, 3212276) is False
    assert should_refocus(0, 3212276) is True
    assert should_refocus(999, 3212276) is True
    assert should_refocus(999, None) is False


def test_window_focus_guard_rejects_invalid_arguments():
    with pytest.raises(ValueError):
        WindowFocusGuard("")
    with pytest.raises(ValueError):
        WindowFocusGuard("WingsMS", interval_sec=0)


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------- WindowFrameSource ----------------

def test_window_source_emits_frames_with_injected_grabber():
    rect = (100, 50, 64, 48)
    calls: list[tuple[int, int, int, int]] = []

    def grab(area: tuple[int, int, int, int]) -> np.ndarray:
        calls.append(area)
        return np.full((area[3], area[2], 3), 128, dtype=np.uint8)

    source = WindowFrameSource(hwnd=1234, grab_fn=grab, client_rect_fn=lambda: rect)
    try:
        first = source.read_frame()
        second = source.read_frame()
    finally:
        source.close()

    assert first is not None and second is not None
    assert (first.width, first.height) == (64, 48)
    assert first.frame_seq == 1 and second.frame_seq == 2
    assert first.is_black is False
    assert first.captured_at > 0.0
    assert calls == [rect, rect]
    assert source.read_frame() is None, "close 后必须停止出帧"


def test_window_source_returns_none_when_minimized_or_grab_fails():
    minimized = WindowFrameSource(
        hwnd=1,
        grab_fn=lambda area: np.zeros((4, 4, 3), dtype=np.uint8),
        client_rect_fn=lambda: (0, 0, 0, 0),
    )
    assert minimized.read_frame() is None, "最小化窗口必须安全返回 None"
    minimized.close()

    empty = WindowFrameSource(
        hwnd=2, grab_fn=lambda area: None, client_rect_fn=lambda: (0, 0, 10, 10)
    )
    assert empty.read_frame() is None, "抓取失败必须安全返回 None"
    empty.close()

    def broken(area: tuple[int, int, int, int]) -> np.ndarray:
        raise RuntimeError("GDI 抓取失败")

    failing = WindowFrameSource(hwnd=3, grab_fn=broken, client_rect_fn=lambda: (0, 0, 10, 10))
    assert failing.read_frame() is None, "抓取异常必须显式降级为 None"
    failing.close()
    failing.close()  # 关闭必须幂等


def test_window_source_requires_title_or_hwnd():
    with pytest.raises(ValueError):
        WindowFrameSource()


def test_window_lost_logs_once_and_recovery_logs_once(caplog):
    state = {"rect": (0, 0, 0, 0)}

    def grab(area: tuple[int, int, int, int]) -> np.ndarray:
        return np.full((area[3], area[2], 3), 128, dtype=np.uint8)

    source = WindowFrameSource(
        hwnd=42, grab_fn=grab, client_rect_fn=lambda: state["rect"]
    )

    with caplog.at_level(logging.INFO, logger="capture.window_source"):
        for _ in range(10):
            assert source.read_frame() is None, "窗口最小化期间必须安全返回 None"

        lost_warnings = [
            record
            for record in caplog.records
            if record.levelno == logging.WARNING and "进入等待恢复状态" in record.getMessage()
        ]
        assert len(lost_warnings) == 1, "连续丢失只能打印一条警告"

        state["rect"] = (10, 10, 32, 24)
        frame = source.read_frame()

        assert frame is not None
        assert (frame.width, frame.height) == (32, 24)
        recovered = [
            record
            for record in caplog.records
            if record.levelno == logging.INFO and "游戏窗口已恢复" in record.getMessage()
        ]
        assert len(recovered) == 1, "恢复时只能打印一条恢复日志"
    source.close()


def test_grab_error_log_is_deduplicated_within_window(caplog):
    def broken(area: tuple[int, int, int, int]) -> np.ndarray:
        raise RuntimeError("GDI 抓取失败")

    source = WindowFrameSource(
        hwnd=7, grab_fn=broken, client_rect_fn=lambda: (0, 0, 10, 10)
    )

    with caplog.at_level(logging.WARNING, logger="capture.window_source"):
        for _ in range(5):
            assert source.read_frame() is None

    warnings = [
        record for record in caplog.records if "窗口抓屏失败" in record.getMessage()
    ]
    assert len(warnings) == 1, "5 秒内相同抓屏错误只能打印一次"
    source.close()


# ---------------- DesktopAlertNotifier ----------------

def test_notifier_cooldown_blocks_duplicate_then_recovers():
    calls: list[tuple[str, str]] = []
    notifier = DesktopAlertNotifier(
        cooldown_sec=0.05, popup_fn=lambda title, message: calls.append((title, message))
    )

    assert notifier.notify("测谎接管", "已停手") is True
    assert _wait_until(lambda: len(calls) == 1)
    assert calls[0] == ("测谎接管", "已停手")

    assert notifier.notify("测谎接管", "再次触发") is False, "冷却期内不得重复弹窗"
    assert len(calls) == 1

    time.sleep(0.06)
    assert notifier.notify("测谎接管", "冷却结束") is True
    assert _wait_until(lambda: len(calls) == 2)
    assert calls[1] == ("测谎接管", "冷却结束")


def test_notifier_does_not_block_main_thread():
    def slow_popup(title: str, message: str) -> None:
        time.sleep(0.15)

    notifier = DesktopAlertNotifier(cooldown_sec=0.0, popup_fn=slow_popup)
    started = time.monotonic()
    assert notifier.notify("急停", "已全释放") is True
    elapsed = time.monotonic() - started
    assert elapsed < 0.05, f"notify 阻塞了主线程：{elapsed:.3f}s"
