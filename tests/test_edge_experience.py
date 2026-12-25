"""边执行经验：成功率降权、实测落点校准、以及主循环消费边事件的闭环。"""

from __future__ import annotations

import pytest

from spatial.memory import MapExperienceMemory
from spatial.topology import MapTopology

TOPO_DATA = {
    "map_id": "edge_exp",
    "nodes": [
        {"node_id": "a", "x_min": 0, "x_max": 100, "y": 0},
        {"node_id": "b", "x_min": 200, "x_max": 300, "y": -50},
    ],
    "edges": [
        {
            "edge_id": "slow_rope",
            "from_node": "a",
            "to_node": "b",
            "action": "climb_up",
            "trigger_x_min": 40,
            "trigger_x_max": 60,
            "target_x": 50,
            "exit_y": 0.0,
            "land_y": -50.0,
        },
        {
            "edge_id": "fast_hop",
            "from_node": "a",
            "to_node": "b",
            "action": "jump_up",
            "trigger_x_min": 40,
            "trigger_x_max": 60,
            "target_x": 50,
            "takeoff_x": 50,
            "land_x": 50,
            "exit_y": 0.0,
            "land_y": -50.0,
        },
    ],
}


def test_edge_penalty_grows_with_failure_ratio():
    memory = MapExperienceMemory(map_id="edge_exp")

    assert memory.edge_penalty("e1") == 0.0

    memory.record_edge_event({"edge_id": "e1", "result": "fail"})
    assert memory.edge_penalty("e1") == 0.0, "样本不足 2 次不得惩罚"

    memory.record_edge_event({"edge_id": "e1", "result": "fail"})
    assert memory.edge_penalty("e1") == pytest.approx(5.0)

    memory2 = MapExperienceMemory(map_id="edge_exp")
    memory2.record_edge_event({"edge_id": "e1", "result": "success"})
    memory2.record_edge_event({"edge_id": "e1", "result": "fail"})
    assert memory2.edge_penalty("e1") == 0.0, "失败率 50% 不应惩罚"

    for _ in range(3):
        memory2.record_edge_event({"edge_id": "e1", "result": "fail"})
    # 1 成功 + 4 失败 → 失败率 0.8，惩罚 (0.8-0.5)*2*5 = 3 秒
    assert memory2.edge_penalty("e1") == pytest.approx(3.0)


def test_edge_measurement_smooths_and_persists():
    memory = MapExperienceMemory(map_id="edge_exp")
    memory.record_edge_event(
        {"edge_id": "rope", "result": "success", "land_x": 100.0, "land_y": -10.0}
    )
    memory.record_edge_event(
        {"edge_id": "rope", "result": "success", "land_x": 100.0, "land_y": -20.0}
    )

    measured = memory.edge_measurement("rope")
    assert measured["measured_land_y"] == pytest.approx(-13.0)
    assert memory.edge_successes("rope") == 2

    restored = MapExperienceMemory.from_dict(memory.to_dict())
    assert restored.edge_successes("rope") == 2
    assert restored.edge_measurement("rope")["measured_land_y"] == pytest.approx(-13.0)


def test_edge_penalty_reroutes_astar():
    topology = MapTopology.from_dict(TOPO_DATA)
    first = topology.plan_path(50.0, 0.0, 250.0, -50.0)
    assert first is not None
    assert [edge.edge_id for edge in first] == ["fast_hop"], "耗时短的跳台应先被选中"

    topology.set_edge_penalty("fast_hop", 30.0)
    second = topology.plan_path(50.0, 0.0, 250.0, -50.0)

    assert second is not None
    assert [edge.edge_id for edge in second] == ["slow_rope"], "高失败率边被罚后必须改道"

    topology.set_edge_penalty("fast_hop", 0.0)
    assert [edge.edge_id for edge in topology.plan_path(50.0, 0.0, 250.0, -50.0)] == ["fast_hop"]


def test_calibrate_edge_updates_landing_and_cost():
    # 只保留爬绳一条边，避免最小代价被更快的跳台边盖住
    single_edge = dict(TOPO_DATA)
    single_edge["edges"] = [TOPO_DATA["edges"][0]]
    topology = MapTopology.from_dict(single_edge)
    before = topology.min_cost("a", "b")

    changed = topology.calibrate_edge("slow_rope", land_y=-250.0)

    assert changed is True
    assert topology.edge("slow_rope").land_y == -250.0
    assert topology.min_cost("a", "b") > before, "绳顶更低（更长）后耗时必须增加"

    assert topology.calibrate_edge("ghost", land_y=0.0) is False
    assert topology.calibrate_edge("slow_rope", land_y=-250.0) is False, "无变化不应重复写"


def test_runner_consumes_edge_events_into_memory_and_topology(tmp_path):
    from tests.test_runner import _runner, ScriptedPerceiver

    perceiver = ScriptedPerceiver([{}])
    runner, _backend, watchdog, _recorder = _runner(tmp_path, perceiver)
    try:
        memory = MapExperienceMemory(map_id="edge_exp")
        topology = MapTopology.from_dict(TOPO_DATA)
        runner._map_memory = memory
        runner._map_topology = topology

        runner._arbiter._record_edge_event("fast_hop", "fail")
        runner._arbiter._record_edge_event("fast_hop", "fail")
        runner._consume_edge_events()

        assert memory.edge_penalty("fast_hop") == pytest.approx(5.0)
        assert topology.edge_penalty("fast_hop") == pytest.approx(5.0)
        assert runner._arbiter.pop_edge_events() == [], "事件被消费后不得重复处理"

        for _ in range(2):
            runner._arbiter._record_edge_event(
                "slow_rope", "success", land_x=55.0, land_y=-250.0
            )
        runner._consume_edge_events()

        assert topology.edge("slow_rope").land_y == -250.0, "两次成功实测后应校准绳顶"
    finally:
        runner.stop()
        watchdog.stop()
