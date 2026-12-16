"""固件物理急停去抖契约测试。

背景：D2 悬空/上电瞬间的单一抖动读数曾被当成真实急停，导致主机弹出
「物理急停：E:physical_estop」并锁存，而板子上根本没接按钮。
固件现在要求 D2 连续低电平达到 ESTOP_DEBOUNCE_MS 才判定急停。

约束：去抖窗口必须远小于验收要求的 100ms 响应（见 acceptance/fault_injection.md FI-06），
所以这里同时守住上下界，避免以后为了"更稳"把窗口调到把真实急停也拖慢。
"""

from __future__ import annotations

import re
from pathlib import Path

from hardware.leonardo_serial import FIRMWARE_MIN_VERSION, parse_firmware_version

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIRMWARE_PATH = PROJECT_ROOT / "hardware" / "leonardo_firmware" / "leonardo_hid.ino"

#: 验收要求：按下急停到按键全松 ≤ 100ms
ESTOP_RESPONSE_LIMIT_MS = 100


def _source() -> str:
    assert FIRMWARE_PATH.is_file(), f"固件源文件不存在：{FIRMWARE_PATH}"
    return FIRMWARE_PATH.read_text(encoding="utf-8")


def _debounce_ms(source: str) -> int:
    matched = re.search(r"ESTOP_DEBOUNCE_MS\s*=\s*(\d+)", source)
    assert matched is not None, "固件必须定义 ESTOP_DEBOUNCE_MS 去抖常量"
    return int(matched.group(1))


def test_estop_debounce_window_is_defined_and_within_response_budget():
    window = _debounce_ms(_source())

    assert 0 < window <= ESTOP_RESPONSE_LIMIT_MS, (
        f"急停去抖窗口必须在 (0, {ESTOP_RESPONSE_LIMIT_MS}]ms 内，实际 {window}ms"
    )


def test_estop_requires_sustained_low_level_before_latching():
    source = _source()
    loop_body = source[source.index("void loop()") :]

    assert "estopLowSinceMs" in loop_body, "循环里必须记录低电平起点时间戳"
    assert "(long)(now - estopLowSinceMs) >= (long)ESTOP_DEBOUNCE_MS" in loop_body, (
        "必须按去抖窗口比较时间戳后才判定急停"
    )


def test_firmware_version_declares_debounce_fix():
    source = _source()
    matched = re.search(r'FW_VERSION\[\]\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', source)
    assert matched is not None, "固件里必须保留 FW_VERSION 常量"
    version = parse_firmware_version(matched.group(1))
    assert version is not None and version >= FIRMWARE_MIN_VERSION
