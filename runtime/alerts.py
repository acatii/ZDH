"""非阻塞桌面弹窗提醒：测谎/急停等边沿事件提示，绝不阻塞主循环。

弹窗统一放到 daemon 线程执行；Windows 下优先置顶 MessageBoxW，
非 Windows 或无 GUI 环境降级为 logger.warning。同一事件带冷却防刷屏。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SEC = 10.0
_MB_TOPMOST = 0x00040000
_MB_ICONWARNING = 0x00000030


def _default_popup(title: str, message: str) -> None:
    """默认弹窗：Windows 置顶警告框，其余环境降级日志。"""
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.MessageBoxW(
                0, message, title, _MB_TOPMOST | _MB_ICONWARNING
            )
            return
        except Exception:
            logger.exception("桌面弹窗失败，降级为日志提醒")
    logger.warning("【%s】%s", title, message)


class DesktopAlertNotifier:
    """带冷却的非阻塞桌面提醒；同一标题在冷却期内只弹一次。"""

    def __init__(
        self,
        cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
        popup_fn: Callable[[str, str], None] | None = None,
    ) -> None:
        if cooldown_sec < 0:
            raise ValueError(f"提醒冷却不得为负：{cooldown_sec}")
        self._cooldown_sec = float(cooldown_sec)
        self._popup_fn = popup_fn if popup_fn is not None else _default_popup
        self._lock = threading.Lock()
        self._last_notified: dict[str, float] = {}

    def notify(self, title: str, message: str) -> bool:
        """非阻塞弹窗；冷却期内返回 False，否则调度后台线程并返回 True。"""
        now = time.monotonic()
        with self._lock:
            last = self._last_notified.get(title)
            if last is not None and (now - last) < self._cooldown_sec:
                logger.debug("提醒冷却中，跳过：%s", title)
                return False
            self._last_notified[title] = now

        thread = threading.Thread(
            target=self._show, args=(title, message), name="DesktopAlert", daemon=True
        )
        thread.start()
        return True

    def _show(self, title: str, message: str) -> None:
        try:
            self._popup_fn(title, message)
        except Exception:
            logger.exception("桌面提醒回调异常：%s", title)
