"""runtime：60 秒环形黑匣子、BotRunner 端到端闭环与感知真实接线验证。

覆盖：黑匣子时间窗淘汰 / 零磁盘开销 / 触发落盘；正常闭环的选技、脉冲与走位；
测谎让权即时全释放并落盘；感知异常触发急停、全释放与黑匣子导出；
ROI 血条直读、MinimapCalibrator 尺寸失配脱图、测谎省算力休眠与退出清零。
"""

from __future__ import annotations

import json
import logging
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
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import SerialLinkDown
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import MinimapScrollTracker
from runtime.blackbox import BlackboxRecorder
from runtime.runner import (
    PLAYER_NAME_TAG_OFFSET_X,
    PLAYER_NAME_TAG_OFFSET_Y,
    BotRunner,
    DefaultPerceptionAdapter,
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
    """名字被遮挡时先用上次位置续接，超过默认 2.5s 才显式失效回退，恢复后立即切回真实位置。"""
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
        )

    first = observe(1, 100.0).player_box
    assert first is not None
    assert (first.x1, first.y1) == (
        160 + PLAYER_NAME_TAG_OFFSET_X,
        376 + PLAYER_NAME_TAG_OFFSET_Y,
    )

    state["visible"] = False
    held = observe(2, 100.5).player_box
    assert held is not None
    assert (held.x1, held.y1) == (first.x1, first.y1), (
        "名字被遮挡的瞬间必须沿用上次识别到的位置，不能立刻掉回画面中心"
    )
    assert held.source == "player_hold", "续接状态必须显式标出来，不能伪装成实时识别"

    # 1.5s / 2.4s 都还在新的 2.5s 容忍窗内：实机 1s 就失效会让怪物坐标整体偏移
    still_held = observe(3, 102.4).player_box
    assert still_held is not None and still_held.source == "player_hold"
    assert observe(3, 102.4).debug_meta["player_anchor"] == "hold"

    expired_snapshot = observe(4, 102.6)
    expired = expired_snapshot.player_box
    assert expired is not None
    assert (
        (expired.x1 + expired.x2) / 2.0,
        (expired.y1 + expired.y2) / 2.0,
    ) == (100.0, 50.0), "丢失超过容忍上限必须显式失效并回退到画面中心降级锚点"
    assert expired_snapshot.debug_meta["player_anchor"] == "center", (
        "回退到画面中心必须在快照里显式标记，裁决层据此放宽命中判定"
    )

    state["visible"] = True
    recovered = observe(5, 102.7).player_box
    assert recovered is not None
    assert (recovered.x1, recovered.y1) == (first.x1, first.y1), "名字恢复后要立刻切回真实识别位置"


def test_player_anchor_hold_window_is_configurable():
    """容忍窗可配置：自定义 0.8s 时，0.9s 就必须判定失效（不再依赖写死的 1.0s）。"""
    name_tag = DetectionBox("player", 160, 376, 230, 402, 0.99, "template")
    monster = DetectionBox("monster", 150, 20, 170, 60, 0.9, "test")
    state = {"visible": True}

    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, name_tag) if state["visible"] else (monster,),
        anchor_hold_sec=0.8,
    )
    image = np.zeros((100, 200, 3), dtype=np.uint8)

    def observe(seq: int, now: float):
        return adapter.observe(FramePacket(seq, now, image, 200, 100, False), frozenset(), now).player_box

    assert observe(1, 100.0) is not None
    state["visible"] = False
    held = observe(2, 100.7)
    assert held is not None and held.source == "player_hold"
    expired = observe(3, 100.9)
    assert expired is not None and expired.source == "camera_center"

    with pytest.raises(ValueError, match="玩家锚点容忍窗必须为正"):
        DefaultPerceptionAdapter(
            tracker=object(),
            bars=None,
            locator=KinematicsFusionLocator(),
            anchor_hold_sec=0.0,
        )


def test_target_details_log_is_rate_limited(caplog):
    """P2 诊断：目标明细带类别/坐标/置信度，且每秒最多一行，不刷屏。"""
    monster = DetectionBox("monster", 150, 20, 170, 60, 0.87, "template")
    player = DetectionBox("player", 100, 100, 120, 140, 0.95, "test")
    adapter = DefaultPerceptionAdapter(
        tracker=object(),
        bars=None,
        locator=KinematicsFusionLocator(),
        map_id=MAP_ID,
        target_detector=lambda _frame: (monster, player),
    )
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    caplog.set_level(logging.INFO, logger="runtime.runner")

    for seq, now in ((1, 100.0), (2, 100.2), (3, 100.9)):
        adapter.observe(FramePacket(seq, now, image, 200, 100, False), frozenset(), now)
    adapter.observe(FramePacket(4, 101.1, image, 200, 100, False), frozenset(), 101.1)

    details = [record for record in caplog.records if "目标明细" in record.getMessage()]
    assert len(details) == 2, "同一秒内的多帧只允许打印一行目标明细"
    message = details[0].getMessage()
    assert "monster@(160,40)" in message
    assert "conf=0.87" in message
    assert "player@(110,120)" in message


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

    assert snapshot2.map_id == "", "配准失败必须标记脱图"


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

