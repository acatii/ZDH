"""runtime：60 秒环形黑匣子、BotRunner 端到端闭环与感知真实接线验证。

覆盖：黑匣子时间窗淘汰 / 零磁盘开销 / 触发落盘；正常闭环的选技、脉冲与走位；
测谎让权即时全释放并落盘；感知异常触发急停、全释放与黑匣子导出；
ROI 血条直读、MinimapCalibrator 尺寸失配脱图、测谎省算力休眠与退出清零。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import random
import time

import numpy as np
import pytest

from arbiter.arbiter import PORTAL_TRANSITION_GRACE_SEC, Arbiter, ArbiterContext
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
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import SerialLinkDown
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import DOT_HOLD_SOURCE, MinimapScrollTracker
from perception.vision_worker import VisionResult
from runtime.blackbox import BlackboxRecorder
from runtime.runner import (
    PLAYER_NAME_TAG_OFFSET_X,
    PLAYER_NAME_TAG_OFFSET_Y,
    BotRunner,
    DefaultPerceptionAdapter,
    _StepStats,
)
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
    blind: bool = False,
    blind_duration: float = 0.0,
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
        is_blind=blind,
        blind_duration=blind_duration,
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
            blind=state.get("blind", False),
            blind_duration=state.get("blind_duration", 0.0),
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


class _SequencedDotTracker:
    """按调用次序返回黄点/陈旧框/None 的假追踪器，用于验证黄点丢失的分级处理。"""

    def __init__(self, frame_box: DetectionBox, dots: list[DetectionBox | None]) -> None:
        self._frame_box = frame_box
        self._dots = list(dots)
        self.calls = 0

    def detect(self, frame: FramePacket) -> DetectionBox:
        return self._frame_box

    def update(self, frame: FramePacket, roi=None) -> DetectionBox | None:
        index = min(self.calls, len(self._dots) - 1)
        self.calls += 1
        return self._dots[index]


class _BgAwareDotTracker:
    """记录传入的背景位移，并暴露真实位移/视觉静止信号的假追踪器。"""

    def __init__(self) -> None:
        self.bg_args: list[tuple[int, int] | None] = []
        self.last_real_delta: tuple[float, float] | None = (6.0, 0.0)
        self.last_visual_still: bool | None = False

    def detect(self, frame: FramePacket) -> DetectionBox:
        return DetectionBox("minimap_frame", 10, 10, 90, 70, 0.95, "white_frame")

    def update(
        self, frame: FramePacket, roi=None, bg_delta: tuple[int, int] | None = None
    ) -> DetectionBox:
        self.bg_args.append(bg_delta)
        return DetectionBox("yellow_dot", 40, 35, 44, 39, 0.9, "minimap_dot")


class _StaticScrollTracker:
    """固定位移的滚动配准桩：只验证"独立位移源"是否被正确读取。"""

    full_size = (100, 80)
    displacement: tuple[int, int] | None = (-4, 2)
    last_match_score: float | None = 0.93

    def locate(self, viewport, search_bounds=None):
        return (0, 0)


class _FlakyBackend(MockInputBackend):
    """模拟串口中断的输入后端：前 N 次写按键失败，重连成功后恢复。"""

    def __init__(self, failures: int, recoverable: bool = True) -> None:
        super().__init__()
        self._remaining_failures = failures
        self._recoverable = recoverable
        self._exhausted = False
        self.reconnects = 0

    @property
    def can_reconnect(self) -> bool:
        return self._recoverable

    @property
    def reconnect_exhausted(self) -> bool:
        return self._exhausted

    def _raw_key_down(self, key: str) -> None:
        self._maybe_fail()
        super()._raw_key_down(key)

    def _raw_pulse(self, key: str, duration_ms: int) -> None:
        self._maybe_fail()
        super()._raw_pulse(key, duration_ms)

    def _maybe_fail(self) -> None:
        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            raise SerialLinkDown("模拟串口断开")

    def try_reconnect(self, now: float | None = None) -> bool:
        self.reconnects += 1
        if not self._recoverable:
            self._exhausted = True
            return False
        return True


class _NullFrameSource(FrameSource):
    """前 N 帧返回 None（模拟窗口丢失），之后恢复出帧。"""

    def __init__(self, null_frames: int, image: np.ndarray) -> None:
        self._remaining_null = null_frames
        self._image = image
        self._seq = 0
        self.closed = False

    def read_frame(self) -> FramePacket | None:
        if self._remaining_null > 0:
            self._remaining_null -= 1
            return None
        self._seq += 1
        height, width = self._image.shape[:2]
        return FramePacket(
            frame_seq=self._seq,
            captured_at=time.monotonic(),
            image=self._image,
            width=width,
            height=height,
        )

    def close(self) -> None:
        self.closed = True


def _runner(
    tmp_path,
    perceiver,
    blackbox: BlackboxRecorder | None = None,
    source: FrameSource | None = None,
    sleep_on_yield: bool = True,
    lie_detect_probe=None,
    lie_alert=None,
    blind_alert=None,
    manual_pause_probe=None,
    manual_dump_probe=None,
    periodic_dump_interval_sec: float | None = None,
    backend: InputBackend | None = None,
    estop_alert=None,
    slow_step_ms: float = 35.0,
    sustained_slow_sec: float = 2.0,
) -> tuple[BotRunner, MockInputBackend, SafetyWatchdog, BlackboxRecorder]:
    skills = _skills()
    config = BotConfig.advanced(
        MAP_ID, skills, {"humanize.idle_pause_probability": 0.0}
    )
    arbiter = Arbiter()
    arbiter.bind(ArbiterContext(topology=MapTopology.from_dict(TOPO_DATA), skills=skills, config=config))
    executor = Executor(skills, config, rng=random.Random(11))
    backend = backend if backend is not None else MockInputBackend()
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
        blind_alert=blind_alert,
        manual_pause_probe=manual_pause_probe,
        manual_dump_probe=manual_dump_probe,
        periodic_dump_interval_sec=periodic_dump_interval_sec,
        estop_alert=estop_alert,
        slow_step_ms=slow_step_ms,
        sustained_slow_sec=sustained_slow_sec,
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
    assert payload[-1]["fail_code"] == "F004_FRAME_STALE"
    assert "F004_FRAME_STALE" in payload[-1]["fail_codes"]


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
    assert runner.failure_counts.get("F999_UNKNOWN", 0) >= 1
    assert "F999_UNKNOWN" in dumps[0].read_text(encoding="utf-8")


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


def test_player_anchor_holds_last_position_when_name_tag_occluded_and_expires():
    """名字被遮挡时先用上次位置续接，超过 1s 才显式失效回退，恢复后立即切回真实位置。"""
    name_tag = DetectionBox("player", 160, 376, 230, 402, 0.99, "template")
    monster = DetectionBox("monster", 150, 20, 170, 60, 0.9, "test")
    state = {"visible": True}

    def detect(_frame):
        return (monster, name_tag) if state["visible"] else (monster,)

    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=detect,
    )
    image = np.zeros((100, 200, 3), dtype=np.uint8)

    def observe(seq: int, now: float):
        return adapter.observe(
            FramePacket(seq, now, image, 200, 100, False), frozenset(), now
        ).player_box

    first = observe(1, 100.0)
    assert first is not None
    assert (first.x1, first.y1) == (
        160 + PLAYER_NAME_TAG_OFFSET_X,
        376 + PLAYER_NAME_TAG_OFFSET_Y,
    )

    state["visible"] = False
    held = observe(2, 100.5)
    assert held is not None
    assert (held.x1, held.y1) == (first.x1, first.y1), (
        "名字被遮挡的瞬间必须沿用上次识别到的位置，不能立刻掉回画面中心"
    )
    assert held.source == "player_hold", "续接状态必须显式标出来，不能伪装成实时识别"

    expired = observe(3, 101.5)
    assert expired is not None
    assert (
        (expired.x1 + expired.x2) / 2.0,
        (expired.y1 + expired.y2) / 2.0,
    ) == (100.0, 50.0), "丢失超过容忍上限必须显式失效并回退到画面中心降级锚点"

    state["visible"] = True
    recovered = observe(4, 101.6)
    assert recovered is not None
    assert (recovered.x1, recovered.y1) == (first.x1, first.y1), "名字恢复后要立刻切回真实识别位置"


def test_player_anchor_falls_back_to_map_bounds_camera_offset_when_name_missing():
    """名字缺失时用地图边界 + 世界坐标推算角色屏幕位置，而不是掉回画面中心。"""
    monster = DetectionBox("monster", 120, 40, 140, 60, 0.9, "test")
    locator = KinematicsFusionLocator()
    locator.reanchor(50.0, 30.0)
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster,),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 200, 100, False)

    anchor = adapter.observe(frame, frozenset(), 100.0).player_box

    assert anchor is not None
    assert anchor.source == "camera_bounds"
    assert (anchor.x1 + anchor.x2) / 2.0 == pytest.approx(50.0, abs=1.0)
    assert (anchor.y1 + anchor.y2) / 2.0 == pytest.approx(30.0, abs=1.0)


def test_camera_center_self_calibrates_from_nameplate_bias():
    """L2：镜头中心按名字锚点自标定，校准值贴合实测，原始模型值保持不变。"""
    locator = KinematicsFusionLocator()
    locator.reanchor(1000.0, 500.0)
    # 名字框中心 (735,402) → 锚点 (722,360)，比原始镜头预测 (640,360) 偏 82px
    name_tag = DetectionBox("player", 694, 394, 776, 410, 0.99, "template")
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (
            DetectionBox("monster", 150, 20, 170, 60, 0.9, "test"),
            name_tag,
        ),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 1280, 720, False)
    for index in range(20):
        adapter.observe(
            FramePacket(index, 100.0 + 0.05 * index, image, 1280, 720, False),
            frozenset(),
            100.0 + 0.05 * index,
        )

    raw = adapter._predicted_player_center(frame, calibrated=False)
    calibrated = adapter._predicted_player_center(frame)

    assert raw == pytest.approx((640.0, 360.0)), "原始模型不得被校准回路改写"
    assert calibrated[0] == pytest.approx(722.0, abs=1.0), "校准后预测应贴合名字锚点实测"
    assert calibrated[1] == pytest.approx(360.0, abs=1.0)


def test_anchor_judgement_frozen_after_observation_epoch_bump():
    """L3：观测换代后镜头模型短暂失真，冻结期内不得把名字锚点当锁错目标拒绝。"""
    locator = KinematicsFusionLocator()
    locator.reanchor(1000.0, 500.0)
    good = DetectionBox("player", 631, 394, 672, 410, 0.99, "template")
    wrong = DetectionBox("player", 160, 376, 230, 402, 0.99, "template")
    current = [good]
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (
            DetectionBox("monster", 150, 20, 170, 60, 0.9, "test"),
            current[0],
        ),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    for index in range(20):
        adapter.observe(
            FramePacket(index, 100.0 + 0.05 * index, image, 1280, 720, False),
            frozenset(),
            100.0 + 0.05 * index,
        )

    locator.bump_epoch()
    current[0] = wrong
    anchor = adapter.observe(
        FramePacket(99, 101.0, image, 1280, 720, False), frozenset(), 101.0
    ).player_box

    assert anchor is not None
    assert anchor.source == "template", "换代冻结期内应保留直接观测的名字锚点"


def test_perception_adapter_records_stage_timings():
    """感知各阶段必须计时：用于定位主循环 40ms 步长的瓶颈，不改变快照内容。"""
    frame_box = DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test")
    dot = DetectionBox("dot", 2, 2, 4, 4, 1.0, "test")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
    )
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 16, 16, False)

    adapter.observe(frame, frozenset(), 100.0)
    stages = adapter.last_stage_ms

    assert {"mm_frame", "mm_dot", "fusion", "targets", "anchor", "bars"} <= set(stages)
    assert all(value >= 0.0 for value in stages.values())


def test_step_stats_reports_stage_breakdown():
    stats = _StepStats(interval_sec=1.0)
    assert stats.record(0.0, 40.0, 2, "navigate", {"capture": 3.0, "mm_scroll": 20.0}) is None

    summary = stats.record(1.1, 40.0, 2, "navigate", {"capture": 5.0, "mm_scroll": 10.0})

    assert summary is not None
    assert "stage_ms" in summary
    assert "capture=4.0/5" in summary
    assert "mm_scroll=15.0/20" in summary


def test_player_anchor_rejects_name_tag_that_jumps_away_from_recent_bias(caplog):
    """名字模板突然跳到画面别处（锁到怪物名/地名）时必须拒绝，改用镜头推算。"""
    locator = KinematicsFusionLocator()
    # 站在地图中部：镜头横纵轴都跟随角色，推算位置可信（预测 = 画面中心 640,360）
    locator.reanchor(1000.0, 500.0)
    good = DetectionBox("player", 631, 394, 672, 410, 0.99, "template")
    wrong = DetectionBox("player", 160, 376, 230, 402, 0.99, "template")
    current = [good]
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (
            DetectionBox("monster", 150, 20, 170, 60, 0.9, "test"),
            current[0],
        ),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((720, 1280, 3), dtype=np.uint8)

    # 先用稳定正确的名字热身，建立「镜头模型系统偏置」基线
    for index in range(20):
        now = 100.0 + 0.05 * index
        adapter.observe(FramePacket(index, now, image, 1280, 720, False), frozenset(), now)

    current[0] = wrong
    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        anchor = adapter.observe(
            FramePacket(99, 101.0, image, 1280, 720, False), frozenset(), 101.0
        ).player_box

    assert anchor is not None
    assert anchor.source == "camera_bounds", "突跳的模板候选不得作为锚点"
    assert any("相对近期偏置突跳" in rec.message for rec in caplog.records)


def test_player_anchor_keeps_name_tag_when_camera_is_clamped_on_that_axis():
    """镜头被地图边界的夹住的那条轴，预测本身会偏上百像素，不得用它否决名字锚点。"""
    locator = KinematicsFusionLocator()
    # 贴地图底边：纵轴镜头已被夹住，横轴仍在跟随
    locator.reanchor(1000.0, 980.0)
    name_tag = DetectionBox("player", 585, 476, 720, 512, 0.99, "template")
    monster = DetectionBox("monster", 150, 20, 170, 60, 0.9, "test")
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, name_tag),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 1280, 720, False)

    anchor = adapter.observe(frame, frozenset(), 100.0).player_box

    assert anchor is not None
    assert anchor.source == "template", "纵轴不可信时不能因为纵轴偏差拒绝名字锚点"
    assert (anchor.x1 + anchor.x2) / 2.0 == pytest.approx(639.5, abs=1.0)
    assert (anchor.y1 + anchor.y2) / 2.0 == pytest.approx(452.0, abs=1.0)


def test_player_anchor_ignores_name_text_in_bottom_left_hud():
    """左下角 HUD 角色信息栏也显示角色名，不能把那里的文字当成脚下名字标签。"""
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 1280, 720, False)
    monster = DetectionBox("monster", 500, 300, 540, 340, 0.9, "test")
    hud_name = DetectionBox("player", 85, 702, 126, 718, 0.98, "template")
    real_name = DetectionBox("player", 180, 421, 221, 437, 0.97, "template")

    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (hud_name, real_name, monster),
    )

    anchor = adapter.observe(frame, frozenset(), 100.0).player_box

    assert anchor is not None
    assert (anchor.x1, anchor.y1) == (
        180 + PLAYER_NAME_TAG_OFFSET_X,
        421 + PLAYER_NAME_TAG_OFFSET_Y,
    )


def test_player_anchor_prefers_player_detection_and_falls_back_to_camera_center():
    """裁决层要靠 player_box 把怪框换算成世界坐标：优先玩家框，缺失时用画面中心。"""
    player = DetectionBox("player", 50, 20, 70, 60, 0.9, "test")
    monster = DetectionBox("monster", 150, 20, 170, 60, 0.9, "test")
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 200, 100, False)

    with_player = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, player),
    )
    assert with_player.observe(frame, frozenset(), 100.0).player_box is player

    # 模板模式识别的是「角色名字标签」：必须按固定偏移挪回身体中心
    name_tag = DetectionBox("player", 160, 376, 230, 402, 0.99, "template")
    tagged = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, name_tag),
    )
    shifted = tagged.observe(frame, frozenset(), 100.0).player_box
    assert shifted is not None
    assert (shifted.x1, shifted.y1) == (
        160 + PLAYER_NAME_TAG_OFFSET_X,
        376 + PLAYER_NAME_TAG_OFFSET_Y,
    ), "名字框必须换算成身体框，否则怪物纵向距离会整体偏掉"

    # 名字标签被局部续命时（source=template_track）依然是名字框，偏移必须照算
    tracked_tag = DetectionBox("player", 160, 376, 230, 402, 0.95, "template_track")
    tracked_adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, tracked_tag),
    )
    tracked_anchor = tracked_adapter.observe(frame, frozenset(), 100.0).player_box
    assert tracked_anchor is not None
    assert (tracked_anchor.x1, tracked_anchor.y1) == (
        160 + PLAYER_NAME_TAG_OFFSET_X,
        376 + PLAYER_NAME_TAG_OFFSET_Y,
    ), "续命得到的名片框漏算偏移，会把角色身体位置整体挪错"

    without_player = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster,),
    )
    anchor = without_player.observe(frame, frozenset(), 100.0).player_box
    assert anchor is not None, "有怪框时必须给出锚点，否则裁决层无法换算世界坐标"
    assert (
        (anchor.x1 + anchor.x2) / 2.0,
        (anchor.y1 + anchor.y2) / 2.0,
    ) == (100.0, 50.0), "镜头居中假设下锚点必须是画面中心"

    no_targets = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (),
    )
    assert no_targets.observe(frame, frozenset(), 100.0).player_box is None, (
        "没有任何目标时不得凭空猜玩家位置"
    )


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

    assert snapshot.map_id == MAP_ID, "标定尺寸不符只是本帧失位，不得当成换图清空地图 ID"
    assert snapshot.is_blind is True, "标定尺寸不符必须显式标记失位（交给盲区保护）"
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

    assert "脱图" not in intent.reason, (
        "单帧失位不得立即判脱图（否则每次过传送门/被遮挡都会踢停长跑）"
    )

    behind = dataclasses.replace(snapshot, blind_duration=1.0)
    stopped = arbiter.decide(behind, now=100.0 + PORTAL_TRANSITION_GRACE_SEC + 0.1)
    assert stopped.intent_type == "emergency_stop"
    assert "定位丢失" in stopped.reason, "失位超过盲区容忍仍必须急停"


def test_dot_hold_keeps_locator_out_of_blind_and_marks_stale():
    frame_box = DetectionBox("minimap_frame", 10, 10, 90, 70, 0.95, "white_frame")
    dot = DetectionBox("yellow_dot", 40, 35, 44, 39, 0.9, "minimap_dot")
    held = DetectionBox("yellow_dot", 40, 35, 44, 39, 0.5, DOT_HOLD_SOURCE)
    tracker = _SequencedDotTracker(frame_box, [dot, held, held, None])
    locator = KinematicsFusionLocator()
    adapter = DefaultPerceptionAdapter(
        tracker=tracker, bars=None, locator=locator, map_id=MAP_ID
    )
    image = np.full((100, 120, 3), 60, dtype=np.uint8)

    def observe(seq: int) -> WorldSnapshot:
        captured_at = 100.0 + seq * 0.02
        return adapter.observe(
            FramePacket(seq, captured_at, image, 120, 100, False), frozenset(), captured_at
        )

    fresh = observe(1)
    assert fresh.is_blind is False
    assert fresh.loc_source == "minimap_dot"
    assert fresh.debug_meta.get("dot_stale") is None

    # 宽限期：感知层给的是陈旧位置，绝不能当新观测（否则角色被钉在原处），
    # 但也绝不能因为没有观测就掉进盲区急停
    for seq in (2, 3):
        stale = observe(seq)
        assert stale.is_blind is False, "宽限期内不得触发盲区急停"
        assert stale.loc_source == DOT_HOLD_SOURCE, "陈旧观测必须在 loc_source 上显式标记"
        assert stale.debug_meta["dot_stale"] is True
        assert stale.debug_meta["dot_hold_frames"] == seq - 1
        assert stale.world_x == pytest.approx(fresh.world_x)
        assert stale.world_y == pytest.approx(fresh.world_y)

    # 感知层超出宽限后返回 None：必须立刻进入盲区保护，绝不续接旧位置
    expired = observe(4)
    assert expired.is_blind is True
    assert expired.loc_source == "blind"
    assert expired.debug_meta.get("dot_stale") is None
    assert expired.blind_duration > 0.0


def test_adapter_forwards_background_displacement_as_independent_evidence():
    frame_box = DetectionBox("minimap_frame", 10, 10, 90, 70, 0.95, "white_frame")
    image = np.full((100, 120, 3), 60, dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 120, 100, False)

    tracker = _BgAwareDotTracker()
    adapter = DefaultPerceptionAdapter(
        tracker=tracker,
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        scroll_tracker=_StaticScrollTracker(),
    )

    snapshot = adapter.observe(frame, frozenset(), 100.0)

    assert tracker.bg_args == [(-4, 2)], "背景位移必须作为独立证据喂给黄点追踪器"
    assert snapshot.debug_meta["bg_delta"] == (-4, 2)
    assert snapshot.debug_meta["dot_real_delta"] == (6.0, 0.0)
    assert snapshot.debug_meta["visual_still"] is False

    # 不支持 bg_delta 形参的旧追踪器必须照常工作（逐帧反射探测只在首次发生）
    legacy = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, DetectionBox("yellow_dot", 40, 35, 44, 39, 0.9, "minimap_dot")),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        scroll_tracker=_StaticScrollTracker(),
    )
    legacy_snapshot = legacy.observe(FramePacket(2, 100.0, image, 120, 100, False), frozenset(), 100.0)
    assert legacy_snapshot.loc_source == "minimap_dot"
    assert "dot_real_delta" not in legacy_snapshot.debug_meta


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
    assert len(reset_calls) == 1, "首帧未检出不得立即退出测谎"
    assert backend.is_muted is True, "确认窗内必须保持静音让权"
    assert locator.vx == 0.0 and locator.vy == 0.0

    for offset in (10.19, 10.29, 10.39, 10.49):
        runner.step_once(now=offset)

    assert source.reads == 6, "确认窗内每帧都要复查画面"
    assert perceiver.calls == 6
    assert len(reset_calls) == 2, "确认退出测谎同样要清理瞬态"
    assert backend.is_muted is False
    assert locator.vx == 0.0 and locator.vy == 0.0
    assert locator.is_blind is False


def test_lie_exit_requires_five_frames_even_when_time_elapsed(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"lie": True}, {"world": (50.0, 0.0)}]),
    )
    runner.step_once(now=0.0)
    for timestamp in (0.1, 0.175, 0.25, 0.325):
        runner.step_once(now=timestamp)

    assert runner._lie_active is True, "未满 5 帧不得退出测谎"
    assert backend.is_muted is True


def test_lie_exit_requires_three_hundred_ms_even_with_five_frames(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"lie": True}, {"world": (50.0, 0.0)}]),
    )
    runner.step_once(now=0.0)
    for timestamp in (0.1, 0.17, 0.24, 0.31, 0.399):
        runner.step_once(now=timestamp)

    assert runner._lie_active is True, "5 帧但仅 299ms 不得退出"
    assert backend.is_muted is True


def test_lie_exit_boundary_five_frames_and_three_hundred_ms(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"lie": True}, {"world": (50.0, 0.0)}]),
    )
    runner.step_once(now=0.0)
    for timestamp in (0.1, 0.17, 0.24, 0.31, 0.4):
        runner.step_once(now=timestamp)

    assert runner._lie_active is False, "5 帧且满 300ms 必须退出"
    assert backend.is_muted is False


def test_lie_exit_dropped_frame_does_not_advance_confirmation(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver(
            [
                {"lie": True},
                {"world": (50.0, 0.0)},
                {"world": (50.0, 0.0), "stale": True},
                {"world": (50.0, 0.0)},
            ]
        ),
    )
    runner.step_once(now=0.0)
    for timestamp in (0.1, 0.2, 0.3, 0.4):
        runner.step_once(now=timestamp)
    runner.step_once(now=0.5)  # 陈旧帧：不得计入确认窗

    assert runner._lie_active is True, "丢帧/陈旧帧不得推进退出计时"
    assert backend.is_muted is True

    runner.step_once(now=0.6)
    assert runner._lie_active is False, "恢复有效帧并补足 5 帧后才允许退出"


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

    for index in range(3):
        runner.step_once(now=1.0 + index * 0.01)

    assert watchdog.is_estopped is False, "人工暂停必须持续喂狗，不得触发看门狗超时"
    assert backend.events.count(("RELEASE_ALL",)) >= 3
    assert not any(event[0] == "DOWN" for event in backend.events), "人工暂停期不得按任何键"
    assert perceiver.calls == 0, "人工暂停期不得跑重型感知"

    probe_state["paused"] = False
    runner.step_once(now=20.0)

    assert perceiver.calls == 1, "恢复后必须重新走正常感知链路"
    assert ("DOWN", "right") in backend.events, "恢复后必须继续正常挂机走位"
    assert backend.held_keys == frozenset({"right"})


def _hp_bar_frame(fill_ratio: float | None) -> np.ndarray:
    """构造带血条的帧；fill_ratio=None 表示把血条 ROI 故意遮黑。"""
    image = np.full((40, 160, 3), 128, dtype=np.uint8)
    if fill_ratio is None:
        image[10:20, 10:110] = 0
    else:
        filled = int(round(100 * fill_ratio))
        image[10:20, 10:10 + filled] = (0, 0, 255)
    return image


def test_runner_hp_occluded_marks_unknown_stops_and_recovers(tmp_path, caplog):
    skills = _skills()
    config = BotConfig.advanced(MAP_ID, skills, {"humanize.idle_pause_probability": 0.0})
    arbiter = Arbiter()
    arbiter.bind(ArbiterContext(topology=MapTopology.from_dict(TOPO_DATA), skills=skills, config=config))
    executor = Executor(skills, config, rng=random.Random(5))
    backend = MockInputBackend()
    watchdog = SafetyWatchdog(backend, main_timeout_sec=0.5, heartbeat_interval_sec=0.01)
    locator = KinematicsFusionLocator()
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        hp_roi=(10, 10, 100, 10),
        hp_hsv_range=((0, 120, 120), (10, 255, 255)),
    )
    source = MockFrameSource(
        [_hp_bar_frame(0.8), _hp_bar_frame(None), _hp_bar_frame(0.8)]
    )
    runner = BotRunner(
        source,
        tracker=None,
        bars=None,
        locator=locator,
        arbiter=arbiter,
        executor=executor,
        backend=backend,
        watchdog=watchdog,
        blackbox=BlackboxRecorder(),
        blackbox_dir=tmp_path,
        perceiver=adapter,
        map_id=MAP_ID,
    )

    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        snapshot1, intent1, _ = runner.step_once(now=1.0)
        snapshot2, intent2, _ = runner.step_once(now=1.03)
        held_after_unknown = backend.held_keys
        snapshot3, intent3, _ = runner.step_once(now=1.06)

    assert snapshot1.hp_ratio == pytest.approx(0.8, abs=0.02)
    assert intent1.intent_type != "emergency_stop"
    assert ("DOWN", "right") in backend.events

    assert snapshot2.hp_ratio < 0.0, "血条被遮挡必须显式输出未知血量"
    assert snapshot2.debug_meta.get("hp_unknown") is True
    assert intent2.intent_type == "emergency_stop"
    assert ("RELEASE_ALL",) in backend.events
    assert any("血量未知" in record.getMessage() for record in caplog.records)
    assert held_after_unknown == frozenset(), "血量未知必须停止一切按键输出"

    assert snapshot3.hp_ratio == pytest.approx(0.8, abs=0.02)
    assert intent3.intent_type != "emergency_stop", "血条恢复后必须自动继续挂机"
    assert backend.held_keys == frozenset({"right"})


def test_runner_blind_timeout_stops_once_and_recovers(tmp_path):
    alerts: list[str] = []
    perceiver = ScriptedPerceiver(
        [
            {"world": (50.0, 0.0)},
            {"world": (50.0, 0.0), "blind": True, "blind_duration": 0.10},
            {"world": (50.0, 0.0), "blind": True, "blind_duration": 0.28},
            {"world": (50.0, 0.0), "blind": True, "blind_duration": 0.40},
            {"world": (50.0, 0.0)},
        ]
    )
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path, perceiver, blind_alert=alerts.append
    )

    runner.step_once(now=1.0)
    assert ("DOWN", "right") in backend.events
    held_before_blind = backend.held_keys
    assert held_before_blind == frozenset({"right"})

    runner.step_once(now=1.03)
    assert backend.held_keys == held_before_blind, "短盲区必须允许沿用惯性继续输出"

    runner.step_once(now=1.06)
    assert ("RELEASE_ALL",) in backend.events
    assert backend.held_keys == frozenset(), "盲区超时必须立即全释放"
    assert len(alerts) == 1, "盲区急停提醒必须仅在边沿触发一次"

    runner.step_once(now=1.09)
    assert len(alerts) == 1, "持续盲区不得重复提醒"

    runner.step_once(now=1.12)
    assert backend.held_keys == frozenset({"right"}), "恢复定位后必须自动继续正常输出"


def test_step_once_reports_step_cost_ms(tmp_path, caplog):
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}])
    )

    assert runner.last_step_ms == 0.0
    with caplog.at_level(logging.DEBUG, logger="runtime.runner"):
        runner.step_once(now=1.0)
    assert runner.last_step_ms >= 0.0
    per_frame = [
        record
        for record in caplog.records
        if "帧处理完成" in record.getMessage()
    ]
    assert per_frame, "逐帧日志必须保留在 DEBUG"
    assert all(record.levelno == logging.DEBUG for record in per_frame)

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="runtime.runner"):
        runner.step_once(now=2.2)
    summary = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "运行统计" in record.getMessage()
    ]
    assert len(summary) == 1, "每秒最多输出一行聚合统计"
    message = summary[0].getMessage()
    assert "fps=" in message and "p95=" in message and "step_ms" in message
    assert not any(
        record.levelno == logging.INFO and "帧处理完成" in record.getMessage()
        for record in caplog.records
    ), "逐帧日志不得再占用 INFO"


# ---------------- 滚动小地图换算 ----------------

def test_adapter_scroll_tracker_outputs_full_world_position():
    rng = np.random.default_rng(11)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    scroll = MinimapScrollTracker(full)
    calibrator = MinimapCalibrator(
        CalibrationProfile(
            map_id=MAP_ID,
            content_width=200,
            content_height=200,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=1.0,
            scale_y=1.0,
            bounds=(0.0, 0.0, 200.0, 200.0),
        )
    )
    image = np.full((200, 200, 3), 50, np.uint8)
    image[10:50, 10:50] = full[80:120, 60:100]
    frame_box = DetectionBox("minimap_frame", 10, 10, 50, 50, 0.95, "white_frame")
    dot = DetectionBox("player_dot", 20, 20, 26, 26, 0.9, "yellow_dot")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=calibrator,
        scroll_tracker=scroll,
    )

    frame = FramePacket(frame_seq=1, captured_at=1.0, image=image, width=200, height=200)
    snapshot = adapter.observe(frame, frozenset(), now=1.0)

    assert snapshot.map_id == MAP_ID
    assert snapshot.world_x == pytest.approx(73.0, abs=0.5), "必须是 scroll_x + 点偏移"
    assert snapshot.world_y == pytest.approx(93.0, abs=0.5)

    blocked = np.full((200, 200, 3), 50, np.uint8)
    blocked[10:50, 10:50] = 20
    frame2 = FramePacket(frame_seq=2, captured_at=1.1, image=blocked, width=200, height=200)
    snapshot2 = adapter.observe(frame2, frozenset(), now=1.1)

    assert snapshot2.map_id == MAP_ID, "配准失败只算失位，不得当成换图"
    assert snapshot2.is_blind is True, "配准失败必须显式标记失位"


def test_perception_warnings_are_throttled_on_repeated_scroll_failure(caplog):
    """脱图时滚动配准会连续失败几十帧，告警必须节流，不能按帧刷屏。"""
    rng = np.random.default_rng(11)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    calibrator = MinimapCalibrator(
        CalibrationProfile(
            map_id=MAP_ID,
            content_width=200,
            content_height=200,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=1.0,
            scale_y=1.0,
            bounds=(0.0, 0.0, 200.0, 200.0),
        )
    )
    frame_box = DetectionBox("minimap_frame", 10, 10, 50, 50, 0.95, "white_frame")
    dot = DetectionBox("player_dot", 20, 20, 26, 26, 0.9, "yellow_dot")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=calibrator,
        scroll_tracker=MinimapScrollTracker(full),
    )

    # 纯色视口既无地形信息也无法配准：每帧都会走「配准失败 → 本帧失位」分支
    blank = np.full((200, 200, 3), 50, np.uint8)
    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        for seq in range(1, 21):
            frame = FramePacket(
                frame_seq=seq, captured_at=float(seq), image=blank.copy(), width=200, height=200
            )
            snapshot = adapter.observe(frame, frozenset(), now=float(seq))
            assert snapshot.map_id == MAP_ID, "配准失败只是失位，不得当成换图清空地图 ID"
            assert snapshot.is_blind is True, "配准失败必须显式标记失位，交给盲区保护"

    failures = [rec for rec in caplog.records if "滚动小地图配准失败" in rec.getMessage()]
    assert len(failures) == 1, f"同一节流窗口内只允许 1 条告警，实际 {len(failures)} 条"


def test_perception_log_throttle_reopens_after_interval(caplog):
    """节流窗口过期后必须放行新事件，不能把后续故障永久静音。"""
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(
            DetectionBox("minimap_frame", 0, 0, 10, 10, 0.9, "white_frame"),
            DetectionBox("player_dot", 1, 1, 3, 3, 0.9, "yellow_dot"),
        ),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
    )
    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        adapter._log_throttled(logging.WARNING, "k", "第一条")
        adapter._log_throttled(logging.WARNING, "k", "第二条")
        adapter._log_throttled(logging.WARNING, "k", "第三条", interval_sec=0.0)

    assert [rec.getMessage() for rec in caplog.records] == ["第一条", "第三条"]


def test_adapter_uses_vr_scroll_fallback_when_yellow_dot_missing():
    rng = np.random.default_rng(31)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    scroll = MinimapScrollTracker(full)
    calibrator = MinimapCalibrator(
        CalibrationProfile(
            map_id=MAP_ID,
            content_width=200,
            content_height=200,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=1.0,
            scale_y=1.0,
            bounds=(0.0, 0.0, 200.0, 200.0),
        )
    )
    image = np.full((200, 200, 3), 50, np.uint8)
    # 视口 100x100 取自完整小地图 (60,80)，VR 镜头范围 (10,10,190,190)
    image[10:110, 10:110] = full[80:180, 60:160]
    frame_box = DetectionBox("minimap_frame", 10, 10, 110, 110, 0.95, "white_frame")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, None),  # type: ignore[arg-type]
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=calibrator,
        scroll_tracker=scroll,
        map_bounds=(10.0, 10.0, 190.0, 190.0),
    )

    frame = FramePacket(frame_seq=1, captured_at=1.0, image=image, width=200, height=200)
    snapshot = adapter.observe(frame, frozenset(), now=1.0)

    assert snapshot.map_id == MAP_ID
    assert snapshot.loc_source == "vr_scroll"
    assert snapshot.is_blind is False
    # 可见区域 [60,80,160,180] 中心即镜头未夹边时的角色位置 (110,130)
    assert snapshot.world_x == pytest.approx(110.0, abs=0.5)
    assert snapshot.world_y == pytest.approx(130.0, abs=0.5)
    assert snapshot.debug_meta["visible_world_rect"] == pytest.approx(
        (60.0, 80.0, 160.0, 180.0)
    )
    assert snapshot.debug_meta["scroll_offset"] == (60, 80)
    assert snapshot.debug_meta["loc_fallback"] == "vr_scroll"
    assert snapshot.debug_meta["vr_bounds"] == (10.0, 10.0, 190.0, 190.0)


def test_adapter_keeps_blind_when_vr_fallback_axis_is_undetermined():
    rng = np.random.default_rng(32)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    scroll = MinimapScrollTracker(full)
    calibrator = MinimapCalibrator(
        CalibrationProfile(
            map_id=MAP_ID,
            content_width=200,
            content_height=200,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=1.0,
            scale_y=1.0,
            bounds=(0.0, 0.0, 200.0, 200.0),
        )
    )
    image = np.full((200, 200, 3), 50, np.uint8)
    # 滚动到最左下：镜头顶到 VR 边界，无法仅靠镜头确定角色坐标
    image[10:110, 10:110] = full[10:110, 10:110]
    frame_box = DetectionBox("minimap_frame", 10, 10, 110, 110, 0.95, "white_frame")
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, None),  # type: ignore[arg-type]
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=calibrator,
        scroll_tracker=scroll,
        map_bounds=(10.0, 10.0, 190.0, 190.0),
    )

    frame = FramePacket(frame_seq=1, captured_at=1.0, image=image, width=200, height=200)
    snapshot = adapter.observe(frame, frozenset(), now=1.0)

    assert snapshot.loc_source == "blind"
    assert snapshot.is_blind is True
    assert "visible_world_rect" in snapshot.debug_meta


# ---------------- 串口断链容忍与重连 ----------------

def test_runner_tolerates_transient_serial_disconnect(tmp_path):
    backend = _FlakyBackend(failures=2)
    runner, _backend, watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}]), backend=backend
    )

    runner.run(max_steps=5, step_interval_sec=0.001)

    assert backend.reconnects == 2, "两帧断链应各触发一次重连"
    assert watchdog.is_estopped is False, "瞬时断链不得触发看门狗急停"
    assert ("DOWN", "right") in backend.events, "重连后必须继续正常下发按键"
    assert runner.failure_counts.get("F005_SERIAL_DISCONNECT", 0) >= 1


def test_runner_records_port_cooldown_fail_code(tmp_path):
    class _CooldownBackend(_FlakyBackend):
        def __init__(self) -> None:
            super().__init__(failures=1, recoverable=True)
            self.reconnect_in_cooldown = True

        def try_reconnect(self, now: float | None = None) -> bool:
            self.reconnects += 1
            self.reconnect_in_cooldown = True
            return False

    backend = _CooldownBackend()
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}]), backend=backend
    )

    runner.run(max_steps=1, step_interval_sec=0.001)

    assert runner.failure_counts.get("F005_SERIAL_DISCONNECT", 0) >= 1
    assert runner.failure_counts.get("F006_PORT_COOLDOWN", 0) >= 1


def test_runner_stops_when_serial_reconnect_exhausted(tmp_path):
    backend = _FlakyBackend(failures=1, recoverable=False)
    runner, _backend, watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}]), backend=backend
    )

    with pytest.raises(SerialLinkDown):
        runner.run(max_steps=3, step_interval_sec=0.001)

    assert watchdog.is_estopped is True, "重连耗尽必须走致命停机"
    assert list(tmp_path.glob("blackbox_*.jsonl")), "致命停机必须导出黑匣子"


# ---------------- 定时分段与手动抓拍黑匣子 ----------------

def test_runner_periodic_dump_contains_three_key_fields(tmp_path):
    perceiver = ScriptedPerceiver(
        [{"world": (50.0, 0.0), "monsters": ((60.0, 0.0),)}]
    )
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path, perceiver, periodic_dump_interval_sec=10.0
    )

    runner.step_once(now=0.0)
    runner.step_once(now=5.0)
    assert list(tmp_path.glob("blackbox_periodic_*.jsonl")) == []

    runner.step_once(now=10.5)
    _recorder.flush()

    dumps = list(tmp_path.glob("blackbox_periodic_*.jsonl"))
    assert len(dumps) == 1
    lines = dumps[0].read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    record = json.loads(lines[0])
    assert record["step_ms"] >= 0.0
    assert record["target_count"] == 2
    assert "reason" not in record
    assert record["intent_reason"], "黑匣子必须记录裁决原因"


def test_runner_run_flushes_blackbox_on_exit(tmp_path):
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"world": (50.0, 0.0)}]),
        manual_dump_probe=lambda: True,
    )

    runner.run(max_steps=1, step_interval_sec=0.001)

    dumps = list(tmp_path.glob("blackbox_manual_snapshot_*.jsonl"))
    assert len(dumps) == 1, "退出时必须 flush 异步黑匣子"


def test_runner_manual_dump_probe_triggers_snapshot_once(tmp_path):
    requested = {"value": True}
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"world": (50.0, 0.0)}]),
        manual_dump_probe=lambda: requested["value"],
    )

    runner.step_once(now=1.0)
    _recorder.flush()
    dumps = list(tmp_path.glob("blackbox_manual_snapshot_*.jsonl"))
    assert len(dumps) == 1

    requested["value"] = False
    runner.step_once(now=1.03)
    assert len(list(tmp_path.glob("blackbox_manual_snapshot_*.jsonl"))) == 1


# ---------------- 窗口丢失等待状态机 ----------------

def test_runner_window_lost_waits_without_serial_traffic(tmp_path, caplog):
    source = _NullFrameSource(10, np.full((16, 16, 3), 128, dtype=np.uint8))
    runner, backend, watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}]), source=source
    )

    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        for index in range(10):
            runner.step_once(now=1.0 + index * 0.03)
        events_while_waiting = list(backend.events)

        assert watchdog.is_estopped is False, "等待期持续喂狗不得超时"

        for index in range(10, 14):
            runner.step_once(now=1.0 + index * 0.03)

    assert events_while_waiting.count(("RELEASE_ALL",)) == 1, "等待期间只能全释放一次"
    messages = [record.getMessage() for record in caplog.records]
    assert sum(1 for message in messages if "已全部松手并进入等待状态" in message) == 1
    assert ("DOWN", "right") in backend.events, "画面恢复后必须继续正常输出"
    assert ("RELEASE_ALL",) in backend.events
    assert backend.held_keys == frozenset({"right"})


# ---------------- 物理急停接线 ----------------

def test_physical_estop_clears_holds_alerts_and_resumes(tmp_path):
    alerts: list[str] = []
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"world": (50.0, 0.0)}]),
        estop_alert=alerts.append,
    )

    runner.step_once(now=1.0)
    assert backend.held_keys == frozenset({"right"})

    assert runner.request_estop("E:physical_estop") is True
    assert backend.held_keys == frozenset(), "物理急停必须清空持键缓存并全释放"
    assert runner.is_estopped is True
    assert "physical_estop" in runner.estop_reason
    assert len(alerts) == 1 and "physical_estop" in alerts[0]
    mark = len(backend.events)

    snapshot, intent, _cmd = runner.step_once(now=1.03)
    assert snapshot is not None
    assert intent.intent_type == "yield", "急停锁存期必须让权"
    assert backend.held_keys == frozenset()
    assert not any(event[0] == "DOWN" for event in backend.events[mark:]), (
        "急停锁存期不得再按任何键"
    )

    assert runner.request_estop("E:physical_estop") is False, "重复急停必须幂等"
    assert len(alerts) == 1, "重复急停不得重复告警"

    assert runner.clear_estop("人工恢复") is True
    _snapshot, intent, _cmd = runner.step_once(now=1.06)
    assert intent.intent_type != "yield"
    assert backend.held_keys == frozenset({"right"}), "恢复后必须能重新走位"


def test_physical_estop_before_first_frame_is_safe(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}])
    )

    runner.request_estop("E:physical_estop")
    _snapshot, intent, _cmd = runner.step_once(now=1.0)

    assert intent.intent_type == "yield"
    assert backend.held_keys == frozenset()
    assert ("DOWN", "right") not in backend.events


def test_f12_estop_works_while_lie_muted_and_resume_is_explicit(tmp_path):
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"lie": True}, {"world": (50.0, 0.0)}]),
    )
    runner.step_once(now=0.0)
    assert backend.is_muted is True

    assert runner.request_estop("F12 瞬时急停") is True
    assert backend.is_stopped is True, "F12 在静音状态下仍必须建立硬锁"
    assert ("RELEASE_ALL",) in backend.events

    backend.unmute()
    assert backend.is_stopped is True, "普通恢复路径不得解除急停硬锁"

    assert runner.clear_estop("F9 显式恢复") is True
    assert backend.is_stopped is False
    assert backend.is_muted is False

    runner.step_once(now=0.1)
    assert backend.is_muted is True, "测谎仍生效时必须重新静音"
    assert ("DOWN", "right") not in backend.events

    for timestamp in (0.2, 0.3, 0.4, 0.5):
        runner.step_once(now=timestamp)
    assert runner._lie_active is False
    assert backend.is_muted is False

    runner.step_once(now=0.6)
    assert ("DOWN", "right") in backend.events, "显式恢复并确认测谎结束后才允许重新输出"


def test_estop_state_still_polls_hotkey_probe(tmp_path):
    polled: list[int] = []

    def probe() -> bool:
        polled.append(1)
        return False

    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path,
        ScriptedPerceiver([{"world": (50.0, 0.0)}]),
        manual_pause_probe=probe,
    )
    runner.request_estop("E:physical_estop")

    runner.step_once(now=1.0)

    assert polled == [1], "急停锁存期仍须轮询热键探针，保证 F10/F9 可用"


# ---------------- 慢帧分级与日志体积 ----------------

class _DelayPerceiver:
    """按可调延时产出快照，用于模拟同步推理慢帧。"""

    def __init__(self) -> None:
        self.delay_sec = 0.0
        self.calls = 0

    def observe(self, frame, last_holds: frozenset[str], now: float) -> WorldSnapshot:
        self.calls += 1
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        return _snapshot(captured_at=now)


def test_single_slow_frame_degrades_interval_without_releasing(tmp_path):
    perceiver = _DelayPerceiver()
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path, perceiver, slow_step_ms=5.0, sustained_slow_sec=10.0
    )

    perceiver.delay_sec = 0.03
    runner.step_once(now=1.0)
    assert runner.step_interval_scale > 1.0, "慢帧必须先降频"
    assert ("RELEASE_ALL",) not in backend.events, "单帧慢不得松手抖动"
    assert runner.is_estopped is False

    perceiver.delay_sec = 0.0
    runner.step_once(now=1.1)
    assert runner.step_interval_scale == 1.0, "恢复快帧后必须恢复正常步频"


def test_sustained_slow_frames_stop_once(tmp_path):
    perceiver = _DelayPerceiver()
    perceiver.delay_sec = 0.03
    runner, backend, _watchdog, _recorder = _runner(
        tmp_path, perceiver, slow_step_ms=5.0, sustained_slow_sec=0.01
    )

    runner.step_once(now=1.0)
    assert ("RELEASE_ALL",) not in backend.events, "首次慢帧只降频"
    runner.step_once(now=1.02)

    assert runner.is_running is False, "持续慢帧必须停手"
    assert runner.is_estopped is True
    assert backend.events.count(("RELEASE_ALL",)) == 1, "停手只允许全释放一次"


def test_frame_logs_are_debug_and_info_is_aggregated(tmp_path, caplog):
    runner, _backend, _watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{"world": (50.0, 0.0)}])
    )

    with caplog.at_level(logging.DEBUG, logger="runtime.runner"):
        for index in range(10):
            runner.step_once(now=1.0 + index * 0.03)
        infos_before = [
            record
            for record in caplog.records
            if record.levelno >= logging.INFO and record.name == "runtime.runner"
        ]
        runner.step_once(now=2.2)
        infos_after = [
            record
            for record in caplog.records
            if record.levelno >= logging.INFO and record.name == "runtime.runner"
        ]

    assert infos_before == [], "逐帧信息不得占用 INFO"
    assert len(infos_after) == 1, "每跨 1 秒只允许一行聚合统计"
    text = infos_after[0].getMessage()
    assert "fps=" in text and "p95=" in text and "frames=" in text
    # 8h 日志预算：1 行/秒、单行 <= 256 字节 → 约 7.4MB，远低于 50MB
    assert len(text.encode("utf-8")) <= 256
    per_frame = [
        record
        for record in caplog.records
        if "帧处理完成" in record.getMessage()
    ]
    assert len(per_frame) == 11
    assert all(record.levelno == logging.DEBUG for record in per_frame)


def test_adapter_rejects_minimap_observation_off_platform():
    """预测仍在平台上、小地图观测却落在无平台区域时必须拒绝该帧观测。"""
    rng = np.random.default_rng(41)
    full = rng.integers(0, 255, (200, 200, 3), dtype=np.uint8)
    scroll = MinimapScrollTracker(full)
    calibrator = MinimapCalibrator(
        CalibrationProfile(
            map_id=MAP_ID,
            content_width=200,
            content_height=200,
            origin_x=0.0,
            origin_y=0.0,
            scale_x=1.0,
            scale_y=1.0,
            bounds=(0.0, 0.0, 200.0, 200.0),
        )
    )
    image = np.full((200, 200, 3), 50, np.uint8)
    image[0:100, 0:100] = full[0:100, 0:100]
    frame_box = DetectionBox("minimap_frame", 0, 0, 100, 100, 0.95, "white_frame")
    dot = DetectionBox("dot", 5, 5, 9, 9, 0.9, "yellow_dot")
    locator = KinematicsFusionLocator()
    locator.reanchor(100.0, 100.0)
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),  # type: ignore[arg-type]
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        calibrator=calibrator,
        scroll_tracker=scroll,
        map_bounds=(0.0, 0.0, 200.0, 200.0),
        stand_check=lambda x, y: 90.0 <= y <= 110.0,
    )
    frame = FramePacket(frame_seq=1, captured_at=1.0, image=image, width=200, height=200)

    snapshot = adapter.observe(frame, frozenset(), now=1.0)
    assert snapshot.debug_meta.get("minimap_rejected") == "off_platform"
    # 观测约 (7,7) 被拒绝，坐标仍保持在平台上的预测值
    assert snapshot.world_y == pytest.approx(100.0, abs=1.0)

    # 连续超过容忍时长仍落在无平台区域 → 判定为地图缺段，改用观测值
    later = adapter.observe(frame, frozenset(), now=5.0)
    assert later.world_y < 20.0


def test_dot_clamped_y_flagged_only_at_viewport_top_and_max_scroll():
    full = np.zeros((322, 179, 3), np.uint8)
    scroll = MinimapScrollTracker(full)
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(
            DetectionBox("minimap_frame", 0, 0, 179, 112, 0.9, "white_frame"), None
        ),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        calibrator=None,
        scroll_tracker=scroll,
    )
    frame_box = DetectionBox("minimap_frame", 0, 0, 179, 112, 0.9, "white_frame")

    # 视口 112 高、底图 322 高 → 最大滚动 210；贴顶 + 滚动到界才算钳制
    assert adapter._is_dot_clamped_y(frame_box, (0, 210), 28.0) is True
    assert adapter._is_dot_clamped_y(frame_box, (0, 209), 28.0) is True
    # 黄点不在顶部 → 不是钳制
    assert adapter._is_dot_clamped_y(frame_box, (0, 210), 60.0) is False
    # 滚动未到上限 → 黄点可以继续上移，不是钳制
    assert adapter._is_dot_clamped_y(frame_box, (0, 150), 28.0) is False
    # 配准失败（None）不得误判
    assert adapter._is_dot_clamped_y(frame_box, None, 28.0) is False


def test_anchor_bias_warning_is_emitted_once_per_session(caplog):
    """偏置随位置漂移会反复跨阈值：只允许每会话提示一次，不能变成刷屏告警。"""
    locator = KinematicsFusionLocator()
    locator.reanchor(1000.0, 500.0)
    # 偏置 120px：超过 80px 的标定提示阈值，但不至于触发候选拒绝（阈值 220px）
    tag = [DetectionBox("player", 694, 394, 776, 410, 0.99, "template")]
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        target_detector=lambda _frame: (
            DetectionBox("monster", 150, 20, 170, 60, 0.9, "test"),
            tag[0],
        ),
        map_bounds=(0.0, 0.0, 2000.0, 1000.0),
    )
    image = np.zeros((720, 1280, 3), dtype=np.uint8)

    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        for index in range(80):
            now = 100.0 + 0.05 * index
            adapter.observe(FramePacket(index, now, image, 1280, 720, False), frozenset(), now)

    warnings = [rec for rec in caplog.records if "稳定偏置" in rec.getMessage()]
    assert len(warnings) == 1, f"偏置提示应只出现一次，实际 {len(warnings)} 次"


def test_wait_next_does_not_add_extra_interval_on_slow_steps(tmp_path):
    """步长按目标周期补齐：慢帧时不得再额外睡满一个周期（40ms 步被压成 70ms 的元凶）。"""
    runner, _backend, watchdog, _recorder = _runner(tmp_path, ScriptedPerceiver([{}]))
    try:
        started = time.monotonic() - 0.05  # 本步已耗时 50ms，超过 30ms 目标周期
        begin = time.monotonic()
        runner._wait_next(0.03, started)
        waited = time.monotonic() - begin

        assert waited < 0.01, f"已超周期时不得再睡，实际等了 {waited * 1000:.1f}ms"
    finally:
        runner.stop()
        watchdog.stop()


def test_wait_next_fills_remaining_cycle_time(tmp_path):
    runner, _backend, watchdog, _recorder = _runner(tmp_path, ScriptedPerceiver([{}]))
    try:
        started = time.monotonic()
        begin = time.monotonic()
        runner._wait_next(0.03, started)
        waited = time.monotonic() - begin

        assert 0.02 <= waited <= 0.09, f"不足周期时应补齐到 30ms，实际 {waited * 1000:.1f}ms"
    finally:
        runner.stop()
        watchdog.stop()


def test_run_honours_short_target_step(tmp_path):
    """60fps 档必须真的跑到 60fps 附近：Windows 默认 15.6ms 定时器会把 16.7ms 睡成 31ms。"""
    runner, _backend, watchdog, _recorder = _runner(
        tmp_path, ScriptedPerceiver([{}] * 40)
    )
    try:
        runner._stop_event.clear()
        started = time.monotonic()
        runner.run(max_steps=20, step_interval_sec=0.0167)
        cycles = 20
        per_step = (time.monotonic() - started) / cycles

        assert per_step < 0.024, f"20 步平均 {per_step * 1000:.1f}ms，60fps 档未生效"
    finally:
        runner.stop()
        watchdog.stop()


# ---------------- 后台视觉（三级流水 + 延迟补偿） ----------------

class _CountingTracker:
    """记录 detect/update/reset_dot 调用的假追踪器，用于判定调用归属与回退路径。"""

    def __init__(self, frame_box: DetectionBox, dot: DetectionBox) -> None:
        self._frame_box = frame_box
        self._dot = dot
        self.detects = 0
        self.updates = 0
        self.resets = 0

    def detect(self, frame: FramePacket) -> DetectionBox:
        self.detects += 1
        return self._frame_box

    def update(self, frame: FramePacket, roi=None) -> DetectionBox:
        self.updates += 1
        return self._dot

    def reset_dot(self) -> None:
        self.resets += 1


class _StubVisionWorker:
    """视觉线程替身：直接给出指定结果/错误，避免测试依赖真实线程调度。"""

    def __init__(self, result=None, error: str | None = None) -> None:
        self._result = result
        self._error = error
        self.submitted: list[int] = []
        self.wait_calls = 0
        self.resets = 0
        self.closed = False

    @property
    def error(self) -> str | None:
        return self._error

    @property
    def is_degraded(self) -> bool:
        return self._error is not None

    def submit(self, frame) -> None:
        if frame is not None:
            self.submitted.append(frame.frame_seq)

    def latest(self):
        return self._result

    def wait_first(self, timeout_sec: float = 0.0):
        self.wait_calls += 1
        return self._result

    def request_reset(self) -> None:
        self.resets += 1

    def close(self) -> None:
        self.closed = True


def _vision_result(
    frame_seq: int,
    captured_at: float,
    *,
    dot: DetectionBox | None = None,
    frame_box: DetectionBox | None = None,
) -> VisionResult:
    return VisionResult(
        frame_seq=frame_seq,
        captured_at=captured_at,
        computed_at=time.monotonic(),
        frame_box=frame_box,
        dot=dot,
        stage_ms=(("mm_frame", 0.4),),
    )


def test_async_vision_produces_same_snapshot_as_sync_path():
    """并行与串行必须产出同样的观测：同一帧、同一秒时延补偿为 0。"""
    frame_box = DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test")
    dot = DetectionBox("dot", 2, 2, 4, 4, 1.0, "test")
    image = np.zeros((16, 16, 3), dtype=np.uint8)
    frame = FramePacket(1, 100.0, image, 16, 16, False)

    sync_adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
    )
    async_adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(frame_box, dot),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    try:
        sync_snapshot = sync_adapter.observe(frame, frozenset(), 100.0)
        async_snapshot = async_adapter.observe(frame, frozenset(), 100.0)

        assert async_snapshot.frame_seq == sync_snapshot.frame_seq
        assert async_snapshot.world_x == pytest.approx(sync_snapshot.world_x)
        assert async_snapshot.world_y == pytest.approx(sync_snapshot.world_y)
        assert async_snapshot.loc_source == sync_snapshot.loc_source
        assert async_adapter.last_stage_ms["mm_frame"] >= 0.0
    finally:
        sync_adapter.close()
        async_adapter.close()


def test_async_vision_records_frame_lag_without_losing_observation():
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    dot = DetectionBox("dot", 2, 2, 4, 4, 1.0, "test")
    worker = _StubVisionWorker(
        _vision_result(3, 99.95, dot=dot, frame_box=DetectionBox("minimap", 0, 0, 10, 10, 1.0, "t"))
    )
    adapter._vision_worker = worker
    try:
        snapshot = adapter.observe(
            FramePacket(5, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
            frozenset(),
            100.0,
        )

        assert worker.submitted == [5], "主循环必须把本帧投递给后台视觉"
        assert snapshot.debug_meta["vision_lag_frames"] == 2
        assert snapshot.debug_meta["perceive_lag_ms"] == pytest.approx(50.0, abs=1.0)
        assert "vision_stale" not in snapshot.debug_meta, "50ms 仍在容忍范围内"
    finally:
        adapter.close()


def test_async_vision_marks_stale_when_result_too_old(caplog):
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    adapter._vision_worker = _StubVisionWorker(_vision_result(1, 99.0))
    try:
        with caplog.at_level(logging.WARNING, logger="runtime.runner"):
            snapshot = adapter.observe(
                FramePacket(9, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
                frozenset(),
                100.0,
            )

        assert snapshot.debug_meta["vision_stale"] is True
        assert any("后台视觉落后" in rec.getMessage() for rec in caplog.records)
    finally:
        adapter.close()


def test_async_vision_falls_back_to_sync_when_worker_dead(caplog):
    """线程报废后必须回退同步计算，并显式告警一次（绝不静默沿用旧结果）。"""
    frame_box = DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test")
    dot = DetectionBox("dot", 2, 2, 4, 4, 1.0, "test")
    tracker = _CountingTracker(frame_box, dot)
    adapter = DefaultPerceptionAdapter(
        tracker=tracker,
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    adapter._vision_worker = _StubVisionWorker(None, error="RuntimeError: 视觉线程崩溃")
    try:
        with caplog.at_level(logging.ERROR, logger="runtime.runner"):
            snapshot = adapter.observe(
                FramePacket(1, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
                frozenset(),
                100.0,
            )

        assert tracker.detects == 1 and tracker.updates == 1, "必须回退到同步视觉"
        assert snapshot.world_x == pytest.approx(3.0), "同步路径仍要给出黄点观测"
        errors = [rec for rec in caplog.records if "回退同步感知" in rec.getMessage()]
        assert len(errors) == 1
    finally:
        adapter.close()


def test_async_vision_without_any_result_degrades_to_blind():
    """线程活着但从未产出结果：显式输出空观测进入盲区，不伪造观测。"""
    tracker = _CountingTracker(
        DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test"),
        DetectionBox("dot", 2, 2, 4, 4, 1.0, "test"),
    )
    adapter = DefaultPerceptionAdapter(
        tracker=tracker,
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    adapter._vision_worker = _StubVisionWorker(None)
    try:
        snapshot = adapter.observe(
            FramePacket(1, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
            frozenset(),
            100.0,
        )

        assert tracker.detects == 0, "线程还活着时不得并发跑同步视觉"
        assert snapshot.is_blind is True
        assert snapshot.player_box is None
        assert not {"mm_frame", "mm_dot", "bars"} & set(adapter.last_stage_ms)
    finally:
        adapter.close()


def test_delay_compensation_extrapolates_to_observation_time():
    """感知结果晚到 50ms 时，坐标必须按当前按键外推到 now，而不是停在旧坐标。"""
    locator = KinematicsFusionLocator()
    locator.reanchor(100.0, 50.0)
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=locator,
        map_id=MAP_ID,
        async_vision=True,
    )
    adapter._vision_worker = _StubVisionWorker(_vision_result(1, 99.95))
    try:
        snapshot = adapter.observe(
            FramePacket(4, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
            frozenset({"right"}),
            100.0,
        )

        assert snapshot.world_x > locator.world_x, "按住右键时必须外推到更靠前的位置"
        assert snapshot.world_y == pytest.approx(locator.world_y)
        assert locator.world_x == pytest.approx(100.0), "外推不得改写真实定位状态"
        assert snapshot.debug_meta["extrapolate_ms"] == pytest.approx(50.0, abs=1.0)
    finally:
        adapter.close()


def test_portal_dot_reset_is_routed_through_worker_thread():
    """追踪器状态归后台线程：主线程只能发重置请求，不能直接改。"""
    tracker = _CountingTracker(
        DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test"),
        DetectionBox("dot", 2, 2, 4, 4, 1.0, "test"),
    )
    adapter = DefaultPerceptionAdapter(
        tracker=tracker,
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    worker = _StubVisionWorker(_vision_result(1, 100.0))
    adapter._vision_worker = worker
    try:
        adapter.reset_minimap_dot_tracking()
        assert worker.resets == 1
        assert tracker.resets == 0, "主线程不得直接清后台线程持有的追踪器"
    finally:
        adapter.close()


def test_adapter_close_stops_async_vision_thread():
    adapter = DefaultPerceptionAdapter(
        tracker=_StaticMinimapTracker(
            DetectionBox("minimap", 0, 0, 10, 10, 1.0, "test"),
            DetectionBox("dot", 2, 2, 4, 4, 1.0, "test"),
        ),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        async_vision=True,
    )
    adapter.observe(
        FramePacket(1, 100.0, np.zeros((16, 16, 3), dtype=np.uint8), 16, 16, False),
        frozenset(),
        100.0,
    )
    thread = adapter._vision_worker._thread
    assert thread is not None and thread.is_alive()

    adapter.close()

    assert not thread.is_alive(), "close 必须真正停掉后台视觉线程"
    adapter.close()



