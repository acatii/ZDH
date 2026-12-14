"""主循环总装：把采集 → 感知 → 裁决 → 执行 → 硬件串成端到端闭环。

本模块只做调度与装配，不含任何业务决策：
- 感知适配器只把 FramePacket 融合成 WorldSnapshot（默认串联 tracker / bars / locator）；
- 裁决与执行分别交给注入的 Arbiter 与 Executor；
- 键鼠只经 InputBackend 下发，每帧喂狗，并按需把闭环写入黑匣子；
- 任何未捕获异常都立即急停、全释放并导出黑匣子，绝不静默退出。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Protocol

from arbiter.arbiter import Arbiter
from capture.source import FrameSource
from core.contracts import (
    ActionIntent,
    DetectionBox,
    FramePacket,
    InputCommand,
    WorldSnapshot,
)
from executor.executor import Executor
from hardware.backend import InputBackend
from perception.kinematics_fusion import KinematicsFusionLocator
from runtime.blackbox import BlackboxRecorder
from runtime.watchdog import MAX_POLL_INTERVAL_SEC, SafetyWatchdog

logger = logging.getLogger(__name__)

DEFAULT_DUMP_COOLDOWN_SEC = 2.0
DEFAULT_STALE_AFTER_SEC = 1.0
DEFAULT_STEP_INTERVAL_SEC = 0.03


class PerceptionAdapter(Protocol):
    """感知适配器协议：只产 WorldSnapshot，严禁做寻路/打怪/按键决策。"""

    def observe(
        self, frame: FramePacket | None, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        """把当前帧融合为只读世界状态；帧缺失时必须给出显式降级快照。"""


class DefaultPerceptionAdapter:
    """默认感知串联：tracker 小地图定位 → bars 血蓝读取 → locator 运动学融合。

    tracker 按能力探测调用：暴露 `detect(frame)->DetectionBox|None` 时先定位小地图内容框，
    暴露 `update(frame, roi=None)->DetectionBox|None` 时追踪玩家黄点；两者可由同一对象提供。
    bars 需暴露 `read(frame)->(hp_ratio, mp_ratio)|None`。
    小地图观测按 locator 期望的坐标单位直接喂入；需要像素↔世界换算时请注入自定义适配器。
    本适配器不包含怪物检测，`targets` 恒为空元组，所有读不到的数据一律显式降级。
    """

    def __init__(
        self,
        tracker: object,
        bars: object,
        locator: KinematicsFusionLocator,
        map_id: str = "",
        stale_after_sec: float = DEFAULT_STALE_AFTER_SEC,
    ) -> None:
        if stale_after_sec <= 0:
            raise ValueError(f"帧陈旧阈值必须为正：{stale_after_sec}")
        self._tracker = tracker
        self._bars = bars
        self._locator = locator
        self._map_id = map_id
        self._stale_after_sec = float(stale_after_sec)
        self._last_captured_at: float | None = None
        self._last_hp = 1.0
        self._last_mp = 1.0

    def observe(
        self, frame: FramePacket | None, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        if frame is None:
            # 帧缺失：不做预测位移，只按原样输出降级快照并标记冻结，交由 Arbiter 保护
            self._locator.update(0.0, last_holds)
            return self._build_snapshot(0, float(now), stale=True, dot=None)

        dt = 0.0
        if self._last_captured_at is not None:
            dt = max(0.0, float(frame.captured_at) - self._last_captured_at)
        self._last_captured_at = float(frame.captured_at)

        frame_box = self._locate_frame_box(frame)
        dot = self._track_player_dot(frame, frame_box)
        self._read_bars(frame)

        minimap_pos = None
        if isinstance(dot, DetectionBox):
            minimap_pos = ((dot.x1 + dot.x2) / 2.0, (dot.y1 + dot.y2) / 2.0)
        self._locator.update(dt, last_holds, minimap_world_pos=minimap_pos)

        stale = bool(frame.is_black) or (
            frame.captured_at > 0.0
            and (float(now) - float(frame.captured_at)) > self._stale_after_sec
        )
        return self._build_snapshot(
            frame.frame_seq, float(frame.captured_at), stale=stale, dot=dot
        )

    # ---------------- 感知串联 ----------------

    def _locate_frame_box(self, frame: FramePacket) -> DetectionBox | None:
        detect = getattr(self._tracker, "detect", None)
        if not callable(detect):
            return None
        return detect(frame)

    def _track_player_dot(
        self, frame: FramePacket, frame_box: DetectionBox | None
    ) -> DetectionBox | None:
        update = getattr(self._tracker, "update", None)
        if not callable(update):
            return None
        if isinstance(frame_box, DetectionBox):
            roi = (
                frame_box.x1,
                frame_box.y1,
                frame_box.x2 - frame_box.x1,
                frame_box.y2 - frame_box.y1,
            )
            return update(frame, roi=roi)
        return update(frame)

    def _read_bars(self, frame: FramePacket) -> None:
        """读血蓝；读不到时沿用上一帧比例（不猜值），由 locator 盲区与 Arbiter 兜底。"""
        reader = getattr(self._bars, "read", None)
        if not callable(reader):
            logger.debug("血蓝检测器缺少 read(frame) 接口，沿用上一帧比例")
            return
        result = reader(frame)
        if result is None:
            logger.debug("本帧血蓝读取失效，沿用上一帧比例 hp=%.2f mp=%.2f", self._last_hp, self._last_mp)
            return
        hp, mp = float(result[0]), float(result[1])
        self._last_hp = min(1.0, max(0.0, hp))
        self._last_mp = min(1.0, max(0.0, mp))

    def _build_snapshot(
        self,
        frame_seq: int,
        captured_at: float,
        stale: bool,
        dot: DetectionBox | None,
    ) -> WorldSnapshot:
        locator = self._locator
        if dot is not None:
            loc_source = str(dot.source)
        elif locator.is_blind:
            loc_source = "blind"
        else:
            loc_source = "kinematics"
        return WorldSnapshot(
            frame_seq=int(frame_seq),
            captured_at=float(captured_at),
            map_id=self._map_id,
            world_x=float(locator.world_x),
            world_y=float(locator.world_y),
            vx=float(locator.vx),
            vy=float(locator.vy),
            loc_source=loc_source,
            is_blind=bool(locator.is_blind),
            blind_duration=float(locator.blind_duration),
            hp_ratio=self._last_hp,
            mp_ratio=self._last_mp,
            targets=(),
            player_box=dot,
            lie_detect_triggered=False,
            frame_stale=bool(stale),
        )


class BotRunner:
    """端到端主循环：单步可测，整体可跑，异常必兜底。"""

    def __init__(
        self,
        frame_source: FrameSource,
        tracker: object,
        bars: object,
        locator: KinematicsFusionLocator,
        arbiter: Arbiter,
        executor: Executor,
        backend: InputBackend,
        watchdog: SafetyWatchdog,
        blackbox: BlackboxRecorder | None = None,
        blackbox_dir: str | Path | None = None,
        perceiver: PerceptionAdapter | None = None,
        map_id: str = "",
        dump_cooldown_sec: float = DEFAULT_DUMP_COOLDOWN_SEC,
    ) -> None:
        if dump_cooldown_sec < 0:
            raise ValueError(f"黑匣子落盘冷却不得为负：{dump_cooldown_sec}")

        self._frame_source = frame_source
        self._arbiter = arbiter
        self._executor = executor
        self._backend = backend
        self._watchdog = watchdog
        self._blackbox = blackbox
        self._blackbox_dir = None if blackbox_dir is None else Path(blackbox_dir)
        self._perceiver: PerceptionAdapter = (
            perceiver
            if perceiver is not None
            else DefaultPerceptionAdapter(tracker, bars, locator, map_id=map_id)
        )
        self._dump_cooldown_sec = float(dump_cooldown_sec)

        self._stop_event = threading.Event()
        self._lie_active = False
        self._emergency_active = False
        self._last_dump_at = float("-inf")

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    # ---------------- 单步闭环 ----------------

    def step_once(
        self, now: float | None = None
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand]:
        """推进一帧闭环：采集 → 感知 → 裁决 → 执行 → 下发 → 喂狗 → 黑匣子。"""
        timestamp = time.monotonic() if now is None else float(now)

        frame = self._frame_source.read_frame()
        snapshot = self._perceiver.observe(frame, self._backend.held_keys, timestamp)
        intent = self._arbiter.decide(snapshot, now=timestamp)

        # 进入或退出测谎/让权都清空执行瞬态，避免旧坐标余量继续冲刺
        lie_detected = bool(snapshot.lie_detect_triggered) or intent.intent_type == "yield"
        entered_lie = lie_detected and not self._lie_active
        if lie_detected != self._lie_active:
            self._lie_active = lie_detected
            self._executor.reset()
            logger.warning("测谎/让权状态切换：%s，已清理执行瞬态", "进入" if lie_detected else "退出")

        cmd = self._executor.step(intent, snapshot, now=timestamp)
        self._backend.apply_command(cmd)
        self._watchdog.feed_main_loop()

        emergency = intent.intent_type == "emergency_stop"
        if self._blackbox is not None:
            self._blackbox.record(snapshot, intent, cmd)
            if emergency and not self._emergency_active:
                self._dump_blackbox("emergency_stop", timestamp)
            elif entered_lie:
                self._dump_blackbox("lie_detect", timestamp)
        self._emergency_active = emergency

        return snapshot, intent, cmd

    # ---------------- 主循环 ----------------

    def run(
        self, max_steps: int | None = None, step_interval_sec: float = DEFAULT_STEP_INTERVAL_SEC
    ) -> None:
        """启动看门狗后循环推进；支持外部 stop() 或 max_steps 优雅退出。"""
        if max_steps is not None and max_steps <= 0:
            raise ValueError(f"max_steps 必须为正：{max_steps}")
        if step_interval_sec < 0:
            raise ValueError(f"step_interval_sec 不得为负：{step_interval_sec}")

        self._stop_event.clear()
        self._watchdog.start()
        steps = 0
        try:
            while not self._stop_event.is_set():
                self.step_once()
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    break
                if self._stop_event.is_set():
                    break
                self._wait_next(step_interval_sec)
        except BaseException as exc:  # 任何未捕获异常都必须保护性停机
            self._handle_fatal(exc)
            raise
        finally:
            self._watchdog.stop()
            try:
                self._frame_source.close()
            finally:
                self._backend.close()

    def stop(self) -> None:
        """外部优雅退出：置位停止事件，主循环下一轮立即收尾。"""
        self._stop_event.set()

    def _wait_next(self, step_interval_sec: float) -> None:
        """分段等待到下一帧截止时间，单次阻塞不超过 20ms（铁律 3）。"""
        deadline = time.monotonic() + step_interval_sec
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            self._stop_event.wait(min(remaining, MAX_POLL_INTERVAL_SEC))

    # ---------------- 兜底与黑匣子 ----------------

    def _handle_fatal(self, exc: BaseException) -> None:
        reason = f"主循环异常：{type(exc).__name__}: {exc}"
        logger.exception("主循环异常退出，立即急停、全释放并导出黑匣子")
        self._watchdog.trigger_estop(reason)
        self._backend.release_all()
        self._dump_blackbox("fatal_exception", time.monotonic(), force=True)

    def _dump_blackbox(self, reason: str, now: float, force: bool = False) -> None:
        recorder = self._blackbox
        if recorder is None:
            return
        if self._blackbox_dir is None:
            logger.error("黑匣子已挂载但未配置导出目录，跳过落盘（原因：%s）", reason)
            return
        if not force and (now - self._last_dump_at) < self._dump_cooldown_sec:
            logger.warning("黑匣子落盘冷却中，本次跳过（原因：%s）", reason)
            return
        self._last_dump_at = now
        try:
            recorder.dump_to_file(self._blackbox_dir, reason)
        except OSError:
            logger.exception("黑匣子落盘失败（原因：%s），磁盘异常已显式上报", reason)
