"""固件版本握手验证：V 查询/上报、最低版本校验、warn/block 策略与向后兼容。

全部使用 Mock 串口，不依赖真实 Arduino 或 Windows；真机验证项见
docs/firmware_flashing.md 的「验证方法」与「未实机验证」章节。
"""

from __future__ import annotations

import logging
import time

import pytest

from hardware.leonardo_serial import (
    FIRMWARE_MIN_VERSION,
    FIRMWARE_POLICY_BLOCK,
    FIRMWARE_POLICY_WARN,
    FIRMWARE_QUERY,
    FIRMWARE_STATUS_INVALID,
    FIRMWARE_STATUS_OK,
    FIRMWARE_STATUS_OUTDATED,
    FIRMWARE_STATUS_PENDING,
    FIRMWARE_STATUS_UNVERSIONED,
    LeonardoSerialBackend,
    format_firmware_version,
    parse_firmware_version,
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
    """带下行回话的假串口，供握手回话测试。"""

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


def _wait_until(predicate, timeout_sec: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _build(serial_port, **kwargs) -> LeonardoSerialBackend:
    return LeonardoSerialBackend(port="COM_TEST", serial_port=serial_port, **kwargs)


# ---------------- 版本解析 ----------------

@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("V:1.1.0", (1, 1, 0)),
        ("V:1.2", (1, 2, 0)),
        ("V:2", (2, 0, 0)),
        ("v1.0.3", (1, 0, 3)),
        ("1.1.0", (1, 1, 0)),
        ("  V:1.1.1  ", (1, 1, 1)),
    ],
)
def test_parse_firmware_version_accepts_valid_forms(line, expected):
    assert parse_firmware_version(line) == expected


@pytest.mark.parametrize(
    "line",
    ["", "V:", "V:abc", "V:1.x.0", "V:1.1.0.0", "V:-1.1.0", "V:1..0", "E:unknown"],
)
def test_parse_firmware_version_rejects_invalid_forms(line):
    assert parse_firmware_version(line) is None, "非法版本必须返回 None，绝不猜版本"


def test_format_firmware_version_is_three_parts():
    assert format_firmware_version(FIRMWARE_MIN_VERSION) == "1.1.0"
    assert format_firmware_version((2, 0, 1)) == "2.0.1"


# ---------------- 连接即握手 ----------------

def test_backend_sends_version_query_on_connect():
    fake = FakeSerial()
    backend = _build(fake)
    assert fake.lines == [f"{FIRMWARE_QUERY}\n"], "连接后必须先查询固件版本"
    assert backend.firmware_status == FIRMWARE_STATUS_PENDING, "未等到回话前不得猜结论"
    assert backend.firmware_compatible is False
    backend.close()


def test_pending_handshake_does_not_block_input():
    fake = FakeSerial()
    backend = _build(fake, firmware_policy=FIRMWARE_POLICY_BLOCK)
    assert backend.firmware_status == FIRMWARE_STATUS_PENDING
    assert backend.is_stopped is False, "握手期不得提前阻断（否则旧固件无法启动）"

    from core.contracts import InputCommand

    backend.apply_command(InputCommand(frozenset({"right"}), (), False, 0.0))
    assert fake.lines[-1] == "D:right\n"
    backend.close()


# ---------------- 回话与校验 ----------------

def test_matching_version_marks_compatible(caplog):
    fake = FakeTalkingSerial()
    backend = _build(fake)
    try:
        with caplog.at_level(logging.INFO, logger="hardware.leonardo_serial"):
            fake.push("V:1.1.0")
            assert _wait_until(lambda: backend.firmware_status == FIRMWARE_STATUS_OK)
    finally:
        backend.close()

    assert backend.firmware_version == "1.1.0"
    assert backend.firmware_compatible is True
    assert backend.is_stopped is False
    assert any("固件握手成功" in record.getMessage() for record in caplog.records)


def test_newer_version_is_accepted():
    fake = FakeTalkingSerial()
    backend = _build(fake)
    try:
        fake.push("V:1.4.2")
        assert _wait_until(lambda: backend.firmware_status == FIRMWARE_STATUS_OK)
    finally:
        backend.close()
    assert backend.firmware_version == "1.4.2"


def test_outdated_version_warns_and_degrades(caplog):
    fake = FakeTalkingSerial()
    backend = _build(fake, firmware_policy=FIRMWARE_POLICY_WARN)
    try:
        with caplog.at_level(logging.WARNING, logger="hardware.leonardo_serial"):
            fake.push("V:0.9.9")
            assert _wait_until(
                lambda: backend.firmware_status == FIRMWARE_STATUS_OUTDATED
            )
    finally:
        backend.close()

    assert backend.firmware_version == "0.9.9"
    assert backend.firmware_compatible is False
    assert backend.is_stopped is False, "warn 策略只降级不阻断"
    messages = [record.getMessage() for record in caplog.records]
    assert any("固件版本校验未通过" in message for message in messages)
    assert any("兼容模式" in message for message in messages)


def test_outdated_version_blocks_under_block_policy(caplog):
    fake = FakeTalkingSerial()
    backend = _build(fake, firmware_policy=FIRMWARE_POLICY_BLOCK)
    try:
        with caplog.at_level(logging.ERROR, logger="hardware.leonardo_serial"):
            fake.push("V:0.9.9")
            assert _wait_until(lambda: backend.is_stopped)
    finally:
        backend.close()

    assert backend.firmware_status == FIRMWARE_STATUS_OUTDATED
    assert backend.is_stopped is True, "block 策略必须硬锁输入"
    assert fake.lines[-1] == "R\n", "阻断前必须先全释放"
    messages = [record.getMessage() for record in caplog.records]
    assert any("固件策略为 block" in message for message in messages)


def test_legacy_firmware_unknown_reply_is_unversioned(caplog):
    fake = FakeTalkingSerial()
    backend = _build(fake)
    try:
        with caplog.at_level(logging.WARNING, logger="hardware.leonardo_serial"):
            fake.push("E:unknown")
            assert _wait_until(
                lambda: backend.firmware_status == FIRMWARE_STATUS_UNVERSIONED
            )
    finally:
        backend.close()

    assert backend.firmware_version is None
    assert backend.is_stopped is False, "旧固件默认按 warn 降级，不得阻断既有用户"
    messages = [record.getMessage() for record in caplog.records]
    assert any("旧固件" in message for message in messages)


def test_invalid_reply_marks_invalid_and_warns():
    fake = FakeTalkingSerial()
    backend = _build(fake)
    try:
        fake.push("V:not-a-version")
        assert _wait_until(lambda: backend.firmware_status == FIRMWARE_STATUS_INVALID)
    finally:
        backend.close()
    assert backend.firmware_compatible is False


def test_silent_board_times_out_to_unversioned(caplog):
    fake = FakeSerial()  # 无 readline：读线程不启动，只能靠惰性超时判定
    with caplog.at_level(logging.WARNING, logger="hardware.leonardo_serial"):
        backend = _build(fake, firmware_probe_timeout_sec=0.0)
        assert backend.firmware_status == FIRMWARE_STATUS_UNVERSIONED
        backend.close()

    assert backend.firmware_version is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("V 查询仍未收到版本回话" in message for message in messages)


def test_probe_is_retried_until_reply_or_exhausted():
    fake = FakeTalkingSerial()  # 有 readline，读线程才会按间隔重发查询
    backend = _build(
        fake,
        firmware_probe_interval_sec=0.01,
        firmware_probe_max_attempts=3,
        firmware_probe_timeout_sec=5.0,
    )
    try:
        assert _wait_until(lambda: fake.lines.count("V\n") >= 3)
        time.sleep(0.05)
    finally:
        backend.close()

    queries = fake.lines.count("V\n")
    assert queries == 3, f"重发次数必须受上限约束，实际 {queries} 次"
    assert backend.firmware_status == FIRMWARE_STATUS_PENDING


def test_handshake_query_does_not_break_key_protocol_after_success():
    fake = FakeTalkingSerial()
    backend = _build(fake)
    try:
        fake.push("V:1.1.0")
        assert _wait_until(lambda: backend.firmware_status == FIRMWARE_STATUS_OK)
        from core.contracts import InputCommand

        backend.apply_command(InputCommand(frozenset({"right"}), (("jump", 40),), False, 0.0))
        backend.heartbeat()
        backend.release_all()
    finally:
        backend.close()

    assert fake.lines[1:5] == ["D:right\n", "P:jump:40\n", "H\n", "R\n"], (
        "握手不得插入额外串口指令，键鼠协议必须逐字节保持原样"
    )


# ---------------- 重连后重新握手 ----------------

def test_reconnect_restarts_handshake(caplog):
    fake = FakeSerial()
    fake.fail_on_write = True
    replacement = FakeTalkingSerial()

    backend = _build(
        fake,
        reconnect_fn=lambda: replacement,
        reconnect_interval_sec=0.0,
    )
    try:
        from core.contracts import InputCommand

        with pytest.raises(Exception):
            backend.apply_command(InputCommand(frozenset({"right"}), (), False, 0.0))
        assert backend.try_reconnect(now=10.0) is True
        assert replacement.lines[:2] == ["R\n", "V\n"], "重连后必须先全释放再重新握手"
        assert backend.firmware_status == FIRMWARE_STATUS_PENDING

        replacement.push("V:1.2.0")
        assert _wait_until(lambda: backend.firmware_status == FIRMWARE_STATUS_OK)
        assert backend.firmware_version == "1.2.0"
    finally:
        backend.close()


def test_unknown_policy_is_rejected():
    with pytest.raises(ValueError):
        _build(FakeSerial(), firmware_policy="ignore")
