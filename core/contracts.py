"""全项目唯一数据契约。

数据流：Capture -> Perception -> Arbiter -> Executor -> Hardware（单向）。
所有跨层传递的对象一律 frozen=True 只读；Arbiter 只读 WorldSnapshot 产出
ActionIntent，Executor 只把 ActionIntent 翻译为 InputCommand 交给 InputBackend。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np


@dataclass(frozen=True, slots=True)
class FramePacket:
    """Capture 产出的单帧原始画面。"""

    frame_seq: int
    captured_at: float
    image: np.ndarray
    width: int
    height: int
    is_black: bool = False


@dataclass(frozen=True, slots=True)
class DetectionBox:
    """Perception 产出的单个检测框，坐标单位为像素。"""

    label: str
    x1: int
    y1: int
    x2: int
    y2: int
    confidence: float
    source: str


@dataclass(frozen=True, slots=True)
class WorldSnapshot:
    """Perception 融合后的世界状态，是 Arbiter 唯一允许读取的输入。"""

    frame_seq: int
    captured_at: float
    map_id: str
    world_x: float
    world_y: float
    vx: float
    vy: float
    loc_source: str
    is_blind: bool
    blind_duration: float
    hp_ratio: float
    mp_ratio: float
    targets: tuple[DetectionBox, ...]
    player_box: DetectionBox | None
    lie_detect_triggered: bool
    frame_stale: bool
    debug_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ActionIntent:
    """Arbiter 产出的单一裁决结果，Executor 只认这个对象。"""

    priority: int
    intent_type: str
    target_x: float | None
    target_y: float | None
    target_id: str | None
    allow_preempt: bool
    force_preempt: bool
    side_actions: tuple[str, ...] = ()
    reason: str = ""
    debug_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class InputCommand:
    """Executor 下发给 InputBackend 的最终输入命令。"""

    desired_holds: frozenset[str]
    pulses: tuple[tuple[str, int], ...] = ()
    release_all: bool = False
    timestamp: float = 0.0
