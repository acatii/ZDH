"""跨图动作先验离线预训练的单元测试（全部使用内存构造的假解包目录）。"""

from __future__ import annotations

import json
from pathlib import Path

from spatial.motion_memory import MotionPriorMemory
from tools.pretrain_motion_priors import (
    EdgeSample,
    build_memory,
    is_air_grab,
    main,
    optimize_bucket,
    pretrain,
    scan_buckets,
)

PHYSICS = {
    "max_speed": 125.0,
    "push_accel": 900.0,
    "drag_accel": 1400.0,
    "jump_speed": 555.0,
    "gravity": 2000.0,
    "climb_speed": 110.0,
}


def _segment(index: int, points: tuple[float, float, float, float]) -> dict:
    return {
        "name": str(index),
        "properties": [
            {"name": "x1", "value": points[0]},
            {"name": "y1", "value": points[1]},
            {"name": "x2", "value": points[2]},
            {"name": "y2", "value": points[3]},
            {"name": "prev", "value": 0},
            {"name": "next", "value": 0},
        ],
    }


def _write_fake_map(
    root: Path,
    map_id: str,
    *,
    lower: tuple[float, float, float, float] = (0.0, 0.0, 400.0, 0.0),
    upper: tuple[float, float, float, float] = (0.0, -300.0, 400.0, -300.0),
    rope: tuple[float, float, float] = (200.0, -300.0, 0.0),
    extra_platforms: tuple[tuple[float, float, float, float], ...] = (),
) -> Path:
    """写一张最小可解析的解包地图：两块平台 + 一根绳子（可追加平台）。"""
    path = root / "json" / "Map" / f"Map{map_id}" / f"{map_id}.img.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    segments = [_segment(0, lower), _segment(1, upper)]
    for offset, points in enumerate(extra_platforms, start=2):
        segments.append(_segment(offset, points))
    payload = {
        "properties": [
            {
                "name": "foothold",
                "properties": [{"properties": [{"properties": segments}]}],
            },
            {
                "name": "ladderRope",
                "properties": [
                    {
                        "properties": [
                            {"name": "x", "value": rope[0]},
                            {"name": "y1", "value": rope[1]},
                            {"name": "y2", "value": rope[2]},
                        ]
                    }
                ],
            },
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _sample(
    kind: str,
    *,
    trigger_x: float,
    rope_x: float,
    x_min: float,
    x_max: float,
    base_y: float = 0.0,
    top_y: float = -300.0,
) -> EdgeSample:
    return EdgeSample(
        kind=kind,
        trigger_x=trigger_x,
        rope_x=rope_x,
        takeoff_x=trigger_x,
        land_x=rope_x,
        base_y=base_y,
        top_y=top_y,
        x_min=x_min,
        x_max=x_max,
        target_x_min=x_min,
        target_x_max=x_max,
    )


def test_scan_dedupes_same_geometry_across_maps(tmp_path: Path):
    for map_id in ("000001001", "000001002", "000001003"):
        _write_fake_map(tmp_path, map_id)

    buckets, stats = scan_buckets(tmp_path)
    climb = [b for b in buckets.values() if b["kind"] == "climb_up"]
    assert len(climb) == 1, "三张几何完全一致的地图必须折叠成同一个几何桶"
    assert climb[0]["count"] == 3
    assert len(climb[0]["maps"]) == 3
    assert stats["maps_scanned"] == 3
    assert stats["maps_skipped"] == 0
    assert stats["edges_total"] >= 3


def test_scan_reports_skip_count_for_broken_map(tmp_path: Path):
    _write_fake_map(tmp_path, "000002001")
    broken = tmp_path / "json" / "Map" / "Map000002002" / "000002002.img.json"
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("{不是合法 JSON", encoding="utf-8")

    buckets, stats = scan_buckets(tmp_path)
    assert stats["maps_scanned"] == 1
    assert stats["maps_skipped"] == 1
    assert buckets, "好图仍必须被正常解析"


def test_pretrain_is_reproducible_with_fixed_seed(tmp_path: Path):
    for map_id in ("000003001", "000003002"):
        _write_fake_map(tmp_path, map_id)
    first, _, _ = pretrain(tmp_path, trials=6, seed=7)
    second, _, _ = pretrain(tmp_path, trials=6, seed=7)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)

    other, _, _ = pretrain(tmp_path, trials=6, seed=99)
    assert other, "换种子仍应产出结果（只是数值可能不同）"


def _climb_sample(rope_x: float, x_min: float, x_max: float) -> EdgeSample:
    return EdgeSample(
        kind="climb_up",
        trigger_x=rope_x,
        rope_x=rope_x,
        takeoff_x=rope_x,
        land_x=rope_x,
        base_y=0.0,
        top_y=-300.0,
        x_min=x_min,
        x_max=x_max,
        target_x_min=x_min,
        target_x_max=x_max,
    )


def test_tight_rope_prefers_larger_release_lead_than_safe_platform():
    """绳底压在平台边沿时，必须比宽阔平台更早松键才不至于冲出去。"""
    rope_x = 400.0
    tight = _climb_sample(rope_x, x_min=0.0, x_max=rope_x)
    safe = _climb_sample(rope_x, x_min=0.0, x_max=rope_x + 200.0)

    tight_best = optimize_bucket("climb_up", [tight], PHYSICS, trials=40, seed=11)
    safe_best = optimize_bucket("climb_up", [safe], PHYSICS, trials=40, seed=11)
    assert tight_best["rate"] > 0.0 and safe_best["rate"] > 0.0
    assert tight_best["release_lead"] > safe_best["release_lead"], (
        f"贴边绳应更早收键：tight={tight_best['release_lead']} safe={safe_best['release_lead']}"
    )


def test_air_grab_simulation_rescues_dangling_rope_bucket():
    """绳底悬在平台外 15px 时，空中跳抓必须能给出明显高于 0 的成功率。"""
    sample = _sample("climb_up", trigger_x=400.0, rope_x=415.0, x_min=0.0, x_max=400.0)
    assert is_air_grab(sample) is True
    result = optimize_bucket("climb_up", [sample], PHYSICS, trials=40, seed=3)
    assert result["rate"] > 0.5, f"空中跳抓成功率过低：{result['rate']}"
    assert -48.0 <= result["trigger_x_offset"] <= 48.0
    assert 0.0 <= result["release_lead"] <= 32.0


def test_dangling_rope_bucket_exported_with_air_grab_metadata(tmp_path: Path):
    """悬空绳桶导出时必须带 grab_mode=air_grab / requires_air_grab=True。"""
    _write_fake_map(tmp_path, "000006001", rope=(415.0, -300.0, 0.0))
    _write_fake_map(tmp_path, "000006002", rope=(390.0, -300.0, 0.0))

    results, buckets, _ = pretrain(tmp_path, trials=8, seed=4)
    air_keys = [key for key in results if "edge=off_near" in key]
    tight_keys = [key for key in results if "edge=tight" in key]
    assert air_keys, f"悬空绳必须单独成桶，实际桶：{sorted(buckets)}"
    assert tight_keys, "平台内贴边绳仍应留在 tight 桶"
    assert all(key.startswith("climb_up|") for key in air_keys + tight_keys)

    air = results[air_keys[0]]
    tight = results[tight_keys[0]]
    assert air["grab_mode"] == "air_grab"
    assert air["requires_air_grab"] is True
    assert tight["grab_mode"] == "ground_grab"
    assert tight["requires_air_grab"] is False
    assert air["rate"] > 0.0

    memory, _ = build_memory(results)
    exported = memory.to_dict()["buckets"]
    assert exported[air_keys[0]]["grab_mode"] == "air_grab"
    assert exported[air_keys[0]]["requires_air_grab"] is True
    assert exported[tight_keys[0]]["grab_mode"] == "ground_grab"


def test_air_control_factor_never_makes_air_grab_easier():
    """保守空中控制系数只会压低成功率，不允许越调越乐观。"""
    sample = _sample("climb_up", trigger_x=400.0, rope_x=448.0, x_min=0.0, x_max=400.0)
    assert is_air_grab(sample) is True

    def rate(factor: float) -> float:
        return optimize_bucket(
            "climb_up", [sample], PHYSICS, trials=40, seed=11, air_control=factor
        )["rate"]

    strict = rate(0.6)
    full = rate(1.0)
    assert strict <= full, f"air_control 变保守后成功率反而升高：{strict} > {full}"
    assert strict < 1.0, "48px 远距悬空绳在保守系数下不应被判成 100%"


def test_tight_bucket_not_polluted_by_dangling_rope():
    """平台内贴边绳与平台外悬空绳不得混在同一桶里相互拉低成功率。"""
    inside = _sample("climb_up", trigger_x=390.0, rope_x=390.0, x_min=0.0, x_max=400.0)
    outside = _sample("climb_up", trigger_x=400.0, rope_x=415.0, x_min=0.0, x_max=400.0)
    assert is_air_grab(inside) is False and is_air_grab(outside) is True
    ground = optimize_bucket("climb_up", [inside], PHYSICS, trials=40, seed=6)
    air = optimize_bucket("climb_up", [outside], PHYSICS, trials=40, seed=6)
    assert ground["rate"] > 0.9, "地面抓绳桶应保持高成功率"
    assert air["rate"] > 0.5


def test_jump_buckets_are_not_marked_as_air_grab(tmp_path: Path):
    """跳跃边的落点本来就在出发平台外，不能被误标成 air_grab（曾把这个统计撑到 617 桶）。"""
    _write_fake_map(
        tmp_path,
        "000007001",
        extra_platforms=((440.0, 0.0, 840.0, 0.0),),
    )
    results, _, _ = pretrain(tmp_path, trials=6, seed=8)
    jumps = [item for key, item in results.items() if not key.startswith("climb_up")]
    assert jumps, "假解包图应能生成跳跃桶"
    for item in jumps:
        assert "requires_air_grab" not in item
        assert "grab_mode" not in item


def test_stale_sim_bucket_is_pruned_but_real_bucket_kept():
    """这次没再生成的仿真桶必须删掉，实机桶必须保留（否则旧几何会永久残留）。"""
    existing = MotionPriorMemory()
    existing._buckets["jump_across|gap=263|dy=-9"] = {
        "attempts": 3,
        "success": 3,
        "fail": 0,
        "source": "sim_prior",
    }
    existing._buckets["climb_up|dx=0|edge=safe|h=4"] = {
        "attempts": 9,
        "success": 8,
        "fail": 1,
        "source": "real",
    }
    results = {
        "climb_up|dx=0|edge=safe|h=4": {
            "trigger_x_offset": 0.0,
            "release_lead": 12.0,
            "rate": 0.9,
            "count": 5,
        }
    }
    memory, merged = build_memory(results, existing, force=False)
    exported = memory.to_dict()["buckets"]
    assert "jump_across|gap=263|dy=-9" not in exported
    assert merged["pruned"] == 1
    assert merged["kept_real"] == 1
    assert exported["climb_up|dx=0|edge=safe|h=4"]["attempts"] == 9


def test_all_exported_params_respect_hard_limits(tmp_path: Path):
    for map_id in ("000004001", "000004002", "000004003"):
        _write_fake_map(tmp_path, map_id)
    results, _, _ = pretrain(tmp_path, trials=8, seed=5)
    assert results
    for key, item in results.items():
        assert -48.0 <= item["trigger_x_offset"] <= 48.0, key
        assert 0.0 <= item["release_lead"] <= 32.0, key
        assert 0.0 <= item["rate"] <= 1.0, key


def test_default_merge_keeps_real_bucket_and_force_overwrites():
    real_key = "climb_up|dx=0|edge=tight|h=-5"
    existing = MotionPriorMemory()
    existing._buckets[real_key] = {
        "attempts": 6,
        "success": 5,
        "fail": 1,
        "trigger_x_offset_ema": 12.0,
        "release_lead_ema": 20.0,
        "updated_at": 1.0,
        "source": "real",
    }
    results = {
        real_key: {"trigger_x_offset": -8, "release_lead": 4, "rate": 0.9, "count": 3},
        "jump_up|dx=0|dy=0": {
            "trigger_x_offset": 8,
            "release_lead": 0,
            "rate": 0.75,
            "count": 2,
        },
    }
    kept, merged = build_memory(results, existing, force=False)
    assert merged["kept_real"] == 1
    assert merged["written"] == 1
    assert kept.to_dict()["buckets"][real_key]["attempts"] == 6, "默认不得覆盖实机桶"
    assert kept.to_dict()["buckets"][real_key]["release_lead_ema"] == 20.0

    forced, merged_force = build_memory(results, existing, force=True)
    assert merged_force["written"] == 2
    overwritten = forced.to_dict()["buckets"][real_key]
    assert overwritten["source"] == "sim_prior"
    assert overwritten["attempts"] == 3
    assert overwritten["map_edge_count"] == 3


def test_cli_writes_loadable_memory_and_report(tmp_path: Path):
    for map_id in ("000005001", "000005002"):
        _write_fake_map(tmp_path, map_id)
    out = tmp_path / "logs" / "memory" / "global_motion_memory.json"
    report = tmp_path / "logs" / "sim_priors" / "sim_prior_summary.md"
    code = main(
        [
            "--ws-root",
            str(tmp_path),
            "--trials",
            "6",
            "--seed",
            "42",
            "--out",
            str(out),
            "--report",
            str(report),
        ]
    )
    assert code == 0
    assert out.is_file() and report.is_file()
    assert not out.with_suffix(out.suffix + ".tmp").exists()

    memory = MotionPriorMemory.load(out)
    assert memory.buckets, "导出的 JSON 必须能加载出桶"
    key = memory.buckets[0]
    prior = memory.lookup(key)
    assert prior is not None, "仿真桶 attempts=3，应直接满足跨图先验门槛"
    assert 0.0 <= prior["release_lead"] <= 32.0
    assert -48.0 <= prior["trigger_x_offset"] <= 48.0

    text = report.read_text(encoding="utf-8")
    assert "跨图动作先验预训练报告" in text
    assert "高频桶 Top 20" in text
