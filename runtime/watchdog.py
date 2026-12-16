"""独立安全看门狗：主控失联或急停时强制全释放，并切断心跳保活。

轮询间隔硬性上限 20ms（铁律 3）；长动作一律靠时间戳判断，不做阻塞等待。
超时采用两级：软超时（默认 300ms）只告警不松手，给同步推理慢帧留出宽限；
硬超时（默认 1s）持续静默才全释放并停心跳，避免慢帧引发反复松手抖动。
"""

from __future__ import annotations

import logging
import threading
import time

from hardware.backend import InputBackend

logger = logging.getLogger(__name__)

MAX_POLL_INTERVAL_SEC = 0.02
DEFAULT_HARD_TIMEOUT_FACTOR = 3.0
DEFAULT_HARD_TIMEOUT_MIN_SEC = 1.0


class SafetyWatchdog:
    """守护线程 + 时间戳判断：主控静默超时或急停即释放全部按键并停心跳。"""

    def __init__(
        self,
        backend: InputBackend,
        main_timeout_sec: float = 0.30,
        heartbeat_interval_sec: float = 0.10,
        poll_interval_sec: float = 0.02,
        hard_timeout_sec: float | None = None,
    ) -> None:
        if poll_interval_sec <= 0 or poll_interval_sec > MAX_POLL_INTERVAL_SEC:
            raise ValueError(
                f"poll_interval_sec 必须落在 (0, {MAX_POLL_INTERVAL_SEC}] 秒内（铁律 3）"
            )
        if main_timeout_sec <= 0 or heartbeat_interval_sec <= 0:
            raise ValueError("main_timeout_sec 与 heartbeat_interval_sec 必须为正")

        self._backend = backend
        self._main_timeout_sec = main_timeout_sec
        self._hard_timeout_sec = (
            max(main_timeout_sec * DEFAULT_HARD_TIMEOUT_FACTOR, DEFAULT_HARD_TIMEOUT_MIN_SEC)
            if hard_timeout_sec is None
            else float(hard_timeout_sec)
        )
        if self._hard_timeout_sec <= main_timeout_sec:
            raise ValueError(
                f"hard_timeout_sec 必须大于 main_timeout_sec："
                f"{self._hard_timeout_sec} <= {main_timeout_sec}"
            )
        self._heartbeat_interval_sec = heartbeat_interval_sec
        self._poll_interval_sec = poll_interval_sec

        self._lock = threading.Lock()
        self._last_feed_at = time.monotonic()
        self._last_heartbeat_at = 0.0
        self._estop_latched = False
        self._estop_reason = ""
        self._trip_logged = False
        self._soft_logged = False
        self._protection_active = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def is_estopped(self) -> bool:
        with self._lock:
            return self._estop_latched

    @property
    def estop_reason(self) -> str:
        with self._lock:
            return self._estop_reason

    @property
    def hard_timeout_sec(self) -> float:
        return self._hard_timeout_sec

    def start(self) -> None:
        """启动守护线程（重复调用幂等）。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._last_feed_at = time.monotonic()
            self._last_heartbeat_at = 0.0
            self._trip_logged = False
            self._thread = threading.Thread(
                target=self._run, name="SafetyWatchdog", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """停止守护线程并等待其退出。"""
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=1.0)
        self._thread = None

    def feed_main_loop(self) -> None:
        """主控每轮调用一次喂狗；超时保护解除后需重新喂狗恢复心跳。"""
        with self._lock:
            self._last_feed_at = time.monotonic()
            self._trip_logged = False
            self._soft_logged = False
            if not self._estop_latched:
                self._protection_active = False

    def trigger_estop(self, reason: str) -> None:
        """锁存急停：守护线程下一轮（≤20ms）立即全释放，且不再发心跳。"""
        with self._lock:
            self._estop_latched = True
            self._estop_reason = reason
        logger.error("急停已锁存：%s", reason)

    def clear_estop(self) -> None:
        """解除急停锁存并恢复心跳（供物理急停人工恢复使用）。"""
        with self._lock:
            self._estop_latched = False
            self._estop_reason = ""
            self._last_feed_at = time.monotonic()
            self._trip_logged = False
            self._soft_logged = False
            self._protection_active = False
        logger.warning("看门狗急停锁存已解除，心跳恢复")

    def _run(self) -> None:
        logger.info(
            "安全看门狗启动：软超时 %.3fs / 硬超时 %.3fs / 心跳 %.3fs / 轮询 %.3fs",
            self._main_timeout_sec,
            self._hard_timeout_sec,
            self._heartbeat_interval_sec,
            self._poll_interval_sec,
        )
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception:
                logger.exception("看门狗单轮异常，继续守护（不吞错）")
            self._stop_event.wait(self._poll_interval_sec)
        logger.info("安全看门狗已停止")

    def _tick(self) -> None:
        now = time.monotonic()
        with self._lock:
            estop = self._estop_latched
            silent_for = now - self._last_feed_at
            need_soft_log = not self._soft_logged
            protection_active = self._protection_active

        if estop or silent_for > self._hard_timeout_sec:
            if not protection_active:
                with self._lock:
                    self._trip_logged = True
                    self._protection_active = True
                logger.error(
                    "保护动作：estop=%s 主控静默 %.3fs → 全释放并停止心跳",
                    estop,
                    silent_for,
                )
                self._backend.release_all()
            else:
                with self._lock:
                    self._trip_logged = True
            self._last_heartbeat_at = 0.0
            return

        if silent_for > self._main_timeout_sec and need_soft_log:
            with self._lock:
                self._soft_logged = True
            logger.warning(
                "主控软超时 %.3fs（硬超时 %.3fs）：判定为慢帧，宽限期内不松手",
                silent_for,
                self._hard_timeout_sec,
            )

        if now - self._last_heartbeat_at >= self._heartbeat_interval_sec:
            self._backend.heartbeat()
            self._last_heartbeat_at = now
