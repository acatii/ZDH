"""硬件层验证：状态差分、左右互斥拦截、ASCII 协议格式、串口故障上报。"""

from __future__ import annotations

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
