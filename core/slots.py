"""线程安全的覆盖式单槽位（容量恒为 1）。

采集帧与视觉结果都走这里：新数据直接覆盖旧数据，只保留最新一份，
绝不排队积压历史帧（项目铁律 3）。
"""

from __future__ import annotations

import threading
import time
from typing import Generic, TypeVar

T = TypeVar("T")


class LatestSlot(Generic[T]):
    """容量为 1 的最新值槽位：put 覆盖写入，get 读取，invalidate 原子清空。"""

    __slots__ = ("_lock", "_item", "_written_at")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._item: T | None = None
        self._written_at: float | None = None

    def put(self, item: T) -> None:
        """覆盖旧值并记录写入时刻（monotonic 时钟）。"""
        with self._lock:
            self._item = item
            self._written_at = time.monotonic()

    def get(self, max_age_sec: float | None = None) -> tuple[T | None, bool]:
        """返回 (最新对象, is_stale)。

        空槽位一律视为过期：(None, True)；max_age_sec 为 None 时不做年龄判断。
        过期仍返回对象本身，由调用方决定是否丢弃或触发保护。
        """
        with self._lock:
            item = self._item
            written_at = self._written_at
        if item is None or written_at is None:
            return None, True
        if max_age_sec is None:
            return item, False
        return item, (time.monotonic() - written_at) > max_age_sec

    def invalidate(self) -> None:
        """换图或急停时原子清空，此后 get 一律返回 (None, True)。"""
        with self._lock:
            self._item = None
            self._written_at = None
