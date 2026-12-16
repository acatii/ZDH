"""60 秒环形黑匣子：平时纯内存滚动，只有触发异常时才落盘。

铁律要求主循环实时：`record` 只做内存追加与按时间窗淘汰，绝不在每帧写磁盘。
`dump_to_file` 仍是同步唯一落盘实现（供离线工具/单测使用）；控制循环统一走
`request_dump()`：把快照放入有界队列后立刻返回，由后台写线程异步落盘。
队列满时优先丢弃低优先级快照并计数，急停/物理急停/串口断连/崩溃等关键事件
永不丢弃；退出时调用 `flush()` 等待队列清空。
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
DEFAULT_DUMP_QUEUE_MAX = 16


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
    fail_code: str = ""
    fail_codes: tuple[str, ...] = ()
    energy_gap: float = 0.0
    random_draws: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _DumpJob:
    """一次异步落盘请求：记录快照在入队时冻结，后台线程只负责写盘。"""

    path: Path
    reason: str
    critical: bool
    records: tuple[BlackboxRecord, ...]
    created_at: float


def _intent_fail_codes(intent: ActionIntent) -> tuple[str, ...]:
    meta = getattr(intent, "debug_meta", None) or {}
    raw = meta.get("fail_codes")
    if isinstance(raw, (list, tuple, set, frozenset)):
        codes = tuple(str(code) for code in raw)
    else:
        single = meta.get("fail_code")
        codes = () if not single else (str(single),)
    primary = str(meta.get("fail_code") or (codes[0] if codes else ""))
    return (primary, *[code for code in codes if code != primary])


class BlackboxRecorder:
    """定长环形缓冲：按时间窗与条数双上限滚动淘汰，线程安全但零磁盘开销。"""

    def __init__(
        self,
        window_sec: float = DEFAULT_WINDOW_SEC,
        max_records: int = DEFAULT_MAX_RECORDS,
        dump_queue_max: int = DEFAULT_DUMP_QUEUE_MAX,
    ) -> None:
        if window_sec <= 0:
            raise ValueError(f"黑匣子时间窗必须为正：{window_sec}")
        if max_records < 1:
            raise ValueError(f"黑匣子最大条数必须 >= 1：{max_records}")
        if dump_queue_max < 1:
            raise ValueError(f"黑匣子落盘队列上限必须 >= 1：{dump_queue_max}")

        self._window_sec = float(window_sec)
        self._max_records = int(max_records)
        self._dump_queue_max = int(dump_queue_max)
        self._records: deque[BlackboxRecord] = deque(maxlen=None)
        self._lock = threading.Lock()
        self._dump_cv = threading.Condition(self._lock)
        self._dump_queue: deque[_DumpJob] = deque()
        self._writer_thread: threading.Thread | None = None
        self._writer_closing = False
        self._inflight = 0
        self._written = 0
        self._dropped_low_priority = 0
        self._last_error: str | None = None
        self._job_seq = 0

    @property
    def window_sec(self) -> float:
        return self._window_sec

    @property
    def max_records(self) -> int:
        return self._max_records

    @property
    def dropped_low_priority(self) -> int:
        """因队列满被丢弃的低优先级快照数。"""
        return self._dropped_low_priority

    @property
    def written_dumps(self) -> int:
        return self._written

    def stats(self) -> dict[str, int | str | None]:
        with self._lock:
            return {
                "queued": len(self._dump_queue),
                "inflight": self._inflight,
                "written": self._written,
                "dropped_low_priority": self._dropped_low_priority,
                "queue_max": self._dump_queue_max,
                "last_error": self._last_error,
            }

    def record(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        cmd: InputCommand,
        step_ms: float = 0.0,
    ) -> None:
        """追加一帧闭环记录并淘汰过期项；只有内存操作，绝不写盘。"""
        timestamp = float(snapshot.captured_at)
        fail_codes = _intent_fail_codes(intent)
        meta = intent.debug_meta or {}
        raw_gap = meta.get("energy_gap", 0.0)
        energy_gap = float(raw_gap) if isinstance(raw_gap, (int, float)) else 0.0
        raw_draws = meta.get("random_draws")
        random_draws = (
            tuple(str(item) for item in raw_draws)
            if isinstance(raw_draws, (list, tuple))
            else ()
        )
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
            fail_code=fail_codes[0] if fail_codes else "",
            fail_codes=fail_codes,
            energy_gap=energy_gap,
            random_draws=random_draws,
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

    # ---------------- 同步落盘（离线工具/单测） ----------------

    def dump_to_file(self, output_dir: str | Path, trigger_reason: str) -> Path:
        """把当前缓冲整体导出为 JSONL，文件名带原因与时间戳，返回写入路径。"""
        with self._lock:
            records = tuple(self._records)
        path = self._build_path(output_dir, trigger_reason)
        self._write_records(path, records)
        logger.error(
            "黑匣子已落盘：%s（%d 条，触发原因：%s）", path, len(records), trigger_reason
        )
        return path

    # ---------------- 异步落盘（控制循环） ----------------

    def request_dump(
        self,
        output_dir: str | Path,
        trigger_reason: str,
        critical: bool = False,
    ) -> bool:
        """非阻塞落盘请求：入队快照后立即返回，磁盘 I/O 交给后台线程。

        返回是否入队成功。低优先级请求在队列满时被丢弃并计数；
        critical=True 的请求会挤掉最旧的低优先级任务，自己绝不丢失。
        """
        path = self._build_path(output_dir, trigger_reason)
        with self._dump_cv:
            records = tuple(self._records)
            if len(self._dump_queue) >= self._dump_queue_max:
                if not critical:
                    self._dropped_low_priority += 1
                    logger.warning(
                        "黑匣子队列已满，丢弃低优先级快照（原因：%s），累计丢弃 %d",
                        trigger_reason,
                        self._dropped_low_priority,
                    )
                    return False
                evicted = self._evict_oldest_low_priority_locked()
                if evicted:
                    self._dropped_low_priority += 1
                else:
                    logger.error(
                        "黑匣子关键事件队列已满且无可淘汰项，超额入队（原因：%s）",
                        trigger_reason,
                    )
            self._dump_queue.append(
                _DumpJob(
                    path=path,
                    reason=trigger_reason,
                    critical=critical,
                    records=records,
                    created_at=time.monotonic(),
                )
            )
            if self._writer_thread is None or not self._writer_thread.is_alive():
                self._writer_closing = False
                self._writer_thread = threading.Thread(
                    target=self._writer_loop, name="BlackboxWriter", daemon=True
                )
                self._writer_thread.start()
            self._dump_cv.notify()
        return True

    def _evict_oldest_low_priority_locked(self) -> bool:
        for index, job in enumerate(self._dump_queue):
            if not job.critical:
                del self._dump_queue[index]
                return True
        return False

    def flush(self, timeout: float = 2.0) -> bool:
        """等待队列与在写任务全部完成；返回是否在超时前清空。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._dump_cv:
            while self._dump_queue or self._inflight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._dump_cv.wait(remaining)
            return True

    def close(self, timeout: float = 2.0) -> None:
        """退出前 flush 并停止后台线程（幂等）。"""
        self.flush(timeout)
        with self._dump_cv:
            self._writer_closing = True
            thread = self._writer_thread
            self._dump_cv.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._writer_thread = None

    def _writer_loop(self) -> None:
        while True:
            with self._dump_cv:
                while not self._dump_queue and not self._writer_closing:
                    self._dump_cv.wait()
                if not self._dump_queue:
                    return
                job = self._dump_queue.popleft()
                self._inflight += 1
            try:
                self._write_records(job.path, job.records)
                logger.error(
                    "黑匣子已异步落盘：%s（%d 条，原因：%s%s）",
                    job.path,
                    len(job.records),
                    job.reason,
                    "，关键事件" if job.critical else "",
                )
            except Exception as exc:  # 磁盘异常必须显式记录，绝不影响主循环
                with self._dump_cv:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("黑匣子异步落盘失败（原因：%s），已显式上报", job.reason)
            finally:
                with self._dump_cv:
                    self._inflight -= 1
                    self._written += 1
                    self._dump_cv.notify_all()

    def _write_records(self, path: Path, records: tuple[BlackboxRecord, ...]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as handle:
            for record in records:
                handle.write(json.dumps(asdict(record), ensure_ascii=False) + "\n")

    def _build_path(self, output_dir: str | Path, trigger_reason: str) -> Path:
        safe_reason = "".join(
            char if char.isalnum() or char in ("-", "_") else "_" for char in trigger_reason
        )
        if not safe_reason:
            safe_reason = "unknown"
        with self._lock:
            self._job_seq += 1
            seq = self._job_seq
        stamp = time.strftime("%Y%m%dT%H%M%S") + f"_{time.time_ns() % 1_000_000:06d}"
        return Path(output_dir) / f"blackbox_{safe_reason}_{stamp}_{seq:04d}.jsonl"

