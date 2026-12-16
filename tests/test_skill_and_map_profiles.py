"""默认技能档案与默认地图的结构、字段与标注校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from config.skill_profile import (
    SKILL_STATUS_MEASURED,
    SKILL_STATUS_UNVERIFIED,
    job_profile_from_mapping,
    load_job_profile,
)
from spatial.topology import MapTopology

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = PROJECT_ROOT / "config" / "skills" / "warrior.json"
MAP_PATH = PROJECT_ROOT / "maps" / "default_map.json"


def _skill_document() -> dict:
    return json.loads(SKILL_PATH.read_text(encoding="utf-8"))


# ---------------- 技能档案 ----------------

def test_default_skill_profile_has_three_skills_with_full_geometry():
    profile, statuses = load_job_profile(SKILL_PATH)

    # 实机只有三个攻击键：普通攻击=1、强力攻击=Ctrl、群体攻击=Shift
    assert len(profile.attacks) == 3
    assert [skill.skill_id for skill in profile.attacks] == ["slash", "thrust", "spin"]
    assert {skill.skill_id: skill.key for skill in profile.attacks} == {
        "slash": "1",
        "thrust": "ctrl",
        "spin": "shift",
    }
    for skill in profile.attacks:
        assert skill.range_front > 0.0
        assert skill.range_back >= 0.0
        assert skill.range_up > 0.0
        assert skill.range_down > 0.0
        assert skill.cast_lock_sec >= 0.0
        assert skill.recovery_sec >= 0.0
        assert skill.hitbox_inset >= 0.0
        assert skill.key
    spin = profile.attack("spin")
    assert spin is not None and spin.range_back > 0.0, "只有环绕群攻允许背后射程"


def test_default_skill_profile_is_marked_uncalibrated():
    _profile, statuses = load_job_profile(SKILL_PATH)

    assert statuses
    assert set(statuses.values()) == {SKILL_STATUS_UNVERIFIED}
    assert SKILL_STATUS_MEASURED not in statuses.values()


def test_skill_profile_missing_field_reports_chinese_error():
    document = _skill_document()
    document["skills"][0].pop("recovery_sec")

    with pytest.raises(ValueError, match="recovery_sec"):
        job_profile_from_mapping(document)


def test_skill_profile_rejects_unknown_field_and_bad_kind():
    document = _skill_document()
    document["skills"][0]["range_side"] = 10.0
    with pytest.raises(ValueError, match="未知字段"):
        job_profile_from_mapping(document)

    document = _skill_document()
    document["skills"][0]["kind"] = "full_screen"
    with pytest.raises(ValueError, match="攻击形态非法"):
        job_profile_from_mapping(document)


def test_skill_profile_rejects_disguised_measured_status():
    document = _skill_document()
    document["skills"][0]["calibration_status"] = "已实测"

    with pytest.raises(ValueError, match="标定状态非法"):
        job_profile_from_mapping(document)


def test_skill_profile_rejects_negative_recovery():
    document = _skill_document()
    document["skills"][0]["recovery_sec"] = -0.2

    with pytest.raises(ValueError, match="不得为负"):
        job_profile_from_mapping(document)


def test_missing_skill_file_raises_actionable_error(tmp_path):
    with pytest.raises(ValueError, match="技能档案不存在"):
        load_job_profile(tmp_path / "no_such_job.json")


# ---------------- 默认地图 ----------------

def test_default_map_is_structurally_complete():
    data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    topology = MapTopology.from_json_file(str(MAP_PATH))

    assert topology.map_id == "default"
    assert len(topology.nodes) >= 4, "至少需要上下多层平台"
    ys = [node.y for node in topology.nodes]
    assert max(ys) - min(ys) >= 200.0, "必须同时包含上层与下层平台"
    actions = {edge.action for edge in topology.edges}
    assert "climb_up" in actions, "至少一条爬绳边，且动作名必须是执行器认得的 climb_up"
    assert "portal" in actions, "至少一条传送门边"
    assert "drop_down" in actions, "自动下跳边可推导"

    for node in topology.nodes:
        assert topology.min_cost("p0", node.node_id) is not None, f"{node.node_id} 不可达"

    notes = " ".join(data.get("notes", []))
    assert "未实机标定" in notes, "未标定坐标必须显式标注"
    assert data.get("calibration_source") != SKILL_STATUS_MEASURED
    assert "calibration" not in data, "未实测前不得塞入会误伤定位的假标定"


def test_default_map_rejects_unknown_edge_reference():
    data = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    data["edges"][0]["to_node"] = "p_missing"

    with pytest.raises(ValueError, match="未知平台"):
        MapTopology.from_dict(data)


def test_legacy_climb_action_is_normalized_for_executor():
    data = {
        "map_id": "legacy",
        "nodes": [
            {"node_id": "lower", "x_min": 0.0, "x_max": 100.0, "y": 100.0},
            {"node_id": "upper", "x_min": 0.0, "x_max": 100.0, "y": 0.0},
        ],
        "edges": [
            {
                "edge_id": "e_rope",
                "from_node": "lower",
                "to_node": "upper",
                "action": "climb",
                "trigger_x_min": 40.0,
                "trigger_x_max": 60.0,
                "target_x": 50.0,
            }
        ],
    }

    topology = MapTopology.from_dict(data)

    assert topology.edges[0].action == "climb_up", "历史 climb 必须归一化为执行器的 climb_up"
