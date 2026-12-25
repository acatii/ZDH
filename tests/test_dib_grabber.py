"""DIBSection 抓屏后端：方法优先级、按窗口缓存、尺寸重建、失败显式返回 None。"""

from __future__ import annotations

import numpy as np

from capture.dib_grabber import PRINT_FLAGS, DibSurfaceGrabber


class FakeSurface:
    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.view = np.zeros((height, width, 4), dtype=np.uint8)
        self.released = False


class FakeBackend:
    """可控的 GDI 替身：不依赖真实窗口，只验证抓屏器的决策逻辑。"""

    def __init__(self) -> None:
        self.bitblt_ok = True
        self.print_ok = True
        self.print_flags_ok: set[int] = set(PRINT_FLAGS)
        self.bitblt_calls = 0
        self.print_calls: list[int] = []
        self.created: list[FakeSurface] = []
        self.released: list[FakeSurface] = []
        self.create_should_fail = False
        self.surface: FakeSurface | None = None

    def create_surface(self, width: int, height: int) -> FakeSurface:
        if self.create_should_fail:
            raise OSError("模拟分配失败")
        if width <= 0 or height <= 0:
            raise ValueError(f"抓屏尺寸非法：{width}x{height}")
        self.surface = FakeSurface(width, height)
        self.created.append(self.surface)
        return self.surface

    def release_surface(self, surface: FakeSurface) -> None:
        surface.released = True
        self.released.append(surface)

    def bitblt_client(self, hwnd: int, surface: FakeSurface) -> bool:
        self.bitblt_calls += 1
        if self.bitblt_ok:
            surface.view[:, :, :3] = 11
        return self.bitblt_ok

    def print_window(self, hwnd: int, surface: FakeSurface, flags: int) -> bool:
        self.print_calls.append(flags)
        if self.print_ok and flags in self.print_flags_ok:
            surface.view[:, :, :3] = 22
            return True
        return False


def test_bitblt_is_preferred_and_cached():
    backend = FakeBackend()
    grabber = DibSurfaceGrabber(backend=backend)

    frame = grabber.grab(100, 16, 8)

    assert frame is not None and frame.shape == (8, 16, 3)
    assert frame[0, 0, 0] == 11, "应走 BitBlt 路径"
    assert backend.print_calls == [], "BitBlt 可用时不应尝试 PrintWindow"

    grabber.grab(100, 16, 8)
    assert grabber.mode == "bitblt"
    grabber.close()


def test_falls_back_to_printwindow_when_bitblt_fails():
    backend = FakeBackend()
    backend.bitblt_ok = False
    grabber = DibSurfaceGrabber(backend=backend)

    frame = grabber.grab(100, 16, 8)

    assert frame is not None and frame[0, 0, 0] == 22
    assert grabber.mode == "print"
    assert backend.print_calls[0] == PRINT_FLAGS[0], "优先使用能拿 DWM 合成内容的 flag"
    grabber.close()


def test_printwindow_skips_unsupported_flags_then_caches_working_one():
    backend = FakeBackend()
    backend.bitblt_ok = False
    backend.print_flags_ok = {0}  # 只支持最朴素的 PrintWindow
    grabber = DibSurfaceGrabber(backend=backend)

    assert grabber.grab(100, 16, 8) is not None
    assert backend.print_calls == list(PRINT_FLAGS[:3])

    backend.print_calls.clear()
    grabber.grab(100, 16, 8)
    assert backend.print_calls[0] == 0, "记住有效 flag，下帧直接用它"
    grabber.close()


def test_returns_none_when_both_methods_fail():
    backend = FakeBackend()
    backend.bitblt_ok = False
    backend.print_ok = False
    grabber = DibSurfaceGrabber(backend=backend)

    assert grabber.grab(100, 16, 8) is None, "抓不到必须显式返回 None，不得返回猜测画面"
    grabber.close()


def test_recreates_surface_when_client_size_changes():
    backend = FakeBackend()
    grabber = DibSurfaceGrabber(backend=backend)

    grabber.grab(100, 16, 8)
    grabber.grab(100, 32, 16)

    assert len(backend.created) == 2
    assert backend.released and backend.released[0].width == 16
    assert grabber.grab(100, 32, 16).shape == (16, 32, 3)
    grabber.close()


def test_hwnd_change_resets_method_detection():
    backend = FakeBackend()
    grabber = DibSurfaceGrabber(backend=backend)

    grabber.grab(100, 16, 8)
    assert grabber.mode == "bitblt"

    backend.bitblt_ok = False
    grabber.grab(200, 16, 8)

    assert grabber.mode == "print", "换窗口后必须重新判定抓屏方法"
    grabber.close()


def test_surface_create_failure_is_explicit():
    backend = FakeBackend()
    backend.create_should_fail = True
    grabber = DibSurfaceGrabber(backend=backend)

    assert grabber.grab(100, 16, 8) is None
    grabber.close()


def test_close_is_idempotent_and_stops_capture():
    backend = FakeBackend()
    grabber = DibSurfaceGrabber(backend=backend)
    grabber.grab(100, 16, 8)

    grabber.close()
    grabber.close()

    assert len(backend.released) == 1, "重复 close 不得重复释放"
    assert grabber.grab(100, 16, 8) is None
