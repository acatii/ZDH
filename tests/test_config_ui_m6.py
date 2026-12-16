"""M6 配置页辅助逻辑与 UI smoke：无 tkinter/显示环境时必须自动 skip。"""

from __future__ import annotations

import sys

import numpy as np
import pytest

from tools import config_ui


def _form(**overrides):
    defaults = config_ui.default_user_config()
    values = {
        "window_title": defaults.window_title,
        "serial_port": defaults.serial_port,
        "hp_roi": config_ui.format_roi(defaults.vitals.hp_roi),
        "hp_hsv": config_ui.format_hsv(defaults.vitals.hp_hsv_range),
        "mp_roi": config_ui.format_roi(defaults.vitals.mp_roi),
        "mp_hsv": config_ui.format_hsv(defaults.vitals.mp_hsv_range),
        "map": defaults.map_path,
        "skills": defaults.skill_path,
        "physics": defaults.physics_path,
        "potion_pct": config_ui.format_percent_text(defaults.potion_hp_threshold),
        "emergency_pct": config_ui.format_percent_text(defaults.emergency_hp_threshold),
        "detect_interval": str(defaults.detect_interval),
    }
    values.update(overrides)
    return values


# ---------------- 纯逻辑 ----------------

@pytest.mark.parametrize("text, expected", [("45", 0.45), ("45%", 0.45), ("45％", 0.45), (" 7.5 ", 0.075)])
def test_parse_percent_text_accepts_common_formats(text, expected):
    assert config_ui.parse_percent_text(text, "喝药阈值") == pytest.approx(expected)


@pytest.mark.parametrize("text", ["", "abc", "-1", "101", "nan"])
def test_parse_percent_text_rejects_invalid(text):
    with pytest.raises(ValueError, match="喝药阈值"):
        config_ui.parse_percent_text(text, "喝药阈值")


def test_config_from_form_roundtrip_and_summary():
    config = config_ui.config_from_form(_form())
    assert config == config_ui.default_user_config()
    summary = config_ui.format_config_summary(config)
    assert "游戏窗口标题" in summary
    assert "喝药阈值：45%" in summary
    assert "检测间隔：3 帧" in summary


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("hp_roi", "1,2,3", "血条 ROI"),
        ("hp_hsv", "0,150,120,10,255", "血条 HSV"),
        ("potion_pct", "99", "喝药阈值必须在"),
        ("emergency_pct", "60", "紧急血量必须低于喝药阈值"),
        ("detect_interval", "0", "检测间隔"),
        ("window_title", "   ", "窗口标题不能为空"),
    ],
)
def test_config_from_form_reports_chinese_errors(field, value, message):
    with pytest.raises(ValueError, match=message):
        config_ui.config_from_form(_form(**{field: value}))


def test_suggest_hsv_from_roi_finds_red_bar():
    image = np.full((40, 160, 3), 30, dtype=np.uint8)
    image[10:20, 10:110] = (0, 0, 255)  # BGR 纯红
    lower, upper = config_ui.suggest_hsv_from_roi(image, (10, 10, 100, 10))
    assert lower[0] <= 2 <= upper[0] or (lower[0] == 0 and upper[0] >= 2)
    assert lower[1] <= 255 and upper[1] == 255
    assert lower[2] <= upper[2]


def test_suggest_hsv_from_roi_rejects_dark_or_invalid_region():
    dark = np.zeros((20, 20, 3), dtype=np.uint8)
    with pytest.raises(ValueError, match="没有足够亮"):
        config_ui.suggest_hsv_from_roi(dark, (0, 0, 20, 20))
    with pytest.raises(ValueError, match="宽高必须为正"):
        config_ui.suggest_hsv_from_roi(dark, (0, 0, 0, 0))
    with pytest.raises(ValueError, match="超出画面范围"):
        config_ui.suggest_hsv_from_roi(dark, (100, 100, 5, 5))


def test_test_serial_port_opens_and_closes():
    class _Handle:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    handle = _Handle()
    calls = {}

    def opener(**kwargs):
        calls.update(kwargs)
        return handle

    config_ui.test_serial_port("COM3", opener=opener)
    assert calls["port"] == "COM3"
    assert calls["baudrate"] == 115200
    assert handle.closed is True


def test_test_serial_port_reports_empty_and_open_failure():
    with pytest.raises(ValueError, match="请先选择或填写串口"):
        config_ui.test_serial_port("  ")

    def failing(**kwargs):
        raise OSError("端口被占用")

    with pytest.raises(RuntimeError, match="无法打开"):
        config_ui.test_serial_port("COM3", opener=failing)


def test_list_serial_ports_returns_list():
    ports = config_ui.list_serial_ports()
    assert isinstance(ports, list)
    assert all(isinstance(port, str) for port in ports)


@pytest.mark.skipif(sys.platform == "win32", reason="该断言只针对非 Windows 降级路径")
def test_non_windows_capabilities_degrade_explicitly():
    assert config_ui.window_enumeration_supported() is False
    assert config_ui.list_window_titles() == []
    available, reason = config_ui.capture_support()
    assert available is False
    assert "手动填写" in reason
    with pytest.raises(RuntimeError, match="不是 Windows"):
        config_ui.capture_window_image("MapleStory")


def test_tkinter_availability_returns_explanation():
    available, reason = config_ui.tkinter_available()
    assert isinstance(available, bool)
    assert reason


# ---------------- UI smoke（无显示环境自动 skip） ----------------

def test_config_wizard_smoke(tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"无显示环境，跳过 UI smoke：{exc}")
    root.withdraw()
    try:
        wizard = config_ui.ConfigWizard(root, config_path=tmp_path / "user_config.json")
        assert len(config_ui.STEP_TITLES) == 5
        assert wizard._step == 0
        wizard._show_step(4)
        assert wizard._step == 4
        assert wizard._collect() == config_ui.default_user_config()
        wizard._on_close()
    finally:
        try:
            root.destroy()
        except tk.TclError as exc:  # 清理失败不应掩盖测试结论
            print(f"警告：测试清理窗口失败：{exc}", file=sys.stderr)


def test_wizard_loads_existing_config(tmp_path):
    tk = pytest.importorskip("tkinter")
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"无显示环境，跳过 UI smoke：{exc}")
    root.withdraw()
    path = tmp_path / "user_config.json"
    saved = config_ui.default_user_config()
    from dataclasses import replace

    saved = replace(saved, window_title="已保存的窗口", serial_port="COM8")
    config_ui.save_user_config(saved, path)
    try:
        wizard = config_ui.ConfigWizard(root, config_path=path)
        assert wizard.window_title.get() == "已保存的窗口"
        assert wizard.serial_port.get() == "COM8"
        wizard._on_close()
    finally:
        try:
            root.destroy()
        except tk.TclError as exc:
            print(f"警告：测试清理窗口失败：{exc}", file=sys.stderr)
