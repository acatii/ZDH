"""基准巡游路线缓存：可复现、指纹失效、按当前位置旋转续接。"""

from __future__ import annotations

from pathlib import Path

from spatial.topology import MapTopology, TourWaypoint
from spatial.tour_route_cache import TourRouteCache, load_tour_cache, save_tour_cache, rotate_tour

TOPO_DATA = {
    "map_id": "cache_map",
    "nodes": [
        {"node_id": "a", "x_min": 0, "x_max": 300, "y": 0, "segments": [[0, 0, 300, 0]]},
        {"node_id": "b", "x_min": 1000, "x_max": 1300, "y": 0, "segments": [[1000, 0, 1300, 0]]},
    ],
    "edges": [
        {
            "edge_id": "rope",
            "from_node": "a",
            "to_node": "b",
            "action": "climb_up",
            "trigger_x_min": 190,
            "trigger_x_max": 210,
            "target_x": 200,
            "exit_y": 0.0,
            "land_y": -50.0,
        }
    ],
}


def _waypoints() -> tuple[TourWaypoint, ...]:
    return (
        TourWaypoint("a", 64.0, 0.0, "a 左端"),
        TourWaypoint("a", 236.0, 0.0, "a 右端"),
        TourWaypoint("a", 200.0, 0.0, "边 rope", edge_id="rope"),
        TourWaypoint("b", 1064.0, 0.0, "b 左端"),
    )


def test_tour_cache_roundtrip(tmp_path):
    path = tmp_path / "cache.route.json"
    topology = MapTopology.from_dict(TOPO_DATA)
    save_tour_cache(path, topology, _waypoints())

    loaded = load_tour_cache(path, topology)

    assert loaded is not None
    assert [wp.label for wp in loaded] == [wp.label for wp in _waypoints()]
    assert loaded[2].edge_id == "rope"


def test_tour_cache_invalidated_by_map_change(tmp_path):
    path = tmp_path / "cache.route.json"
    topology = MapTopology.from_dict(TOPO_DATA)
    save_tour_cache(path, topology, _waypoints())

    topology.calibrate_edge("rope", land_y=-250.0)

    assert load_tour_cache(path, topology) is None, "实测校准改变地图后缓存必须作废"


def test_tour_cache_rejects_other_map(tmp_path):
    path = tmp_path / "cache.route.json"
    topology = MapTopology.from_dict(TOPO_DATA)
    save_tour_cache(path, topology, _waypoints())

    other = MapTopology.from_dict({**TOPO_DATA, "map_id": "another_map"})
    assert load_tour_cache(path, other) is None


def test_tour_cache_missing_or_corrupt_returns_none(tmp_path):
    topology = MapTopology.from_dict(TOPO_DATA)
    assert load_tour_cache(tmp_path / "absent.json", topology) is None

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert load_tour_cache(broken, topology) is None


def test_arbiter_uses_cached_route_and_rotates_to_current_position(tmp_path):
    from dataclasses import replace

    from tests.test_tour import _context_for, _skills, _snapshot
    from arbiter.arbiter import Arbiter

    skills = _skills()
    topology = MapTopology.from_dict(TOPO_DATA)
    cache = TourRouteCache(tmp_path / "cache.route.json")
    ctx = replace(
        _context_for(topology, skills),
        tour_route=cache,
        tour_mode=True,
    )

    arbiter = Arbiter()
    arbiter.bind(ctx)
    arbiter.decide(_snapshot((150.0, 0.0)), now=1.0)
    first = arbiter._tour_waypoints
    assert first, "首次应生成路线"
    assert cache.path.exists(), "首次生成后必须写缓存"

    second_arbiter = Arbiter()
    second_arbiter.bind(ctx)
    # 站在 b 平台上：缓存命中后应旋转到 b 的航点，而不是从 a 重新开始
    second_arbiter.decide(_snapshot((1150.0, 0.0)), now=1.0)
    second = second_arbiter._tour_waypoints

    assert second
    assert second[0].node_id == "b", "缓存路线必须按当前位置旋转续接"
    assert len(second) == len(first)


def test_rotate_tour_starts_from_nearest_waypoint_on_same_node():
    waypoints = _waypoints()

    assert rotate_tour(waypoints, start_x=64.0, start_node_id="a") == waypoints, (
        "起点就是首个航点时保持原顺序"
    )
    rotated = rotate_tour(waypoints, start_x=239.0, start_node_id="a")
    assert rotated[0].x == 236.0, "同平台多个航点应选横向最近的那个作为续接起点"
    assert len(rotated) == len(waypoints)
    assert rotate_tour(waypoints, start_x=0.0, start_node_id=None) == waypoints


def test_tour_route_cache_persists_only_once(tmp_path):
    topology = MapTopology.from_dict(TOPO_DATA)
    cache = TourRouteCache(tmp_path / "cache.route.json")
    build_calls: list[int] = []

    def _build() -> tuple[TourWaypoint, ...]:
        build_calls.append(1)
        return _waypoints()

    first = cache.resolve(topology, _build, start_x=150.0, start_node_id="a")
    assert first == _waypoints()
    assert build_calls == [1]
    assert cache.path.exists()

    second = cache.resolve(topology, _build, start_x=150.0, start_node_id="a")
    assert second[0].x == 200.0, "缓存命中后应按当前位置旋转到最近航点"
    assert len(second) == len(_waypoints())
    assert build_calls == [1], "缓存命中后不得重复生成路线"
