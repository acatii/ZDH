"""单机 Windows 客户区抓屏采集源：按窗口标题或 hwnd 定位游戏画面。

只负责把窗口客户区变成 FramePacket，不做任何识别或决策。
窗口缺失、最小化或抓取失败一律返回 None（显式失效），绝不抛异常打断主循环。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from collections.abc import Callable

import cv2
import numpy as np

from capture.source import FrameSource, is_black_image
from core.contracts import FramePacket

# 高频抓屏与推理并发时避免 OpenCV 线程池抢占 CPU
cv2.setNumThreads(1)

logger = logging.getLogger(__name__)

RECT = tuple[int, int, int, int]
GrabFn = Callable[[RECT], np.ndarray | None]
DEFAULT_LOG_DEDUP_SEC = 5.0

_GRAB_DEPENDENCY_HINT = (
    "缺少抓屏依赖：请先执行 pip install mss（推荐）或 pip install pillow 后重试"
)


class _WinRect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _WinPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("WindowFrameSource 仅支持 Windows 桌面抓屏")


def _find_hwnd_by_title(keyword: str) -> int | None:
    """按标题关键词（不区分大小写）查找第一个可见顶层窗口。"""
    if not keyword:
        return None
    _require_windows()
    user32 = ctypes.windll.user32
    matched: list[int] = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _callback(hwnd, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        if keyword.lower() in buffer.value.lower():
            matched.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(callback_type(_callback), 0)
    return matched[0] if matched else None


def _client_rect(hwnd: int) -> RECT | None:
    """取客户区屏幕矩形 (left, top, width, height)；最小化/无效窗口返回 None。"""
    _require_windows()
    user32 = ctypes.windll.user32
    rect = _WinRect()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return None  # 最小化：客户区宽高 <= 0
    origin = _WinPoint(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        return None
    return (int(origin.x), int(origin.y), width, height)


class WindowFrameSource(FrameSource):
    """单机窗口客户区抓屏源；支持注入抓取后端与客户区矩形便于无窗口单测。"""

    def __init__(
        self,
        window_title: str = "",
        hwnd: int | None = None,
        grab_fn: GrabFn | None = None,
        client_rect_fn: Callable[[], RECT | None] | None = None,
    ) -> None:
        if hwnd is None and not window_title:
            raise ValueError("必须提供 window_title 或 hwnd 之一")

        self._window_title = window_title
        self._fixed_hwnd = hwnd is not None
        self._hwnd = None if hwnd is None else int(hwnd)
        self._client_rect_fn = client_rect_fn
        self._frame_seq = 0
        self._closed = False
        self._sct = None
        self._window_lost = False
        self._last_log_at: dict[str, float] = {}

        if grab_fn is None:
            self._grab_fn: GrabFn = self._build_default_grabber()
        else:
            self._grab_fn = grab_fn

    # ---------------- 抓屏后端 ----------------

    def _build_default_grabber(self) -> GrabFn:
        try:
            import mss  # type: ignore[import-not-found]
        except ImportError:
            mss = None

        if mss is not None:
            self._sct = mss.mss()

            def grab_mss(rect: RECT) -> np.ndarray:
                left, top, width, height = rect
                shot = self._sct.grab(
                    {"left": left, "top": top, "width": width, "height": height}
                )
                return np.asarray(shot)[:, :, :3].copy()

            return grab_mss

        try:
            from PIL import ImageGrab  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(_GRAB_DEPENDENCY_HINT) from exc

        def grab_pil(rect: RECT) -> np.ndarray:
            left, top, width, height = rect
            image = ImageGrab.grab(bbox=(left, top, left + width, top + height))
            return np.asarray(image)[:, :, ::-1].copy()  # RGB → BGR

        return grab_pil

    # ---------------- 采集 ----------------

    def _log_dedup(self, key: str, message: str, *args: object) -> None:
        """同一 key 在 DEFAULT_LOG_DEDUP_SEC 内最多打印一次警告，避免每帧刷屏。"""
        now = time.monotonic()
        last = self._last_log_at.get(key)
        if last is not None and now - last < DEFAULT_LOG_DEDUP_SEC:
            return
        self._last_log_at[key] = now
        logger.warning(message, *args)

    def read_frame(self) -> FramePacket | None:
        if self._closed:
            return None

        rect = self._resolve_rect()
        if rect is None:
            return None

        try:
            image = self._grab_fn(rect)
        except Exception as exc:  # 抓屏属于系统边界，失败必须显式记录后安全返回
            self._log_dedup("grab_error", "窗口抓屏失败（hwnd=%s）：%s", self._hwnd, exc)
            return None
        if image is None or image.size == 0:
            return None

        height, width = image.shape[:2]
        if width <= 0 or height <= 0:
            return None

        self._frame_seq += 1
        return FramePacket(
            frame_seq=self._frame_seq,
            captured_at=time.monotonic(),
            image=image,
            width=int(width),
            height=int(height),
            is_black=is_black_image(image),
        )

    def _resolve_rect(self) -> RECT | None:
        """窗口丢失/恢复状态机：进入与退出各只打印一次，等待期间不重复告警。"""
        rect = self._resolve_rect_raw()
        if rect is None:
            if not self._window_lost:
                self._window_lost = True
                logger.warning(
                    "未找到游戏窗口或窗口已最小化（标题=%r），进入等待恢复状态",
                    self._window_title,
                )
            return None
        if self._window_lost:
            self._window_lost = False
            logger.info("游戏窗口已恢复（标题=%r），继续采集", self._window_title)
        return rect

    def _resolve_rect_raw(self) -> RECT | None:
        if self._client_rect_fn is not None:
            return self._validate_rect(self._client_rect_fn())

        if self._hwnd is None:
            self._hwnd = _find_hwnd_by_title(self._window_title)
            if self._hwnd is None:
                return None

        rect = _client_rect(self._hwnd)
        if rect is None and not self._fixed_hwnd:
            # 标题定位的窗口可能已关闭：清缓存，下一帧重新查找
            self._hwnd = None
        return rect

    @staticmethod
    def _validate_rect(rect: RECT | None) -> RECT | None:
        """注入矩形同样要做最小化校验，宽高非正一律视为失效。"""
        if rect is None:
            return None
        left, top, width, height = rect
        if width <= 0 or height <= 0:
            return None
        return (int(left), int(top), int(width), int(height))

    def close(self) -> None:
        self._closed = True
        if self._sct is None:
            return
        try:
            self._sct.close()
        except Exception:
            logger.exception("抓屏资源释放失败")
        finally:
            self._sct = None
