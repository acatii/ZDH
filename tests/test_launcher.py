"""热键上升沿防抖与单机实机入口（dry-run 装配）验证。"""

from __future__ import annotations

import numpy as np

import run_bot
from capture.source import FrameSource
from core.contracts import FramePacket, WorldSnapshot
from hardware.backend import MockInputBackend
from runtime.hotkeys import VK_F9, VK_F10, HotkeyToggle


# ---------------- HotkeyToggle ----------------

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
            world_y=0.0,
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


def test_build_runner_rejects_real_mode_without_serial_port():
    try:
        run_bot.build_runner(dry_run=False, serial_port=None)
    except ValueError as exc:
        assert "串口" in str(exc)
    else:  # pragma: no cover - 明确失败路径
        raise AssertionError("实机模式缺少串口必须显式报错")
