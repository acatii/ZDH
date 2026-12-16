"""固件键名覆盖契约测试：主机可能发出的每个键名，固件都必须认识。

背景：执行层内部用逻辑键名 "jump" 表示跳跃，而固件早期只认一小撮键名，
结果实机上跳跃指令被固件回 E:key 后丢弃（下跳穿板、脱困跳全都失效）。
本测试把"固件认识哪些键名"和"主机实际会发哪些键名"钉在一起，
以后再加键位不会再出现无声失效。
"""

from __future__ import annotations

import re
from pathlib import Path

from config.skill_profile import load_job_profile
from hardware.leonardo_serial import FIRMWARE_MIN_VERSION, parse_firmware_version

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIRMWARE_PATH = PROJECT_ROOT / "hardware" / "leonardo_firmware" / "leonardo_hid.ino"
SKILL_PATH = PROJECT_ROOT / "config" / "skills" / "warrior.json"

#: 执行层硬编码的逻辑键名（executor.py 里的 left/right/up/down/jump 与脱困跳）
EXECUTOR_LOGICAL_KEYS = frozenset({"left", "right", "up", "down", "jump"})


def _firmware_source() -> str:
    assert FIRMWARE_PATH.is_file(), f"固件源文件不存在：{FIRMWARE_PATH}"
    return FIRMWARE_PATH.read_text(encoding="utf-8")


def _firmware_key_names(source: str) -> set[str]:
    """从 resolveKey 的 strcmp 链里提取固件认识的键名。"""
    return set(re.findall(r'strcmp\(name,\s*"([^"]+)"\)\s*==\s*0', source))


def _is_single_printable_ascii(name: str) -> bool:
    return len(name) == 1 and 0x20 <= ord(name) <= 0x7E


def test_firmware_reports_version_not_lower_than_host_minimum():
    source = _firmware_source()
    matched = re.search(r'FW_VERSION\[\]\s*=\s*"([0-9]+\.[0-9]+\.[0-9]+)"', source)
    assert matched is not None, "固件里必须保留 FW_VERSION 常量"
    firmware = parse_firmware_version(matched.group(1))
    assert firmware is not None and firmware >= FIRMWARE_MIN_VERSION, (
        f"固件版本 {matched.group(1)} 低于主机最低要求 "
        f"{'.'.join(str(part) for part in FIRMWARE_MIN_VERSION)}"
    )


def test_firmware_supports_raw_hid_code_escape():
    """#HH 写法是"全键盘都能用"的兜底：表里没列的键也要能发。"""
    source = _firmware_source()
    resolve_body = source[source.index("uint8_t resolveKey") : source.index("void releaseEverything")]
    assert "name[0] == '#'" in resolve_body, "固件必须识别 #HH 开头的原始 HID 码"
    assert "strtol(name + 1, &end, 16)" in resolve_body, " #HH 必须按十六进制解析"
    assert "0x80 + (usage - 0xE0)" in resolve_body, "修饰键需转成 Keyboard 库的 0x80~0x87"
    assert "136 + usage" in resolve_body, "普通键需转成 Keyboard 库的 code-136 形式"


def test_every_skill_key_is_recognised_by_firmware():
    profile, _statuses = load_job_profile(SKILL_PATH)
    names = _firmware_key_names(_firmware_source())

    missing = [
        skill.key
        for skill in profile.attacks
        if not _is_single_printable_ascii(skill.key) and skill.key not in names
    ]
    assert not missing, f"技能档案里的键位固件不认识（实机会回 E:key）：{missing}"


def test_executor_logical_keys_are_recognised_by_firmware():
    names = _firmware_key_names(_firmware_source())

    missing = sorted(key for key in EXECUTOR_LOGICAL_KEYS if key not in names)
    assert not missing, f"执行层会用到的逻辑键名固件不认识：{missing}"


def test_firmware_covers_full_keyboard_groups():
    """方向/修饰/编辑/功能键这几组必须齐，缺一组就等于"键盘不全"。"""
    names = _firmware_key_names(_firmware_source())
    required = {
        "left",
        "right",
        "up",
        "down",
        "ctrl",
        "shift",
        "alt",
        "space",
        "enter",
        "esc",
        "tab",
        "backspace",
        "delete",
        "insert",
        "home",
        "end",
        "pageup",
        "pagedown",
        "capslock",
        *(f"f{index}" for index in range(1, 13)),
        *(f"kp{index}" for index in range(0, 10)),
    }
    missing = sorted(required - names)
    assert not missing, f"固件键名表缺少这些键：{missing}"
