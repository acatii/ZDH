"""契约层验证：字段集合、只读性、类型约束与默认值。"""

from __future__ import annotations

from dataclasses import fields

import numpy as np
import pytest

from core.contracts import ActionIntent, DetectionBox, FramePacket, InputCommand, WorldSnapshot


def _detection(label: str = "monster") -> DetectionBox:
    return DetectionBox(label=label, x1=10, y1=20, x2=30, y2=40, confidence=0.9, source="template")


def _snapshot() -> WorldSnapshot:
    return WorldSnapshot(
        frame_seq=1,
        captured_at=1000.0,
        map_id="henesys",
        world_x=12.5,
        world_y=-3.0,
        vx=0.4,
        vy=0.0,
        loc_source="template",
        is_blind=False,
        blind_duration=0.0,
        hp_ratio=0.8,
        mp_ratio=0.5,
        targets=(_detection(),),
        player_box=None,
        lie_detect_triggered=False,
        frame_stale=False,
    )


def _action() -> ActionIntent:
    return ActionIntent(
        priority=2,
        intent_type="walk_to",
        target_x=1.0,
        target_y=2.0,
        target_id=None,
        allow_preempt=True,
        force_preempt=False,
    )


@pytest.mark.parametrize(
    ("contract", "expected"),
    [
        (
            FramePacket,
            {"frame_seq", "captured_at", "image", "width", "height", "is_black"},
        ),
        (
            DetectionBox,
            {"label", "x1", "y1", "x2", "y2", "confidence", "source"},
        ),
        (
            WorldSnapshot,
            {
                "frame_seq",
                "captured_at",
                "map_id",
                "world_x",
                "world_y",
                "vx",
                "vy",
                "loc_source",
                "is_blind",
                "blind_duration",
                "hp_ratio",
                "mp_ratio",
                "targets",
                "player_box",
                "lie_detect_triggered",
                "frame_stale",
                "debug_meta",
            },
        ),
        (
            ActionIntent,
            {
                "priority",
                "intent_type",
                "target_x",
                "target_y",
                "target_id",
                "allow_preempt",
                "force_preempt",
                "side_actions",
                "reason",
                "debug_meta",
            },
        ),
        (
            InputCommand,
            {"desired_holds", "pulses", "release_all", "timestamp"},
        ),
    ],
)
def test_field_names_are_locked(contract, expected):
    """字段名与数量不得擅自增删改。"""
    assert {f.name for f in fields(contract)} == expected
    assert contract.__dataclass_params__.frozen is True


def test_all_contracts_are_frozen_and_slotted():
    samples = [
        FramePacket(1, 0.0, np.zeros((4, 4, 3), dtype=np.uint8), 4, 4),
        _detection(),
        _snapshot(),
        _action(),
        InputCommand(desired_holds=frozenset({"left"})),
    ]
    for item in samples:
        assert not hasattr(item, "__dict__"), f"{type(item).__name__} 应使用 slots"
    assert type(samples[0]).__dataclass_params__.frozen is True


def test_frame_packet_is_immutable_and_defaults_to_not_black():
    packet = FramePacket(
        frame_seq=7,
        captured_at=123.4,
        image=np.zeros((2, 3, 3), dtype=np.uint8),
        width=3,
        height=2,
    )
    assert packet.is_black is False
    with pytest.raises(Exception):
        packet.frame_seq = 8  # type: ignore[misc]


def test_world_snapshot_holds_tuple_and_optional_player_box():
    snap = _snapshot()
    assert isinstance(snap.targets, tuple)
    assert snap.player_box is None
    with pytest.raises(Exception):
        snap.hp_ratio = 0.1  # type: ignore[misc]


def test_debug_meta_default_is_isolated_per_instance():
    first, second = _snapshot(), _snapshot()
    assert first.debug_meta == {}
    assert first.debug_meta is not second.debug_meta


def test_action_intent_defaults():
    action = _action()
    assert action.side_actions == ()
    assert isinstance(action.side_actions, tuple)
    assert action.reason == ""
    assert action.debug_meta == {}


def test_input_command_defaults():
    command = InputCommand(desired_holds=frozenset({"up", "attack"}))
    assert isinstance(command.desired_holds, frozenset)
    assert command.pulses == ()
    assert command.release_all is False
    assert command.timestamp == 0.0
