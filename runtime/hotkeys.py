"""非阻塞全局热键状态切换器：上升沿检测，长按只触发一次。

只读取按键状态并切换内部暂停/退出/急停标记，不阻塞、不发送任何输入。
可作为 BotRunner.manual_pause_probe 直接传入；F12 可挂载瞬时全松手回调。
"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)

VK_F9 = 0x78
VK_F10 = 0x79
VK_F11 = 0x7A
VK_F12 = 0x7B

MONITOR_INTERVAL_SEC = 0.01
MONITOR_JOIN_TIMEOUT_SEC = 0.2
ADMIN_HINT = (
    "⚠️ 当前未以管理员权限运行！若游戏以管理员身份启动，"
    "全局热键（F9/F10/F12）将被系统拦截失效，请右键终端「以管理员身份运行」本程序"
)
ACCESS_OK_MESSAGE = "热键自检通过（F9暂停 / F10优雅退出 / F12瞬时急停）"


def _windows_key_down(vk: int) -> bool:
    """Windows 读取异步按键状态；非 Windows 安全返回 False。"""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)


def _is_admin() -> bool:
    """Windows 下判断当前进程是否具备管理员权限。"""
    if sys.platform != "win32":
        return True
    return bool(ctypes.windll.shell32.IsUserAnAdmin() != 0)


def check_hotkey_accessibility(
    is_admin_fn: Callable[[], bool] | None = None,
    probe_fn: Callable[[int], bool] | None = None,
) -> tuple[bool, str]:
    """启动自检：热键能否被读到、是否具备管理员权限（否则会被系统拦截）。"""
    probe = probe_fn if probe_fn is not None else _windows_key_down
    try:
        probe(VK_F9)
    except Exception as exc:  # 探测属系统边界，异常必须转成可读提示
        return (False, f"⚠️ 热键自检异常：{exc}，请检查权限或输入法占用")

    admin_check = is_admin_fn if is_admin_fn is not None else _is_admin
    try:
        is_admin = bool(admin_check())
    except Exception as exc:
        return (False, f"⚠️ 无法确认管理员权限（{exc}），热键可能被系统拦截")
    if not is_admin:
        return (False, ADMIN_HINT)
    return (True, ACCESS_OK_MESSAGE)


class HotkeyToggle:
    """F9 暂停、F10 退出、F11 抓拍、F12 瞬时急停；全部为上升沿触发。

    后台监听线程与主循环可能同时调用 poll()，所有状态变更都在锁内完成，
    回调统一在锁外触发，既消除双轮询竞态，也避免回调重入死锁。
    """

    def __init__(
        self,
        toggle_vk: int = VK_F9,
        exit_vk: int = VK_F10,
        key_down_fn: Callable[[int], bool] | None = None,
        snapshot_vk: int = VK_F11,
        estop_vk: int = VK_F12,
        on_estop: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
    ) -> None:
        keys = [int(toggle_vk), int(exit_vk), int(snapshot_vk), int(estop_vk)]
        if len(set(keys)) != 4:
            raise ValueError("暂停、退出、抓拍与急停热键必须互不相同")
        self._toggle_vk, self._exit_vk, self._snapshot_vk, self._estop_vk = keys
        self._key_down = key_down_fn if key_down_fn is not None else _windows_key_down
        self._on_estop = on_estop
        self._on_resume = on_resume
        self._lock = threading.RLock()
        self._paused = False
        self._exit_requested = False
        self._snapshot_requested = False
        self._estop_requested = False
        self._toggle_was_down = False
        self._exit_was_down = False
        self._snapshot_was_down = False
        self._estop_was_down = False
        self._monitor_thread: threading.Thread | None = None
        self._monitor_stop = threading.Event()
        self._monitor_interval = MONITOR_INTERVAL_SEC

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    def is_exit_requested(self) -> bool:
        with self._lock:
            return self._exit_requested

    def is_estop_requested(self) -> bool:
        with self._lock:
            return self._estop_requested

    def force_pause(self) -> None:
        """外部急停后强制置为暂停，使下一次 F9 成为明确的恢复上升沿。"""
        with self._lock:
            self._paused = True

    def consume_snapshot_request(self) -> bool:
        """读取并清零手动抓拍请求：按一次只触发一次。"""
        with self._lock:
            requested = self._snapshot_requested
            self._snapshot_requested = False
            return requested

    def start_monitor(self, interval_sec: float = MONITOR_INTERVAL_SEC) -> None:
        """启动 daemon 后台监听线程，10ms 级轮询热键，不等主循环帧周期。"""
        if interval_sec <= 0:
            raise ValueError(f"热键监听间隔必须为正：{interval_sec}")
        if self._monitor_thread is not None and self._monitor_thread.is_alive():
            return
        self._monitor_interval = float(interval_sec)
        self._monitor_stop.clear()
        thread = threading.Thread(
            target=self._monitor_loop, name="hotkey-monitor", daemon=True
        )
        self._monitor_thread = thread
        thread.start()

    def stop_monitor(self) -> None:
        """通知后台监听线程退出并等待收尾（自身线程内调用时跳过 join）。"""
        self._monitor_stop.set()
        thread = self._monitor_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=MONITOR_JOIN_TIMEOUT_SEC)
        self._monitor_thread = None

    def _monitor_loop(self) -> None:
        while not self._monitor_stop.is_set():
            try:
                self.poll()
            except Exception:  # 监听线程不得因单次读取异常退出
                logger.exception("热键监听轮询异常")
            self._monitor_stop.wait(self._monitor_interval)

    def poll(self) -> bool:
        """轮询热键并返回当前是否暂停；仅上升沿改变状态，线程安全。"""
        fire_resume = False
        fire_estop = False
        with self._lock:
            toggle_down = bool(self._key_down(self._toggle_vk))
            if toggle_down and not self._toggle_was_down:
                self._paused = not self._paused
                fire_resume = not self._paused
            self._toggle_was_down = toggle_down

            exit_down = bool(self._key_down(self._exit_vk))
            if exit_down and not self._exit_was_down:
                self._exit_requested = True
            self._exit_was_down = exit_down

            snapshot_down = bool(self._key_down(self._snapshot_vk))
            if snapshot_down and not self._snapshot_was_down:
                self._snapshot_requested = True
            self._snapshot_was_down = snapshot_down

            estop_down = bool(self._key_down(self._estop_vk))
            if estop_down and not self._estop_was_down:
                self._estop_requested = True
                self._paused = True
                self._exit_requested = True
                fire_estop = True
            self._estop_was_down = estop_down

            paused = self._paused

        if fire_estop:
            self._fire_estop()
        if fire_resume:
            self._fire_resume()
        return paused

    def _fire_estop(self) -> None:
        callback = self._on_estop
        if callback is None:
            return
        try:
            callback()
        except Exception:  # 急停回调属外部边界，失败只上报不得打断监听
            logger.exception("F12 瞬时急停回调异常")

    def _fire_resume(self) -> None:
        callback = self._on_resume
        if callback is None:
            return
        try:
            callback()
        except Exception:  # 恢复回调属外部边界，失败只上报不得打断监听
            logger.exception("F9 恢复回调异常")
