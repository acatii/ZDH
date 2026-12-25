"""跨图动作先验离线预训练的单元测试（全部使用内存构造的假解包目录）。"""

from __future__ import annotations

import json
from pathlib import Path

from spatial.motion_memory import MotionPriorMemory
from tools.pretrain_motion_priors import (
    EdgeSample,
    build_memory,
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
) -> Path:
    """写一张最小可解析的解包地图：两块平台 + 一根绳子。"""
    path = root / "json" / "Map" / f"Map{map_id}" / f"{map_id}.img.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "properties": [
            {
                "name": "foothold",
                "properties": [
                    {"properties": [{"properties": [_segment(0, lower), _segment(1, upper)]}]}
                ],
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
