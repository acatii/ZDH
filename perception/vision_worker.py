"""小地图视觉后台线程：把每帧的模板/配准计算挪出主循环，与抓屏、裁决并行。

数据流仍是单向的（Capture → Perception → Arbiter → Executor）：
主循环把最新帧**覆盖式**投给后台线程（铁律 3，绝不排队积压历史帧），
线程算完把 `VisionResult` 覆盖写入结果槽，主循环非阻塞读取并按 `frame_seq` 与本帧配对。

零静默失败（铁律 4）：
- 线程内任何异常都会记录 traceback、清空结果槽并置失效，`latest()` 此后返回 None，
  调用方必须显式降级（同步兜底或标记视觉不可用），绝不拿旧结果假装还有观测；
- 结果自带 `captured_at`，调用方据此计算延迟并做补偿，而不是假装结果是最新的。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.contracts import DetectionBox, FramePacket
from core.slots import LatestSlot

logger = logging.getLogger(__name__)

#: 空闲轮询间隔（秒）：远小于主循环步长，同时避免窗口丢失时线程空转烧 CPU
IDLE_POLL_SEC = 0.005
#: 关闭后台线程时等待其收尾的上限（秒）
JOIN_TIMEOUT_SEC = 2.0
#: 启动阶段等待首个视觉结果的预算（秒）：单次阻塞仍按 idle_poll_sec 分段（铁律 3）
FIRST_RESULT_TIMEOUT_SEC = 0.05


@dataclass(frozen=True, slots=True)
class VisionResult:
    """一帧纯视觉计算的产物：只含几何观测与血蓝原始读数，不含任何决策。

    `frame_seq`/`captured_at` 是该结果对应的帧身份：主循环靠它配对与算延迟，
    `stage_ms` 是各阶段耗时（名字 → 毫秒），供日志定位瓶颈。
    `hp_ratio/mp_ratio` 为 None 表示本帧读取失败，绝不填猜测值。
    """

    frame_seq: int
    captured_at: float
    computed_at: float
    frame_box: DetectionBox | None = None
    view_size: tuple[int, int] | None = None
    scroll: tuple[int, int] | None = None
    visible_rect: tuple[float, float, float, float] | None = None
    dot: DetectionBox | None = None
    hp_ratio: float | None = None
    mp_ratio: float | None = None
    stage_ms: tuple[tuple[str, float], ...] = ()
    #: 上一帧被采纳的背景平移量（像素）：独立于黄点的位移证据，缺失为 None
    bg_delta: tuple[int, int] | None = None
    #: 背景配准的模板匹配得分（0~1）：低于阈值的那帧不会产出位移
    scroll_score: float | None = None
    #: 背景配准命中的分支（color / terrain）：terrain 表示走了地形掩膜回退
    scroll_mode: str | None = None
    #: 角色真实位移 = Δ黄点屏幕位移 − Δ背景平移（像素）；证据不足为 None
    dot_real_delta: tuple[float, float] | None = None
    #: 视觉静止（黄点不动 **且** 背景不滚）；证据不足为 None，仅供上层判定撞墙
    visual_still: bool | None = None

    @property
    def stage_ms_dict(self) -> dict[str, float]:
        """阶段耗时转成普通字典（供上层统计/日志读取）。"""
        return {name: float(value) for name, value in self.stage_ms}


class LatestVisionWorker:
    """把纯视觉计算放进单个后台线程，容量为 1 的覆盖式槽位双向解耦。

    约定：
    - `compute(frame) -> VisionResult` 必须只依赖帧与只读标定，且所有可变状态
      （模板追踪器/滚动配准器）只由本线程访问；
    - `reset_hook` 由 `request_reset()` 异步触发，同样在后台线程内执行，
      避免主线程与视觉线程并发改动追踪器；
    - 线程一旦异常退出即永久失效：`error` 非 None，`submit()` 不再受理，
      `latest()` 恒为 None，由调用方切回同步路径（线程已退出，不存在并发访问）。
    """

    def __init__(
        self,
        compute: Callable[[FramePacket], VisionResult],
        *,
        reset_hook: Callable[[], None] | None = None,
        name: str = "minimap-vision",
        idle_poll_sec: float = IDLE_POLL_SEC,
        join_timeout_sec: float = JOIN_TIMEOUT_SEC,
    ) -> None:
        if idle_poll_sec <= 0.0:
            raise ValueError(f"空闲轮询间隔必须为正：{idle_poll_sec}")
        if join_timeout_sec <= 0.0:
            raise ValueError(f"线程收尾等待上限必须为正：{join_timeout_sec}")
        self._compute = compute
        self._reset_hook = reset_hook
        self._name = name
        self._idle_poll_sec = float(idle_poll_sec)
        self._join_timeout_sec = float(join_timeout_sec)
        self._frame_slot: LatestSlot[FramePacket] = LatestSlot()
        self._result_slot: LatestSlot[VisionResult] = LatestSlot()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._reset_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._error: str | None = None
        self._last_computed_seq: int | None = None
        self._compute_count = 0
        self._last_compute_ms = 0.0

    # ---------------- 主循环侧 ----------------

    @property
    def error(self) -> str | None:
        """后台线程失效原因；None 表示正常（线程可能尚未启动）。"""
        return self._error

    @property
    def is_degraded(self) -> bool:
        """后台线程是否已报废（必须切回同步路径）。"""
        return self._error is not None

    @property
    def compute_count(self) -> int:
        """已完成的计算帧数（供自检/长跑统计）。"""
        return self._compute_count

    @property
    def last_compute_ms(self) -> float:
        """最近一次视觉计算耗时（毫秒）。"""
        return self._last_compute_ms

    def submit(self, frame: FramePacket | None) -> None:
        """覆盖式投递最新帧；线程已失效或帧缺失时直接忽略。"""
        if frame is None or self._error is not None:
            return
        self._start()
        self._frame_slot.put(frame)
        self._wake.set()

    def latest(self) -> VisionResult | None:
        """非阻塞读取最新视觉结果；线程失效后恒为 None。"""
        if self._error is not None:
            return None
        result, _stale = self._result_slot.get()
        return result

    def wait_first(self, timeout_sec: float = FIRST_RESULT_TIMEOUT_SEC) -> VisionResult | None:
        """启动阶段等待首个结果：分段轮询，单次阻塞不超过 idle_poll_sec（铁律 3）。"""
        deadline = time.monotonic() + max(0.0, float(timeout_sec))
        result = self.latest()
        while result is None and not self._stop.is_set():
            if time.monotonic() >= deadline:
                return None
            time.sleep(self._idle_poll_sec)
            result = self.latest()
        return result

    def request_reset(self) -> None:
        """请求在后台线程内执行重置钩子（例如传送门过图后清空黄点模板）。"""
        if self._reset_hook is None:
            return
        if self._error is not None:
            logger.warning("后台视觉已失效，忽略重置请求：%s", self._error)
            return
        self._reset_requested.set()
        self._wake.set()
        # 尚未启动线程时也要真正执行这次重置，而不是留下一个永远没人消费的请求
        self._start()

    def close(self) -> None:
        """停止后台线程并清空槽位；可重复调用。"""
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self._join_timeout_sec)
            if thread.is_alive():
                logger.warning(
                    "后台视觉线程未在 %.1fs 内退出（可能仍在处理最后一帧），进程退出时强制回收",
                    self._join_timeout_sec,
                )
        self._frame_slot.invalidate()
        self._result_slot.invalidate()

    # ---------------- 后台线程侧 ----------------

    def _start(self) -> None:
        if self._thread is not None or self._stop.is_set():
            return
        thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread = thread
        thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self._idle_poll_sec)
            self._wake.clear()
            if self._stop.is_set():
                return
            if self._reset_requested.is_set():
                self._reset_requested.clear()
                if not self._run_reset():
                    return
            frame, _stale = self._frame_slot.get()
            # 同一帧只算一次：抓屏比视觉慢时避免对同一帧空转重算
            if frame is None or frame.frame_seq == self._last_computed_seq:
                continue
            self._last_computed_seq = frame.frame_seq
            started = time.perf_counter()
            try:
                result = self._compute(frame)
            except Exception as exc:  # 视觉计算属系统边界：显式上报并失效，绝不吞掉
                logger.exception("小地图视觉线程异常，已停用后台视觉")
                self._fail(exc)
                return
            self._last_compute_ms = (time.perf_counter() - started) * 1000.0
            self._compute_count += 1
            self._result_slot.put(result)

    def _run_reset(self) -> bool:
        """在后台线程内执行重置钩子；失败即失效并返回 False。"""
        hook = self._reset_hook
        if hook is None:
            return True
        try:
            hook()
        except Exception as exc:  # 追踪器状态已被破坏：显式失效，交给上层兜底
            logger.exception("后台视觉重置钩子异常，已停用后台视觉")
            self._fail(exc)
            return False
        return True

    def _fail(self, exc: BaseException) -> None:
        """标记失效并清空结果槽：此后 latest() 恒为 None，绝不返回旧观测。"""
        self._error = f"{type(exc).__name__}: {exc}"
        self._result_slot.invalidate()
        self._frame_slot.invalidate()
