"""M3 地图与寻路验证：连通性自检、边类型 schema、override 合并、地图 CLI、
AOE 站位与局部重规划。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pytest

import run_bot
from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import FrameSource
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import DetectionBox, FramePacket, WorldSnapshot
from spatial.positioning import cluster_monsters, select_aoe_station
from spatial.topology import (
    MapTopology,
    PathLatch,
    PlatformNode,
    TopologyEdge,
    apply_override,
)
from tools.calibrate_map import build_map_data
from tools.map_check import main as map_check_main

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MAP_PATH = PROJECT_ROOT / "maps" / "default_map.json"
EXAMPLE_MAP_PATH = PROJECT_ROOT / "maps" / "example_map.json"
OVERRIDE_EXAMPLE_PATH = PROJECT_ROOT / "maps" / "map_override.example.json"


# ---------------- 连通性自检 ----------------

def _codes(report) -> list[str]:
    return [issue.code for issue in report.issues]


def _errors(report) -> list[str]:
    return [issue.code for issue in report.errors]


def test_default_map_passes_connectivity_without_any_issue():
    topology = MapTopology.from_json_file(str(DEFAULT_MAP_PATH))

    report = topology.validate_connectivity()

    assert report.ok is True
    assert report.issues == (), f"默认地图不应有任何问题：{_codes(report)}"
    assert report.spawn_node_id == "p0"
    assert len(report.sccs) == 1, "默认地图必须整体强连通（掉下去还能上来）"
    assert set(report.sccs[0]) == {"p0", "p1", "p2", "p3"}


def test_isolated_node_raises_error():
    topology = MapTopology(
        [
            PlatformNode("p0", 0.0, 100.0, 0.0, spawn=True),
            PlatformNode("p1", 0.0, 100.0, -100.0),
            PlatformNode("p2", 200.0, 300.0, -100.0),
        ],
        [
            _edge("e_up", "p0", "p1", "climb_up", (40.0, 60.0), 50.0),
            _edge("e_drop", "p1", "p0", "drop_down", (40.0, 60.0), 50.0),
        ],
    )

    report = topology.validate_connectivity()

    assert report.ok is False
    assert "ISOLATED_NODE" in _errors(report)
    message = report.format_issues()
    assert "p2" in message and "孤立" in message


def test_decoration_and_spawn_nodes_are_exempt_from_isolated_error():
    decorated = MapTopology(
        [
            PlatformNode("p0", 0.0, 100.0, 0.0, spawn=True),
            PlatformNode("floating_deco", 500.0, 600.0, -100.0, decoration=True),
        ],
        [],
    )
    report = decorated.validate_connectivity()

    assert report.ok is True, _errors(report)
    assert "UNREACHABLE_NODE" in _codes(report), "装饰平台仍应留下不可达 WARNING"

    spawn_only = MapTopology(
        [
            PlatformNode("p0", 0.0, 100.0, 0.0, spawn=True),
            PlatformNode("p1", 200.0, 300.0, -100.0, spawn=True),
        ],
        [],
    )
    report_spawn = spawn_only.validate_connectivity()

    assert report_spawn.ok is True, _errors(report_spawn)
    assert "MULTIPLE_SPAWN" in _codes(report_spawn)


def test_missing_climb_edge_reports_sink_scc_error():
    topology = MapTopology(
        [
            PlatformNode("p_ground", 0.0, 400.0, 0.0, spawn=True),
            PlatformNode("p_top", 0.0, 400.0, -200.0),
        ],
        [_edge("e_up", "p_ground", "p_top", "climb_up", (180.0, 220.0), 200.0)],
    )

    report = topology.validate_connectivity()

    assert report.ok is False
    sink_issues = [issue for issue in report.errors if issue.code == "SINK_SCC"]
    assert len(sink_issues) == 1
    assert "p_top" in sink_issues[0].node_ids
    assert "上不来" in sink_issues[0].message


def test_terminal_sink_scc_downgrades_to_return_warning():
    topology = MapTopology(
        [
            PlatformNode("p_ground", 0.0, 400.0, 0.0, spawn=True),
            PlatformNode("boss_room", 0.0, 400.0, -200.0, terminal=True),
        ],
        [_edge("e_gate", "p_ground", "boss_room", "teleport", (180.0, 220.0), 200.0)],
    )

    report = topology.validate_connectivity()

    assert report.ok is True, _errors(report)
    codes = _codes(report)
    assert "NO_RETURN_NODE" in codes
    assert "UNREACHABLE_NODE" not in codes


def test_unreachable_node_warns_and_empty_map_errors():
    topology = MapTopology(
        [
            PlatformNode("p0", 0.0, 100.0, 0.0, spawn=True),
            PlatformNode("p1", 0.0, 100.0, -100.0),
            PlatformNode("p2", 500.0, 600.0, 0.0),
        ],
        [
            _edge("e_up", "p0", "p1", "climb_up", (40.0, 60.0), 50.0),
            _edge("e_drop", "p1", "p0", "drop_down", (40.0, 60.0), 50.0),
            _edge("e_out", "p0", "p2", "walk", (80.0, 90.0), 520.0),
            _edge("e_back", "p2", "p0", "walk", (520.0, 530.0), 60.0),
        ],
    )
    # p1/p2 均可达且可回，不应有 WARNING；删掉 p1 的回来的边看不可回
    broken = MapTopology(
        [
            PlatformNode("p0", 0.0, 100.0, 0.0, spawn=True),
            PlatformNode("p1", 0.0, 100.0, -100.0),
        ],
        [_edge("e_up", "p0", "p1", "climb_up", (40.0, 60.0), 50.0)],
    )

    assert topology.validate_connectivity().ok is True
    assert "NO_RETURN_NODE" in _codes(broken.validate_connectivity())

    empty = MapTopology([], [])
    empty_report = empty.validate_connectivity()

    assert empty_report.ok is False
    assert _errors(empty_report) == ["MAP_EMPTY"]


# ---------------- 边类型 schema 与旧 JSON 兼容 ----------------

def _edge(
    edge_id: str,
    from_node: str,
    to_node: str,
    action: str,
    trigger: tuple[float, float],
    target_x: float,
    **extra,
) -> TopologyEdge:
    return TopologyEdge(
        edge_id=edge_id,
        from_node=from_node,
        to_node=to_node,
        action=action,
        trigger_x_min=trigger[0],
        trigger_x_max=trigger[1],
        target_x=target_x,
        **extra,
    )


NEW_SCHEMA_DATA = {
    "map_id": "schema",
    "nodes": [
        {"node_id": "p0", "x_min": 0, "x_max": 400, "y": 0, "spawn": True},
        {"node_id": "p1", "x_min": 0, "x_max": 400, "y": -120},
        {"node_id": "p2", "x_min": 420, "x_max": 800, "y": 0},
        {"node_id": "p3", "x_min": 0, "x_max": 400, "y": -240},
    ],
    "edges": [
        {
            "edge_id": "e_jump_up",
            "from_node": "p0",
            "to_node": "p1",
            "action": "jump_up",
            "edge_type": "jump_up",
            "trigger_x_min": 180,
            "trigger_x_max": 220,
            "target_x": 200,
            "takeoff_x": 200.0,
            "exit_y": 0.0,
        },
        {
            "edge_id": "e_walk_off",
            "from_node": "p1",
            "to_node": "p0",
            "action": "walk_off",
            "edge_type": "walk_off",
            "trigger_x_min": 340,
            "trigger_x_max": 360,
            "target_x": 360,
            "takeoff_x": 350.0,
            "land_x": 370.0,
            "exit_y": -120.0,
        },
        {
            "edge_id": "e_jump_across",
            "from_node": "p0",
            "to_node": "p2",
            "action": "jump_across",
            "edge_type": "jump_across",
            "trigger_x_min": 380,
            "trigger_x_max": 400,
            "target_x": 440,
            "takeoff_x": 395.0,
            "land_x": 440.0,
        },
        {
            "edge_id": "e_rope_to_rope",
            "from_node": "p2",
            "to_node": "p0",
            "action": "rope_to_rope",
            "edge_type": "rope_to_rope",
            "trigger_x_min": 500,
            "trigger_x_max": 520,
            "target_x": 500,
        },
        {
            "edge_id": "e_climb",
            "from_node": "p1",
            "to_node": "p3",
            "action": "climb",
            "trigger_x_min": 100,
            "trigger_x_max": 120,
            "target_x": 110,
        },
        {
            "edge_id": "e_teleport",
            "from_node": "p3",
            "to_node": "p1",
            "action": "teleport",
            "trigger_x_min": 10,
            "trigger_x_max": 20,
            "target_x": 15,
        },
        {
            "edge_id": "e_slope",
            "from_node": "p3",
            "to_node": "p0",
            "action": "walk",
            "edge_type": "walk",
            "trigger_x_min": 200,
            "trigger_x_max": 260,
            "target_x": 230,
            "y_min": -240.0,
            "y_max": 0.0,
        },
    ],
}


def test_new_edge_types_and_fields_parse():
    topology = MapTopology.from_dict(NEW_SCHEMA_DATA)
    by_id = {edge.edge_id: edge for edge in topology.edges}

    assert by_id["e_jump_up"].edge_type == "jump_up"
    assert by_id["e_jump_up"].takeoff_x == pytest.approx(200.0)
    assert by_id["e_jump_up"].exit_y == pytest.approx(0.0)
    assert by_id["e_walk_off"].land_x == pytest.approx(370.0)
    assert by_id["e_jump_across"].land_x == pytest.approx(440.0)
    assert by_id["e_rope_to_rope"].edge_type == "rope_to_rope"
    assert by_id["e_climb"].action == "climb_up", "旧 climb 动作必须归一化为 climb_up"
    assert by_id["e_climb"].edge_type == "climb_up"
    assert by_id["e_slope"].is_slope is True
    assert (by_id["e_slope"].y_min, by_id["e_slope"].y_max) == (-240.0, 0.0)

    assert topology.validate_connectivity().ok is True


def test_legacy_json_without_new_fields_still_loads():
    topology = MapTopology.from_json_file(str(EXAMPLE_MAP_PATH))
    by_action = {edge.action for edge in topology.edges}

    assert "climb_up" in by_action
    assert all(edge.edge_type in {"climb_up", "drop_down", "walk", "other"} for edge in topology.edges)
    assert topology.validate_connectivity().ok is True


def test_invalid_edge_schema_raises():
    with pytest.raises(ValueError, match="land_x"):
        TopologyEdge(
            edge_id="bad_jump",
            from_node="p0",
            to_node="p1",
            action="jump_across",
            trigger_x_min=0,
            trigger_x_max=10,
            target_x=5,
        )

    with pytest.raises(ValueError, match="y_max < y_min"):
        TopologyEdge(
            edge_id="bad_slope",
            from_node="p0",
            to_node="p1",
            action="walk",
            trigger_x_min=0,
            trigger_x_max=10,
            target_x=5,
            y_min=10.0,
            y_max=-10.0,
        )

    with pytest.raises(ValueError, match="成对"):
        TopologyEdge(
            edge_id="half_slope",
            from_node="p0",
            to_node="p1",
            action="walk",
            trigger_x_min=0,
            trigger_x_max=10,
            target_x=5,
            y_min=0.0,
        )


# ---------------- override 四步合并 ----------------

BASE_OVERRIDE_MAP = {
    "map_id": "ov",
    "nodes": [
        {"node_id": "p0", "x_min": 0, "x_max": 200, "y": 0, "spawn": True},
        {"node_id": "p1", "x_min": 0, "x_max": 200, "y": -100},
        {"node_id": "p2", "x_min": 0, "x_max": 200, "y": 200},
    ],
    "edges": [
        {
            "edge_id": "e_up",
            "from_node": "p0",
            "to_node": "p1",
            "action": "climb_up",
            "trigger_x_min": 90,
            "trigger_x_max": 110,
            "target_x": 100,
        },
        {
            "edge_id": "e_drop",
            "from_node": "p1",
            "to_node": "p0",
            "action": "drop_down",
            "trigger_x_min": 90,
            "trigger_x_max": 110,
            "target_x": 100,
        },
        {
            "edge_id": "e_down",
            "from_node": "p0",
            "to_node": "p2",
            "action": "drop_down",
            "trigger_x_min": 90,
            "trigger_x_max": 110,
            "target_x": 100,
        },
        {
            "edge_id": "e_back",
            "from_node": "p2",
            "to_node": "p0",
            "action": "climb_up",
            "trigger_x_min": 90,
            "trigger_x_max": 110,
            "target_x": 100,
        },
    ],
}

OVERRIDE = {
    "disable_nodes": ["p2"],
    "disable_edges": ["e_back"],
    "node_overrides": {"p1": {"x_max": 260.0}},
    "edge_overrides": {"e_back": {"base_cost": 9.0}, "e_up": {"base_cost": 1.5}},
    "extra_nodes": [
        {"node_id": "p3", "x_min": 300, "x_max": 400, "y": 0, "pass_through": True}
    ],
    "extra_edges": [
        {
            "edge_id": "e_p0p3",
            "from_node": "p0",
            "to_node": "p3",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 200,
            "target_x": 320,
        },
        {
            "edge_id": "e_p3p0",
            "from_node": "p3",
            "to_node": "p0",
            "action": "walk",
            "trigger_x_min": 300,
            "trigger_x_max": 320,
            "target_x": 180,
        },
        {
            "edge_id": "e_ghost",
            "from_node": "p0",
            "to_node": "not_exist",
            "action": "walk",
            "trigger_x_min": 0,
            "trigger_x_max": 10,
            "target_x": 5,
        },
    ],
}


def test_override_applies_disable_before_patch_before_add(caplog):
    with caplog.at_level(logging.WARNING):
        merged = apply_override(BASE_OVERRIDE_MAP, OVERRIDE, label="test_override")

    node_ids = [node["node_id"] for node in merged["nodes"]]
    edge_ids = [edge["edge_id"] for edge in merged["edges"]]

    assert node_ids == ["p0", "p1", "p3"], "禁用节点 p2 后不能再被补边救回"
    assert "e_down" not in edge_ids and "e_back" not in edge_ids
    assert "e_p0p3" in edge_ids and "e_p3p0" in edge_ids
    assert "e_ghost" not in edge_ids, "补边引用不存在平台必须跳过"
    p1 = next(node for node in merged["nodes"] if node["node_id"] == "p1")
    assert p1["x_max"] == 260.0
    e_up = next(edge for edge in merged["edges"] if edge["edge_id"] == "e_up")
    assert e_up["base_cost"] == 1.5

    messages = [record.getMessage() for record in caplog.records]
    assert any("e_back" in message and "不存在" in message for message in messages)
    assert any("not_exist" in message for message in messages)

    topology = MapTopology.from_dict(merged)
    assert topology.validate_connectivity().ok is True
    assert topology.node("p2") is None
    # 补边耗时按真实距离计算：0.2s 起步刹停 + |320-190|/125px/s
    assert topology.min_cost("p0", "p3") == pytest.approx(1.24)


def test_override_is_deterministic():
    first = apply_override(BASE_OVERRIDE_MAP, OVERRIDE, label="a")
    second = apply_override(BASE_OVERRIDE_MAP, OVERRIDE, label="b")

    assert first == second
    assert BASE_OVERRIDE_MAP["nodes"][2]["node_id"] == "p2", "override 不得改动入参"


def test_map_override_example_file_validates_default_map():
    topology = MapTopology.from_files(str(DEFAULT_MAP_PATH), str(OVERRIDE_EXAMPLE_PATH))

    assert topology.node("p_left_ledge") is not None
    assert topology.node("p_left_ledge").spawn is False
    assert topology.node("p0").spawn is True
    report = topology.validate_connectivity()
    assert report.ok is True, report.format_issues()


# ---------------- 地图 CLI 退出码 ----------------

def test_map_check_cli_returns_zero_for_default_map(capsys):
    assert map_check_main(["--map", str(DEFAULT_MAP_PATH)]) == 0

    assert "连通性自检通过" in capsys.readouterr().out


def test_map_check_cli_returns_one_for_broken_map(tmp_path):
    broken = tmp_path / "broken_map.json"
    broken.write_text(
        json.dumps(
            {
                "map_id": "broken",
                "nodes": [
                    {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0, "spawn": True},
                    {"node_id": "p1", "x_min": 300, "x_max": 400, "y": 0},
                ],
                "edges": [],
            }
        ),
        encoding="utf-8",
    )

    assert map_check_main(["--map", str(broken)]) == 1


def test_map_check_cli_returns_two_for_missing_or_invalid_file(tmp_path):
    missing = tmp_path / "missing.json"
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{not json", encoding="utf-8")

    assert map_check_main(["--map", str(missing)]) == 2
    assert map_check_main(["--map", str(invalid)]) == 2


def test_camera_bounds_prefers_vr_then_calibration():
    """镜头夹取边界必须优先用解包 VR 边界，缺失/非法时才回退标定 bounds。"""

    class _Profile:
        bounds = (-746.0, -237.0, 2687.0, 1034.0)

    class _Calibrator:
        profile = _Profile()

    assert run_bot._resolve_camera_bounds(
        {"camera_bounds": [-661, -151, 2618, 883]}, _Calibrator(), None
    ) == (-661.0, -151.0, 2618.0, 883.0)
    assert run_bot._resolve_camera_bounds({}, _Calibrator(), None) == (
        -746.0,
        -237.0,
        2687.0,
        1034.0,
    )
    assert run_bot._resolve_camera_bounds(
        {"camera_bounds": [1, 2, 3]}, _Calibrator(), None
    ) == (-746.0, -237.0, 2687.0, 1034.0)


# ---------------- run_bot 启动闸门与 override 生效 ----------------

class _FakeSource(FrameSource):
    def __init__(self) -> None:
        self.reads = 0

    def read_frame(self) -> FramePacket:
        self.reads += 1
        image = np.full((16, 16, 3), 128, dtype=np.uint8)
        return FramePacket(self.reads, float(self.reads), image, 16, 16, False)

    def close(self) -> None:
        pass


def _broken_map_data() -> dict:
    return {
        "map_id": "broken",
        "nodes": [
            {"node_id": "p0", "x_min": 0, "x_max": 100, "y": 0, "spawn": True},
            {"node_id": "p1", "x_min": 300, "x_max": 400, "y": 0},
        ],
        "edges": [],
    }


def test_run_bot_blocks_startup_on_connectivity_error(tmp_path):
    map_path = tmp_path / "broken_map.json"
    map_path.write_text(json.dumps(_broken_map_data(), ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError, match="连通性自检失败"):
        run_bot.build_runner(
            dry_run=True,
            frame_source=_FakeSource(),
            map_path=map_path,
            blackbox_dir=tmp_path,
        )


def test_run_bot_applies_sibling_map_override_and_starts(tmp_path):
    map_path = tmp_path / "broken_map.json"
    map_path.write_text(json.dumps(_broken_map_data(), ensure_ascii=False), encoding="utf-8")
    override = {
        "extra_edges": [
            {
                "edge_id": "e_bridge",
                "from_node": "p0",
                "to_node": "p1",
                "action": "walk",
                "trigger_x_min": 80,
                "trigger_x_max": 95,
                "target_x": 320,
                "edge_type": "walk",
            },
            {
                "edge_id": "e_bridge_back",
                "from_node": "p1",
                "to_node": "p0",
                "action": "walk",
                "trigger_x_min": 305,
                "trigger_x_max": 320,
                "target_x": 80,
                "edge_type": "walk",
            },
        ]
    }
    (tmp_path / "map_override.json").write_text(
        json.dumps(override, ensure_ascii=False), encoding="utf-8"
    )

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=_FakeSource(),
        map_path=map_path,
        blackbox_dir=tmp_path,
    )

    topology = runner._arbiter._context.topology
    assert topology.node("p1") is not None
    assert topology.min_cost("p0", "p1") is not None
    assert topology.min_cost("p1", "p0") is not None


# ---------------- 标定工具新 schema ----------------

def test_calibrate_map_outputs_new_schema_and_validates():
    data = build_map_data(
        "demo",
        (500, 300),
        [(0.0, 500.0, 250.0), (100.0, 200.0, 150.0)],
        [(0, 1, 150.0)],
    )

    assert data["schema_version"] == 1
    spawn_nodes = [node["node_id"] for node in data["nodes"] if node.get("spawn")]
    assert spawn_nodes == ["p0"], "最低平台必须自动标记 spawn"
    edge = data["edges"][0]
    assert edge["edge_type"] == "climb_up"
    assert edge["takeoff_x"] == pytest.approx(150.0)
    assert edge["land_x"] == pytest.approx(150.0)
    assert MapTopology.from_dict(data).validate_connectivity().ok is True


# ---------------- AOE 站位 ----------------

def _melee_skill() -> AttackSkillSpec:
    return AttackSkillSpec(
        skill_id="melee_aoe",
        key="a",
        kind=AttackKind.CENTERED_AOE,
        range_front=110.0,
        range_back=110.0,
        range_up=60.0,
        range_down=60.0,
        damage_weight=1.0,
        cooldown_sec=0.9,
        cast_lock_sec=0.2,
    )


def _ranged_skill() -> AttackSkillSpec:
    return AttackSkillSpec(
        skill_id="ranged_aoe",
        key="s",
        kind=AttackKind.FRONT_AOE,
        range_front=320.0,
        range_back=0.0,
        range_up=80.0,
        range_down=80.0,
        damage_weight=1.0,
        cooldown_sec=1.2,
        cast_lock_sec=0.2,
    )


def _platform(x_min: float = 0.0, x_max: float = 1000.0, y: float = 0.0) -> PlatformNode:
    return PlatformNode("p0", x_min, x_max, y)


def test_cluster_monsters_splits_by_floor_and_gap():
    clusters = cluster_monsters(
        [(100.0, 0.0), (140.0, 0.0), (400.0, 0.0), (430.0, 0.0), (120.0, 200.0)]
    )

    assert [cluster.size for cluster in clusters] == [2, 1, 2]
    assert clusters[0].monster_xs == (100.0, 140.0)
    assert clusters[1].y == pytest.approx(200.0)


def test_aoe_station_dense_cluster_covers_all():
    profile = JobSkillProfile(attacks=(_melee_skill(),))
    monsters = [(420.0, 0.0), (440.0, 0.0), (460.0, 0.0), (480.0, 0.0), (500.0, 0.0)]

    station = select_aoe_station(profile, _platform(), monsters, current_x=0.0)

    assert station is not None
    assert station.expected_hits == 5, "密集怪堆必须一次覆盖全部"
    assert station.cluster_size == 5
    assert 0.0 <= station.goal_x <= 1000.0
    assert station.goal_y == pytest.approx(0.0)


def test_aoe_station_dispersed_clusters_pick_single_cluster():
    profile = JobSkillProfile(attacks=(_melee_skill(),))
    monsters = [(100.0, 0.0), (900.0, 0.0)]

    station = select_aoe_station(profile, _platform(), monsters, current_x=500.0)

    assert station is not None
    assert station.expected_hits == 1, "分散怪堆不可能一网打尽，只能挑一堆"
    assert min(abs(station.goal_x - 100.0), abs(station.goal_x - 900.0)) <= 110.0


def test_aoe_station_respects_platform_edge_margin():
    profile = JobSkillProfile(attacks=(_melee_skill(),))
    monsters = [(480.0, 0.0), (495.0, 0.0)]

    station = select_aoe_station(
        profile, _platform(0.0, 500.0), monsters, current_x=0.0, edge_margin=15.0
    )

    assert station is not None
    assert station.expected_hits == 2
    assert station.goal_x <= 500.0 - 15.0, "站位不得贴到悬崖边缘外"
    assert station.goal_x >= 15.0


def test_aoe_station_single_monster_inside_reach():
    profile = JobSkillProfile(attacks=(_melee_skill(),))

    station = select_aoe_station(profile, _platform(), [(300.0, 0.0)], current_x=0.0)

    assert station is not None
    assert station.expected_hits == 1
    assert abs(station.goal_x - 300.0) <= 110.0


def test_aoe_station_supports_melee_and_ranged_reach():
    monsters = [(700.0, 0.0)]
    melee = JobSkillProfile(attacks=(_melee_skill(),))
    ranged = JobSkillProfile(attacks=(_ranged_skill(),))

    melee_station = select_aoe_station(melee, _platform(), monsters, current_x=100.0)
    ranged_station = select_aoe_station(ranged, _platform(), monsters, current_x=100.0)

    assert melee_station is not None and ranged_station is not None
    assert melee_station.expected_hits == 1
    assert ranged_station.expected_hits == 1
    assert melee_station.goal_x >= 700.0 - 110.0
    assert ranged_station.goal_x >= 700.0 - 320.0
    assert ranged_station.goal_x < melee_station.goal_x, "远程技能应能在更远处开打"


def test_aoe_station_ignores_monsters_on_other_floor():
    profile = JobSkillProfile(attacks=(_melee_skill(),))

    station = select_aoe_station(profile, _platform(), [(300.0, -400.0)], current_x=0.0)

    assert station is None, "别的楼层上的怪不能隔着地板算命中"


def test_aoe_station_accepts_slope_monster_within_height_range():
    profile = JobSkillProfile(attacks=(_melee_skill(),))
    slope = PlatformNode(
        "slope",
        -500.0,
        800.0,
        532.5,
        y_min=437.0,
        y_max=677.0,
    )

    station = select_aoe_station(profile, slope, [(100.0, 450.0)], current_x=-100.0)

    assert station is not None, "斜坡高度区间内的怪必须能算出 AOE 站位"
    assert station.expected_hits == 1


def test_arbiter_navigates_to_aoe_station_when_out_of_reach():
    topology = MapTopology.from_dict(
        {
            "map_id": "aoe_map",
            "nodes": [
                {"node_id": "p0", "x_min": 0.0, "x_max": 1000.0, "y": 0.0, "spawn": True}
            ],
            "edges": [],
        }
    )
    skills = JobSkillProfile(attacks=(_melee_skill(),))
    config = BotConfig.advanced(
        "aoe_map",
        skills,
        overrides={
            "fatigue.energy_drain_per_sec": 0.0,
            "humanize.idle_pause_probability": 0.0,
        },
    )
    context = ArbiterContext(topology=topology, skills=skills, config=config)
    snapshot = _snapshot(monsters=((400.0, 0.0),), world=(50.0, 0.0))

    intent = Arbiter().decide(snapshot, now=0.0, context=context)

    assert intent.intent_type == "navigate"
    assert intent.target_y == pytest.approx(0.0)
    assert intent.target_x is not None
    assert intent.target_x + 110.0 >= 450.0, "AOE 目标点必须进入技能射程"
    assert intent.target_x < 450.0, "不应贴脸站到怪物脚下"


# ---------------- 局部重规划 ----------------

LOCAL_TOPOLOGY = {
    "map_id": "local",
    "nodes": [
        {"node_id": "p_bottom", "x_min": 0, "x_max": 200, "y": 0, "spawn": True},
        {"node_id": "p_upper", "x_min": 240, "x_max": 400, "y": -50},
        {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
    ],
    "edges": [
        {
            "edge_id": "e_direct",
            "from_node": "p_bottom",
            "to_node": "p_upper",
            "action": "climb_up",
            "trigger_x_min": 150,
            "trigger_x_max": 160,
            "target_x": 260,
        },
        {
            "edge_id": "e_bridge",
            "from_node": "p_bottom",
            "to_node": "p_right",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 190,
            "target_x": 460,
        },
        {
            "edge_id": "e_up_right",
            "from_node": "p_right",
            "to_node": "p_upper",
            "action": "climb_up",
            "trigger_x_min": 550,
            "trigger_x_max": 560,
            "target_x": 380,
        },
        {
            "edge_id": "e_to_bottom",
            "from_node": "p_upper",
            "to_node": "p_bottom",
            "action": "drop_down",
            "trigger_x_min": 300,
            "trigger_x_max": 310,
            "target_x": 100,
        },
    ],
}


def _local_topology() -> MapTopology:
    return MapTopology.from_dict(LOCAL_TOPOLOGY)


def _edge_by_id(topology: MapTopology, edge_id: str):
    for edge in topology.edges:
        if edge.edge_id == edge_id:
            return edge
    raise AssertionError(f"缺少边 {edge_id}")


def test_path_latch_reset_clears_goal_and_path():
    topology = _local_topology()
    latch = PathLatch()
    latch.update(
        "p_upper",
        [_edge_by_id(topology, "e_direct")],
        frozenset(),
        now=0.0,
        goal_xy=(300.0, -50.0),
    )

    latch.reset()

    assert latch.locked_goal is None
    assert latch.locked_path is None
    assert latch.locked_goal_xy is None


def test_latch_rebase_after_landing_on_wrong_platform():
    topology = _local_topology()
    latch = PathLatch(lock_duration_sec=0.6)
    intended = [_edge_by_id(topology, "e_bridge"), _edge_by_id(topology, "e_up_right")]
    latch.update("p_upper", intended, frozenset(), now=0.0, goal_xy=(320.0, -50.0))

    # 下跳落错台：本当在 p_bottom，实际落在 p_right
    rebased = latch.rebase(topology, current_x=520.0, current_y=0.0, now=0.1)

    assert rebased is not None
    assert [edge.edge_id for edge in rebased] == ["e_up_right"]
    assert [edge.edge_id for edge in latch.locked_path] == ["e_up_right"]
    assert latch.locked_goal == "p_upper", "局部重规划不得更换目标"
    assert latch.locked_goal_xy == (320.0, -50.0), "原目标点必须保留"


def test_latch_rebase_skips_blacklisted_edge():
    topology = _local_topology()
    latch = PathLatch(lock_duration_sec=0.6)
    latch.update(
        "p_upper",
        [_edge_by_id(topology, "e_bridge"), _edge_by_id(topology, "e_up_right")],
        frozenset(),
        now=0.0,
        goal_xy=(320.0, -50.0),
    )

    rebased = latch.rebase(
        topology, current_x=20.0, current_y=0.0, blocked_edges=frozenset({"e_direct"}), now=0.1
    )

    assert rebased is not None
    assert [edge.edge_id for edge in rebased] == ["e_bridge", "e_up_right"]


def test_latch_rebase_returns_none_when_goal_unreachable(caplog):
    topology = _local_topology()
    latch = PathLatch()
    latch.update(
        "p_upper",
        [_edge_by_id(topology, "e_direct")],
        frozenset(),
        now=0.0,
        goal_xy=(320.0, -50.0),
    )

    with caplog.at_level(logging.WARNING):
        rebased = latch.rebase(
            topology,
            current_x=20.0,
            current_y=0.0,
            blocked_edges=frozenset({"e_direct", "e_bridge", "e_up_right"}),
            now=0.1,
        )

    assert rebased is None
    assert latch.locked_path is None
    assert latch.locked_goal == "p_upper", "目标不可达也不能丢弃原任务链"
    assert any("局部重规划失败" in record.getMessage() for record in caplog.records)


def test_latch_rebase_without_locked_goal_returns_none():
    latch = PathLatch()

    assert latch.rebase(_local_topology(), 20.0, 0.0, frozenset(), now=0.0) is None


def test_arbiter_replans_locally_after_landing_on_wrong_platform():
    topology = _local_topology()
    skills = JobSkillProfile(attacks=(_melee_skill(),))
    config = BotConfig.advanced(
        "local",
        skills,
        overrides={
            "fatigue.energy_drain_per_sec": 0.0,
            "humanize.idle_pause_probability": 0.0,
        },
    )
    latch = PathLatch(lock_duration_sec=0.6)
    stale = [_edge_by_id(topology, "e_direct")]
    latch.update("p_upper", stale, frozenset(), now=0.0, goal_xy=(320.0, -50.0))
    context = ArbiterContext(
        topology=topology,
        skills=skills,
        config=config,
        latch=latch,
        goal_x=320.0,
        goal_y=-50.0,
    )
    # 下跳落错台：原路径首边 e_direct 从 p_bottom 起步，人却站在 p_right
    snapshot = _snapshot(world=(520.0, 0.0), map_id="local")

    intent = Arbiter().decide(snapshot, now=0.1, context=context)

    assert intent.intent_type == "navigate"
    assert intent.target_id == "e_up_right", "必须从落错后的 p_right 局部重算路径"
    assert intent.target_x == pytest.approx(555.0)
    assert latch.locked_goal == "p_upper", "原目标不变，任务链不重启"
    assert [edge.edge_id for edge in latch.locked_path] == ["e_up_right"]


# ---------------- 测试辅助 ----------------

def _snapshot(
    monsters: tuple[tuple[float, float], ...] = (),
    world: tuple[float, float] = (50.0, 0.0),
    map_id: str = "aoe_map",
) -> WorldSnapshot:
    player = DetectionBox("player", 100, 100, 120, 140, 0.9, "test")
    targets: list[DetectionBox] = [player]
    for dx, dy in monsters:
        cx, cy = 110.0 + dx, 120.0 - dy
        targets.append(DetectionBox("monster", cx - 8, cy - 10, cx + 8, cy + 10, 0.8, "test"))
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=map_id,
        world_x=world[0],
        world_y=world[1],
        vx=0.0,
        vy=0.0,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=1.0,
        mp_ratio=1.0,
        targets=tuple(targets),
        player_box=player,
        lie_detect_triggered=False,
        frame_stale=False,
    )
