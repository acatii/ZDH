"""黑匣子异步落盘：主循环非阻塞、队列上限、关键事件不丢、退出 flush。"""

from __future__ import annotations

import threading
import time

from runtime.blackbox import BlackboxRecorder


def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def _blocked_recorder(queue_max: int = 8):
    recorder = BlackboxRecorder(dump_queue_max=queue_max)
    gate = threading.Event()
    started = threading.Event()

    def _blocking_write(path, records) -> None:
        started.set()
        assert gate.wait(2.0)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n", encoding="utf-8")

    recorder._write_records = _blocking_write  # type: ignore[method-assign]
    return recorder, gate, started


def test_request_dump_returns_without_waiting_for_disk(tmp_path):
    recorder, gate, started = _blocked_recorder()

    begin = time.monotonic()
    assert recorder.request_dump(tmp_path, "periodic") is True
    elapsed = time.monotonic() - begin

    assert started.wait(1.0), "后台写线程必须启动"
    assert elapsed < 0.05, f"主循环入队不得等待磁盘 I/O：{elapsed:.3f}s"

    gate.set()
    assert recorder.flush(2.0) is True


def test_queue_limit_drops_low_priority_and_counts(tmp_path):
    recorder, gate, _started = _blocked_recorder(queue_max=2)
    assert recorder.request_dump(tmp_path, "first") is True
    assert _wait_until(lambda: recorder.stats()["inflight"] == 1)

    assert recorder.request_dump(tmp_path, "low1") is True
    assert recorder.request_dump(tmp_path, "low2") is True
    assert recorder.request_dump(tmp_path, "low3") is False, "队列满必须拒绝低优先级"
    assert recorder.dropped_low_priority == 1
    assert recorder.stats()["queued"] == 2

    gate.set()
    assert recorder.flush(2.0) is True


def test_critical_events_are_never_dropped_when_queue_full(tmp_path):
    recorder, gate, _started = _blocked_recorder(queue_max=2)
    assert recorder.request_dump(tmp_path, "first") is True
    assert _wait_until(lambda: recorder.stats()["inflight"] == 1)

    assert recorder.request_dump(tmp_path, "low1") is True
    assert recorder.request_dump(tmp_path, "low2") is True
    assert recorder.request_dump(tmp_path, "physical_estop", critical=True) is True
    assert recorder.request_dump(tmp_path, "emergency_stop", critical=True) is True
    assert recorder.request_dump(tmp_path, "fatal_exception", critical=True) is True

    gate.set()
    assert recorder.flush(2.0) is True

    names = {path.name for path in tmp_path.glob("blackbox_*.jsonl")}
    assert any("physical_estop" in name for name in names)
    assert any("emergency_stop" in name for name in names)
    assert any("fatal_exception" in name for name in names)
    assert recorder.dropped_low_priority >= 1


def test_close_flushes_pending_jobs(tmp_path):
    recorder, gate, _started = _blocked_recorder(queue_max=4)
    assert recorder.request_dump(tmp_path, "session_end") is True
    gate.set()
    recorder.close(timeout=2.0)

    assert recorder.stats()["queued"] == 0
    assert len(list(tmp_path.glob("blackbox_session_end_*.jsonl"))) == 1
