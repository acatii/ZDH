"""固件契约：物理急停已移除（1.3.0 起）。

背景：板子上没有急停按钮，D2 悬空或被短接时会被读成低电平，旧固件（1.2.x）因此
反复上报 `E:physical_estop`，主机弹出「物理急停」并锁存停手。1.3.0 起固件不再读取
D2、也不再上报该行；主机端的解析保留，用于兼容仍在用旧固件的控制板。
"""

from __future__ import annotations

import re
from pathlib import Path

from hardware.leonardo_serial import FIRMWARE_MIN_VERSION, parse_firmware_version

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIRMWARE_PATH = PROJECT_ROOT / "hardware" / "leonardo_firmware" / "leonardo_hid.ino"

#: 移除物理急停的固件版本
ESTOP_REMOVED_VERSION = (1, 3, 0)


def _source() -> str:
    assert FIRMWARE_PATH.is_file(), f"固件源文件不存在：{FIRMWARE_PATH}"
    return FIRMWARE_PATH.read_text(encoding="utf-8")


def test_firmware_no_longer_reads_estop_pin_or_reports_estop():
    source = _source()

    assert "ESTOP_PIN" not in source, (
        "固件不得再把 D2 当急停输入：板上没按钮时引脚悬空/被短接会被读成低电平"
    )
    assert "estopLowSinceMs" not in source, "急停去抖的状态变量必须一并删掉"
    assert 'F("E:physical_estop")' not in source, (
        "固件不得再上报物理急停，否则主机会弹「MapleBot 急停」并锁存停手"
    )


def test_estop_removal_ships_with_recognizable_firmware_version():
    source = _source()
    matched = re.search(r'FW_VERSION\[\]\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', source)
    assert matched is not None, "固件里必须保留 FW_VERSION 常量"
    version = parse_firmware_version(matched.group(1))
    assert version is not None, f"固件版本号无法解析：{matched.group(1)}"
    assert version >= ESTOP_REMOVED_VERSION, (
        f"移除急停后的固件版本必须 >= {'.'.join(str(p) for p in ESTOP_REMOVED_VERSION)}，"
        f"便于确认板子刷的是新固件，实际 {matched.group(1)}"
    )
    assert version >= FIRMWARE_MIN_VERSION, "固件自报版本不得低于主机最低要求，否则会被降级告警"
