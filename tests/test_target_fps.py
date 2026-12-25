"""帧率档位（30/60）在配置层与配置页之间的契约。

覆盖：BotConfig 归一化、UserConfig 校验与 JSON 往返、旧配置文件缺字段的兼容、
配置页表单解析与错误提示、步长与帧率的换算。
"""

from __future__ import annotations

import pytest

from config.bot_config import SUPPORTED_TARGET_FPS, BotConfig
from config.skill_profile import JobSkillProfile
from config.user_config import UserConfig, default_user_config
from tools import config_ui
from tools.config_ui import config_from_form, format_config_summary


def _skills() -> JobSkillProfile:
    return JobSkillProfile(attacks=())


def _form(**overrides):
    defaults = default_user_config()
    base = {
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
        "target_fps": "60",
    }
    base.update(overrides)
    return base


def test_step_interval_matches_target_fps():
    config = BotConfig.advanced("101000000", _skills(), {"performance.target_fps": 60})
    assert config.performance.target_fps == 60
    assert config.performance.step_interval_sec == pytest.approx(1.0 / 60.0)

    slow = BotConfig.advanced("101000000", _skills(), {"performance.target_fps": 30})
    assert slow.performance.target_fps == 30
    assert slow.performance.step_interval_sec == pytest.approx(1.0 / 30.0)


def test_default_preset_runs_at_60fps_to_keep_up_with_capture():
    """默认档必须是 60：采集/感知都在后台线程，主循环跑 30 等于丢掉一半画面。"""
    default = BotConfig.standard("101000000", _skills())

    assert default.performance.target_fps == 60
    assert default.performance.step_interval_sec == pytest.approx(1.0 / 60.0)


def test_unsupported_fps_is_normalized_to_nearest_supported():
    config = BotConfig.advanced("101000000", _skills(), {"performance.target_fps": 55})
    assert config.performance.target_fps in SUPPORTED_TARGET_FPS
    assert config.performance.target_fps == 60


def test_user_config_rejects_fps_outside_supported():
    with pytest.raises(ValueError, match="目标帧率"):
        UserConfig(target_fps=45)


def test_user_config_roundtrip_keeps_target_fps():
    config = UserConfig(**{
        "window_title": "WingsMS",
        "map_path": "maps/ws/101000000.json",
        "skill_path": "config/skills/warrior.json",
        "target_fps": 60,
    })
    mapping = config.to_mapping()

    assert mapping["target_fps"] == 60
    assert UserConfig.from_mapping(mapping).target_fps == 60


def test_old_config_without_target_fps_defaults_to_60():
    """旧配置缺 target_fps 时按当前默认档补齐（默认档已从 30 提到 60）。"""
    mapping = default_user_config().to_mapping()
    mapping.pop("target_fps")

    assert UserConfig.from_mapping(mapping).target_fps == 60


def test_performance_overrides_drive_bot_config():
    config = UserConfig(**{
        "window_title": "WingsMS",
        "map_path": "maps/ws/101000000.json",
        "skill_path": "config/skills/warrior.json",
        "target_fps": 60,
    })

    bot = BotConfig.advanced("101000000", _skills(), config.performance_overrides())

    assert bot.performance.target_fps == 60


def test_form_parses_fps_and_summary_shows_it():
    parsed = config_from_form(_form(target_fps="60"))
    assert parsed.target_fps == 60
    assert "60 fps" in format_config_summary(parsed)

    parsed_slow = config_from_form(_form(target_fps="30"))
    assert parsed_slow.target_fps == 30


def test_form_rejects_unknown_fps_with_chinese_message():
    with pytest.raises(ValueError, match="目标帧率只能选"):
        config_from_form(_form(target_fps="45"))

    with pytest.raises(ValueError, match="目标帧率"):
        config_from_form(_form(target_fps="fast"))
