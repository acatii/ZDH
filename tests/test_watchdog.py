"""安全看门狗验证：静默超时全释放、心跳周期、急停停心跳、恢复喂狗。"""

from __future__ import annotations

import time

import pytest

from hardware.backend import MockInputBackend
from runtime.watchdog import MAX_POLL_INTERVAL_SEC, SafetyWatchdog


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.005) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _spin(duration: float, interval: float = 0.005) -> None:
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        time.sleep(interval)


def test_release_all_after_main_loop_silence():
    """默认 0.30s 未喂狗即触发全释放。"""
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend)
    watchdog.start()
    try:
        assert _wait_until(lambda: ("RELEASE_ALL",) in backend.events), "静默超时未触发全释放"
    finally:
        watchdog.stop()


def test_heartbeat_sent_while_main_loop_feeds():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend, main_timeout_sec=0.5, heartbeat_interval_sec=0.02)
    watchdog.start()

    def feed_until_heartbeat() -> bool:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            watchdog.feed_main_loop()
            if ("HEARTBEAT",) in backend.events:
                return True
            time.sleep(0.005)
        return False

    try:
        assert feed_until_heartbeat(), "主控正常时未发出心跳"
        assert ("RELEASE_ALL",) not in backend.events
    finally:
        watchdog.stop()


def test_estop_stops_heartbeat_and_forces_release():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend, main_timeout_sec=0.5, heartbeat_interval_sec=0.01)
    watchdog.start()
    try:
        def feed_until_heartbeat() -> bool:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                watchdog.feed_main_loop()
                if ("HEARTBEAT",) in backend.events:
                    return True
                time.sleep(0.005)
            return False

        assert feed_until_heartbeat()

        watchdog.trigger_estop("测试急停")
        assert watchdog.is_estopped is True
        assert watchdog.estop_reason == "测试急停"
        assert _wait_until(lambda: ("RELEASE_ALL",) in backend.events), "急停未触发全释放"

        mark = len(backend.events)
        _spin(0.12)
        after = backend.events[mark:]
        assert ("HEARTBEAT",) not in after, "急停后仍在发送心跳"
    finally:
        watchdog.stop()


def test_feeding_again_resumes_heartbeat_after_timeout_trip():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(
        backend, main_timeout_sec=0.08, heartbeat_interval_sec=0.01, poll_interval_sec=0.005
    )
    watchdog.start()
    try:
        assert _wait_until(lambda: ("RELEASE_ALL",) in backend.events)
        trip_index = len(backend.events)

        deadline = time.monotonic() + 2.0
        resumed = False
        while time.monotonic() < deadline:
            watchdog.feed_main_loop()
            if ("HEARTBEAT",) in backend.events[trip_index:]:
                resumed = True
                break
            time.sleep(0.005)
        assert resumed, "恢复喂狗后心跳未恢复"
    finally:
        watchdog.stop()


def test_poll_interval_over_20ms_is_rejected():
    with pytest.raises(ValueError):
        SafetyWatchdog(MockInputBackend(), poll_interval_sec=MAX_POLL_INTERVAL_SEC + 0.001)


def test_stop_halts_protection_thread():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend, main_timeout_sec=0.05, heartbeat_interval_sec=0.01)
    watchdog.start()
    assert watchdog.is_running is True

    watchdog.stop()
    assert watchdog.is_running is False

    mark = len(backend.events)
    _spin(0.12)
    assert backend.events[mark:] == [], "看门狗停止后仍在发事件"


# ---------------- 软/硬超时分级 ----------------

def test_soft_timeout_does_not_release_until_hard_timeout():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(
        backend,
        main_timeout_sec=0.05,
        hard_timeout_sec=0.25,
        heartbeat_interval_sec=0.01,
        poll_interval_sec=0.005,
    )
    watchdog.start()
    try:
        _spin(0.12)
        assert ("RELEASE_ALL",) not in backend.events, (
            "软超时只应告警，给同步推理慢帧留宽限，不得每帧松手"
        )

        assert _wait_until(
            lambda: ("RELEASE_ALL",) in backend.events, timeout=1.0
        ), "硬超时持续静默必须全释放"
    finally:
        watchdog.stop()


def test_hard_timeout_releases_only_once_per_episode():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(
        backend,
        main_timeout_sec=0.03,
        hard_timeout_sec=0.08,
        heartbeat_interval_sec=0.01,
        poll_interval_sec=0.005,
    )
    watchdog.start()
    try:
        assert _wait_until(lambda: ("RELEASE_ALL",) in backend.events, timeout=1.0)
        mark = len(backend.events)
        _spin(0.10)
        assert backend.events[mark:].count(("RELEASE_ALL",)) == 0, (
            "同一静默episode 不允许每 20ms 重复全释放刷串口"
        )
    finally:
        watchdog.stop()


def test_clear_estop_resumes_heartbeat():
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(
        backend, main_timeout_sec=0.5, heartbeat_interval_sec=0.01
    )
    watchdog.start()
    try:
        watchdog.trigger_estop("物理急停测试")
        assert _wait_until(lambda: ("RELEASE_ALL",) in backend.events)
        watchdog.clear_estop()
        assert watchdog.is_estopped is False

        mark = len(backend.events)
        assert _wait_until(
            lambda: ("HEARTBEAT",) in backend.events[mark:], timeout=1.0
        ), "解除急停后必须恢复心跳"
    finally:
        watchdog.stop()
