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
    """输入后端基类：线程安全的状态差分 + 左右互斥安全拦截。

    输入锁分两级：
    - muted：只静音普通键鼠输出，安全释放（release_all）仍可穿透；
    - stopped：硬锁，必须先置 stopped 再全释放，只有显式 clear_stop() 才能解除。
    两级互不越权：unmute() 不会解除 stopped，普通恢复命令也不会自动放行。
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._held_keys: set[str] = set()
        self._muted = False
        self._stopped = False
        self._stop_reason = ""

    @property
    def held_keys(self) -> frozenset[str]:
        """当前已按住的键（只读快照），供测试与上位机自检。"""
        with self._lock:
            return frozenset(self._held_keys)

    @property
    def is_muted(self) -> bool:
        with self._lock:
            return self._muted

    @property
    def is_stopped(self) -> bool:
        with self._lock:
            return self._stopped

    @property
    def stop_reason(self) -> str:
        with self._lock:
            return self._stop_reason

    def mute(self) -> None:
        """静音普通输出：释放当前持键，后续按键/脉冲一律丢弃，安全释放仍生效。"""
        with self._lock:
            self._muted = True
            self._release_all_locked()
        logger.info("输入已静音（muted），普通键鼠输出暂停")

    def unmute(self) -> None:
        """解除静音；绝不会顺带解除 stopped 硬锁。"""
        with self._lock:
            self._muted = False
        logger.info("输入静音已解除（muted=False）")

    def lock(self, reason: str = "") -> None:
        """硬锁：先置 stopped 再全释放，之后普通命令全部拒绝，直到显式 clear_stop。"""
        with self._lock:
            self._stopped = True
            self._stop_reason = str(reason)
            self._release_all_locked()
        logger.error("输入硬锁已置位（stopped）：%s", self._stop_reason or "未提供原因")

    def clear_stop(self, reason: str = "") -> None:
        """显式解除 stopped 硬锁；普通恢复路径不得调用本方法。"""
        with self._lock:
            if not self._stopped:
                return
            self._stopped = False
            self._stop_reason = ""
        logger.warning("输入硬锁已显式解除（stopped=False）：%s", reason or "未提供原因")

    def _release_all_locked(self) -> None:
        """调用方已持锁时执行底层全释放，避免 RLock 重入带来的语义歧义。"""
        self._raw_release_all()
        self._held_keys.clear()

    def apply_command(self, cmd: InputCommand) -> None:
        """状态差分执行：只下发差异，长按中的键绝不重复发包。"""
        with self._lock:
            if self._stopped:
                logger.debug("stopped 硬锁生效，丢弃普通输入命令")
                return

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

            if self._muted:
                # 安全释放已在上面放行；普通按键与脉冲在静音期一律丢弃
                logger.debug("muted 静音生效，丢弃普通输入命令")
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
