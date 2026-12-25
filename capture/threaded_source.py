"""后台抓屏线程：把 22ms 的窗口抓取移出主循环，与感知/裁决流水线并行。

主循环只从「容量为 1 的覆盖式最新槽位」取帧（项目铁律 3）：抓屏线程永远只保留最新一帧，
旧帧直接丢弃，绝不排队积压历史帧。窗口丢失/抓取失败时线程不写入，主循环读到 None，
由上层按既有路径进入等待恢复与保护，绝不拿旧帧假装还在采集。
"""

from __future__ import annotations

import logging
import threading
import time

from capture.source import FrameSource
from core.contracts import FramePacket
from core.slots import LatestSlot

logger = logging.getLogger(__name__)

#: 抓屏线程空闲轮询间隔（秒）：窗口丢失时避免空转烧 CPU，远小于主循环步长
IDLE_POLL_SEC = 0.005
#: 首帧最长等待（秒）：抓屏是 20ms 级操作，等首帧不能把主循环启动卡住
FIRST_FRAME_TIMEOUT_SEC = 0.2
#: 等新帧的最小预算（秒）：抓屏极快时也要留出线程切换余量，否则会重复返回同一帧
MIN_FRESH_WAIT_SEC = 0.01
#: 线程退出最多等待时间（秒）
JOIN_TIMEOUT_SEC = 2.0


class ThreadedFrameSource(FrameSource):
    """把任意 FrameSource 包成「后台采集 + 覆盖式最新槽位」的读帧接口。

    - `read_frame()` 只在拿到**新帧**（frame_seq 变化）时返回，避免主循环连续两次处理同一帧
      导致 dt=0、预测不推进；等待上限为一个采集周期，超时则返回当前帧交由上层按陈旧处理。
    - `close()` 先停线程再关底层源，保证抓屏资源不被两个线程同时使用。
    """

    def __init__(
        self,
        source: FrameSource,
        *,
        idle_poll_sec: float = IDLE_POLL_SEC,
        join_timeout_sec: float = JOIN_TIMEOUT_SEC,
    ) -> None:
        if idle_poll_sec <= 0.0:
            raise ValueError(f"空闲轮询间隔必须为正：{idle_poll_sec}")
        self._source = source
        self._idle_poll_sec = float(idle_poll_sec)
        self._join_timeout_sec = float(join_timeout_sec)
        self._slot: LatestSlot[FramePacket] = LatestSlot()
        self._stop_event = threading.Event()
        self._started_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_returned_seq = -1
        # 抓屏线程异常退出后置位：此后 read_frame 立即返回 None，走上层保护路径
        self._degraded = False
        self._source_closed = False
        # 最近一次成功采集的耗时（秒），供上层观测抓屏吞吐
        self._last_grab_sec = 0.0

    @property
    def last_grab_sec(self) -> float:
        """最近一帧底层抓取耗时（秒）；未采集过为 0。"""
        return self._last_grab_sec

    def start(self) -> None:
        if self._thread is not None:
            return
        thread = threading.Thread(target=self._loop, name="frame-capture", daemon=True)
        self._thread = thread
        thread.start()
        self._started_event.wait(timeout=1.0)

    def _loop(self) -> None:
        self._started_event.set()
        try:
            while not self._stop_event.is_set():
                started = time.perf_counter()
                try:
                    frame = self._source.read_frame()
                except Exception as exc:  # 采集属系统边界：显式记录并降级，不让线程静默死亡
                    logger.exception("后台抓屏线程异常，停止采集：%s", exc)
                    self._degraded = True
                    self._slot.invalidate()
                    return
                self._last_grab_sec = time.perf_counter() - started
                if frame is not None:
                    self._slot.put(frame)
                else:
                    # 窗口丢失/抓取失败：清槽位，避免主循环拿到过期帧
                    self._slot.invalidate()
                    self._stop_event.wait(self._idle_poll_sec)
        finally:
            # 抓屏后端（如 mss 的 GDI DC）归属创建它的线程，必须由本线程释放
            self._close_source()

    def read_frame(self) -> FramePacket | None:
        self.start()
        if self._degraded:
            return None
        frame, _stale = self._slot.get()
        if frame is None:
            # 首帧尚未到达（例如刚开始运行或窗口刚恢复）：分段等一小会儿，
            # 避免主循环第一步就拿到 None 被误判成「窗口丢失」。
            frame = self._await_frame(time.monotonic() + FIRST_FRAME_TIMEOUT_SEC)
            if frame is None:
                return None
        if frame.frame_seq == self._last_returned_seq:
            # 抓屏比主循环慢时，等一小会儿拿新帧；预算按实测采集周期的 1.5 倍给，
            # 且不低于 MIN_FRESH_WAIT_SEC，避免抓屏极快时因线程调度竞争重复返回旧帧。
            budget = max(self._last_grab_sec * 1.5, MIN_FRESH_WAIT_SEC)
            deadline = time.monotonic() + budget
            while time.monotonic() < deadline and not self._stop_event.is_set():
                time.sleep(self._idle_poll_sec)
                candidate, _ = self._slot.get()
                if candidate is not None and candidate.frame_seq != self._last_returned_seq:
                    frame = candidate
                    break
        self._last_returned_seq = frame.frame_seq
        return frame

    def _await_frame(self, deadline: float) -> FramePacket | None:
        """分段轮询等待首帧：单次阻塞不超过 idle_poll_sec（铁律 3）。"""
        while time.monotonic() < deadline and not self._stop_event.is_set():
            time.sleep(self._idle_poll_sec)
            candidate, _ = self._slot.get()
            if candidate is not None:
                return candidate
            if self._degraded:
                return None
        return None

    def close(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=self._join_timeout_sec)
            if thread.is_alive():
                logger.warning("后台抓屏线程未在 %.1fs 内退出", self._join_timeout_sec)
            self._thread = None
        self._slot.invalidate()
        # 线程已在本线程（或从未启动）时兜底关闭；否则由抓屏线程的 finally 负责
        self._close_source()

    def _close_source(self) -> None:
        if self._source_closed:
            return
        self._source_closed = True
        try:
            self._source.close()
        except Exception:
            logger.exception("关闭抓屏源失败")
