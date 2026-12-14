"""覆盖式单槽位验证：覆盖语义、过期判定、原子清空、并发安全。"""

from __future__ import annotations

import threading
import time

from core.slots import LatestSlot


def _wait_clock_tick(max_spins: int = 2_000_000) -> bool:
    """自旋等待 monotonic 前进至少一个刻度（本机时钟可能被量化到毫秒）。"""
    start = time.monotonic()
    for _ in range(max_spins):
        if time.monotonic() != start:
            return True
    return False


def test_empty_slot_is_stale():
    slot: LatestSlot[int] = LatestSlot()
    assert slot.get() == (None, True)
    assert slot.get(max_age_sec=1.0) == (None, True)


def test_put_overwrites_and_returns_latest_only():
    slot: LatestSlot[int] = LatestSlot()
    for value in (1, 2, 3):
        slot.put(value)
    assert slot.get() == (3, False)


def test_fresh_item_is_not_stale():
    slot: LatestSlot[str] = LatestSlot()
    slot.put("frame")
    assert slot.get(max_age_sec=1.0) == ("frame", False)


def test_aged_item_is_stale_but_still_returned():
    """max_age_sec=0.0 时，任何非零年龄都应判为过期，但对象仍要返回。"""
    slot: LatestSlot[str] = LatestSlot()
    slot.put("frame")
    assert _wait_clock_tick(), "monotonic 时钟未前进，测试环境异常"
    item, is_stale = slot.get(max_age_sec=0.0)
    assert item == "frame"
    assert is_stale is True


def test_none_max_age_never_stale():
    slot: LatestSlot[str] = LatestSlot()
    slot.put("frame")
    assert slot.get(max_age_sec=None) == ("frame", False)


def test_invalidate_clears_atomically():
    slot: LatestSlot[str] = LatestSlot()
    slot.put("frame")
    slot.invalidate()
    assert slot.get() == (None, True)
    slot.put("again")
    assert slot.get() == ("again", False)


def test_concurrent_put_get_keeps_latest_and_does_not_raise():
    slot: LatestSlot[int] = LatestSlot()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(200):
                slot.put(i)
        except BaseException as exc:  # 记录线程内异常，便于断言零静默失败
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(200):
                slot.get(max_age_sec=5.0)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(4)]
    threads += [threading.Thread(target=reader) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    item, is_stale = slot.get()
    assert item == 199
    assert is_stale is False
