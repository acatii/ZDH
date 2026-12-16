"""热键上升沿防抖与单机实机入口（dry-run 装配）验证。"""

from __future__ import annotations

import json
import logging
import threading
import time

import cv2
import numpy as np
import pytest

import run_bot
from capture.source import FrameSource
from config.physics_profile import load_physics_profile
from core.contracts import DetectionBox, FramePacket, WorldSnapshot
from hardware.backend import MockInputBackend
from runtime.hotkeys import (
    VK_F9,
    VK_F10,
    VK_F11,
    VK_F12,
    HotkeyToggle,
    check_hotkey_accessibility,
)
from runtime.runner import DefaultPerceptionAdapter
from spatial.topology import MapTopology


# ---------------- HotkeyToggle ----------------

def test_template_boxes_are_relabelled_for_arbiter():
    """模板标签必须映射成 monster / player，否则裁决层会把识别结果全部丢掉。"""
    infer = lambda _image: [  # noqa: E731
        DetectionBox("100101/100101_2", 10, 10, 30, 30, 0.9, "template"),
        DetectionBox("player/player_1", 50, 50, 80, 90, 0.9, "template"),
    ]

    boxes = run_bot._relabel_template_boxes(infer)(np.zeros((8, 8, 3), np.uint8))

    assert [box.label for box in boxes] == ["monster", "player"]
    assert boxes[0].confidence == 0.9 and boxes[1].x1 == 50

def test_hotkey_toggle_edge_debounce_and_exit_request():
    pressed = {VK_F9: False, VK_F10: False}
    hotkeys = HotkeyToggle(key_down_fn=lambda vk: pressed.get(vk, False))

    assert hotkeys.poll() is False
    assert hotkeys.is_exit_requested() is False

    pressed[VK_F9] = True
    assert hotkeys.poll() is True, "首次按下必须切入暂停"
    assert hotkeys.poll() is True, "长按不放不得反复切换"
    assert hotkeys.poll() is True

    pressed[VK_F9] = False
    assert hotkeys.poll() is True, "松开后仍应保持暂停"

    pressed[VK_F9] = True
    assert hotkeys.poll() is False, "再次上升沿必须恢复挂机"

    pressed[VK_F10] = True
    hotkeys.poll()
    assert hotkeys.is_exit_requested() is True, "F10 上升沿必须请求退出"


# ---------------- build_runner（dry-run） ----------------

class _FakeSource(FrameSource):
    def __init__(self) -> None:
        self.reads = 0
        self.closed = False

    def read_frame(self) -> FramePacket:
        self.reads += 1
        image = np.full((16, 16, 3), 128, dtype=np.uint8)
        return FramePacket(self.reads, float(self.reads), image, 16, 16, False)

    def close(self) -> None:
        self.closed = True


class _StubPerceiver:
    def __init__(self) -> None:
        self.calls = 0

    def observe(self, frame, last_holds: frozenset[str], now: float) -> WorldSnapshot:
        self.calls += 1
        return WorldSnapshot(
            frame_seq=self.calls,
            captured_at=float(now),
            map_id=run_bot.DEFAULT_MAP_ID,
            world_x=50.0,
            world_y=560.0,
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


def test_build_runner_dry_run_loops_without_real_hardware(tmp_path):
    source = _FakeSource()
    perceiver = _StubPerceiver()

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=source,
        perceiver=perceiver,
        blackbox_dir=tmp_path,
    )
    assert isinstance(runner._backend, MockInputBackend), "dry-run 必须使用 Mock 后端"

    runner.run(max_steps=5, step_interval_sec=0.005)

    assert perceiver.calls == 5
    assert source.reads == 5
    assert source.closed is True, "退出必须关闭抓屏源"


def test_build_runner_dry_run_uses_default_perceiver(tmp_path):
    source = _FakeSource()

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=source,
        blackbox_dir=tmp_path,
    )
    assert isinstance(runner._perceiver, DefaultPerceptionAdapter)

    runner.run(max_steps=3, step_interval_sec=0.005)

    assert source.reads == 3
    assert source.closed is True


def test_build_runner_rejects_real_mode_without_serial_port():
    try:
        run_bot.build_runner(dry_run=False, serial_port=None)
    except ValueError as exc:
        assert "串口" in str(exc)
    else:  # pragma: no cover - 明确失败路径
        raise AssertionError("实机模式缺少串口必须显式报错")


def test_build_runner_loads_default_map_skills_and_physics(tmp_path):
    runner = run_bot.build_runner(
        dry_run=True, frame_source=_FakeSource(), blackbox_dir=tmp_path
    )

    context = runner._arbiter._context
    physics = load_physics_profile(run_bot.DEFAULT_PHYSICS_PATH)
    assert runner._map_id == "default"
    assert context is not None and context.physics is not None
    assert context.pixel_scale_x == pytest.approx(physics.pixel_scale)
    assert context.obs_lag_sec == pytest.approx(physics.obs_lag)
    assert runner._executor._obs_lag_sec == pytest.approx(physics.obs_lag)
    assert len(context.skills.attacks) == 3, "默认必须加载真实技能档案而非占位单技能"
    assert context.skills.attack("slash") is not None
    assert context.skills.attack("slash").key == "1", "普通攻击必须用实机键位 1"


def test_build_runner_degrades_when_default_skill_file_missing(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(run_bot, "DEFAULT_SKILL_PATH", tmp_path / "missing_skill.json")

    with caplog.at_level(logging.WARNING):
        runner = run_bot.build_runner(
            dry_run=True, frame_source=_FakeSource(), blackbox_dir=tmp_path
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any("降级为内置单技能" in message for message in messages)
    assert len(runner._arbiter._context.skills.attacks) == 1


def test_build_runner_keeps_injected_topology_without_loading_default_map(tmp_path):
    topology = MapTopology.from_dict(
        {
            "map_id": "custom_map",
            "nodes": [{"node_id": "p0", "x_min": 0.0, "x_max": 100.0, "y": 50.0}],
            "edges": [],
        }
    )

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=_FakeSource(),
        topology=topology,
        map_id="custom_map",
        blackbox_dir=tmp_path,
    )

    assert runner._map_id == "custom_map", "外部注入拓扑时不得被默认地图覆盖地图 ID"


# ---------------- 识别器自动探测与降级 ----------------

def test_build_runner_warns_when_no_model_and_no_templates(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(run_bot, "DEFAULT_MODEL_PATH", tmp_path / "models" / "best.pt")
    monkeypatch.setattr(run_bot, "DEFAULT_TEMPLATE_DIR", tmp_path / "models" / "templates")

    with caplog.at_level(logging.WARNING):
        run_bot.build_runner(
            dry_run=True, frame_source=_FakeSource(), blackbox_dir=tmp_path
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any("不会主动攻击" in message for message in messages)


def test_build_runner_degrades_to_template_detector(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(run_bot, "DEFAULT_MODEL_PATH", tmp_path / "missing.pt")
    templates = tmp_path / "templates"
    templates.mkdir()
    rng = np.random.default_rng(5)
    cv2.imwrite(
        str(templates / "slime.png"),
        rng.integers(0, 255, (20, 20, 3), dtype=np.uint8),
    )

    with caplog.at_level(logging.WARNING):
        run_bot.build_runner(
            dry_run=True,
            frame_source=_FakeSource(),
            template_dir=templates,
            blackbox_dir=tmp_path,
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any("已降级启用模板识别" in message for message in messages)
    assert not any("不会主动攻击" in message for message in messages)


def test_build_runner_logs_target_count_with_custom_detector(tmp_path, caplog):
    calls = {"count": 0}

    def detector(frame: FramePacket) -> tuple[DetectionBox, ...]:
        calls["count"] += 1
        return (DetectionBox("monster", 2, 2, 8, 8, 0.9, "test"),)

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=_FakeSource(),
        target_detector=detector,
        blackbox_dir=tmp_path,
    )

    with caplog.at_level(logging.DEBUG, logger="runtime.runner"):
        runner.run(max_steps=2, step_interval_sec=0.005)

    messages = [record.getMessage() for record in caplog.records]
    assert any("targets=1" in message for message in messages)
    assert calls["count"] == 2


def test_build_runner_warns_about_placeholder_map(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(run_bot, "DEFAULT_MAP_PATH", tmp_path / "missing_default_map.json")

    with caplog.at_level(logging.WARNING):
        run_bot.build_runner(
            dry_run=True, frame_source=_FakeSource(), blackbox_dir=tmp_path
        )

    messages = [record.getMessage() for record in caplog.records]
    assert any("单平台占位地图" in message for message in messages)


def test_build_runner_loads_map_calibration_and_scroll_tracker(tmp_path, monkeypatch):
    monkeypatch.setattr(run_bot, "DEFAULT_MODEL_PATH", tmp_path / "missing.pt")
    monkeypatch.setattr(run_bot, "DEFAULT_TEMPLATE_DIR", tmp_path / "no_templates")

    minimap = np.full((80, 120, 3), 90, np.uint8)
    minimap[10:20, 10:30] = 200
    minimap_path = tmp_path / "demo_minimap.png"
    assert cv2.imwrite(str(minimap_path), minimap)

    data = {
        "map_id": "demo_map",
        "auto_derive_drops": True,
        "nodes": [
            {"node_id": "p0", "x_min": 0.0, "x_max": 120.0, "y": 70.0},
            {"node_id": "p1", "x_min": 10.0, "x_max": 60.0, "y": 30.0},
        ],
        "edges": [
            {
                "edge_id": "climb_p0_p1",
                "from_node": "p0",
                "to_node": "p1",
                "action": "climb",
                "trigger_x_min": 22.0,
                "trigger_x_max": 38.0,
                "target_x": 30.0,
                "base_cost": 1.0,
            }
        ],
        "calibration": {
            "map_id": "demo_map",
            "content_width": 120,
            "content_height": 80,
            "origin_x": 0.0,
            "origin_y": 0.0,
            "scale_x": 1.0,
            "scale_y": 1.0,
            "flip_y": False,
            "bounds": [0.0, 0.0, 120.0, 80.0],
        },
        "minimap_image": minimap_path.name,
    }
    map_path = tmp_path / "demo_map.json"
    map_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=_FakeSource(),
        map_path=map_path,
        blackbox_dir=tmp_path,
    )

    assert runner._map_id == "demo_map"
    assert runner._perceiver._calibrator is not None
    assert runner._perceiver._scroll_tracker is not None
    assert runner._perceiver._scroll_tracker.full_size == (120, 80)


def test_hotkey_f11_snapshot_request_is_edge_triggered():
    pressed = {"f11": False}
    hotkeys = HotkeyToggle(key_down_fn=lambda vk: pressed["f11"] and vk == VK_F11)

    assert hotkeys.consume_snapshot_request() is False

    pressed["f11"] = True
    hotkeys.poll()
    hotkeys.poll()  # 长按只算一次上升沿
    assert hotkeys.consume_snapshot_request() is True
    assert hotkeys.consume_snapshot_request() is False

    pressed["f11"] = False
    hotkeys.poll()
    pressed["f11"] = True
    hotkeys.poll()
    assert hotkeys.consume_snapshot_request() is True


def test_configure_logging_writes_structured_frame_log(tmp_path):
    root = logging.getLogger()
    before = set(root.handlers)
    try:
        directory = run_bot.configure_logging(tmp_path, retention_days=1)
        assert directory == tmp_path

        runner = run_bot.build_runner(
            dry_run=True,
            frame_source=_FakeSource(),
            blackbox_dir=tmp_path / "blackbox",
        )
        runner.step_once(now=1.0)
        runner.step_once(now=2.2)

        for handler in root.handlers:
            handler.flush()

        content = (tmp_path / "bot.log").read_text(encoding="utf-8")
    finally:
        for handler in set(root.handlers) - before:
            root.removeHandler(handler)
            handler.close()

    assert (tmp_path / "bot.log").exists()
    assert "运行统计" in content
    assert "fps=" in content and "p95=" in content


# ---------------- F12 瞬时急停与权限自检 ----------------

def test_hotkey_f12_triggers_instant_estop_callback():
    pressed = {"f12": False}
    fired: list[str] = []
    hotkeys = HotkeyToggle(
        key_down_fn=lambda vk: pressed["f12"] and vk == VK_F12,
        on_estop=lambda: fired.append("estop"),
    )

    pressed["f12"] = True
    hotkeys.poll()
    hotkeys.poll()  # 长按只触发一次

    assert fired == ["estop"]
    assert hotkeys.is_estop_requested() is True
    assert hotkeys.is_paused is True
    assert hotkeys.is_exit_requested() is True


def test_hotkey_monitor_fires_estop_within_100ms():
    backend = MockInputBackend()
    pressed = {"f12": False}
    stopped: list[bool] = []

    class _Stopper:
        def stop(self) -> None:
            stopped.append(True)

    def _estop() -> None:
        backend.release_all()
        _Stopper().stop()

    hotkeys = HotkeyToggle(
        key_down_fn=lambda vk: pressed["f12"] and vk == VK_F12,
        on_estop=_estop,
    )
    hotkeys.start_monitor(0.01)
    try:
        started = time.monotonic()
        pressed["f12"] = True
        deadline = started + 1.0
        while time.monotonic() < deadline and not stopped:
            time.sleep(0.002)
        elapsed = time.monotonic() - started
    finally:
        hotkeys.stop_monitor()

    assert stopped, "后台监听必须触发急停回调"
    assert elapsed < 0.1, f"急停响应过慢：{elapsed:.3f}s"
    assert ("RELEASE_ALL",) in backend.events


def test_check_hotkey_accessibility_warns_without_admin():
    ok, message = check_hotkey_accessibility(
        is_admin_fn=lambda: False, probe_fn=lambda vk: False
    )

    assert ok is False
    assert "管理员" in message
    assert "F9/F10/F12" in message


# ---------------- 热键线程安全与恢复回调 ----------------

def test_hotkey_concurrent_polls_toggle_only_once():
    pressed = {VK_F9: True}
    hotkeys = HotkeyToggle(key_down_fn=lambda vk: pressed.get(vk, False))

    threads = [
        threading.Thread(target=lambda: [hotkeys.poll() for _ in range(300)])
        for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert hotkeys.is_paused is True, "并发轮询不得重复触发暂停/恢复切换"


def test_hotkey_force_pause_then_f9_fires_resume_once():
    pressed = {VK_F9: False}
    resumed: list[str] = []
    hotkeys = HotkeyToggle(
        key_down_fn=lambda vk: pressed.get(vk, False), on_resume=lambda: resumed.append("r")
    )

    hotkeys.force_pause()
    assert hotkeys.is_paused is True

    pressed[VK_F9] = True
    hotkeys.poll()
    hotkeys.poll()  # 长按只算一次
    assert hotkeys.is_paused is False
    assert resumed == ["r"]

    pressed[VK_F9] = False
    hotkeys.poll()
    pressed[VK_F9] = True
    hotkeys.poll()  # 第二次按下是暂停，不应触发恢复
    assert hotkeys.is_paused is True
    assert resumed == ["r"]

    pressed[VK_F9] = False
    hotkeys.poll()
    pressed[VK_F9] = True
    hotkeys.poll()  # 第二次恢复
    assert hotkeys.is_paused is False
    assert resumed == ["r", "r"]


def test_f12_handler_uses_public_request_estop_and_stops():
    calls: list[str] = []

    class _StubRunner:
        def request_estop(self, reason: str) -> bool:
            calls.append(reason)
            return True

        def stop(self) -> None:
            calls.append("stop")

    handler = run_bot._make_estop_handler({"runner": _StubRunner()})
    handler()

    assert calls[0].startswith("F12")
    assert calls[-1] == "stop"


def test_f9_resume_handler_clears_estop():
    calls: list[str] = []

    class _StubRunner:
        def clear_estop(self, reason: str = "") -> bool:
            calls.append(reason)
            return True

    run_bot._make_resume_handler({"runner": _StubRunner()})()
    assert calls and "F9" in calls[0]


def test_build_runner_wires_physical_estop_relay(tmp_path, monkeypatch):
    captured: dict[str, object] = {}

    class _FakeSerialBackend(MockInputBackend):
        def __init__(
            self, port, on_physical_estop=None, firmware_policy="warn"
        ) -> None:
            super().__init__()
            captured["callback"] = on_physical_estop
            captured["firmware_policy"] = firmware_policy

    monkeypatch.setattr(run_bot, "LeonardoSerialBackend", _FakeSerialBackend)
    runner = run_bot.build_runner(
        dry_run=False,
        serial_port="COM_TEST",
        frame_source=_FakeSource(),
        perceiver=_StubPerceiver(),
        blackbox_dir=tmp_path,
        firmware_policy="block",
    )

    assert captured["firmware_policy"] == "block", "固件策略必须透传到串口后端"

    runner.step_once(now=1.0)
    assert runner._backend.held_keys == frozenset({"right"})

    callback = captured["callback"]
    assert callable(callback), "build_runner 必须把物理急停回调接到后端"
    callback("E:physical_estop")

    assert runner.is_estopped is True
    assert runner._backend.held_keys == frozenset(), "物理急停必须清空持键缓存"
    assert ("RELEASE_ALL",) in runner._backend.events


def test_build_runner_passes_anchor_hold_window_to_perceiver(tmp_path):
    """P1 修复：名字丢失容忍窗可配置，并透传到默认感知适配器（默认 2.5s）。"""
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=_FakeSource(),
        blackbox_dir=tmp_path,
        anchor_hold_sec=3.0,
    )
    assert isinstance(runner._perceiver, DefaultPerceptionAdapter)
    assert runner._perceiver._anchor_hold_sec == pytest.approx(3.0)

    default_parser = run_bot._build_arg_parser()
    parsed = default_parser.parse_args(["--dry-run"])
    assert parsed.anchor_hold_sec == pytest.approx(2.5), "默认容忍窗必须是 2~3s 区间内的 2.5s"
