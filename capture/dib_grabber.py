"""GDI DIBSection 抓屏后端：一次分配、逐帧复用、零中间拷贝。

参考 E 盘资料库（MAC `src/vision/capture.py`）的持久 DIBSection 思路，并按本项目
客户端实测校正了方法优先级：

    实测 1280x720（窗口标题 WingsMS）
    BitBlt(clientDC)          4.0 ms   ← 正确画面，且不要求窗口处于前台
    PrintWindow(CLIENT)      16.6 ms
    PrintWindow(CLIENT|FULL) 34.6 ms
    mss.grab                 22.2 ms

资料库是 PrintWindow 优先、BitBlt 兜底；本客户端恰好相反，所以这里 BitBlt 优先。
两种方法都按 hwnd 缓存成败，避免对不支持 PrintWindow 的 DirectX 客户端每帧重复试错。

抓屏失败一律返回 None（显式失效），不返回猜测画面、不静默降级成上一帧。
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes

import cv2
import numpy as np

logger = logging.getLogger(__name__)

PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
#: PrintWindow 的尝试顺序：能拿到 DWM 合成内容的 flag 排前面
PRINT_FLAGS: tuple[int, ...] = (PW_CLIENTONLY | PW_RENDERFULLCONTENT, PW_CLIENTONLY, 0)
#: 单块表面尺寸上限（像素），防止异常尺寸申请超大内存
MAX_SURFACE_PIXELS = 64 * 1024 * 1024


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", ctypes.c_uint32 * 3)]


class GdiSurface:
    """持久 DIBSection 表面：内存由系统位图持有，NumPy 视图直接指向它。"""

    __slots__ = ("width", "height", "screen_dc", "mem_dc", "bitmap", "old_bitmap", "view")

    def __init__(self, width: int, height: int, screen_dc: int, mem_dc: int,
                 bitmap: int, old_bitmap: int, view: np.ndarray) -> None:
        self.width = width
        self.height = height
        self.screen_dc = screen_dc
        self.mem_dc = mem_dc
        self.bitmap = bitmap
        self.old_bitmap = old_bitmap
        self.view = view


class GdiBackend:
    """薄封装的 GDI 调用层；单测用假实现替换，无需真实窗口。"""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("DIBSection 抓屏仅支持 Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self._bind()

    def _bind(self) -> None:
        user32, gdi32 = self._user32, self._gdi32
        user32.GetDC.argtypes = (wintypes.HWND,)
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = (wintypes.HWND, wintypes.HDC, wintypes.UINT)
        user32.PrintWindow.restype = wintypes.BOOL
        gdi32.CreateCompatibleDC.argtypes = (wintypes.HDC,)
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateDIBSection.argtypes = (
            wintypes.HDC,
            ctypes.POINTER(_BitmapInfo),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        )
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = (wintypes.HDC, wintypes.HGDIOBJ)
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = (wintypes.HDC,)
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.BitBlt.argtypes = (
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        )
        gdi32.BitBlt.restype = wintypes.BOOL

    # ---- 表面分配 ----

    def create_surface(self, width: int, height: int) -> GdiSurface:
        if width <= 0 or height <= 0:
            raise ValueError(f"抓屏尺寸非法：{width}x{height}")
        if width * height > MAX_SURFACE_PIXELS:
            raise ValueError(f"抓屏尺寸过大：{width}x{height}")

        info = _BitmapInfo()
        info.bmiHeader.biSize = ctypes.sizeof(_BitmapInfoHeader)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height  # 负高度 = 自上而下，与图像行序一致
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0  # BI_RGB

        screen_dc = self._user32.GetDC(0)
        if not screen_dc:
            raise OSError("GetDC(0) 失败，无法创建抓屏表面")
        mem_dc = self._gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            self._user32.ReleaseDC(0, screen_dc)
            raise OSError("CreateCompatibleDC 失败")
        bits = ctypes.c_void_p()
        bitmap = self._gdi32.CreateDIBSection(
            screen_dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0
        )
        if not bitmap or not bits.value:
            self._gdi32.DeleteDC(mem_dc)
            self._user32.ReleaseDC(0, screen_dc)
            raise OSError("CreateDIBSection 失败")
        old_bitmap = self._gdi32.SelectObject(mem_dc, bitmap)
        # 只有全部分配成功后才暴露 NumPy 视图
        view = np.ctypeslib.as_array(
            ctypes.cast(bits.value, ctypes.POINTER(ctypes.c_uint8)),
            shape=(height, width, 4),
        )
        return GdiSurface(width, height, screen_dc, mem_dc, bitmap, old_bitmap, view)

    def release_surface(self, surface: GdiSurface) -> None:
        """幂等释放；单个失败不影响其余资源释放。"""
        for action, args in (
            (self._gdi32.SelectObject, (surface.mem_dc, surface.old_bitmap)),
            (self._gdi32.DeleteDC, (surface.mem_dc,)),
            (self._gdi32.DeleteObject, (surface.bitmap,)),
            (self._user32.ReleaseDC, (0, surface.screen_dc)),
        ):
            try:
                action(*args)
            except Exception:
                logger.exception("抓屏表面资源释放失败：%s", action.__name__)

    # ---- 抓取 ----

    def bitblt_client(self, hwnd: int, surface: GdiSurface) -> bool:
        client_dc = self._user32.GetDC(hwnd)
        if not client_dc:
            return False
        try:
            return bool(
                self._gdi32.BitBlt(
                    surface.mem_dc,
                    0,
                    0,
                    surface.width,
                    surface.height,
                    client_dc,
                    0,
                    0,
                    SRCCOPY | CAPTUREBLT,
                )
            )
        finally:
            self._user32.ReleaseDC(hwnd, client_dc)

    def print_window(self, hwnd: int, surface: GdiSurface, flags: int) -> bool:
        return bool(self._user32.PrintWindow(hwnd, surface.mem_dc, flags))


class DibSurfaceGrabber:
    """DIBSection 抓屏器：持久表面 + 方法自适配，输出独立 BGR 数组。

    输出用 `cv2.cvtColor` 复制一份（实测 0.74ms）：表面内存下一帧会被覆盖，
    必须交给消费方独立内存，否则调用方跨帧持有的图会串帧。
    """

    def __init__(self, backend: GdiBackend | None = None) -> None:
        self._backend = backend if backend is not None else GdiBackend()
        self._surface: GdiSurface | None = None
        self._mode = "auto"          # auto / bitblt / print
        self._print_flag: int | None = None
        self._hwnd: int | None = None
        self._closed = False
        # 最近一次成功抓取的耗时（秒），供上层统计
        self.last_elapsed_sec = 0.0

    @property
    def mode(self) -> str:
        """当前生效的抓取方法（auto 表示尚未确定）。"""
        return self._mode

    def _ensure_surface(self, width: int, height: int) -> GdiSurface | None:
        surface = self._surface
        if surface is not None and surface.width == width and surface.height == height:
            return surface
        if surface is not None:
            self._backend.release_surface(surface)
            self._surface = None
        try:
            self._surface = self._backend.create_surface(width, height)
        except (OSError, ValueError) as exc:
            logger.error("创建抓屏表面失败（%dx%d）：%s", width, height, exc)
            return None
        logger.info("抓屏表面已创建：%dx%d（DIBSection 持久复用）", width, height)
        return self._surface

    def _capture(self, hwnd: int, surface: GdiSurface) -> bool:
        if hwnd != self._hwnd:
            # 换了窗口就重新判定：不同客户端支持的方法可能不同
            self._hwnd = hwnd
            self._mode = "auto"
            self._print_flag = None

        if self._mode in ("auto", "bitblt"):
            if self._backend.bitblt_client(hwnd, surface):
                if self._mode != "bitblt":
                    logger.info("抓屏方法已确定：BitBlt(clientDC)")
                self._mode = "bitblt"
                return True
            if self._mode == "bitblt":
                logger.warning("BitBlt(clientDC) 失效，重新探测抓屏方法")
            self._mode = "auto"

        flags: list[int] = list(PRINT_FLAGS)
        if self._print_flag is not None and self._print_flag in flags:
            flags.remove(self._print_flag)
            flags.insert(0, self._print_flag)
        for flag in flags:
            if self._backend.print_window(hwnd, surface, flag):
                if self._print_flag != flag or self._mode != "print":
                    logger.info("抓屏方法已确定：PrintWindow(flag=0x%X)", flag)
                self._mode = "print"
                self._print_flag = flag
                return True
        return False

    def grab(self, hwnd: int, width: int, height: int) -> np.ndarray | None:
        """抓一帧，返回独立 BGR 数组；任何失败都返回 None。"""
        if self._closed or not hwnd:
            return None
        surface = self._ensure_surface(width, height)
        if surface is None:
            return None
        started = cv2.getTickCount()
        if not self._capture(hwnd, surface):
            return None
        frame = cv2.cvtColor(surface.view, cv2.COLOR_BGRA2BGR)
        self.last_elapsed_sec = (cv2.getTickCount() - started) / cv2.getTickFrequency()
        return frame

    def close(self) -> None:
        self._closed = True
        surface = self._surface
        self._surface = None
        if surface is not None:
            self._backend.release_surface(surface)
