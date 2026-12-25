"""单机 Windows 客户区抓屏采集源：按窗口标题或 hwnd 定位游戏画面。

只负责把窗口客户区变成 FramePacket，不做任何识别或决策。
窗口缺失、最小化或抓取失败一律返回 None（显式失效），绝不抛异常打断主循环。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable

import cv2
import numpy as np

from capture.dib_grabber import DibSurfaceGrabber
from capture.source import FrameSource, is_black_image
from core.contracts import FramePacket
from core.log_throttle import LogThrottle

# 高频抓屏与推理并发时避免 OpenCV 线程池抢占 CPU
cv2.setNumThreads(1)

logger = logging.getLogger(__name__)

RECT = tuple[int, int, int, int]
GrabFn = Callable[[RECT], np.ndarray | None]
DEFAULT_LOG_DEDUP_SEC = 5.0
#: DIBSection 连续失败多少次后本会话固定改用兜底后端
DIB_DISABLE_AFTER_FAILURES = 3

_GRAB_DEPENDENCY_HINT = (
    "缺少抓屏依赖：请先执行 pip install mss（推荐）或 pip install pillow 后重试"
)


def to_bgr(image: np.ndarray) -> np.ndarray:
    """把抓屏后端返回的数组统一转成 BGR 三通道。

    实测 1280x720：`np.asarray(shot)[:, :, :3].copy()` 要 4.5ms，
    而 `cv2.cvtColor(BGRA2BGR)` 只要 0.85ms，且同样产出独立内存（不会与后端复用缓冲串帧）。
    """
    if image is None or image.size == 0:
        return image
    if image.ndim != 3:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    channels = image.shape[2]
    if channels == 4:
        return cv2.cvtColor(image, cv2.COLOR_BGRA2BGR)
    if channels == 3:
        return np.ascontiguousarray(image)
    return image[:, :, :3].copy()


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


def should_refocus(foreground_hwnd: int | None, game_hwnd: int | None) -> bool:
    """前台窗口不是游戏窗口时返回 True（用于"游戏失去焦点就拉回"的判定）。

    HID 按键只会送到**前台窗口**：实测长跑中只要有别的窗口抢到前台，机器人发出的
    方向/跳全部打到别的程序上，游戏画面完全不动（21:38~21:45 因此卡死 7 分钟，
    期间「长时间无位移」告警刷屏但看不出原因）。
    """
    if game_hwnd is None or int(game_hwnd) <= 0:
        return False
    return int(foreground_hwnd or 0) != int(game_hwnd)


class WindowFocusGuard:
    """前台焦点守卫：后台线程每隔一段时间确认游戏窗口仍在前台，被抢走就拉回。

    只做"把游戏窗口拉回前台"这一件事，不参与任何决策；找不到窗口时保持等待并
    限速告警，绝不静默假装一切正常。
    """

    def __init__(self, window_title: str, interval_sec: float = 1.0) -> None:
        if not window_title:
            raise ValueError("焦点守卫必须给定窗口标题")
        if interval_sec <= 0:
            raise ValueError(f"焦点检查间隔必须为正：{interval_sec}")
        self._title = str(window_title)
        self._interval = float(interval_sec)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._hwnd: int | None = None
        self._refocus_count = 0
        self._last_warn_at = 0.0

    @property
    def refocus_count(self) -> int:
        """累计把游戏窗口拉回前台的次数（0 表示整轮焦点都没被抢走）。"""
        return self._refocus_count

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="window-focus-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        while not self._stop.wait(self._interval):
            hwnd = self._hwnd or _find_hwnd_by_title(self._title)
            self._hwnd = hwnd
            if hwnd is None:
                continue
            if not should_refocus(int(user32.GetForegroundWindow()), hwnd):
                continue
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE：最小化时先还原
            user32.SetForegroundWindow(hwnd)
            self._refocus_count += 1
            now = time.monotonic()
            if now - self._last_warn_at >= 10.0:
                self._last_warn_at = now
                logger.warning(
                    "游戏窗口失去前台焦点，已自动拉回（累计 %d 次）：HID 按键只会送到前台窗口，"
                    "抢焦点期间机器人动作全部落空",
                    self._refocus_count,
                )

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
        self._sct_thread_id: int | None = None
        self._dib: DibSurfaceGrabber | None = None
        self._fallback_grabber: GrabFn | None = None
        self._dib_fail_streak = 0
        self._dib_disabled = False
        self._window_lost = False
        self._log = LogThrottle(DEFAULT_LOG_DEDUP_SEC)

        if grab_fn is None:
            self._grab_fn: GrabFn = self._build_default_grabber()
        else:
            self._grab_fn = grab_fn

    # ---------------- 抓屏后端 ----------------

    def _build_default_grabber(self) -> GrabFn:
        dib = self._build_dib_grabber()
        if dib is not None:
            return dib
        return self._build_mss_or_pil_grabber()

    def _build_dib_grabber(self) -> GrabFn | None:
        """首选 DIBSection：持久表面 + BitBlt(clientDC)，实测 4.0ms（mss 22.2ms）。"""
        try:
            grabber = DibSurfaceGrabber()
        except (RuntimeError, OSError) as exc:
            logger.warning("DIBSection 抓屏后端初始化失败，改用 mss：%s", exc)
            return None
        self._dib = grabber

        def grab_dib(rect: RECT) -> np.ndarray | None:
            if not self._dib_disabled:
                frame = grabber.grab(self._hwnd or 0, rect[2], rect[3])
                if frame is not None:
                    self._dib_fail_streak = 0
                    return frame
                self._dib_fail_streak += 1
                if self._dib_fail_streak >= DIB_DISABLE_AFTER_FAILURES:
                    # 某些独占全屏客户端拿不到客户区内容：本会话固定改走兜底，
                    # 避免每帧都白付一次失败调用。
                    self._dib_disabled = True
                    logger.warning(
                        "DIBSection 连续 %d 帧抓取失败，本会话改用 mss 兜底",
                        self._dib_fail_streak,
                    )
            fallback = self._ensure_fallback_grabber()
            return fallback(rect) if fallback is not None else None

        return grab_dib

    def _ensure_fallback_grabber(self) -> GrabFn | None:
        if self._fallback_grabber is not None:
            return self._fallback_grabber
        self._fallback_grabber = self._build_mss_or_pil_grabber(raise_on_missing=False)
        return self._fallback_grabber

    def _build_mss_or_pil_grabber(self, raise_on_missing: bool = True) -> GrabFn | None:
        try:
            import mss  # type: ignore[import-not-found]
        except ImportError:
            mss = None

        if mss is not None:
            def grab_mss(rect: RECT) -> np.ndarray:
                left, top, width, height = rect
                sct = self._ensure_sct()
                shot = sct.grab(
                    {"left": left, "top": top, "width": width, "height": height}
                )
                return to_bgr(np.asarray(shot))

            return grab_mss

        try:
            from PIL import ImageGrab  # type: ignore[import-not-found]
        except ImportError as exc:
            if not raise_on_missing:
                return None
            raise RuntimeError(_GRAB_DEPENDENCY_HINT) from exc

        def grab_pil(rect: RECT) -> np.ndarray:
            left, top, width, height = rect
            image = ImageGrab.grab(bbox=(left, top, left + width, top + height))
            return cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2BGR)

        return grab_pil

    def _ensure_sct(self):
        """在当前线程内创建 mss 实例。

        mss 内部的 GDI DC 存在 `threading.local` 里，跨线程复用会直接报
        `'_thread._local' object has no attribute 'srcdc'`；因此抓屏线程化后
        必须由真正调用的线程各自创建，不能在主线程提前实例化。
        """
        thread_id = threading.get_ident()
        if self._sct is None or self._sct_thread_id != thread_id:
            import mss  # type: ignore[import-not-found]

            self._sct = mss.mss()
            self._sct_thread_id = thread_id
        return self._sct

    # ---------------- 采集 ----------------

    def _log_dedup(self, key: str, message: str, *args: object) -> None:
        """同一 key 在 DEFAULT_LOG_DEDUP_SEC 内最多打印一次警告，避免每帧刷屏。"""
        self._log.log(logger, logging.WARNING, key, message, *args)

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
        dib = self._dib
        self._dib = None
        if dib is not None:
            try:
                dib.close()
            except Exception:
                logger.exception("DIBSection 抓屏资源释放失败")
        sct = self._sct
        if sct is None:
            return
        self._sct = None
        if self._sct_thread_id != threading.get_ident():
            # mss 的 GDI 资源归属创建它的线程：跨线程关闭释放不掉，交给该线程自行收尾，
            # 这里只断开引用，避免在错误线程里操作 DC 引发崩溃。
            self._sct_thread_id = None
            return
        self._sct_thread_id = None
        try:
            sct.close()
        except Exception:
            logger.exception("抓屏资源释放失败")
