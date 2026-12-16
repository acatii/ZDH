"""M6 配置模型与启动优先级：加载/保存/校验/恢复默认/地图与技能体检。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

import run_bot
from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import MockFrameSource
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from config.user_config import (
    USER_CONFIG_SCHEMA_VERSION,
    UserConfig,
    default_user_config,
    inspect_map_file,
    inspect_skill_file,
    load_user_config,
    save_user_config,
)
from config.vitals import DEFAULT_VITALS, VitalsProfile
from core.contracts import WorldSnapshot
from spatial.topology import MapTopology, PlatformNode

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAP = PROJECT_ROOT / "maps" / "default_map.json"
DEFAULT_SKILLS = PROJECT_ROOT / "config" / "skills" / "warrior.json"


def _config(**overrides) -> UserConfig:
    config = replace(default_user_config(), **overrides)
    return config


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _broken_map(tmp_path: Path) -> Path:
    return _write_json(
        tmp_path / "broken_map.json",
        {
            "schema_version": 1,
            "map_id": "broken",
            "nodes": [
                {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0, "spawn": True},
                {"node_id": "p1", "x_min": 200, "x_max": 300, "y": 0},
            ],
            "edges": [],
        },
    )


# ---------------- 默认值与序列化 ----------------

def test_default_config_is_valid_and_complete():
    config = default_user_config()
    assert config.window_title
    # 默认路径由 Path 拼出，分隔符随平台：统一按 Path 语义比较，避免写死 "/"
    assert Path(config.map_path) == Path("maps/default_map.json")
    assert Path(config.skill_path) == Path("config/skills/warrior.json")
    assert config.vitals == DEFAULT_VITALS
    assert 0.0 < config.emergency_hp_threshold < config.potion_hp_threshold
    payload = config.to_mapping()
    assert payload["schema_version"] == USER_CONFIG_SCHEMA_VERSION
    assert UserConfig.from_mapping(payload) == config


def test_from_mapping_rejects_unknown_and_missing_fields():
    payload = default_user_config().to_mapping()
    with pytest.raises(ValueError, match="未知字段"):
        UserConfig.from_mapping({**payload, "mystery": 1})
    with pytest.raises(ValueError, match="未知字段"):
        UserConfig.from_mapping(
            {**payload, "safety": {**payload["safety"], "mystery": 1}}
        )
    incomplete = dict(payload)
    del incomplete["map"]
    with pytest.raises(ValueError, match="缺少必填字段"):
        UserConfig.from_mapping(incomplete)
    with pytest.raises(ValueError, match="schema_version"):
        UserConfig.from_mapping({key: value for key, value in payload.items() if key != "schema_version"})


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"window_title": "  "}, "窗口标题不能为空"),
        ({"potion_hp_threshold": 0.1}, "喝药阈值必须在"),
        ({"potion_hp_threshold": 0.99}, "喝药阈值必须在"),
        ({"emergency_hp_threshold": 0.45}, "紧急血量必须低于喝药阈值"),
        ({"detect_interval": 0}, "检测间隔必须"),
        ({"detect_interval": True}, "检测间隔必须是整数"),
    ],
)
def test_invalid_values_raise_chinese_errors(overrides, message):
    with pytest.raises(ValueError, match=message):
        _config(**overrides)


def test_bad_vitals_mapping_is_rejected():
    payload = default_user_config().to_mapping()
    payload["vitals"]["hp_roi"] = [0, 0, 0, 10]
    with pytest.raises(ValueError, match="宽高必须为正"):
        UserConfig.from_mapping(payload)


# ---------------- 加载 / 保存 / 恢复默认 ----------------

def test_load_missing_returns_none_or_chinese_error(tmp_path):
    missing = tmp_path / "absent.json"
    assert load_user_config(missing) is None
    with pytest.raises(ValueError, match="配置文件不存在"):
        load_user_config(missing, require_exists=True)


def test_save_then_load_roundtrip_is_atomic(tmp_path):
    path = tmp_path / "user_config.json"
    config = _config(window_title="MapleStory 测试", serial_port="COM9")
    saved = save_user_config(config, path)

    assert saved == path
    assert not path.with_name(path.name + ".tmp").exists()
    loaded = load_user_config(path, require_exists=True)
    assert loaded == config
    assert loaded.serial_port == "COM9"


def test_save_validation_failure_keeps_original_file(tmp_path):
    path = tmp_path / "user_config.json"
    original = '{"keep": "me"}\n'
    path.write_text(original, encoding="utf-8")

    bad = _config(map_path=str(_broken_map(tmp_path)))
    with pytest.raises(ValueError, match="地图体检未通过"):
        save_user_config(bad, path)

    assert path.read_text(encoding="utf-8") == original
    assert not path.with_name(path.name + ".tmp").exists()


def test_load_rejects_corrupted_json_and_non_user_format(tmp_path):
    corrupted = tmp_path / "corrupted.json"
    corrupted.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON 解析失败"):
        load_user_config(corrupted)

    legacy = tmp_path / "legacy.json"
    _write_json(legacy, {"vitals": DEFAULT_VITALS.to_mapping(), "detect_interval": 2})
    with pytest.raises(ValueError, match="不是配置页格式"):
        load_user_config(legacy)


def test_restore_default_resets_all_fields():
    changed = _config(
        window_title="另一个游戏",
        serial_port="COM7",
        potion_hp_threshold=0.7,
        emergency_hp_threshold=0.1,
        detect_interval=5,
    )
    assert changed != default_user_config()
    assert default_user_config() == UserConfig()


# ---------------- 地图 / 技能 / 物理档案体检 ----------------

def test_inspect_default_map_and_skill_are_valid():
    map_result = inspect_map_file(DEFAULT_MAP)
    assert map_result.node_count == 4
    assert map_result.edge_count == 8
    assert map_result.warnings == ()

    skill_result = inspect_skill_file(DEFAULT_SKILLS)
    assert skill_result.attack_count >= 1


def test_inspect_map_reports_missing_invalid_and_error(tmp_path):
    with pytest.raises(ValueError, match="地图文件不存在"):
        inspect_map_file(tmp_path / "missing.json")

    invalid = tmp_path / "invalid.json"
    invalid.write_text("{bad", encoding="utf-8")
    with pytest.raises(ValueError, match="地图加载失败"):
        inspect_map_file(invalid)

    with pytest.raises(ValueError, match="地图体检未通过"):
        inspect_map_file(_broken_map(tmp_path))


def test_inspect_skill_reports_missing_file(tmp_path):
    with pytest.raises(ValueError, match="技能档案不存在"):
        inspect_skill_file(tmp_path / "missing.json")


def test_validate_files_reports_physics_warning_without_blocking(tmp_path):
    config = _config(physics_path=str(tmp_path / "missing_physics.json"))
    warnings = config.validate_files()
    assert any("物理档案不存在" in warning for warning in warnings)


def test_validate_files_rejects_invalid_physics(tmp_path):
    invalid = _write_json(
        tmp_path / "physics.json",
        {"schema_version": 1, "fields": {"max_speed": {"value": "很快"}}},
    )
    with pytest.raises(ValueError, match="必须是数字"):
        _config(physics_path=str(invalid)).validate_files()


# ---------------- run_bot 配置优先级 ----------------

def _write_user_config(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "user_config.json"
    save_user_config(_config(**overrides), path)
    return path


def test_resolve_launch_options_uses_user_config_by_default(tmp_path):
    vitals = VitalsProfile(
        hp_roi=(1, 2, 30, 4),
        hp_hsv_range=((0, 150, 120), (10, 255, 255)),
        mp_roi=(1, 6, 30, 4),
        mp_hsv_range=((100, 120, 120), (130, 255, 255)),
    )
    path = _write_user_config(
        tmp_path,
        window_title="配置页窗口",
        serial_port="COM6",
        vitals=vitals,
        detect_interval=5,
        potion_hp_threshold=0.6,
        emergency_hp_threshold=0.2,
    )

    options = run_bot.resolve_launch_options(user_config_path=path)

    assert options.user_config is not None
    assert options.window_title == "配置页窗口"
    assert options.serial_port == "COM6"
    assert options.vitals == vitals
    assert options.detect_interval == 5
    assert options.safety_overrides == {
        "safety.potion_hp_threshold": 0.6,
        "safety.emergency_hp_threshold": 0.2,
    }
    assert options.config_path is None


def test_cli_overrides_user_config_field_by_field(tmp_path):
    user_vitals = VitalsProfile(
        hp_roi=(1, 2, 30, 4),
        hp_hsv_range=((0, 150, 120), (10, 255, 255)),
        mp_roi=(1, 6, 30, 4),
        mp_hsv_range=((100, 120, 120), (130, 255, 255)),
    )
    path = _write_user_config(tmp_path, vitals=user_vitals, detect_interval=5)

    options = run_bot.resolve_launch_options(
        window_title="命令行窗口",
        serial_port="COM2",
        hp_roi=(9, 9, 90, 9),
        hp_hsv_range=((0, 200, 200), (5, 255, 255)),
        detect_interval=1,
        user_config_path=path,
    )

    assert options.window_title == "命令行窗口"
    assert options.serial_port == "COM2"
    assert options.detect_interval == 1
    assert options.vitals is not None
    assert options.vitals.hp_roi == (9, 9, 90, 9)
    # 未在命令行覆盖的蓝条沿用配置页
    assert options.vitals.mp_roi == user_vitals.mp_roi


def test_legacy_config_replaces_user_config(tmp_path):
    path = _write_user_config(tmp_path, window_title="配置页窗口", serial_port="COM6")
    legacy = _write_json(
        tmp_path / "legacy.json",
        {"vitals": DEFAULT_VITALS.to_mapping(), "detect_interval": 7},
    )

    options = run_bot.resolve_launch_options(config_path=str(legacy), user_config_path=path)

    assert options.user_config is None
    assert options.config_path == str(legacy)
    assert options.window_title == run_bot.DEFAULT_WINDOW_TITLE
    assert options.vitals is None
    assert options.detect_interval is None


def test_config_path_can_point_to_user_config(tmp_path):
    path = _write_user_config(tmp_path, window_title="指定配置页", map_path=str(DEFAULT_MAP))

    options = run_bot.resolve_launch_options(config_path=str(path), user_config_path=tmp_path / "none.json")

    assert options.user_config is not None
    assert options.window_title == "指定配置页"
    assert options.config_path is None


def test_saved_config_loads_into_dry_run_runner(tmp_path):
    """验收口径：配置页保存后，dry-run 能直接装配出同一套血蓝与安全阈值。"""
    vitals = VitalsProfile(
        hp_roi=(10, 10, 100, 10),
        hp_hsv_range=((0, 150, 120), (10, 255, 255)),
        mp_roi=(10, 25, 100, 10),
        mp_hsv_range=((100, 120, 120), (130, 255, 255)),
    )
    config = _config(vitals=vitals, detect_interval=4, emergency_hp_threshold=0.2)
    path = tmp_path / "user_config.json"
    save_user_config(config, path)

    options = run_bot.resolve_launch_options(user_config_path=path)
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_frame()]),
        vitals=options.vitals,
        map_path=options.map_path,
        skill_path=options.skill_path,
        detect_interval=options.detect_interval,
        config_overrides=options.safety_overrides,
        blackbox_dir=tmp_path,
    )

    assert runner._perceiver._hp_roi == vitals.hp_roi
    assert runner._perceiver._mp_roi == vitals.mp_roi
    assert runner._arbiter._context.config.safety.emergency_hp_threshold == pytest.approx(0.2)


def test_build_runner_defaults_to_user_config_file(tmp_path, monkeypatch):
    """直接调用 build_runner（不经过 main）时也必须优先加载配置页文件。"""
    vitals = VitalsProfile(
        hp_roi=(11, 12, 110, 12),
        hp_hsv_range=((1, 151, 121), (11, 255, 255)),
        mp_roi=(11, 27, 110, 12),
        mp_hsv_range=((101, 121, 121), (131, 255, 255)),
    )
    path = tmp_path / "user_config.json"
    save_user_config(_config(vitals=vitals, emergency_hp_threshold=0.2), path)
    monkeypatch.setattr(run_bot, "DEFAULT_USER_CONFIG_PATH", path)

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_frame()]),
        blackbox_dir=tmp_path,
    )

    assert runner._perceiver._hp_roi == vitals.hp_roi
    assert runner._arbiter._context.config.safety.emergency_hp_threshold == pytest.approx(0.2)


def test_build_runner_applies_safety_overrides(tmp_path):
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_frame()]),
        vitals=DEFAULT_VITALS,
        config_overrides={
            "safety.potion_hp_threshold": 0.55,
            "safety.emergency_hp_threshold": 0.2,
        },
        blackbox_dir=tmp_path,
    )
    safety = runner._arbiter._context.config.safety
    assert safety.potion_hp_threshold == pytest.approx(0.55)
    assert safety.emergency_hp_threshold == pytest.approx(0.2)


def test_emergency_hp_triggers_p0_estop():
    skills = JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a",
                key="a",
                kind=AttackKind.CENTERED_AOE,
                range_front=100,
                range_back=100,
                range_up=50,
                range_down=50,
                damage_weight=1.0,
                cooldown_sec=1.0,
                cast_lock_sec=0.0,
            ),
        )
    )
    config = BotConfig.advanced("m", skills, {"safety.emergency_hp_threshold": 0.2})
    context = ArbiterContext(
        topology=MapTopology([PlatformNode("p0", 0, 1000, 0, spawn=True)], [], "m"),
        skills=skills,
        config=config,
    )
    snapshot = WorldSnapshot(
        frame_seq=1,
        captured_at=1.0,
        map_id="m",
        world_x=10.0,
        world_y=0.0,
        vx=0.0,
        vy=0.0,
        loc_source="minimap",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=0.1,
        mp_ratio=1.0,
        targets=(),
        player_box=None,
        lie_detect_triggered=False,
        frame_stale=False,
    )

    intent = Arbiter().decide(snapshot, now=1.0, context=context)

    assert intent.intent_type == "emergency_stop"
    assert "紧急阈值" in intent.reason


def test_parser_has_config_ui_and_optional_window_title():
    parser = run_bot._build_arg_parser()
    args = parser.parse_args(["--config-ui"])
    assert args.config_ui is True
    assert args.window_title is None

    plain = parser.parse_args(["--dry-run"])
    assert plain.config_ui is False
    assert plain.window_title is None


def _frame():
    import numpy as np

    return np.full((40, 160, 3), 100, dtype=np.uint8)
