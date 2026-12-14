"""非阻塞全局热键状态切换器：上升沿检测，长按只触发一次。

只读取按键状态并切换内部暂停/退出标记，不阻塞、不发送任何输入。
可作为 BotRunner.manual_pause_probe 直接传入。
"""

from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable

VK_F9 = 0x78
VK_F10 = 0x79


def _windows_key_down(vk: int) -> bool:
    """Windows 读取异步按键状态；非 Windows 安全返回 False。"""
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(int(vk)) & 0x8000)


class HotkeyToggle:
    """F9 暂停/恢复切换、F10 请求退出；全部为上升沿触发，防长按连切。"""

    def __init__(
        self,
        toggle_vk: int = VK_F9,
        exit_vk: int = VK_F10,
        key_down_fn: Callable[[int], bool] | None = None,
    ) -> None:
        if int(toggle_vk) == int(exit_vk):
            raise ValueError("暂停热键与退出热键不得相同")
        self._toggle_vk = int(toggle_vk)
        self._exit_vk = int(exit_vk)
        self._key_down = key_down_fn if key_down_fn is not None else _windows_key_down
        self._paused = False
        self._exit_requested = False
        self._toggle_was_down = False
        self._exit_was_down = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    def is_exit_requested(self) -> bool:
        return self._exit_requested

    def poll(self) -> bool:
        """轮询热键并返回当前是否暂停；仅上升沿改变状态。"""
        toggle_down = bool(self._key_down(self._toggle_vk))
        if toggle_down and not self._toggle_was_down:
            self._paused = not self._paused
        self._toggle_was_down = toggle_down

        exit_down = bool(self._key_down(self._exit_vk))
        if exit_down and not self._exit_was_down:
            self._exit_requested = True
        self._exit_was_down = exit_down

        return self._paused
