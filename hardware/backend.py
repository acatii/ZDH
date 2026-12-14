"""硬件输入抽象层：全项目唯一允许触碰键鼠的出口。

Executor 只产出 InputCommand，由本层做状态差分后落到具体后端（Mock / Leonardo 串口）。
锁为 RLock，保证 apply_command 内部调用 release_all（同样取锁）不会自锁死。
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod

from core.contracts import InputCommand

logger = logging.getLogger(__name__)


class InputBackend(ABC):
    """输入后端基类：线程安全的状态差分 + 左右互斥安全拦截。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._held_keys: set[str] = set()

    @property
    def held_keys(self) -> frozenset[str]:
        """当前已按住的键（只读快照），供测试与上位机自检。"""
        with self._lock:
            return frozenset(self._held_keys)

    def apply_command(self, cmd: InputCommand) -> None:
        """状态差分执行：只下发差异，长按中的键绝不重复发包。"""
        with self._lock:
            desired = set(cmd.desired_holds)
            if "left" in desired and "right" in desired:
                logger.error(
                    "左右互斥被违反：desired_holds=%s，已执行全释放拦截", sorted(desired)
                )
                self.release_all()
                raise ValueError("desired_holds 不允许同时包含 'left' 与 'right'")

            if cmd.release_all:
                self.release_all()
                return

            for key in sorted(self._held_keys - desired):
                self._raw_key_up(key)
                self._held_keys.discard(key)

            for key in sorted(desired - self._held_keys):
                self._raw_key_down(key)
                self._held_keys.add(key)

            for key, duration_ms in cmd.pulses:
                self._raw_pulse(key, duration_ms)

    def release_all(self) -> None:
        """全释放并清空本地按住集合。"""
        with self._lock:
            self._raw_release_all()
            self._held_keys.clear()

    def heartbeat(self) -> None:
        """心跳保活，硬件侧以此判断上位机存活。"""
        with self._lock:
            self._raw_heartbeat()

    def close(self) -> None:
        """关闭前先释放所有按键，避免退出时卡键。"""
        with self._lock:
            self.release_all()

    @abstractmethod
    def _raw_key_down(self, key: str) -> None:
        """底层按下。"""

    @abstractmethod
    def _raw_key_up(self, key: str) -> None:
        """底层松开。"""

    @abstractmethod
    def _raw_pulse(self, key: str, duration_ms: int) -> None:
        """底层定长脉冲。"""

    @abstractmethod
    def _raw_release_all(self) -> None:
        """底层全释放。"""

    @abstractmethod
    def _raw_heartbeat(self) -> None:
        """底层心跳。"""


class MockInputBackend(InputBackend):
    """内存后端：只记录原始事件，供单元测试与高速沙盒仿真使用。"""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[tuple] = []

    def _raw_key_down(self, key: str) -> None:
        self.events.append(("DOWN", key))

    def _raw_key_up(self, key: str) -> None:
        self.events.append(("UP", key))

    def _raw_pulse(self, key: str, duration_ms: int) -> None:
        self.events.append(("PULSE", key, duration_ms))

    def _raw_release_all(self) -> None:
        self.events.append(("RELEASE_ALL",))

    def _raw_heartbeat(self) -> None:
        self.events.append(("HEARTBEAT",))
