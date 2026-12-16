"""硬件层验证：状态差分、左右互斥拦截、ASCII 协议格式、串口故障上报。"""

from __future__ import annotations

import logging
import time

import pytest

from core.contracts import InputCommand
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import (
    PULSE_MAX_MS,
    PULSE_MIN_MS,
    LeonardoSerialBackend,
    SerialLinkDown,
)


class FakeSerial:
    """假串口：记录写入字节流，可按需注入写失败。"""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.closed = False
        self.fail_on_write = False

    def write(self, payload: bytes) -> int:
        if self.fail_on_write:
            raise OSError("串口写失败（测试注入）")
        self.writes.append(payload)
        return len(payload)

    def flush(self) -> None:
        if self.fail_on_write:
            raise OSError("串口 flush 失败（测试注入）")

    def close(self) -> None:
        self.closed = True

    @property
    def lines(self) -> list[str]:
        return [chunk.decode("ascii") for chunk in self.writes]


class FakeTalkingSerial(FakeSerial):
    """带下行回话的假串口，供后台读线程测试。"""

    def __init__(self) -> None:
        super().__init__()
        self._inbox: list[bytes] = []
        self._pending = b""

    def push(self, line: str) -> None:
        self._inbox.append((line + "\n").encode("ascii"))

    @property
    def in_waiting(self) -> int:
        queued = len(self._inbox[0]) if self._inbox else 0
        return len(self._pending) + queued

    def readline(self) -> bytes:
        if not self._pending and self._inbox:
            self._pending = self._inbox.pop(0)
        if not self._pending:
            return b""
        line, _, rest = self._pending.partition(b"\n")
        self._pending = rest
        return line + b"\n"


def _cmd(holds: set[str] | frozenset[str] = frozenset(), **kwargs) -> InputCommand:
    return InputCommand(desired_holds=frozenset(holds), **kwargs)


def test_abstract_backend_cannot_be_instantiated():
    with pytest.raises(TypeError):
        InputBackend()  # type: ignore[abstract]


def test_held_key_is_not_repressed():
    backend = MockInputBackend()
    backend.apply_command(_cmd({"right"}))
    backend.apply_command(_cmd({"right"}))
    backend.apply_command(_cmd({"right"}))
    assert backend.events == [("DOWN", "right")]
    assert backend.held_keys == frozenset({"right"})


def test_diff_only_emits_changes():
    backend = MockInputBackend()
    backend.apply_command(_cmd({"right", "attack"}))
    assert backend.events == [("DOWN", "attack"), ("DOWN", "right")]

    backend.apply_command(_cmd({"attack", "jump"}))
    assert backend.events[2:] == [("UP", "right"), ("DOWN", "jump")]
    assert backend.held_keys == frozenset({"attack", "jump"})


def test_left_right_conflict_releases_all_and_raises():
    backend = MockInputBackend()
    backend.apply_command(_cmd({"right"}))

    with pytest.raises(ValueError):
        backend.apply_command(_cmd({"left", "right"}))

    assert ("RELEASE_ALL",) in backend.events
    assert backend.held_keys == frozenset()
    assert ("DOWN", "left") not in backend.events
    assert ("DOWN", "right") not in backend.events[2:]


def test_release_all_flag_clears_state_and_stops_pressing():
    backend = MockInputBackend()
    backend.apply_command(_cmd({"right"}))
    backend.apply_command(_cmd({"right"}, release_all=True))

    assert backend.events[-1] == ("RELEASE_ALL",)
    assert backend.held_keys == frozenset()


def test_pulses_are_forwarded_without_touching_holds():
    backend = MockInputBackend()
    backend.apply_command(_cmd({"right"}, pulses=(("potion", 50),)))

    assert ("PULSE", "potion", 50) in backend.events
    assert ("DOWN", "potion") not in backend.events
    assert backend.held_keys == frozenset({"right"})


def test_heartbeat_and_close_are_raw_events():
    backend = MockInputBackend()
    backend.heartbeat()
    assert backend.events[-1] == ("HEARTBEAT",)

    backend.apply_command(_cmd({"right"}))
    backend.close()
    assert backend.events[-1] == ("RELEASE_ALL",)
    assert backend.held_keys == frozenset()


def test_serial_protocol_lines_are_exact():
    fake = FakeSerial()
    backend = LeonardoSerialBackend(port="COM_TEST", serial_port=fake)

    backend.apply_command(_cmd({"right"}))
    backend.apply_command(_cmd({"right"}, pulses=(("potion", 50),)))
    backend.apply_command(_cmd())
    backend.heartbeat()
    backend.release_all()

    assert fake.lines == ["D:right\n", "P:potion:50\n", "U:right\n", "H\n", "R\n"]


def test_serial_pulse_duration_is_clamped():
    fake = FakeSerial()
    backend = LeonardoSerialBackend(port="COM_TEST", serial_port=fake)

    backend.apply_command(_cmd(pulses=(("attack", 1), ("jump", 99999))))

    assert fake.lines == [
        f"P:attack:{PULSE_MIN_MS}\n",
        f"P:jump:{PULSE_MAX_MS}\n",
    ]


def test_serial_rejects_key_that_breaks_protocol():
    fake = FakeSerial()
    backend = LeonardoSerialBackend(port="COM_TEST", serial_port=fake)

    with pytest.raises(ValueError):
        backend.apply_command(_cmd({"bad:key"}))

    assert fake.lines == []


def test_serial_write_failure_raises_and_latches_down():
    fake = FakeSerial()
    backend = LeonardoSerialBackend(port="COM_TEST", serial_port=fake)
    fake.fail_on_write = True

    with pytest.raises(SerialLinkDown):
        backend.apply_command(_cmd({"right"}))

    assert backend.is_down is True
    assert backend.held_keys == frozenset()

    with pytest.raises(SerialLinkDown):
        backend.heartbeat()


def test_serial_close_releases_then_closes():
    fake = FakeSerial()
    backend = LeonardoSerialBackend(port="COM_TEST", serial_port=fake)
    backend.apply_command(_cmd({"right"}))

    backend.close()

    assert fake.lines[-1] == "R\n"
    assert fake.closed is True


# ---------------- 有限次重连与后台读回话 ----------------

def test_serial_reconnect_success_sends_release_and_resets_state(caplog):
    fake = FakeSerial()
    fake.fail_on_write = True
    replacement = FakeSerial()
    attempts = {"count": 0}

    def reconnect_fn():
        attempts["count"] += 1
        return replacement

    backend = LeonardoSerialBackend(
        port="COM_TEST",
        serial_port=fake,
        reconnect_fn=reconnect_fn,
        reconnect_interval_sec=0.0,
    )

    with caplog.at_level(logging.INFO, logger="hardware.leonardo_serial"):
        with pytest.raises(SerialLinkDown):
            backend.apply_command(_cmd({"right"}))

        assert backend.is_down is True
        assert any("串口链路断开" in record.getMessage() for record in caplog.records)

        assert backend.try_reconnect(now=10.0) is True

    assert attempts["count"] == 1
    assert backend.is_down is False
    assert backend.held_keys == frozenset()
    assert replacement.lines[0] == "R\n"
    assert any("串口重连成功" in record.getMessage() for record in caplog.records)

    backend.apply_command(_cmd({"right"}))
    assert replacement.lines[-1] == "D:right\n"
    backend.close()


def test_serial_reconnect_exhausts_after_max_attempts():
    fake = FakeSerial()
    fake.fail_on_write = True
    attempts = {"count": 0}

    def reconnect_fn():
        attempts["count"] += 1
        raise OSError("串口不存在（测试注入）")

    backend = LeonardoSerialBackend(
        port="COM_TEST",
        serial_port=fake,
        reconnect_fn=reconnect_fn,
        max_reconnect_attempts=3,
        reconnect_interval_sec=0.0,
    )

    with pytest.raises(SerialLinkDown):
        backend.apply_command(_cmd({"right"}))

    for _ in range(3):
        assert backend.try_reconnect() is False

    assert attempts["count"] == 3
    assert backend.reconnect_exhausted is True
    assert backend.try_reconnect() is False, "耗尽后不得再尝试"
    assert attempts["count"] == 3


def test_serial_reader_logs_replies_and_triggers_physical_estop(caplog):
    fake = FakeTalkingSerial()
    received: list[str] = []

    with caplog.at_level(logging.INFO, logger="hardware.leonardo_serial"):
        backend = LeonardoSerialBackend(
            port="COM_TEST",
            serial_port=fake,
            on_physical_estop=received.append,
        )
        fake.push("E:pulse_full")
        fake.push("E:physical_estop")

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not received:
            time.sleep(0.01)

    assert received == ["E:physical_estop"]
    messages = [record.getMessage() for record in caplog.records]
    assert any("控制板回报异常：E:pulse_full" in message for message in messages)
    assert any("控制板回报异常：E:physical_estop" in message for message in messages)
    backend.close()


# ---------------- 物理急停回话 → BotRunner 接线 ----------------

def test_physical_estop_relay_calls_runner_and_force_pauses():
    import run_bot

    calls: list[str] = []

    class _StubRunner:
        def request_estop(self, reason: str) -> bool:
            calls.append(reason)
            return True

    class _StubHotkeys:
        paused = False

        def force_pause(self) -> None:
            self.paused = True

    hotkeys = _StubHotkeys()
    relay = run_bot.PhysicalEstopRelay(hotkeys=hotkeys)
    relay.bind(_StubRunner())

    fake = FakeTalkingSerial()
    backend = LeonardoSerialBackend(
        port="COM_TEST", serial_port=fake, on_physical_estop=relay
    )
    try:
        fake.push("E:physical_estop")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not calls:
            time.sleep(0.01)
    finally:
        backend.close()

    assert calls and "physical_estop" in calls[0]
    assert hotkeys.paused is True, "物理急停后必须强制进入暂停，等待 F9 恢复"


def test_physical_estop_before_runner_bind_is_delivered():
    import run_bot

    calls: list[str] = []

    class _StubRunner:
        def request_estop(self, reason: str) -> bool:
            calls.append(reason)
            return True

    relay = run_bot.PhysicalEstopRelay()
    relay("E:physical_estop")
    assert calls == []

    relay.bind(_StubRunner())
    assert calls and "physical_estop" in calls[0], "早到的急停必须在绑定后补发"

