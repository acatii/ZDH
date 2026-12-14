"""runtime：60 秒环形黑匣子、BotRunner 端到端闭环与感知真实接线验证。

覆盖：黑匣子时间窗淘汰 / 零磁盘开销 / 触发落盘；正常闭环的选技、脉冲与走位；
测谎让权即时全释放并落盘；感知异常触发急停、全释放与黑匣子导出；
ROI 血条直读、MinimapCalibrator 尺寸失配脱图、测谎省算力休眠与退出清零。
"""

from __future__ import annotations

import json
import random
import time

import numpy as np
import pytest

from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import FrameSource, MockFrameSource
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import (
    ActionIntent,
    DetectionBox,
    FramePacket,
    InputCommand,
    WorldSnapshot,
)
from executor.executor import Executor
from hardware.backend import MockInputBackend
from perception.kinematics_fusion import KinematicsFusionLocator
from runtime.blackbox import BlackboxRecorder
from runtime.runner import BotRunner, DefaultPerceptionAdapter
from runtime.watchdog import SafetyWatchdog
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.topology import MapTopology

MAP_ID = "henesys"

TOPO_DATA = {
    "map_id": MAP_ID,
    "nodes": [
        {"node_id": "p_left", "x_min": 0, "x_max": 200, "y": 0},
        {"node_id": "p_right", "x_min": 440, "x_max": 600, "y": 0},
    ],
    "edges": [
        {
            "edge_id": "e_walk",
            "from_node": "p_left",
            "to_node": "p_right",
            "action": "walk",
            "trigger_x_min": 180,
            "trigger_x_max": 190,
            "target_x": 460,
        }
    ],
}


def _skills() -> JobSkillProfile:
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a_centered",
                key="a",
                kind=AttackKind.CENTERED_AOE,
                range_front=110.0,
                range_back=110.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=1.0,
                cooldown_sec=0.9,
                cast_lock_sec=0.0,
                can_hold=True,
            ),
            AttackSkillSpec(
                skill_id="a_front_single",
                key="d",
                kind=AttackKind.FRONT_SINGLE,
                range_front=160.0,
                range_back=0.0,
                range_up=80.0,
                range_down=80.0,
                damage_weight=2.4,
                cooldown_sec=0.6,
                cast_lock_sec=0.0,
                can_hold=False,
            ),
        )
    )


def _snapshot(
    monster_offsets: tuple[tuple[float, float], ...] = (),
    world: tuple[float, float] = (50.0, 0.0),
    hp: float = 1.0,
    mp: float = 1.0,
    lie: bool = False,
    stale: bool = False,
    captured_at: float = 0.0,
    frame_seq: int = 0,
) -> WorldSnapshot:
    """构造测试快照：怪物坐标以玩家为原点的世界偏移给出。"""
    player = DetectionBox("player", 100, 100, 120, 140, 0.9, "test")
    targets: list[DetectionBox] = [player]
    for dx, dy in monster_offsets:
        cx, cy = 110.0 + dx, 120.0 - dy
        targets.append(DetectionBox("monster", cx - 8, cy - 10, cx + 8, cy + 10, 0.8, "test"))
    return WorldSnapshot(
        frame_seq=frame_seq,
        captured_at=captured_at,
        map_id=MAP_ID,
        world_x=world[0],
        world_y=world[1],
        vx=0.0,
        vy=0.0,
        loc_source="test",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=hp,
        mp_ratio=mp,
        targets=tuple(targets),
        player_box=player,
        lie_detect_triggered=lie,
        frame_stale=stale,
    )


class ScriptedPerceiver:
    """按脚本逐帧产出 WorldSnapshot 的测试感知适配器（只产数据，不做决策）。"""

    def __init__(self, states: list[dict]) -> None:
        if not states:
            raise ValueError("脚本状态不得为空")
        self._states = states
        self._index = 0
        self.calls = 0

    def observe(
        self, frame, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        state = self._states[min(self._index, len(self._states) - 1)]
        self._index += 1
        self.calls += 1
        return _snapshot(
            monster_offsets=state.get("monsters", ()),
            world=state.get("world", (50.0, 0.0)),
            hp=state.get("hp", 1.0),
            mp=state.get("mp", 1.0),
            lie=state.get("lie", False),
            stale=state.get("stale", False),
            captured_at=now,
            frame_seq=0 if frame is None else frame.frame_seq,
        )


class ExplodingPerceiver:
    """成功一帧后抛异常，验证主循环兜底。"""

    def __init__(self) -> None:
        self.calls = 0

    def observe(self, frame, last_holds: frozenset[str], now: float) -> WorldSnapshot:
        self.calls += 1
        if self.calls >= 2:
            raise RuntimeError("感知管线爆炸")
        return _snapshot(captured_at=now)


class _CountingSource(FrameSource):
    """统计读取次数的内存采集源，用于验证测谎休眠期间跳过重型读帧。"""

    def __init__(self, image: np.ndarray) -> None:
        self._image = image
        self.reads = 0
        self.closed = False

    def read_frame(self) -> FramePacket | None:
        self.reads += 1
        height, width = self._image.shape[:2]
        return FramePacket(
            frame_seq=self.reads,
            captured_at=time.monotonic(),
            image=self._image,
            width=width,
            height=height,
            is_black=False,
        )

    def close(self) -> None:
        self.closed = True


class _StaticMinimapTracker:
    """固定返回小地图内容框与黄点的假追踪器。"""

    def __init__(self, frame_box: DetectionBox, dot: DetectionBox) -> None:
        self._frame_box = frame_box
        self._dot = dot

    def detect(self, frame: FramePacket) -> DetectionBox:
        return self._frame_box

    def update(self, frame: FramePacket, roi=None) -> DetectionBox:
        return self._dot


def _runner(
    tmp_path,
    perceiver,
    blackbox: BlackboxRecorder | None = None,
    source: FrameSource | None = None,
    sleep_on_yield: bool = True,
    lie_detect_probe=None,
    lie_alert=None,
    manual_pause_probe=None,
) -> tuple[BotRunner, MockInputBackend, SafetyWatchdog, BlackboxRecorder]:
    skills = _skills()
    config = BotConfig.advanced(
        MAP_ID, skills, {"humanize.idle_pause_probability": 0.0}
    )
    arbiter = Arbiter()
    arbiter.bind(ArbiterContext(topology=MapTopology.from_dict(TOPO_DATA), skills=skills, config=config))
    executor = Executor(skills, config, rng=random.Random(11))
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend, main_timeout_sec=0.5, heartbeat_interval_sec=0.01)
    recorder = blackbox if blackbox is not None else BlackboxRecorder()
    if source is None:
        source = MockFrameSource(
            [np.full((16, 16, 3), 128, dtype=np.uint8)], loop=True
        )
    runner = BotRunner(
        source,
        tracker=None,
        bars=None,
        locator=KinematicsFusionLocator(),
        arbiter=arbiter,
        executor=executor,
        backend=backend,
        watchdog=watchdog,
        blackbox=recorder,
        blackbox_dir=tmp_path,
        perceiver=perceiver,
        map_id=MAP_ID,
        sleep_on_yield=sleep_on_yield,
        lie_detect_probe=lie_detect_probe,
        lie_alert=lie_alert,
        manual_pause_probe=manual_pause_probe,
    )
    return runner, backend, watchdog, recorder


# ---------------- 黑匣子 ----------------

def test_blackbox_prunes_expired_and_keeps_disk_untouched(tmp_path):
    recorder = BlackboxRecorder(window_sec=1.0, max_records=10)
    intent = ActionIntent(4, "attack", None, None, "a_centered", False, False, (), "测试攻击")
    cmd = InputCommand(frozenset({"a"}), (("d", 60),), False, 0.0)

    for timestamp in (0.0, 0.5, 2.0):
        recorder.record(_snapshot(captured_at=timestamp), intent, cmd)

    records = recorder.snapshot_records()
    assert [record.timestamp for record in records] == [2.0]
    assert list(tmp_path.iterdir()) == [], "平时不得有任何磁盘写入"

    path = recorder.dump_to_file(tmp_path, "emergency_stop")

    assert path.exists() and path.suffix == ".jsonl"
    assert "emergency_stop" in path.name
    payload = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(payload) == 1
    assert payload[0]["intent_type"] == "attack"
    assert payload[0]["intent_reason"] == "测试攻击"
    assert payload[0]["desired_holds"] == ["a"]
    assert payload[0]["pulses"] == [["d", 60]]
    assert payload[0]["release_all"] is False


def test_blackbox_caps_max_records():
    recorder = BlackboxRecorder(window_sec=60.0, max_records=3)
    intent = ActionIntent(4, "navigate", 10.0, 0.0, None, False, False, (), "")
    cmd = InputCommand(frozenset({"right"}))

    for index in range(5):
        recorder.record(_snapshot(captured_at=float(index)), intent, cmd)

    records = recorder.snapshot_records()
    assert [record.timestamp for record in records] == [2.0, 3.0, 4.0]


# ---------------- 端到端闭环 ----------------

def test_runner_closed_loop_attacks_potions_and_navigates(tmp_path):
    states = [
        {"monsters": ((30.0, 0.0),)},  # 0：单体技（不可长按）→ 脉冲下发
        {"monsters": ((30.0, 0.0), (45.0, 0.0))},  # 1：群攻技能 → 长按
        *({"world": (50.0, 0.0)} for _ in range(8)),  # 2~9：无怪 → 走向平台中心
    ]
    runner, backend, watchdog, recorder = _runner(tmp_path, ScriptedPerceiver(states))

    runner.run(max_steps=len(states), step_interval_sec=0.01)

    events = backend.events
    assert any(event[0] == "PULSE" and event[1] == "d" for event in events if event[0] == "PULSE")
    assert ("DOWN", "a") in events
    assert ("DOWN", "right") in events
    assert ("HEARTBEAT",) in events, "主循环未持续喂狗，看门狗未发心跳"
    assert watchdog.is_estopped is False
    assert events.count(("RELEASE_ALL",)) == 2, "不应触发保护性全释放（仅 finally 显式释放 + 关闭各一次）"
    assert len(recorder.snapshot_records()) == len(states)
    assert list(tmp_path.glob("*.jsonl")) == [], "正常闭环不应落盘"
    assert backend.held_keys == frozenset()


def test_runner_lie_detect_transition_releases_and_dumps(tmp_path):
    states = [
        {"monsters": ((30.0, 0.0),)},
        {"lie": True},
        {"lie": True},
    ]
    runner, backend, watchdog, _recorder = _runner(tmp_path, ScriptedPerceiver(states))

    runner.run(max_steps=len(states), step_interval_sec=0.005)

    assert ("RELEASE_ALL",) in backend.events
    assert watchdog.is_estopped is False
    assert backend.held_keys == frozenset()

    dumps = list(tmp_path.glob("blackbox_lie_detect_*.jsonl"))
    assert len(dumps) == 1, "进入测谎仅允许落盘一次（边沿触发 + 冷却）"
    payload = [
        json.loads(line) for line in dumps[0].read_text(encoding="utf-8").splitlines() if line
    ]
    assert payload[-1]["intent_type"] == "yield"
    assert payload[-1]["release_all"] is True


def test_runner_stale_frame_emergency_dumps_blackbox(tmp_path):
    runner, backend, watchdog, _recorder = _runner(tmp_path, ScriptedPerceiver([{"stale": True}]))

    runner.run(max_steps=1, step_interval_sec=0.005)

    assert ("RELEASE_ALL",) in backend.events
    assert watchdog.is_estopped is False
    dumps = list(tmp_path.glob("blackbox_emergency_stop_*.jsonl"))
    assert len(dumps) == 1
    payload = [
        json.loads(line) for line in dumps[0].read_text(encoding="utf-8").splitlines() if line
    ]
    assert payload[-1]["intent_type"] == "emergency_stop"
    assert payload[-1]["release_all"] is True


def test_runner_perception_failure_triggers_estop_release_and_dump(tmp_path):
    runner, backend, watchdog, _recorder = _runner(tmp_path, ExplodingPerceiver())

    with pytest.raises(RuntimeError, match="感知管线爆炸"):
        runner.run(max_steps=5, step_interval_sec=0.005)

    assert watchdog.is_estopped is True
    assert "感知管线爆炸" in watchdog.estop_reason
    assert ("RELEASE_ALL",) in backend.events
    dumps = list(tmp_path.glob("blackbox_fatal_exception_*.jsonl"))
    assert len(dumps) == 1, "未捕获异常必须导出黑匣子"
    assert dumps[0].read_text(encoding="utf-8").strip() != ""


# ---------------- 感知真实接线 ----------------

def test_default_perception_adapter_reads_hp_bar_from_roi():
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        hp_roi=(10, 10, 100, 10),
        hp_hsv_range=((0, 120, 120), (10, 255, 255)),
    )
    image = np.zeros((40, 160, 3), dtype=np.uint8)
    image[10:20, 10:70] = (0, 0, 255)
    frame = FramePacket(1, 100.0, image, 160, 40, False)

    snapshot = adapter.observe(frame, frozenset(), 100.0)

    assert snapshot.hp_ratio == pytest.approx(0.6, abs=0.02)
    assert snapshot.mp_ratio == 1.0


def test_minimap_calibration_size_mismatch_marks_map_empty_and_emergency():
    profile = CalibrationProfile(
        map_id=MAP_ID,
        content_width=120,
        content_height=90,
        origin_x=0.0,
        origin_y=0.0,
        scale_x=1.0,
        scale_y=1.0,
    )
    frame_box = DetectionBox("minimap_frame", 10, 10, 90, 70, 0.95, "white_frame")
    dot = DetectionBox("yellow_dot", 40, 35, 44, 39, 0.9, "minimap_dot")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=MinimapCalibrator(profile),
        target_detector=lambda frame: (dot,),
        lie_detect_probe=lambda frame, now: True,
    )
    image = np.full((100, 120, 3), 60, dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 120, 100, False)

    snapshot = adapter.observe(frame, frozenset(), 100.0)

    assert snapshot.map_id == "", "标定尺寸不符必须显式置空 map_id 触发脱图保护"
    assert snapshot.targets == (dot,)
    assert snapshot.lie_detect_triggered is True

    skills = _skills()
    arbiter = Arbiter()
    arbiter.bind(
        ArbiterContext(
            topology=MapTopology.from_dict(TOPO_DATA),
            skills=skills,
            config=BotConfig.standard(MAP_ID, skills),
        )
    )
    intent = arbiter.decide(snapshot, now=100.0)

    assert intent.intent_type == "emergency_stop"
    assert "脱图" in intent.reason


def test_runner_yield_sleep_skips_heavy_perception_and_resets_on_exit(tmp_path):
    probe_state = {"takeover": True}
    perceiver = ScriptedPerceiver([{"lie": True}, {"world": (50.0, 0.0)}])
    source = _CountingSource(np.full((16, 16, 3), 128, dtype=np.uint8))
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        perceiver,
        source=source,
        sleep_on_yield=True,
        lie_detect_probe=lambda: probe_state["takeover"],
    )

    locator = runner._locator
    locator.update(0.1, frozenset({"right"}))
    assert locator.vx > 0.0

    reset_calls: list[int] = []
    original_reset = runner._arbiter.reset_transient
    runner._arbiter.reset_transient = lambda: (reset_calls.append(1), original_reset())

    runner.step_once(now=10.0)
    runner.step_once(now=10.03)
    runner.step_once(now=10.06)

    assert source.reads == 1, "测谎接管期必须跳过重型读帧"
    assert perceiver.calls == 1, "测谎接管期必须跳过重型感知"
    assert reset_calls == [1], "进入测谎应清理一次瞬态"
    assert locator.vx == 0.0 and locator.vy == 0.0, "进入测谎必须清空残留速度"
    assert ("RELEASE_ALL",) in backend.events

    probe_state["takeover"] = False
    runner.step_once(now=10.09)

    assert source.reads == 2, "退出测谎后必须恢复读帧"
    assert perceiver.calls == 2
    assert len(reset_calls) == 2, "退出测谎同样要清理瞬态"
    assert locator.vx == 0.0 and locator.vy == 0.0
    assert locator.is_blind is False


def test_runner_lie_transition_alerts_only_once(tmp_path):
    alerts: list[str] = []
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"lie": True}, {"lie": True}, {"lie": True}]),
        lie_alert=alerts.append,
    )

    runner.run(max_steps=3, step_interval_sec=0.005)

    assert len(alerts) == 1, "测谎提醒必须仅在进入边沿触发一次"
    assert "测谎" in alerts[0]


def test_runner_manual_pause_stops_output_and_resumes(tmp_path):
    probe_state = {"paused": True}
    perceiver = ScriptedPerceiver([{"world": (50.0, 0.0)}])
    runner, backend, watchdog, _recorder = _runner(
        tmp_path,
        perceiver,
        manual_pause_probe=lambda: probe_state["paused"],
    )

    runner.run(max_steps=3, step_interval_sec=0.01)

    assert watchdog.is_estopped is False, "人工暂停必须持续喂狗，不得触发看门狗超时"
    assert backend.events.count(("RELEASE_ALL",)) >= 3
    assert not any(event[0] == "DOWN" for event in backend.events), "人工暂停期不得按任何键"
    assert perceiver.calls == 0, "人工暂停期不得跑重型感知"

    probe_state["paused"] = False
    runner.step_once(now=20.0)

    assert perceiver.calls == 1, "恢复后必须重新走正常感知链路"
    assert ("DOWN", "right") in backend.events, "恢复后必须继续正常挂机走位"
    assert backend.held_keys == frozenset({"right"})
