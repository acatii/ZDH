"""跨地图通用动作记忆与单图边参数微调的单元测试。

覆盖：几何分桶一致性、样本门槛、EMA 与硬限幅、原子读写与损坏容错、
单图记忆 v1→v2 兼容，以及「A 图学到 → B 图首帧带入」的跨图迁移。
"""

from __future__ import annotations

import json
import logging
import types
from pathlib import Path

import pytest

from arbiter.arbiter import Arbiter
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import WorldSnapshot
from runtime.runner import BotRunner
from spatial.memory import MEMORY_SCHEMA_VERSION, DEFAULT_EDGE_PENALTY_MAX_SEC, MapExperienceMemory
from spatial.motion_memory import (
    MOTION_PENALTY_FULL_SAMPLES,
    MOTION_SCHEMA_VERSION,
    MotionPriorMemory,
    edge_geometry_key,
)
from spatial.topology import MapTopology, TourWaypoint

MAP_A = "101000000"
MAP_B = "202000000"


def _skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a",
                key="a",
                kind=AttackKind.FRONT_AOE,
                range_front=120.0,
                range_back=0.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=1.0,
                cooldown_sec=0.8,
                cast_lock_sec=0.2,
                can_hold=True,
            ),
        )
    )


def _climb_topology(
    map_id: str,
    *,
    trigger_x: float,
    rope_x: float,
    base_x_min: float,
    base_x_max: float,
    base_y: float = -1650.0,
    top_y: float = -1934.0,
) -> MapTopology:
    return MapTopology.from_dict(
        {
            "map_id": map_id,
            "nodes": [
                {
                    "node_id": "base",
                    "x_min": base_x_min,
                    "x_max": base_x_max,
                    "y": base_y,
                    "segments": [[base_x_min, base_y, base_x_max, base_y]],
                },
                {
                    "node_id": "top",
                    "x_min": base_x_min,
                    "x_max": base_x_max,
                    "y": top_y,
                    "segments": [[base_x_min, top_y, base_x_max, top_y]],
                },
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": trigger_x - 6,
                    "trigger_x_max": trigger_x + 6,
                    "target_x": trigger_x,
                    "takeoff_x": trigger_x + 13,
                    "land_x": rope_x,
                    "exit_y": base_y,
                    "land_y": top_y,
                }
            ],
        }
    )


def _snapshot(world: tuple[float, float]) -> WorldSnapshot:
    return WorldSnapshot(
        frame_seq=0,
        captured_at=0.0,
        map_id=MAP_A,
        world_x=world[0],
        world_y=world[1],
        vx=0.0,
        vy=0.0,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=1.0,
        mp_ratio=1.0,
        targets=(),
        player_box=None,
        lie_detect_triggered=False,
        frame_stale=False,
    )


def _context(topology: MapTopology, memory=None, motion=None):
    from arbiter.arbiter import ArbiterContext

    return ArbiterContext(
        topology=topology,
        skills=_skills(),
        config=BotConfig.standard(topology.map_id, _skills()),
        memory=memory,
        motion_memory=motion,
        tour_mode=True,
    )


# ---------------- 几何分桶 ----------------


def test_edge_geometry_key_uses_geometry_not_map_or_edge_id():
    """不同地图、不同边 id，只要几何同量级就必须落进同一个桶。"""
    topo_a = _climb_topology(
        MAP_A, trigger_x=675.0, rope_x=722.0, base_x_min=660.0, base_x_max=960.0
    )
    topo_b = _climb_topology(
        MAP_B, trigger_x=1000.0, rope_x=1047.0, base_x_min=985.0, base_x_max=1285.0
    )
    edge_a = topo_a.edge("climb_base_top")
    edge_b = topo_b.edge("climb_base_top")
    assert edge_a is not None and edge_b is not None
    key_a = edge_geometry_key(edge_a, topo_a.node("base"), topo_a.node("top"))
    key_b = edge_geometry_key(edge_b, topo_b.node("base"), topo_b.node("top"))
    assert key_a == key_b
    assert key_a.startswith("climb_up|dx=")
    assert "edge=mid" in key_a

    # 绳底压边沿（<24px）与远离边沿（>64px）必须分到不同桶
    tight = _climb_topology(
        MAP_B, trigger_x=1000.0, rope_x=1004.0, base_x_min=985.0, base_x_max=1285.0
    )
    safe = _climb_topology(
        MAP_B, trigger_x=1000.0, rope_x=1200.0, base_x_min=985.0, base_x_max=1285.0
    )
    tight_edge = tight.edge("climb_base_top")
    safe_edge = safe.edge("climb_base_top")
    assert tight_edge is not None and safe_edge is not None
    assert "edge=tight" in edge_geometry_key(tight_edge, tight.node("base"))
    assert "edge=safe" in edge_geometry_key(safe_edge, safe.node("base"))


def test_edge_geometry_key_covers_jump_actions():
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_A,
            "nodes": [
                {"node_id": "low", "x_min": 0, "x_max": 400, "y": 0.0, "segments": [[0, 0, 400, 0]]},
                {"node_id": "high", "x_min": 0, "x_max": 400, "y": -80.0, "segments": [[0, -80, 400, -80]]},
                {"node_id": "far", "x_min": 600, "x_max": 900, "y": -80.0, "segments": [[600, -80, 900, -80]]},
            ],
            "edges": [
                {
                    "edge_id": "up",
                    "from_node": "low",
                    "to_node": "high",
                    "action": "jump_up",
                    "edge_type": "jump_up",
                    "trigger_x_min": 94,
                    "trigger_x_max": 106,
                    "target_x": 100,
                    "takeoff_x": 100,
                    "land_x": 140,
                    "exit_y": 0.0,
                    "land_y": -80.0,
                },
                {
                    "edge_id": "across",
                    "from_node": "low",
                    "to_node": "far",
                    "action": "jump_across",
                    "edge_type": "jump_across",
                    "trigger_x_min": 294,
                    "trigger_x_max": 306,
                    "target_x": 300,
                    "takeoff_x": 300,
                    "land_x": 640,
                    "exit_y": 0.0,
                    "land_y": -80.0,
                },
            ],
        }
    )
    up = topology.edge("up")
    across = topology.edge("across")
    assert up is not None and across is not None
    up_key = edge_geometry_key(up, topology.node("low"), topology.node("high"))
    across_key = edge_geometry_key(across, topology.node("low"), topology.node("far"))
    assert up_key.startswith("jump_up|dx=")
    assert "dy=" in up_key
    assert across_key.startswith("jump_across|gap=")


# ---------------- 门槛 / EMA / 限幅 ----------------


def test_motion_memory_sample_gate_and_beta_smoothing():
    memory = MotionPriorMemory()
    event = {"result": "success", "release_lead": 20.0}
    memory.record("climb_up|dx=48|edge=mid|h=256", event)
    memory.record("climb_up|dx=48|edge=mid|h=256", event)
    assert memory.lookup("climb_up|dx=48|edge=mid|h=256") is None, "样本不足 3 次不得生效"
    assert memory.penalty("climb_up|dx=48|edge=mid|h=256") == 0.0

    memory.record("climb_up|dx=48|edge=mid|h=256", {"result": "fail"})
    prior = memory.lookup("climb_up|dx=48|edge=mid|h=256")
    assert prior is not None
    assert prior["attempts"] == 3
    assert principle_close(prior["success_rate"], (2 + 1) / (3 + 2))


def principle_close(left: float, right: float, tol: float = 1e-9) -> bool:
    return abs(left - right) <= tol


def test_motion_memory_clamps_params_and_uses_ema():
    memory = MotionPriorMemory(ema_alpha=0.3)
    key = "climb_up|dx=48|edge=tight|h=256"
    memory.record(key, {"result": "success", "release_lead": 999.0, "trigger_x_offset": -999.0})
    stats = memory.lookup(key, min_samples=1)
    assert stats is not None
    assert stats["release_lead"] == 32.0, "提前收键必须被裁剪到 32px 上限"
    assert stats["trigger_x_offset"] == -48.0, "触发点偏移必须被裁剪到 ±48px"

    memory.record(key, {"result": "success", "release_lead": 0.0, "trigger_x_offset": 0.0})
    stats = memory.lookup(key, min_samples=1)
    assert stats is not None
    assert principle_close(stats["release_lead"], 0.7 * 32.0)
    assert principle_close(stats["trigger_x_offset"], 0.7 * -48.0)


def test_climb_geometry_key_splits_dangling_rope_classes():
    """绳底在平台内 / 贴平台外侧悬空 / 远距悬空必须落进三个不同桶。"""
    inside = _climb_topology(
        MAP_A, trigger_x=390.0, rope_x=390.0, base_x_min=0.0, base_x_max=400.0
    )
    near = _climb_topology(
        MAP_A, trigger_x=415.0, rope_x=415.0, base_x_min=0.0, base_x_max=400.0
    )
    far = _climb_topology(
        MAP_A, trigger_x=445.0, rope_x=445.0, base_x_min=0.0, base_x_max=400.0
    )
    for topology, expected in (
        (inside, "tight"),
        (near, "off_near"),
        (far, "off_far"),
    ):
        edge = topology.edge("climb_base_top")
        assert edge is not None
        key = edge_geometry_key(edge, topology.node("base"), topology.node("top"))
        assert f"edge={expected}" in key, key
    assert "edge=tight" not in edge_geometry_key(
        near.edge("climb_base_top"), near.node("base"), near.node("top")
    )


def test_motion_memory_atomic_save_and_corrupt_fallback(tmp_path: Path, caplog):
    path = tmp_path / "logs" / "memory" / "global_motion_memory.json"
    memory = MotionPriorMemory()
    memory.record("jump_up|dx=48|dy=5", {"result": "fail"})
    memory.save(path)
    assert path.is_file()
    assert not (tmp_path / "logs" / "memory" / "global_motion_memory.json.tmp").exists()

    loaded = MotionPriorMemory.load(path)
    assert loaded.buckets == memory.buckets
    assert loaded.to_dict()["schema_version"] == MOTION_SCHEMA_VERSION

    path.write_text("{ 这不是合法 JSON", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="spatial.motion_memory"):
        recovered = MotionPriorMemory.load_or_empty(path)
    assert recovered.buckets == ()
    assert any("加载失败" in record.message for record in caplog.records)

    missing = MotionPriorMemory.load_or_empty(tmp_path / "nope.json")
    assert missing.buckets == ()


# ---------------- 单图记忆 v1 → v2 兼容 ----------------


def test_map_memory_loads_v1_json_and_upgrades_to_v2(tmp_path: Path):
    payload = {
        "schema_version": 1,
        "map_id": MAP_A,
        "bin_width": 100.0,
        "ema_alpha": 0.3,
        "zones": [],
        "platforms": {},
        "edges": {"climb_a_b": {"success": 2, "fail": 0, "measured_land_x": 722.0}},
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    memory = MapExperienceMemory.load(path, expected_map_id=MAP_A)
    params = memory.edge_params("climb_a_b")
    assert params["trigger_x_offset"] == 0.0
    assert params["release_lead"] == 0.0
    assert params["measured_land_x"] == 722.0
    assert memory.edge_success_rate("climb_a_b") == 1.0
    assert not memory.edge_samples("unknown") >= 2

    memory.save(path)
    upgraded = json.loads(path.read_text(encoding="utf-8"))
    assert upgraded["schema_version"] == MEMORY_SCHEMA_VERSION
    edge = upgraded["edges"]["climb_a_b"]
    for key in ("action", "trigger_x_offset", "release_lead", "geom_key", "updated_at"):
        assert key in edge


def test_map_memory_edge_success_rate_needs_two_samples():
    memory = MapExperienceMemory()
    memory.record_edge_event({"edge_id": "e1", "result": "success"})
    assert memory.edge_success_rate("e1") is None
    memory.record_edge_event({"edge_id": "e1", "result": "fail"})
    assert memory.edge_success_rate("e1") == 0.5


# ---------------- 跨图迁移 ----------------


def test_cross_map_climb_prior_applied_on_first_attempt(tmp_path: Path):
    """A 图学到贴边绳的提前收键与触发点偏移后，B 图首帧就该带入，且 B 图实测能覆盖。"""
    topo_a = _climb_topology(
        MAP_A, trigger_x=675.0, rope_x=722.0, base_x_min=660.0, base_x_max=960.0
    )
    edge_a = topo_a.edge("climb_base_top")
    assert edge_a is not None
    geom = edge_geometry_key(edge_a, topo_a.node("base"), topo_a.node("top"))

    motion = MotionPriorMemory()
    for _ in range(3):
        motion.record(
            geom,
            {
                "result": "success",
                "release_lead": 24.0,
                "trigger_x_offset": 16.0,
            },
        )
    path = tmp_path / "global_motion_memory.json"
    motion.save(path)
    reloaded = MotionPriorMemory.load(path)

    topo_b = _climb_topology(
        MAP_B, trigger_x=1000.0, rope_x=1047.0, base_x_min=985.0, base_x_max=1285.0
    )
    edge_b = topo_b.edge("climb_base_top")
    assert edge_b is not None
    ctx = _context(topo_b, motion=reloaded)
    arbiter = Arbiter()
    arbiter.bind(ctx)
    waypoint = TourWaypoint(
        "base", 1016.0, -1650.0, "边 climb_base_top", edge_id="climb_base_top"
    )
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(topo_b)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint

    intent = arbiter._tour_start_edge(
        edge_b,
        _snapshot((1016.0, -1650.0)),
        topo_b.node("base"),
        waypoint,
        arbiter._latch,
        1.0,
        ctx=ctx,
    )
    assert intent.target_x == 1016.0, "触发点应叠加跨图先验的 +16px 偏移"
    assert arbiter._tour_climb_release_lead.get("climb_base_top") == 24.0
    assert intent.debug_meta.get("climb_release_lead") == 24.0

    # B 图自己攒够 2 次实测后，单图记忆优先于跨图先验
    memory_b = MapExperienceMemory(map_id=MAP_B)
    for _ in range(2):
        memory_b.record_edge_event(
            {
                "edge_id": "climb_base_top",
                "result": "success",
                "trigger_x_offset": -8.0,
                "release_lead": 0.0,
            }
        )
    ctx_b = _context(topo_b, memory=memory_b, motion=reloaded)
    arbiter_b = Arbiter()
    arbiter_b.bind(ctx_b)
    arbiter_b._tour_waypoints = (waypoint,)
    arbiter_b._tour_topology_id = id(topo_b)
    arbiter_b._tour_index = 0
    arbiter_b._tour_goal = waypoint
    intent_b = arbiter_b._tour_start_edge(
        edge_b,
        _snapshot((992.0, -1650.0)),
        topo_b.node("base"),
        waypoint,
        arbiter_b._latch,
        1.0,
        ctx=ctx_b,
    )
    assert intent_b.target_x == 992.0, "单图实测（-8px）必须覆盖跨图先验（+16px）"
    assert arbiter_b._tour_climb_release_lead.get("climb_base_top") is None


def test_legacy_v1_edge_record_does_not_shadow_motion_prior():
    """v1 老记录只有成败计数（参数是补出来的 0.0），不得盖住跨图几何先验。"""
    topo = _climb_topology(
        MAP_A, trigger_x=675.0, rope_x=722.0, base_x_min=660.0, base_x_max=960.0
    )
    edge = topo.edge("climb_base_top")
    assert edge is not None
    geom = edge_geometry_key(edge, topo.node("base"), topo.node("top"))

    legacy = MapExperienceMemory.from_dict(
        {
            "map_id": MAP_A,
            "schema_version": 1,
            "edges": {
                "climb_base_top": {
                    "success": 2,
                    "fail": 1,
                    "measured_land_x": 700.0,
                    "measured_land_y": -1934.0,
                }
            },
        }
    )
    assert legacy.edge_samples("climb_base_top") == 3
    assert legacy.edge_param_prior("climb_base_top") is None, "v1 记录不得被当成学到过参数"
    # 兼容：默认值查询仍然可用，不抛错
    assert legacy.edge_params("climb_base_top")["trigger_x_offset"] == 0.0

    motion = MotionPriorMemory()
    for _ in range(3):
        motion.record(geom, {"result": "success", "release_lead": 24.0, "trigger_x_offset": 16.0})

    arbiter = Arbiter()
    ctx = _context(topo, memory=legacy, motion=motion)
    arbiter.bind(ctx)
    prior = arbiter._resolve_edge_prior(ctx, edge)
    assert prior.source == "motion_memory", "单图只有 v1 计数时必须落到跨图先验"
    assert prior.trigger_x_offset == 16.0
    assert prior.release_lead == 24.0

    upgraded = MapExperienceMemory.from_dict(legacy.to_dict())
    upgraded.record_edge_event(
        {
            "edge_id": "climb_base_top",
            "result": "fail",
            "trigger_x_offset": -8.0,
            "release_lead": 12.0,
        }
    )
    assert upgraded.edge_param_prior("climb_base_top") is not None
    params = upgraded.edge_params("climb_base_top")
    assert params["trigger_x_offset"] == -8.0, "首条实测参数不能被 v1 占位的 0.0 稀释"
    assert params["release_lead"] == 12.0
    assert arbiter._resolve_edge_prior(_context(topo, memory=upgraded, motion=motion), edge).source == (
        "map_memory"
    )


def test_trigger_offset_prior_is_clamped_into_platform_range():
    topo = _climb_topology(
        MAP_A, trigger_x=675.0, rope_x=722.0, base_x_min=660.0, base_x_max=960.0
    )
    edge = topo.edge("climb_base_top")
    assert edge is not None
    memory = MapExperienceMemory(map_id=MAP_A)
    for _ in range(2):
        memory.record_edge_event(
            {"edge_id": "climb_base_top", "result": "fail", "trigger_x_offset": 48.0}
        )
    # 把触发点压到平台右端附近，先验 +48 必须被夹回 x_max
    narrow = MapTopology.from_dict(
        {
            "map_id": MAP_A,
            "nodes": [
                {"node_id": "base", "x_min": 660, "x_max": 690, "y": -1650.0, "segments": [[660, -1650, 690, -1650]]},
                {"node_id": "top", "x_min": 660, "x_max": 960, "y": -1934.0, "segments": [[660, -1934, 960, -1934]]},
            ],
            "edges": [
                {
                    "edge_id": "climb_base_top",
                    "from_node": "base",
                    "to_node": "top",
                    "action": "climb_up",
                    "edge_type": "climb_up",
                    "trigger_x_min": 664,
                    "trigger_x_max": 676,
                    "target_x": 670,
                    "takeoff_x": 683,
                    "land_x": 722,
                    "exit_y": -1650.0,
                    "land_y": -1934.0,
                }
            ],
        }
    )
    edge_narrow = narrow.edge("climb_base_top")
    assert edge_narrow is not None
    ctx = _context(narrow, memory=memory)
    arbiter = Arbiter()
    arbiter.bind(ctx)
    waypoint = TourWaypoint(
        "base", 718.0, -1650.0, "边 climb_base_top", edge_id="climb_base_top"
    )
    arbiter._tour_waypoints = (waypoint,)
    arbiter._tour_topology_id = id(narrow)
    arbiter._tour_index = 0
    arbiter._tour_goal = waypoint
    intent = arbiter._tour_start_edge(
        edge_narrow,
        _snapshot((718.0, -1650.0)),
        narrow.node("base"),
        waypoint,
        arbiter._latch,
        1.0,
        ctx=ctx,
    )
    assert intent.target_x is not None and intent.target_x <= 690.0, (
        "触发点偏移必须被夹回平台可站立区间"
    )


# ---------------- 冷启动软惩罚 ----------------


def test_penalty_scales_with_sample_confidence():
    """失败率相同的前提下，样本越少越不该重罚；满样本仍是封顶 5s。"""

    def bucket(attempts: int, fail: int, **extra) -> dict:
        return {
            "attempts": attempts,
            "success": attempts - fail,
            "fail": fail,
            "trigger_x_offset_ema": 0.0,
            "release_lead_ema": 0.0,
            "updated_at": 0.0,
            **extra,
        }

    memory = MotionPriorMemory()
    memory._buckets["small"] = bucket(3, 2)
    memory._buckets["full"] = bucket(6, 4)
    memory._buckets["allfail"] = bucket(5, 5)
    assert memory.penalty("small") < memory.penalty("full")
    assert memory.penalty("full") == pytest.approx(
        (4 / 6 - 0.5) * 2.0 * DEFAULT_EDGE_PENALTY_MAX_SEC, abs=1e-3
    )
    assert memory.penalty("allfail") == pytest.approx(DEFAULT_EDGE_PENALTY_MAX_SEC, abs=1e-3)


def test_penalty_scales_sim_bucket_by_edge_count():
    """仿真桶按全服出现次数缩放：冷门 3 次的桶不能和 20 次的高频桶同权降权。"""

    def sim_bucket(edge_count: int) -> dict:
        return {
            "attempts": 3,
            "success": 0,
            "fail": 3,
            "trigger_x_offset_ema": 0.0,
            "release_lead_ema": 0.0,
            "updated_at": 0.0,
            "source": "sim_prior",
            "map_edge_count": edge_count,
        }

    memory = MotionPriorMemory()
    memory._buckets["rare"] = sim_bucket(3)
    memory._buckets["common"] = sim_bucket(20)
    assert memory.penalty("rare") < memory.penalty("common")
    assert memory.penalty("common") == pytest.approx(DEFAULT_EDGE_PENALTY_MAX_SEC, abs=1e-3)


def test_record_marks_sim_bucket_as_real_so_pretrain_cannot_overwrite(tmp_path: Path):
    """实机写入样本后必须把 source 从 sim_prior 切回 real，否则下次预训练会覆盖调好的参数。"""
    path = tmp_path / "motion.json"
    payload = {
        "schema_version": MOTION_SCHEMA_VERSION,
        "ema_alpha": 0.3,
        "buckets": {
            "climb_up|dx=0|edge=tight|h=-5": {
                "attempts": 3,
                "success": 2,
                "fail": 1,
                "trigger_x_offset_ema": 8.0,
                "release_lead_ema": 16.0,
                "updated_at": 0.0,
                "source": "sim_prior",
                "sim_success_rate": 0.66,
                "map_edge_count": 5,
            }
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    memory = MotionPriorMemory.load(path)

    memory.record(
        "climb_up|dx=0|edge=tight|h=-5",
        {"result": "success", "release_lead": 20.0, "trigger_x_offset": 12.0},
    )
    entry = memory.to_dict()["buckets"]["climb_up|dx=0|edge=tight|h=-5"]
    assert entry["source"] == "real"
    assert entry.get("had_sim_prior") is True
    assert entry["attempts"] == 4
    assert entry["map_edge_count"] == 5, "实机写入不应丢仿真期统计字段"

    from tools.pretrain_motion_priors import build_memory

    merged, stats = build_memory(
        {
            "climb_up|dx=0|edge=tight|h=-5": {
                "trigger_x_offset": -8,
                "release_lead": 4,
                "rate": 0.9,
                "count": 7,
            }
        },
        memory,
        force=False,
    )
    assert stats["kept_real"] == 1, "已被实机调过的桶默认不得被仿真覆盖"
    assert merged.to_dict()["buckets"]["climb_up|dx=0|edge=tight|h=-5"]["attempts"] == 4


def test_low_success_bucket_gives_cold_start_path_penalty():
    topology = MapTopology.from_dict(
        {
            "map_id": MAP_B,
            "nodes": [
                {"node_id": "low", "x_min": 0, "x_max": 400, "y": 0.0, "segments": [[0, 0, 400, 0]]},
                {"node_id": "high", "x_min": 0, "x_max": 400, "y": -80.0, "segments": [[0, -80, 400, -80]]},
            ],
            "edges": [
                {
                    "edge_id": "up",
                    "from_node": "low",
                    "to_node": "high",
                    "action": "jump_up",
                    "edge_type": "jump_up",
                    "trigger_x_min": 94,
                    "trigger_x_max": 106,
                    "target_x": 100,
                    "takeoff_x": 100,
                    "land_x": 140,
                    "exit_y": 0.0,
                    "land_y": -80.0,
                }
            ],
        }
    )
    edge = topology.edge("up")
    assert edge is not None
    geom = edge_geometry_key(edge, topology.node("low"), topology.node("high"))

    motion = MotionPriorMemory()
    for _ in range(4):
        motion.record(geom, {"result": "fail"})
    partial = motion.penalty(geom)
    assert 0.0 < partial < 5.0, "样本不足 5 次时惩罚要按置信度缩放"
    for _ in range(MOTION_PENALTY_FULL_SAMPLES - 4):
        motion.record(geom, {"result": "fail"})
    assert motion.penalty(geom) == 5.0, "满 5 次全失败才封顶 DEFAULT_EDGE_PENALTY_MAX_SEC"

    stub = types.SimpleNamespace()
    stub._arbiter = types.SimpleNamespace(
        pop_edge_events=lambda: [
            {"edge_id": "up", "result": "fail", "action": "jump_up", "geom_key": geom}
        ]
    )
    stub._map_memory = MapExperienceMemory(map_id=MAP_B)
    stub._motion_memory = motion
    stub._map_topology = topology
    BotRunner._consume_edge_events(stub)

    assert stub._map_memory.edge_samples("up") == 1
    assert topology.edge_penalty("up") > 0.0, (
        "单图样本不足时要用跨图几何桶失败率给新图冷启动软惩罚"
    )
