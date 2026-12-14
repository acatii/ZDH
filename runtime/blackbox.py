"""60 秒环形黑匣子：平时纯内存滚动，只有触发异常时才落盘。

铁律要求主循环实时：`record` 只做内存追加与按时间窗淘汰，绝不在每帧写磁盘；
`dump_to_file` 是唯一落盘入口，只在急停/测谎/未捕获异常等触发点调用。
本模块只记录事实，不做任何裁决或输入。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from core.contracts import ActionIntent, InputCommand, WorldSnapshot

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_SEC = 60.0
DEFAULT_MAX_RECORDS = 3600


@dataclass(frozen=True, slots=True)
class BlackboxRecord:
    """单帧闭环快照：世界状态 + 裁决意图 + 实际下发命令。"""

    timestamp: float
    world_x: float
    world_y: float
    vx: float
    hp_ratio: float
    mp_ratio: float
    target_count: int
    intent_type: str
    intent_reason: str
    desired_holds: tuple[str, ...]
    pulses: tuple[tuple[str, int], ...]
    release_all: bool
    step_ms: float = 0.0


class BlackboxRecorder:
    """定长环形缓冲：按时间窗与条数双上限滚动淘汰，线程安全但零磁盘开销。"""

    def __init__(
        self,
        window_sec: float = DEFAULT_WINDOW_SEC,
        max_records: int = DEFAULT_MAX_RECORDS,
    ) -> None:
        if window_sec <= 0:
            raise ValueError(f"黑匣子时间窗必须为正：{window_sec}")
        if max_records < 1:
            raise ValueError(f"黑匣子最大条数必须 >= 1：{max_records}")

        self._window_sec = float(window_sec)
        self._max_records = int(max_records)
        self._records: deque[BlackboxRecord] = deque(maxlen=None)
        self._lock = threading.Lock()

    @property
    def window_sec(self) -> float:
        return self._window_sec

    @property
    def max_records(self) -> int:
        return self._max_records

    def record(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        cmd: InputCommand,
        step_ms: float = 0.0,
    ) -> None:
        """追加一帧闭环记录并淘汰过期项；只有内存操作，绝不写盘。"""
        timestamp = float(snapshot.captured_at)
        record = BlackboxRecord(
            timestamp=timestamp,
            world_x=float(snapshot.world_x),
            world_y=float(snapshot.world_y),
            vx=float(snapshot.vx),
            hp_ratio=float(snapshot.hp_ratio),
            mp_ratio=float(snapshot.mp_ratio),
            target_count=len(snapshot.targets),
            intent_type=str(intent.intent_type),
            intent_reason=str(intent.reason),
            desired_holds=tuple(sorted(cmd.desired_holds)),
            pulses=tuple((str(key), int(duration_ms)) for key, duration_ms in cmd.pulses),
            release_all=bool(cmd.release_all),
            step_ms=float(step_ms),
        )
        with self._lock:
            self._records.append(record)
            self._prune(timestamp)

    def _prune(self, now: float) -> None:
        """以最新记录时间戳为基准剔除时间窗外与超量记录（调用方已持锁）。"""
        cutoff = now - self._window_sec
        while self._records and self._records[0].timestamp < cutoff:
            self._records.popleft()
        while len(self._records) > self._max_records:
            self._records.popleft()

    def snapshot_records(self) -> list[BlackboxRecord]:
        """返回当前窗口内的只读记录列表（副本，外部改动不影响缓冲）。"""
        with self._lock:
            return list(self._records)

    def dump_to_file(self, output_dir: str | Path, trigger_reason: str) -> Path:
        """把当前缓冲整体导出为 JSONL，文件名带原因与时间戳，返回写入路径。"""
        target_dir = Path(output_dir)
        target_dir.mkdir(parents=True, exist_ok=True)

        safe_reason = "".join(
            char if char.isalnum() or char in ("-", "_") else "_" for char in trigger_reason
        )
        if not safe_reason:
            safe_reason = "unknown"
        stamp = time.strftime("%Y%m%dT%H%M%S") + f"_{time.time_ns() % 1_000_000:06d}"
        path = target_dir / f"blackbox_{safe_reason}_{stamp}.jsonl"

        with self._lock:
            records = list(self._records)

        with path.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")

        logger.error(
            "黑匣子已落盘：%s（%d 条，触发原因：%s）", path, len(records), trigger_reason
        )
        return path
