"""巡游覆盖进度的持久化：保存/加载往返、地图不匹配拒绝、缺文件显式为空。"""

from __future__ import annotations

from tools.tour_soak import (
    load_tour_progress,
    save_tour_progress,
    tour_progress_path,
)


def test_tour_progress_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "101000000.tour.json"
    save_tour_progress(
        path, "101000000", {"covered_nodes": ["p1", "p2"], "covered_edges": ["e1"]}
    )

    data = load_tour_progress(path, "101000000")

    assert data["map_id"] == "101000000"
    assert data["covered_nodes"] == ["p1", "p2"]
    assert data["covered_edges"] == ["e1"]
    assert data["saved_at"]


def test_tour_progress_rejects_other_map(tmp_path):
    path = tmp_path / "101000000.tour.json"
    save_tour_progress(path, "101000000", {"covered_nodes": ["p1"], "covered_edges": []})

    assert load_tour_progress(path, "999999999") == {}, "他图进度不得静默套用"


def test_tour_progress_missing_file_returns_empty(tmp_path):
    assert load_tour_progress(tmp_path / "absent.tour.json", "101000000") == {}


def test_tour_progress_corrupt_file_returns_empty(tmp_path):
    path = tmp_path / "broken.tour.json"
    path.write_text("{not json", encoding="utf-8")

    assert load_tour_progress(path, "101000000") == {}


def test_tour_progress_path_uses_map_memory_dir():
    path = tour_progress_path("maps/ws/101000000.json")

    assert path.name == "101000000.tour.json"
    assert path.parent.name == "map_memory"
