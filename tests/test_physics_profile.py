"""物理档案 schema、加载、非法值与缺字段降级验证。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config.physics_profile import (
    DEFAULT_OBS_LAG_SEC,
    PHYSICS_FIELD_NAMES,
    PHYSICS_SCHEMA,
    SCHEMA_VERSION,
    SOURCE_BUILTIN,
    SOURCE_MEASURED,
    PhysicsProfile,
    default_physics_profile,
    dump_physics_profile,
    load_physics_profile,
    physics_profile_from_mapping,
    write_physics_profile,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SHIPPED_PROFILE = PROJECT_ROOT / "config" / "physics_profile.json"


def _valid_document() -> dict:
    return json.loads(json.dumps(dump_physics_profile(default_physics_profile())))


def test_shipped_profile_has_all_fields_with_unit_range_and_source():
    profile = load_physics_profile(SHIPPED_PROFILE)

    assert profile.schema_version == SCHEMA_VERSION
    assert profile.degraded_fields == (), "随仓库发布的档案不得缺字段"
    raw = json.loads(SHIPPED_PROFILE.read_text(encoding="utf-8"))
    assert raw["schema_version"] == SCHEMA_VERSION

    for spec in PHYSICS_SCHEMA:
        entry = raw["fields"][spec.name]
        assert entry["unit"] == spec.unit
        assert entry["range"] == [spec.minimum, spec.maximum]
        assert entry["source"] in {SOURCE_BUILTIN, SOURCE_MEASURED}
        assert spec.minimum <= profile.values[spec.name] <= spec.maximum


def test_shipped_profile_uses_mac_v83_motion_values():
    profile = load_physics_profile(SHIPPED_PROFILE)

    assert profile.max_speed == pytest.approx(125.0)
    assert profile.push_accel == pytest.approx(1400.0)
    assert profile.drag_accel == pytest.approx(800.0)
    assert profile.jump_speed == pytest.approx(555.0)
    assert profile.gravity == pytest.approx(2000.0)
    assert profile.climb_speed == pytest.approx(110.0)
    for name in (
        "max_speed",
        "push_accel",
        "drag_accel",
        "jump_speed",
        "gravity",
        "climb_speed",
    ):
        assert profile.source(name) == SOURCE_MEASURED


def test_default_profile_matches_schema_estimates():
    profile = default_physics_profile()

    assert tuple(profile.values) == PHYSICS_FIELD_NAMES
    for spec in PHYSICS_SCHEMA:
        assert profile.values[spec.name] == pytest.approx(spec.default)
        assert profile.sources[spec.name] == SOURCE_BUILTIN
    assert profile.obs_lag == pytest.approx(DEFAULT_OBS_LAG_SEC)
    assert profile.measured_fields() == ()


def test_out_of_range_value_reports_chinese_error():
    document = _valid_document()
    document["fields"]["max_speed"]["value"] = -5.0

    with pytest.raises(ValueError, match="max_speed") as excinfo:
        physics_profile_from_mapping(document)
    assert "范围" in str(excinfo.value)


def test_non_numeric_and_bool_values_rejected():
    document = _valid_document()
    document["fields"]["obs_lag"]["value"] = "很快"
    with pytest.raises(ValueError, match="必须是数字"):
        physics_profile_from_mapping(document)

    document = _valid_document()
    document["fields"]["obs_lag"]["value"] = True
    with pytest.raises(ValueError, match="必须是数字"):
        physics_profile_from_mapping(document)

    document = _valid_document()
    document["fields"]["obs_lag"]["value"] = float("inf")
    with pytest.raises(ValueError, match="有限数字"):
        physics_profile_from_mapping(document)


def test_unknown_field_and_illegal_source_rejected():
    document = _valid_document()
    document["fields"]["fly_speed"] = {"value": 1.0, "source": SOURCE_BUILTIN}
    with pytest.raises(ValueError, match="未知物理字段"):
        physics_profile_from_mapping(document)

    document = _valid_document()
    document["fields"]["max_speed"]["source"] = "猜的"
    with pytest.raises(ValueError, match="来源非法"):
        physics_profile_from_mapping(document)


def test_unit_and_range_mismatch_rejected():
    document = _valid_document()
    document["fields"]["obs_lag"]["unit"] = "毫秒"
    with pytest.raises(ValueError, match="单位不匹配"):
        physics_profile_from_mapping(document)

    document = _valid_document()
    document["fields"]["obs_lag"]["range"] = [0.0, 0.5]
    with pytest.raises(ValueError, match="range 与 schema 不一致"):
        physics_profile_from_mapping(document)


def test_schema_version_mismatch_rejected():
    document = _valid_document()
    document["schema_version"] = SCHEMA_VERSION + 1
    with pytest.raises(ValueError, match="schema_version 不兼容"):
        physics_profile_from_mapping(document)

    document = _valid_document()
    document.pop("schema_version")
    with pytest.raises(ValueError, match="缺少 schema_version"):
        physics_profile_from_mapping(document)


def test_missing_field_degrades_to_estimate_with_warning():
    document = _valid_document()
    document["fields"].pop("obs_lag")
    warnings: list[str] = []

    profile = physics_profile_from_mapping(document, warn=warnings.append)

    assert profile.obs_lag == pytest.approx(DEFAULT_OBS_LAG_SEC)
    assert profile.sources["obs_lag"] == SOURCE_BUILTIN
    assert profile.degraded_fields == ("obs_lag",)
    assert any("obs_lag" in message and "降级" in message for message in warnings)


def test_missing_value_degrades_with_warning():
    document = _valid_document()
    document["fields"]["feet_offset"].pop("value")
    warnings: list[str] = []

    profile = physics_profile_from_mapping(document, warn=warnings.append)

    assert profile.feet_offset == pytest.approx(0.0)
    assert profile.degraded_fields == ("feet_offset",)
    assert any("feet_offset" in message for message in warnings)


def test_missing_file_degrades_with_actionable_hint(tmp_path):
    warnings: list[str] = []
    missing = tmp_path / "physics_profile.json"

    profile = load_physics_profile(missing, warn=warnings.append)

    assert profile.measured_fields() == ()
    assert any(str(missing) in message for message in warnings)
    assert any("calibrate_physics.py" in message for message in warnings)


def test_broken_json_reports_chinese_error(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ValueError, match="JSON 解析失败"):
        load_physics_profile(path, warn=lambda _message: None)


def test_write_and_reload_preserves_measured_sources(tmp_path):
    base = default_physics_profile()
    values = dict(base.values)
    sources = dict(base.sources)
    values["max_speed"] = 312.5
    sources["max_speed"] = SOURCE_MEASURED
    profile = physics_profile_from_mapping(
        dump_physics_profile(
            PhysicsProfile(
                schema_version=base.schema_version,
                values=values,
                sources=sources,
                degraded_fields=base.degraded_fields,
            )
        )
    )

    written = write_physics_profile(profile, tmp_path / "physics_profile.json")
    reloaded = load_physics_profile(written)

    assert reloaded.max_speed == pytest.approx(312.5)
    assert reloaded.source("max_speed") == SOURCE_MEASURED
    assert reloaded.measured_fields() == ("max_speed",)
    assert reloaded.degraded_fields == ()
