"""主循环总装：把采集 → 感知 → 裁决 → 执行 → 硬件串成端到端闭环。

本模块只做调度与装配，不含任何业务决策：
- 感知适配器只把 FramePacket 融合成 WorldSnapshot（默认串联 tracker / bars / locator）；
- 裁决与执行分别交给注入的 Arbiter 与 Executor；
- 键鼠只经 InputBackend 下发，每帧喂狗，并按需把闭环写入黑匣子；
- 任何未捕获异常都立即急停、全释放并导出黑匣子，绝不静默退出。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Protocol

from arbiter.arbiter import P0_EMERGENCY, P1_YIELD, Arbiter
from capture.source import FrameSource
from core.contracts import (
    ActionIntent,
    DetectionBox,
    FramePacket,
    InputCommand,
    WorldSnapshot,
)
from core.failcodes import FailCode, FailCodeAggregator
from executor.executor import Executor
from hardware.backend import InputBackend
from hardware.leonardo_serial import SerialLinkDown
from perception.bars import read_bar_ratio
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import MinimapScrollTracker
from perception.target_detector import PLAYER_LABELS
from runtime.blackbox import BlackboxRecorder
from runtime.watchdog import MAX_POLL_INTERVAL_SEC, SafetyWatchdog
from spatial.calibration import MinimapCalibrator

logger = logging.getLogger(__name__)

DEFAULT_DUMP_COOLDOWN_SEC = 2.0
DEFAULT_STALE_AFTER_SEC = 1.0
DEFAULT_STEP_INTERVAL_SEC = 0.03
SLOW_STEP_MS = 35.0
DEFAULT_LOG_DEDUP_SEC = 5.0
STATS_INTERVAL_SEC = 1.0
DEFAULT_SUSTAINED_SLOW_SEC = 2.0
#: 模板识别的玩家锚点是「角色名字标签」：名字在脚下、不随朝向翻转、不随动作变形，
#: 比角色贴图稳定得多（实测匹配分 0.98~1.00，角色贴图只有 0.85~1.00）。
#: 名字框中心 → 角色身体中心的偏移（像素，实测 1280x720：右移 -13、上移 -42）。
PLAYER_NAME_TAG_OFFSET_X = -13
PLAYER_NAME_TAG_OFFSET_Y = -42
#: 左下角 HUD 角色信息栏同样显示角色名，模板会把它误当成脚下名字标签；
#: 按画面比例排除该角落（1280x720 时约为 x<205、y>677 的底部左侧区域）。
PLAYER_HUD_EXCLUDE_X_RATIO = 0.16
PLAYER_HUD_EXCLUDE_Y_RATIO = 0.94
#: 名字模板锚点与「地图边界 + 世界坐标」预测位置的最大允许偏差；超过即告警提示检查标定
CAMERA_ANCHOR_DEVIATION_WARN_PX = 80.0
#: 玩家名字标签被遮挡时，最多沿用「上一次识别到的位置」多久（秒）。
#: 超时必须显式失效并回退降级锚点，绝不无限期拿旧位置假装角色还在那里。
PLAYER_ANCHOR_HOLD_SEC = 1.0
DEFAULT_MAX_SLOW_INTERVAL_SCALE = 8.0
STATS_MAX_SAMPLES = 2048
LIE_EXIT_CONFIRM_SEC = 0.30
LIE_EXIT_CONFIRM_FRAMES = 5
CRITICAL_DUMP_REASONS = frozenset(
    {"emergency_stop", "physical_estop", "serial_disconnect", "fatal_exception"}
)
_FAIL_CODE_VALUES = frozenset(code.value for code in FailCode)


class _LieExitConfirmation:
    """测谎退出确认窗：连续未检出满 300ms 且至少 5 帧才放行。

    丢帧/陈旧帧不推进计时，避免一帧抖动或掉帧就误判测谎结束。
    """

    def __init__(
        self, confirm_sec: float = LIE_EXIT_CONFIRM_SEC, confirm_frames: int = LIE_EXIT_CONFIRM_FRAMES
    ) -> None:
        if confirm_sec <= 0 or confirm_frames < 1:
            raise ValueError("测谎退出确认窗必须为正")
        self._confirm_sec = float(confirm_sec)
        self._confirm_frames = int(confirm_frames)
        self._since: float | None = None
        self._frames = 0

    def reset(self) -> None:
        self._since = None
        self._frames = 0

    def observe_miss(self, now: float) -> bool:
        if self._since is None:
            self._since = float(now)
            self._frames = 1
        else:
            self._frames += 1
        return self._frames >= self._confirm_frames and (
            float(now) - self._since
        ) >= self._confirm_sec


class PerceptionAdapter(Protocol):
    """感知适配器协议：只产 WorldSnapshot，严禁做寻路/打怪/按键决策。"""

    def observe(
        self, frame: FramePacket | None, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        """把当前帧融合为只读世界状态；帧缺失时必须给出显式降级快照。"""


class _StepStats:
    """1 秒窗口聚合统计：把逐帧日志压成一行 FPS / P95，控制长跑日志体积。

    只在内存里累加，不落盘、不阻塞；窗口到达 STATS_INTERVAL_SEC 时返回摘要文本，
    由调用方决定日志级别（默认 INFO，一行/秒）。
    """

    def __init__(self, interval_sec: float = STATS_INTERVAL_SEC) -> None:
        if interval_sec <= 0:
            raise ValueError(f"统计窗口必须为正：{interval_sec}")
        self._interval_sec = float(interval_sec)
        self._window_start: float | None = None
        self._frames = 0
        self._steps_ms: list[float] = []
        self._target_sum = 0
        self._target_max = 0
        self._intents: dict[str, int] = {}

    def record(
        self, now: float, step_ms: float, target_count: int, intent_type: str
    ) -> str | None:
        """记录一帧；窗口满 1 秒时返回聚合摘要，否则返回 None。"""
        timestamp = float(now)
        if self._window_start is None:
            self._window_start = timestamp
        self._frames += 1
        if len(self._steps_ms) < STATS_MAX_SAMPLES:
            self._steps_ms.append(float(step_ms))
        self._target_sum += int(target_count)
        self._target_max = max(self._target_max, int(target_count))
        self._intents[intent_type] = self._intents.get(intent_type, 0) + 1

        elapsed = timestamp - self._window_start
        if elapsed < self._interval_sec:
            return None
        summary = self._format(elapsed)
        self._reset(timestamp)
        return summary

    def _format(self, elapsed: float) -> str:
        frames = self._frames
        samples = sorted(self._steps_ms)
        p95 = samples[min(len(samples) - 1, int(round(0.95 * (len(samples) - 1))))] if samples else 0.0
        avg = sum(samples) / len(samples) if samples else 0.0
        peak = samples[-1] if samples else 0.0
        fps = frames / elapsed if elapsed > 0 else 0.0
        intents = ",".join(f"{key}={value}" for key, value in sorted(self._intents.items()))
        target_avg = self._target_sum / frames if frames else 0.0
        return (
            f"运行统计 {elapsed:.1f}s frames={frames} fps={fps:.1f} "
            f"step_ms(avg={avg:.1f} p95={p95:.1f} max={peak:.1f}) "
            f"targets(avg={target_avg:.1f} max={self._target_max}) intents[{intents}]"
        )

    def _reset(self, now: float) -> None:
        self._window_start = now
        self._frames = 0
        self._steps_ms.clear()
        self._target_sum = 0
        self._target_max = 0
        self._intents.clear()


class DefaultPerceptionAdapter:
    """默认感知串联：tracker 小地图定位 → bars 血蓝读取 → locator 运动学融合。

    tracker 按能力探测调用：暴露 `detect(frame)->DetectionBox|None` 时先定位小地图内容框，
    暴露 `update(frame, roi=None)->DetectionBox|None` 时追踪玩家黄点；两者可由同一对象提供。
    血蓝优先按 `hp_roi/hp_hsv_range`、`mp_roi/mp_hsv_range` 直读；未配置时兼容
    `bars.read(frame)->(hp_ratio, mp_ratio)|None`。传入 `calibrator` 时按内容区尺寸做
    像素→世界换算；尺寸不符或越界会把本帧 `map_id` 置空触发上层脱图急停。
    可选 `target_detector` 与 `lie_detect_probe` 分别填充 `targets` 与测谎标记；
    所有读不到的数据一律显式降级，绝不猜坐标或血量。
    """

    def __init__(
        self,
        tracker: object,
        bars: object,
        locator: KinematicsFusionLocator,
        map_id: str = "",
        stale_after_sec: float = DEFAULT_STALE_AFTER_SEC,
        calibrator: MinimapCalibrator | None = None,
        hp_roi: tuple[int, int, int, int] | None = None,
        hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
        mp_roi: tuple[int, int, int, int] | None = None,
        mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
        target_detector: Callable[[FramePacket], tuple[DetectionBox, ...]] | None = None,
        lie_detect_probe: Callable[[FramePacket | None, float], bool] | None = None,
        scroll_tracker: MinimapScrollTracker | None = None,
        map_bounds: tuple[float, float, float, float] | None = None,
        pixel_scale_x: float = 1.0,
        pixel_scale_y: float = 1.0,
    ) -> None:
        if stale_after_sec <= 0:
            raise ValueError(f"帧陈旧阈值必须为正：{stale_after_sec}")
        if (hp_roi is None) != (hp_hsv_range is None):
            raise ValueError("hp_roi 与 hp_hsv_range 必须同时配置")
        if (mp_roi is None) != (mp_hsv_range is None):
            raise ValueError("mp_roi 与 mp_hsv_range 必须同时配置")
        if pixel_scale_x <= 0.0 or pixel_scale_y <= 0.0:
            raise ValueError(f"像素比例必须为正：pixel_scale=({pixel_scale_x}, {pixel_scale_y})")
        if map_bounds is not None:
            min_x, min_y, max_x, max_y = map_bounds
            if max_x <= min_x or max_y <= min_y:
                raise ValueError(f"地图边界必须满足 min < max：{map_bounds}")

        self._tracker = tracker
        self._bars = bars
        self._locator = locator
        self._map_id = map_id
        self._stale_after_sec = float(stale_after_sec)
        self._calibrator = calibrator
        self._hp_roi = hp_roi
        self._hp_hsv_range = hp_hsv_range
        self._mp_roi = mp_roi
        self._mp_hsv_range = mp_hsv_range
        self._target_detector = target_detector
        self._lie_detect_probe = lie_detect_probe
        self._scroll_tracker = scroll_tracker
        if map_bounds is None and calibrator is not None:
            map_bounds = calibrator.profile.bounds
        self._map_bounds = map_bounds
        self._pixel_scale_x = float(pixel_scale_x)
        self._pixel_scale_y = float(pixel_scale_y)
        self._last_captured_at: float | None = None
        self._hp_known = False
        self._hp_unknown_logged = False
        self._last_hp = -1.0
        self._last_mp = 1.0
        self._center_anchor_logged = False
        # 玩家锚点「识别一次后惯性续接」：名字被遮挡时不立刻掉回画面中心，先沿用上次位置
        self._anchor_box: DetectionBox | None = None
        self._anchor_seen_at: float | None = None
        self._anchor_hold_logged = False
        self._anchor_lost_logged = False
        self._bounds_anchor_logged = False
        self._anchor_deviation_logged = False

    def observe(
        self, frame: FramePacket | None, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        if frame is None:
            # 帧缺失：不做预测位移，只按原样输出降级快照并标记冻结，交由 Arbiter 保护
            self._locator.update(0.0, last_holds)
            return self._build_snapshot(
                0,
                float(now),
                stale=True,
                dot=None,
                lie_detected=self._probe_lie(None, now),
            )

        dt = 0.0
        if self._last_captured_at is not None:
            dt = max(0.0, float(frame.captured_at) - self._last_captured_at)
        self._last_captured_at = float(frame.captured_at)

        frame_box = self._locate_frame_box(frame)
        dot = self._track_player_dot(frame, frame_box)
        self._read_bars(frame)

        minimap_pos = None
        map_id = self._map_id
        if isinstance(dot, DetectionBox):
            minimap_pos = ((dot.x1 + dot.x2) / 2.0, (dot.y1 + dot.y2) / 2.0)
            if self._calibrator is not None and isinstance(frame_box, DetectionBox):
                offset_x = minimap_pos[0] - frame_box.x1
                offset_y = minimap_pos[1] - frame_box.y1
                if self._scroll_tracker is not None:
                    viewport = frame.image[
                        frame_box.y1:frame_box.y2, frame_box.x1:frame_box.x2
                    ]
                    scroll = self._scroll_tracker.locate(viewport)
                    if scroll is None:
                        logger.warning("滚动小地图配准失败，本帧标记脱图")
                        map_id = ""
                        minimap_pos = None
                    else:
                        try:
                            minimap_pos = self._calibrator.pixel_to_world(
                                offset_x + scroll[0],
                                offset_y + scroll[1],
                                current_size=self._scroll_tracker.full_size,
                            )
                        except ValueError as exc:
                            # 尺寸不符/越界：拒绝喂错误坐标，并把本帧标成脱图交给上层急停
                            logger.warning("小地图标定失效（%s），本帧标记脱图", exc)
                            map_id = ""
                            minimap_pos = None
                else:
                    current_size = (frame_box.x2 - frame_box.x1, frame_box.y2 - frame_box.y1)
                    try:
                        minimap_pos = self._calibrator.pixel_to_world(
                            offset_x, offset_y, current_size=current_size
                        )
                    except ValueError as exc:
                        # 尺寸不符/越界：拒绝喂错误坐标，并把本帧标成脱图交给上层急停
                        logger.warning("小地图标定失效（%s），本帧标记脱图", exc)
                        map_id = ""
                        minimap_pos = None
        self._locator.update(dt, last_holds, minimap_world_pos=minimap_pos)

        stale = bool(frame.is_black) or (
            frame.captured_at > 0.0
            and (float(now) - float(frame.captured_at)) > self._stale_after_sec
        )
        targets = self._detect_targets(frame)
        return self._build_snapshot(
            frame.frame_seq,
            float(frame.captured_at),
            stale=stale,
            dot=dot,
            map_id=map_id,
            targets=targets,
            lie_detected=self._probe_lie(frame, now),
            player_box=self._player_anchor(targets, frame, float(now)),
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
        """优先按 ROI + HSV 直读血蓝条；未配置时才走 bars.read(frame) 兼容路径。

        血条读不到一律显式标成「血量未知」并输出 -1.0，绝不沿用旧值假装满血。
        """
        configured = False
        if self._hp_roi is not None and self._hp_hsv_range is not None:
            configured = True
            hp = read_bar_ratio(frame, self._hp_roi, self._hp_hsv_range)
            self._update_hp_state(hp, frame=frame)
        if self._mp_roi is not None and self._mp_hsv_range is not None:
            configured = True
            mp = read_bar_ratio(frame, self._mp_roi, self._mp_hsv_range)
            if mp is None:
                logger.debug("本帧蓝条读取失效，沿用上一帧 mp=%.2f", self._last_mp)
            else:
                self._last_mp = min(1.0, max(0.0, float(mp)))
        if configured:
            return

        reader = getattr(self._bars, "read", None)
        if not callable(reader):
            logger.debug("血蓝检测器缺少 read(frame) 接口，标记血量未知")
            self._update_hp_state(None, frame=frame)
            return
        result = reader(frame)
        if result is None:
            logger.debug("本帧血蓝读取失效，标记血量未知（上一帧 mp=%.2f）", self._last_mp)
            self._update_hp_state(None, frame=frame)
            return
        hp, mp = float(result[0]), float(result[1])
        self._update_hp_state(hp, frame=frame)
        self._last_mp = min(1.0, max(0.0, mp))

    def _update_hp_state(
        self, hp: float | None, frame: FramePacket | None = None
    ) -> None:
        """维护血量已知标记，并在已知/未知切换边沿打日志防刷屏。

        未知时给出可直接照抄的校准命令（含当前帧尺寸），避免用户只看到静默急停。
        """
        if hp is None:
            if not self._hp_unknown_logged:
                size = "未知" if frame is None else f"{frame.width}x{frame.height}"
                logger.warning(
                    "血量未知：无法从 ROI %s 读取血条，已停止输出保护。"
                    "请按当前画面尺寸 %s 校准血蓝 ROI/HSV："
                    "--hp-roi x,y,w,h --hp-hsv h,s,v,h,s,v"
                    " 或 --config config/default_bot.json",
                    self._hp_roi,
                    size,
                )
                self._hp_unknown_logged = True
            self._hp_known = False
            self._last_hp = -1.0
            return
        self._last_hp = min(1.0, max(0.0, float(hp)))
        self._hp_known = True
        if self._hp_unknown_logged:
            logger.info("血条读取已恢复：hp=%.2f", self._last_hp)
            self._hp_unknown_logged = False

    def _detect_targets(self, frame: FramePacket) -> tuple[DetectionBox, ...]:
        if self._target_detector is None:
            return ()
        boxes = tuple(self._target_detector(frame))
        logger.debug("识别到目标数量 targets=%d", len(boxes))
        return boxes

    def _predicted_player_center(self, frame: FramePacket) -> tuple[float, float] | None:
        """用地图边界 + 当前世界坐标推算角色在画面里的像素位置（镜头夹取模型）。

        镜头跟随角色，但到地图边缘会被夹住：镜头左/上边界 = clamp(角色世界坐标 - 半屏, 边界)。
        世界坐标来自小地图黄点 + 标定（或运动学融合），不依赖主画面角色识别。
        没有地图边界或帧尺寸非法时返回 None，由上层退回旧的降级路径。
        """
        bounds = self._map_bounds
        if bounds is None:
            return None
        height, width = frame.image.shape[:2]
        if width <= 0 or height <= 0:
            return None
        min_x, min_y, max_x, max_y = bounds
        screen_w = width * self._pixel_scale_x
        screen_h = height * self._pixel_scale_y
        if max_x - min_x <= screen_w:
            camera_left = (min_x + max_x - screen_w) / 2.0
        else:
            camera_left = min(
                max(self._locator.world_x - screen_w / 2.0, min_x),
                max_x - screen_w,
            )
        if max_y - min_y <= screen_h:
            camera_top = (min_y + max_y - screen_h) / 2.0
        else:
            camera_top = min(
                max(self._locator.world_y - screen_h / 2.0, min_y),
                max_y - screen_h,
            )
        screen_x = (self._locator.world_x - camera_left) / self._pixel_scale_x
        screen_y = (self._locator.world_y - camera_top) / self._pixel_scale_y
        return screen_x, screen_y

    def _player_anchor(
        self, targets: tuple[DetectionBox, ...], frame: FramePacket, now: float
    ) -> DetectionBox | None:
        """给出玩家在画面里的身体框，供裁决层把怪框换算成世界坐标。

        首选：名字模板识别（名字在脚下、不随朝向翻转，最准）。
        兜底：名字被遮挡/颜色变化时，用「地图边界 + 世界坐标」推算镜头位置，得到角色屏幕位置，
              不再掉回画面中心；同时与模板结果做偏差自检，偏差过大显式告警。
        更次：没有地图边界时才沿用上次位置惯性续接（最长 PLAYER_ANCHOR_HOLD_SEC），
              再不行才回退画面中心并告警。
        一个怪框都没有且没有缓存时返回 None，让上层放弃换算而不是猜坐标。
        """
        height, width = frame.image.shape[:2]
        players = [
            box
            for box in targets
            if box.label in PLAYER_LABELS
            and not self._is_hud_name_candidate(box, width, height)
        ]
        if players:
            box = max(players, key=lambda item: (item.x2 - item.x1) * (item.y2 - item.y1))
            anchor = box
            # template 是名字标签首帧识别，template_track 是后续局部续命，两者都还是「名字框」
            if box.source.startswith("template"):
                anchor = replace(
                    box,
                    x1=box.x1 + PLAYER_NAME_TAG_OFFSET_X,
                    x2=box.x2 + PLAYER_NAME_TAG_OFFSET_X,
                    y1=box.y1 + PLAYER_NAME_TAG_OFFSET_Y,
                    y2=box.y2 + PLAYER_NAME_TAG_OFFSET_Y,
                )
            predicted = self._predicted_player_center(frame)
            if predicted is not None:
                anchor_cx = (anchor.x1 + anchor.x2) / 2.0
                anchor_cy = (anchor.y1 + anchor.y2) / 2.0
                deviation = math.hypot(anchor_cx - predicted[0], anchor_cy - predicted[1])
                if deviation > CAMERA_ANCHOR_DEVIATION_WARN_PX:
                    if not self._anchor_deviation_logged:
                        logger.warning(
                            "玩家锚点与地图边界预测偏差 %.0fpx（模板=(%.0f,%.0f) 预测=(%.0f,%.0f)）："
                            "请检查小地图标定、地图边界或 pixel_scale 是否与游戏一致",
                            deviation,
                            anchor_cx,
                            anchor_cy,
                            predicted[0],
                            predicted[1],
                        )
                        self._anchor_deviation_logged = True
                elif self._anchor_deviation_logged:
                    logger.info("玩家锚点与地图边界预测已重新对齐（偏差 %.0fpx）", deviation)
                    self._anchor_deviation_logged = False
            self._anchor_box = anchor
            self._anchor_seen_at = float(now)
            if self._anchor_hold_logged or self._anchor_lost_logged or self._bounds_anchor_logged:
                logger.info("玩家锚点已恢复实时识别")
            self._anchor_hold_logged = False
            self._anchor_lost_logged = False
            self._bounds_anchor_logged = False
            return anchor

        predicted = self._predicted_player_center(frame)
        if predicted is not None:
            if not targets:
                return None
            self._anchor_box = None
            self._anchor_seen_at = None
            cx = min(max(predicted[0], 0.0), max(width - 1.0, 0.0))
            cy = min(max(predicted[1], 0.0), max(height - 1.0, 0.0))
            if not self._bounds_anchor_logged:
                logger.warning(
                    "玩家名字未识别，改用地图边界+世界坐标推算玩家屏幕位置 (%.0f,%.0f)"
                    "（source=camera_bounds）",
                    cx,
                    cy,
                )
                self._bounds_anchor_logged = True
            return DetectionBox(
                "player",
                cx - 1.0,
                cy - 1.0,
                cx + 1.0,
                cy + 1.0,
                1.0,
                "camera_bounds",
            )

        held = self._hold_anchor(float(now))
        if held is not None:
            return held

        if not targets:
            return None
        if not self._center_anchor_logged:
            logger.warning(
                "未识别到玩家框，按「镜头居中」用画面中心 (%d,%d) 当玩家锚点换算怪物坐标；"
                "若角色不在画面中心，请提供地图标定或能识别玩家位置的模型",
                width // 2,
                height // 2,
            )
            self._center_anchor_logged = True
        return DetectionBox(
            "player",
            width // 2 - 1,
            height // 2 - 1,
            width // 2 + 1,
            height // 2 + 1,
            1.0,
            "camera_center",
        )

    @staticmethod
    def _is_hud_name_candidate(box: DetectionBox, width: int, height: int) -> bool:
        """判断玩家名字框是否落在左下角 HUD 角色信息栏（那里也会显示角色名）。"""
        cx = (box.x1 + box.x2) / 2.0
        cy = (box.y1 + box.y2) / 2.0
        return (
            cx < width * PLAYER_HUD_EXCLUDE_X_RATIO
            and cy > height * PLAYER_HUD_EXCLUDE_Y_RATIO
        )

    def _hold_anchor(self, now: float) -> DetectionBox | None:
        """用缓存的身体框续接锚点；超过容忍时限则显式失效并清空缓存。"""
        box = self._anchor_box
        seen_at = self._anchor_seen_at
        if box is None or seen_at is None:
            return None
        elapsed = max(0.0, float(now) - seen_at)
        if elapsed > PLAYER_ANCHOR_HOLD_SEC:
            if not self._anchor_lost_logged:
                logger.warning(
                    "玩家锚点已丢失 %.2fs（上限 %.1fs），显式失效并回退降级锚点",
                    elapsed,
                    PLAYER_ANCHOR_HOLD_SEC,
                )
                self._anchor_lost_logged = True
            self._anchor_box = None
            self._anchor_seen_at = None
            return None
        if not self._anchor_hold_logged:
            logger.warning(
                "玩家名字被遮挡/未识别，暂用 %.2fs 前的位置惯性续接（最长 %.1fs）",
                elapsed,
                PLAYER_ANCHOR_HOLD_SEC,
            )
            self._anchor_hold_logged = True
        return replace(box, source="player_hold")

    def _probe_lie(self, frame: FramePacket | None, now: float) -> bool:
        if self._lie_detect_probe is None:
            return False
        return bool(self._lie_detect_probe(frame, float(now)))

    def _build_snapshot(
        self,
        frame_seq: int,
        captured_at: float,
        stale: bool,
        dot: DetectionBox | None,
        map_id: str | None = None,
        targets: tuple[DetectionBox, ...] = (),
        lie_detected: bool = False,
        player_box: DetectionBox | None = None,
    ) -> WorldSnapshot:
        locator = self._locator
        if dot is not None:
            loc_source = str(dot.source)
        elif locator.is_blind:
            loc_source = "blind"
        else:
            loc_source = "kinematics"
        meta: dict[str, object] = {}
        if not self._hp_known:
            meta["hp_unknown"] = True
        if stale:
            meta["fail_code"] = FailCode.FRAME_STALE.value
        return WorldSnapshot(
            frame_seq=int(frame_seq),
            captured_at=float(captured_at),
            map_id=self._map_id if map_id is None else map_id,
            world_x=float(locator.world_x),
            world_y=float(locator.world_y),
            vx=float(locator.vx),
            vy=float(locator.vy),
            loc_source=loc_source,
            is_blind=bool(locator.is_blind),
            blind_duration=float(locator.blind_duration),
            hp_ratio=self._last_hp if self._hp_known else -1.0,
            mp_ratio=self._last_mp,
            targets=targets,
            player_box=player_box,
            lie_detect_triggered=bool(lie_detected),
            frame_stale=bool(stale),
            debug_meta=meta,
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
        sleep_on_yield: bool = True,
        lie_detect_probe: Callable[[], bool] | None = None,
        lie_alert: Callable[[str], None] | None = None,
        blind_alert: Callable[[str], None] | None = None,
        manual_pause_probe: Callable[[], bool] | None = None,
        manual_dump_probe: Callable[[], bool] | None = None,
        periodic_dump_interval_sec: float | None = None,
        dump_cooldown_sec: float = DEFAULT_DUMP_COOLDOWN_SEC,
        estop_alert: Callable[[str], None] | None = None,
        slow_step_ms: float = SLOW_STEP_MS,
        sustained_slow_sec: float = DEFAULT_SUSTAINED_SLOW_SEC,
        max_slow_interval_scale: float = DEFAULT_MAX_SLOW_INTERVAL_SCALE,
    ) -> None:
        if dump_cooldown_sec < 0:
            raise ValueError(f"黑匣子落盘冷却不得为负：{dump_cooldown_sec}")
        if slow_step_ms <= 0:
            raise ValueError(f"慢帧阈值必须为正：{slow_step_ms}")
        if sustained_slow_sec <= 0:
            raise ValueError(f"持续慢帧判定时长必须为正：{sustained_slow_sec}")
        if max_slow_interval_scale < 1.0:
            raise ValueError(f"降频倍率上限不得小于 1：{max_slow_interval_scale}")

        self._frame_source = frame_source
        self._arbiter = arbiter
        self._executor = executor
        self._backend = backend
        self._watchdog = watchdog
        self._locator = locator
        self._blackbox = blackbox
        self._blackbox_dir = None if blackbox_dir is None else Path(blackbox_dir)
        self._perceiver: PerceptionAdapter = (
            perceiver
            if perceiver is not None
            else DefaultPerceptionAdapter(tracker, bars, locator, map_id=map_id)
        )
        self._sleep_on_yield = bool(sleep_on_yield)
        self._lie_detect_probe = lie_detect_probe
        self._lie_alert = lie_alert
        self._blind_alert = blind_alert
        self._estop_alert = estop_alert
        self._manual_pause_probe = manual_pause_probe
        self._manual_dump_probe = manual_dump_probe
        self._periodic_dump_interval_sec = (
            float(periodic_dump_interval_sec)
            if periodic_dump_interval_sec is not None and periodic_dump_interval_sec > 0
            else None
        )
        self._last_periodic_dump_at: float | None = None
        self._waiting_window = False
        self._log_dedup_at: dict[str, float] = {}
        self._map_id = map_id
        self._dump_cooldown_sec = float(dump_cooldown_sec)

        self._stop_event = threading.Event()
        self._lie_active = False
        self._lie_exit = _LieExitConfirmation()
        self._manual_paused = False
        self._emergency_active = False
        self._last_dump_at = float("-inf")
        self._last_snapshot: WorldSnapshot | None = None
        self._last_step_ms = 0.0
        self._failcodes = FailCodeAggregator()
        self._link_down_dumped = False

        # 物理急停锁存：可跨线程调用，主线程负责清理瞬态并让权
        self._estop_lock = threading.Lock()
        self._estop_latched = False
        self._estop_reason = ""
        self._estop_entered = False
        self._resume_pending = False

        # 慢帧分级：先降频，持续超时才停手
        self._stats = _StepStats()
        self._slow_step_ms = float(slow_step_ms)
        self._sustained_slow_sec = float(sustained_slow_sec)
        self._max_slow_interval_scale = float(max_slow_interval_scale)
        self._slow_interval_scale = 1.0
        self._slow_since: float | None = None

    @property
    def is_running(self) -> bool:
        return not self._stop_event.is_set()

    @property
    def is_estopped(self) -> bool:
        with self._estop_lock:
            return self._estop_latched

    @property
    def estop_reason(self) -> str:
        with self._estop_lock:
            return self._estop_reason

    @property
    def step_interval_scale(self) -> float:
        """当前降频倍率（1.0 表示正常步频），供测试与自检。"""
        return self._slow_interval_scale

    @property
    def failure_counts(self) -> dict[str, int]:
        """累计失败码计数，供日志/自检/测试读取。"""
        return self._failcodes.counts()

    def failure_minute_counts(self, minute: int) -> dict[str, int]:
        """指定分钟桶的失败码计数。"""
        return self._failcodes.minute_counts(minute)

    # ---------------- 单步闭环 ----------------

    @property
    def last_step_ms(self) -> float:
        """最近一次 step_once 的总耗时（毫秒），只读。"""
        return self._last_step_ms

    def step_once(
        self, now: float | None = None
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand]:
        """推进一帧闭环并统计耗时：采集 → 感知 → 裁决 → 执行 → 下发 → 喂狗 → 黑匣子。"""
        started = time.perf_counter()
        try:
            snapshot, intent, cmd, timestamp, entered_lie, quiet = self._step_once_core(now)
        finally:
            step_ms = (time.perf_counter() - started) * 1000.0
            self._last_step_ms = step_ms

        if quiet:
            # 窗口丢失等待期间：只喂狗，不刷帧日志、不再下发任何指令
            return snapshot, intent, cmd

        logger.debug(
            "帧处理完成 step_ms=%.2f targets=%d intent=%s reason=%s",
            step_ms,
            len(snapshot.targets),
            intent.intent_type,
            intent.reason,
        )
        summary = self._stats.record(
            timestamp, step_ms, len(snapshot.targets), intent.intent_type
        )
        if summary is not None:
            logger.info("%s", summary)
        self._handle_frame_outcome(snapshot, intent, cmd, timestamp, entered_lie, step_ms)
        self._update_slow_mode(timestamp, step_ms)
        return snapshot, intent, cmd

    def _update_slow_mode(self, now: float, step_ms: float) -> None:
        """慢帧分级：单帧超阈值只降频并告警；持续超时才停手保护。

        与看门狗软/硬超时配合：软超时只记录不松手，避免每帧松手→下帧重按抖动。
        """
        if step_ms <= self._slow_step_ms:
            if self._slow_since is not None:
                self._slow_since = None
                self._slow_interval_scale = 1.0
                logger.info("慢帧已恢复：step_ms=%.1f，恢复正常步频", step_ms)
            return

        first_slow = self._slow_since is None
        if first_slow:
            self._slow_since = float(now)
        self._slow_interval_scale = min(
            self._max_slow_interval_scale,
            max(2.0, self._slow_interval_scale * 2.0),
        )
        if first_slow:
            self._log_dedup(
                logging.WARNING,
                "slow_frame",
                "检测到慢帧 step_ms=%.1f (>%.0f)：先降频到 %.1fx 并延长看门狗宽限，暂不松手",
                step_ms,
                self._slow_step_ms,
                self._slow_interval_scale,
            )
            return

        sustained = float(now) - self._slow_since
        if sustained < self._sustained_slow_sec:
            return
        with self._estop_lock:
            if self._estop_latched:
                return
            self._estop_latched = True
            self._estop_reason = (
                f"慢帧持续 {sustained:.1f}s（step_ms={step_ms:.1f}），停手保护"
            )
            reason = self._estop_reason
        logger.error("%s", reason)
        self._watchdog.trigger_estop(reason)
        try:
            self._backend.release_all()
        except Exception:  # 硬件边界失败必须显式上报，但仍要停止主循环
            logger.exception("慢帧停手保护全释放失败")
        self._notify_estop_alert(reason)
        self.stop()

    # ---------------- 物理急停 ----------------

    def request_estop(self, reason: str) -> bool:
        """任意线程可调用的急停入口：锁存、全释放、停心跳并告警。

        只做线程安全的最小动作（置位 + 硬件全释放），执行/裁决瞬态的清理交给主线程
        下一帧完成，避免跨线程改动状态机。返回是否为首次锁存。
        """
        message = str(reason) or "未提供急停原因"
        with self._estop_lock:
            if self._estop_latched:
                logger.debug("急停已锁存，忽略重复请求：%s", message)
                return False
            self._estop_latched = True
            self._estop_reason = message
        logger.error("收到物理急停，立即全释放并停止输出：%s", message)
        try:
            lock = getattr(self._backend, "lock", None)
            if callable(lock):
                lock(message)
            else:  # 兼容自定义后端：至少保证全释放
                self._backend.release_all()
        except Exception:  # 硬件边界失败必须显式上报，且仍保持急停锁存
            logger.exception("物理急停全释放失败")
        self._watchdog.trigger_estop(message)
        self._notify_estop_alert(message)
        self._dump_blackbox(
            "physical_estop", time.monotonic(), force=True, critical=True
        )
        return True

    def clear_estop(self, reason: str = "人工恢复") -> bool:
        """解除急停锁存并恢复心跳；返回此前是否处于急停。"""
        with self._estop_lock:
            if not self._estop_latched:
                return False
            self._estop_latched = False
            self._estop_reason = ""
        # 急停解除是唯一被允许显式清除 stopped 硬锁的路径
        clear_stop = getattr(self._backend, "clear_stop", None)
        if callable(clear_stop):
            clear_stop(reason)
        unmute = getattr(self._backend, "unmute", None)
        if callable(unmute):
            unmute()
        self._resume_pending = True
        self._watchdog.clear_estop()
        self._watchdog.feed_main_loop()
        logger.warning("急停已解除（%s），下一帧清理瞬态并恢复挂机", reason)
        return True

    def _log_dedup(
        self,
        level: int,
        key: str,
        message: str,
        *args: object,
        interval_sec: float = DEFAULT_LOG_DEDUP_SEC,
    ) -> None:
        """同一 key 在 interval_sec 内最多打印一次，避免等待期每帧刷屏。"""
        now = time.monotonic()
        last = self._log_dedup_at.get(key)
        if last is not None and now - last < interval_sec:
            return
        self._log_dedup_at[key] = now
        logger.log(level, message, *args)

    def _handle_frame_outcome(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        cmd: InputCommand,
        timestamp: float,
        entered_lie: bool,
        step_ms: float,
    ) -> None:
        """黑匣子记录、急停/测谎/定时/手动落盘与盲区提醒（全部非阻塞）。"""
        emergency = intent.intent_type == "emergency_stop"
        if self._blackbox is not None:
            self._blackbox.record(snapshot, intent, cmd, step_ms=step_ms)
            if emergency and not self._emergency_active:
                self._dump_blackbox("emergency_stop", timestamp)
            elif entered_lie:
                self._dump_blackbox("lie_detect", timestamp)

        if self._manual_dump_probe is not None and bool(self._manual_dump_probe()):
            self._dump_blackbox("manual_snapshot", timestamp, force=True)
        if self._periodic_dump_interval_sec is not None and self._blackbox is not None:
            if self._last_periodic_dump_at is None:
                self._last_periodic_dump_at = timestamp
            elif timestamp - self._last_periodic_dump_at >= self._periodic_dump_interval_sec:
                self._last_periodic_dump_at = timestamp
                self._dump_blackbox("periodic", timestamp, force=True)

        if emergency and not self._emergency_active and "定位丢失" in intent.reason:
            self._notify_blind_alert(intent.reason)
        self._emergency_active = emergency

    # ---------------- 失败码埋点 ----------------

    def _merge_fail_codes(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        executor_codes: tuple[str, ...],
        now: float,
    ) -> ActionIntent:
        """把各层失败码合并进 debug_meta，并做累计/分钟聚合；无异常时原样返回。"""
        codes: list[str] = []

        def _collect(meta: object) -> None:
            if not isinstance(meta, dict):
                return
            raw = meta.get("fail_codes")
            if isinstance(raw, (list, tuple, set, frozenset)):
                candidates = [str(code) for code in raw]
            else:
                candidates = []
            single = meta.get("fail_code")
            if single:
                candidates.insert(0, str(single))
            for candidate in candidates:
                resolved = FailCode.UNKNOWN if candidate not in _FAIL_CODE_VALUES else candidate
                if resolved not in codes:
                    codes.append(resolved)

        _collect(snapshot.debug_meta)
        _collect(intent.debug_meta)
        for code in executor_codes:
            resolved = FailCode.UNKNOWN if code not in _FAIL_CODE_VALUES else code
            if resolved not in codes:
                codes.append(resolved)

        for code in codes:
            self._failcodes.record(code, now)
        if codes:
            logger.warning("失败码触发 fail_code=%s", ",".join(codes))

        summary = self._failcodes.drain_completed_minutes(now)
        if summary is not None:
            logger.info("%s", summary)

        if not codes:
            return intent
        merged = dict(intent.debug_meta)
        merged["fail_code"] = codes[0]
        merged["fail_codes"] = list(codes)
        return replace(intent, debug_meta=merged)

    def _record_fail_event(self, code: FailCode, detail: str, now: float) -> None:
        """记录没有帧级 intent 的失败事件（串口断连/端口冷却/兜底异常）。"""
        resolved = self._failcodes.record(code, now)
        logger.warning("失败码事件 fail_code=%s detail=%s", resolved.value, detail)
        if self._blackbox is None:
            return
        snapshot = self._last_snapshot or self._placeholder_snapshot(now)
        intent = ActionIntent(
            P1_YIELD,
            "yield",
            None,
            None,
            None,
            True,
            False,
            (),
            f"失败事件：{detail}",
            debug_meta={"fail_code": resolved.value},
        )
        self._blackbox.record(
            snapshot, intent, InputCommand(frozenset(), (), False, float(now))
        )

    def _step_once_core(
        self, now: float | None = None
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand, float, bool, bool]:
        timestamp = time.monotonic() if now is None else float(now)

        # 每帧只轮询一次热键：既驱动人工暂停，也保证急停锁存期 F10 退出仍生效。
        probe = self._manual_pause_probe
        paused = bool(probe()) if probe is not None else False

        if self._estop_latched:
            return self._step_estopped(timestamp)

        if self._resume_pending:
            self._resume_pending = False
            self._estop_entered = False
            self._clear_transient_state(timestamp)
            logger.warning("急停解除后恢复挂机：已清理瞬态并重锚定位")

        if paused:
            snapshot, intent, cmd = self._step_manual_pause(timestamp)
            return snapshot, intent, cmd, timestamp, False, False
        if self._manual_paused:
            self._manual_paused = False
            self._clear_transient_state(timestamp)
            logger.warning("人工暂停结束：清理瞬态并重锚定位")

        snapshot = self._sleep_yield_snapshot(timestamp)
        if snapshot is not None:
            self._last_snapshot = snapshot
            intent = self._arbiter.decide(snapshot, now=timestamp)
            intent, entered_lie = self._prepare_intent(
                snapshot, intent, timestamp, frame_available=False
            )
            cmd = self._executor.step(intent, snapshot, now=timestamp)
            intent = self._merge_fail_codes(
                snapshot, intent, self._executor.pop_fail_codes(), timestamp
            )
            self._backend.apply_command(cmd)
            self._watchdog.feed_main_loop()
            return snapshot, intent, cmd, timestamp, entered_lie, False

        frame = self._frame_source.read_frame()
        if frame is None:
            return self._step_window_lost(timestamp)

        if self._waiting_window:
            self._waiting_window = False
            self._clear_transient_state(timestamp)
            logger.info("游戏窗口或画面已恢复，退出等待状态继续运行")

        snapshot = self._perceiver.observe(frame, self._backend.held_keys, timestamp)
        self._last_snapshot = snapshot
        intent = self._arbiter.decide(snapshot, now=timestamp)
        intent, entered_lie = self._prepare_intent(
            snapshot, intent, timestamp, frame_available=not snapshot.frame_stale
        )

        cmd = self._executor.step(intent, snapshot, now=timestamp)
        intent = self._merge_fail_codes(
            snapshot, intent, self._executor.pop_fail_codes(), timestamp
        )
        self._backend.apply_command(cmd)
        self._watchdog.feed_main_loop()

        return snapshot, intent, cmd, timestamp, entered_lie, False

    def _prepare_intent(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        now: float,
        *,
        frame_available: bool,
    ) -> tuple[ActionIntent, bool]:
        """应用测谎状态机；退出确认窗内继续让权，绝不提前恢复输出。"""
        entered_lie, still_yielding = self._apply_lie_transition(
            snapshot, intent, now, frame_available=frame_available
        )
        if still_yielding and intent.intent_type != "yield":
            intent = ActionIntent(
                P1_YIELD,
                "yield",
                None,
                None,
                None,
                True,
                False,
                (),
                "测谎未检出确认中：需连续 300ms 且至少 5 帧未检出，暂不恢复输出",
                debug_meta={"fail_code": FailCode.LIE_DETECT.value},
            )
        return intent, entered_lie

    def _apply_lie_transition(
        self,
        snapshot: WorldSnapshot,
        intent: ActionIntent,
        now: float,
        *,
        frame_available: bool,
    ) -> tuple[bool, bool]:
        """测谎状态机：进入立即让权；退出需连续 300ms/5 帧未检出。

        返回 (是否首次进入, 当前是否仍处于让权态)。丢帧/陈旧帧不推进退出计时，
        避免一帧抖动或掉帧就误判测谎结束。
        """
        detected = bool(snapshot.lie_detect_triggered) or intent.intent_type == "yield"
        if detected:
            self._lie_exit.reset()
            if not self._lie_active:
                self._lie_active = True
                self._clear_transient_state(now)
                self._backend.mute()
                logger.warning("测谎/让权进入：已静音、清理瞬态并重锚定位")
                self._notify_lie_alert(intent.reason)
                return True, True
            if not self._backend.is_muted:
                # 急停硬锁可能显式解除过静音；测谎仍生效时必须重新静音
                self._backend.mute()
            return False, True

        if not self._lie_active:
            return False, False

        confirmed = False
        if frame_available and not snapshot.frame_stale:
            confirmed = self._lie_exit.observe_miss(now)
        if not confirmed:
            if not self._backend.is_muted:
                self._backend.mute()
            return False, True

        self._lie_active = False
        self._lie_exit.reset()
        self._clear_transient_state(now)
        self._backend.unmute()
        logger.warning("测谎/让权退出：连续未检出已满 300ms/5 帧，恢复挂机")
        return False, False

    def _step_window_lost(
        self, timestamp: float
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand, float, bool, bool]:
        """窗口/画面丢失等待状态机：首次进入全释放一次，之后零串口指令只喂狗。"""
        snapshot = self._perceiver.observe(None, self._backend.held_keys, timestamp)
        self._last_snapshot = snapshot
        intent = ActionIntent(
            P0_EMERGENCY,
            "emergency_stop",
            None,
            None,
            None,
            True,
            True,
            (),
            "窗口或画面丢失，等待恢复",
        )
        cmd = InputCommand(frozenset(), (), True, timestamp)

        if self._waiting_window:
            # 失焦期间冻结精力：只推进时间戳，不消耗也不恢复
            self._arbiter.freeze_energy(timestamp)
            self._watchdog.feed_main_loop()
            return snapshot, intent, cmd, timestamp, False, True

        self._waiting_window = True
        self._emergency_active = True
        self._clear_transient_state(timestamp)
        try:
            self._backend.release_all()
        except Exception:  # 释放属硬件边界，失败必须显式上报后进入等待
            logger.exception("窗口丢失时全释放失败")
        self._arbiter.freeze_energy(timestamp)
        self._log_dedup(
            logging.WARNING,
            "window_lost",
            "游戏窗口或画面丢失，已全部松手并进入等待状态",
        )
        self._watchdog.feed_main_loop()
        return snapshot, intent, cmd, timestamp, False, False

    def _step_manual_pause(
        self, now: float
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand]:
        """人工接管：不读帧不做视觉，直接让权全释放并持续喂狗。"""
        if not self._manual_paused:
            self._manual_paused = True
            self._clear_transient_state(now)
            logger.warning("人工暂停接管：停手让权")
        self._arbiter.freeze_energy(now)

        snapshot = self._last_snapshot
        if snapshot is None:
            snapshot = self._placeholder_snapshot(now)
        else:
            snapshot = replace(snapshot, captured_at=float(now), frame_stale=False)
        self._last_snapshot = snapshot

        intent = ActionIntent(
            P1_YIELD, "yield", None, None, None, True, False, (), "人工暂停接管：停止输出"
        )
        cmd = InputCommand(frozenset(), (), True, float(now))
        self._backend.apply_command(cmd)
        self._watchdog.feed_main_loop()

        if self._blackbox is not None:
            self._blackbox.record(snapshot, intent, cmd)
        return snapshot, intent, cmd

    def _step_estopped(
        self, timestamp: float
    ) -> tuple[WorldSnapshot, ActionIntent, InputCommand, float, bool, bool]:
        """急停锁存期间：不读帧、不做视觉、不再下发任何按键，只保持让权与喂狗。"""
        if not self._estop_entered:
            self._estop_entered = True
            self._clear_transient_state(timestamp)
            logger.error("急停锁存中：停止一切输出，等待 F9 或人工解除（%s）", self._estop_reason)
        # 急停期间冻结精力：不消耗也不恢复，解除后从当前时刻继续计时
        self._arbiter.freeze_energy(timestamp)

        snapshot = self._last_snapshot
        if snapshot is None:
            snapshot = self._placeholder_snapshot(timestamp)
        else:
            snapshot = replace(snapshot, captured_at=float(timestamp), frame_stale=False)
        self._last_snapshot = snapshot

        intent = ActionIntent(
            P1_YIELD,
            "yield",
            None,
            None,
            None,
            True,
            False,
            (),
            f"急停锁存：{self._estop_reason}",
        )
        # release_all=False：急停入口已全释放，锁存期内不要每帧重发 R 刷串口
        cmd = InputCommand(frozenset(), (), False, timestamp)
        self._backend.apply_command(cmd)
        self._watchdog.feed_main_loop()
        if self._blackbox is not None:
            self._blackbox.record(snapshot, intent, cmd)
        logger.debug("急停锁存中：保持让权，不输出键鼠")
        return snapshot, intent, cmd, timestamp, False, False

    def _placeholder_snapshot(self, now: float) -> WorldSnapshot:
        locator = self._locator
        return WorldSnapshot(
            frame_seq=0,
            captured_at=float(now),
            map_id=self._map_id,
            world_x=float(locator.world_x),
            world_y=float(locator.world_y),
            vx=float(locator.vx),
            vy=float(locator.vy),
            loc_source="manual_pause",
            is_blind=bool(locator.is_blind),
            blind_duration=float(locator.blind_duration),
            hp_ratio=1.0,
            mp_ratio=1.0,
            targets=(),
            player_box=None,
            lie_detect_triggered=False,
            frame_stale=False,
        )

    def _clear_transient_state(self, now: float | None = None) -> None:
        """清空执行/裁决瞬态并重锚定位，防止旧坐标余量继续冲刺。"""
        self._executor.reset()
        self._arbiter.reset_transient()
        # 解冻精力并从当前时刻重新计时：暂停/急停时长不会被一次性补算
        self._arbiter.resume_energy(time.monotonic() if now is None else float(now))
        self._locator.reanchor(self._locator.world_x, self._locator.world_y)

    def _notify_lie_alert(self, reason: str) -> None:
        alert = self._lie_alert
        if alert is None:
            return
        try:
            alert(f"检测到测谎/让权：{reason}")
        except Exception:  # 提醒属外部边界，失败只上报不得打断主循环
            logger.exception("测谎桌面提醒回调异常")

    def _notify_blind_alert(self, reason: str) -> None:
        alert = self._blind_alert
        if alert is None:
            return
        try:
            alert(reason)
        except Exception:  # 提醒属外部边界，失败只上报不得打断主循环
            logger.exception("盲区停手提醒回调异常")

    def _notify_estop_alert(self, reason: str) -> None:
        alert = self._estop_alert
        if alert is None:
            return
        try:
            alert(reason)
        except Exception:  # 提醒属外部边界，失败只上报不得打断主循环
            logger.exception("急停桌面提醒回调异常")

    def _sleep_yield_snapshot(self, now: float) -> WorldSnapshot | None:
        """测谎接管期内省算力：跳过读帧与重型视觉，复用上一帧快照推进让权。

        仅在提供了轻量探针且探针确认仍被接管时生效；探针返回 False 表示已结束接管，
        此时返回 None 走正常感知链路，以便从画面确认退出测谎。
        """
        if not (self._lie_active and self._sleep_on_yield):
            return None
        probe = self._lie_detect_probe
        base = self._last_snapshot
        if probe is None or base is None:
            return None
        if not probe():
            return None
        return replace(
            base,
            captured_at=float(now),
            lie_detect_triggered=True,
            frame_stale=False,
            targets=(),
            player_box=None,
        )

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
                try:
                    self.step_once()
                except SerialLinkDown:
                    if not self._tolerate_link_down():
                        raise
                    steps += 1
                    if max_steps is not None and steps >= max_steps:
                        break
                    self._wait_next(step_interval_sec)
                    continue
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
            if self._periodic_dump_interval_sec is not None and self._blackbox is not None:
                try:
                    if self._blackbox.snapshot_records():
                        self._dump_blackbox("session_end", time.monotonic(), force=True)
                except Exception:
                    logger.exception("会话结束黑匣子落盘失败")
            if self._blackbox is not None:
                try:
                    self._blackbox.flush(timeout=2.0)
                except Exception:
                    logger.exception("退出时黑匣子 flush 失败")
            self._backend.release_all()
            try:
                self._frame_source.close()
            finally:
                self._backend.close()

    def stop(self) -> None:
        """外部优雅退出：置位停止事件，主循环下一轮立即收尾。"""
        self._stop_event.set()

    def _tolerate_link_down(self) -> bool:
        """串口瞬时断开的容忍窗口：能重连且未耗尽时继续喂狗并尝试重连。"""
        if not getattr(self._backend, "can_reconnect", False):
            logger.error("串口不支持重连，升级为致命停机")
            return False
        if getattr(self._backend, "reconnect_exhausted", True):
            logger.error("串口重连次数已耗尽，升级为致命停机")
            return False

        logger.warning("串口链路断开，进入自动重连窗口（持续喂狗防误报）")
        now = time.monotonic()
        self._record_fail_event(FailCode.SERIAL_DISCONNECT, "串口链路断开", now)
        if not self._link_down_dumped:
            self._link_down_dumped = True
            self._dump_blackbox("serial_disconnect", now, force=True, critical=True)
        self._clear_transient_state(now)
        self._watchdog.feed_main_loop()
        try:
            reconnected = bool(self._backend.try_reconnect())
        except Exception:  # 重连实现异常不得打断主循环，交给次数上限兜底
            logger.exception("串口重连调用异常，后续按节流继续尝试")
            return True
        if reconnected:
            self._link_down_dumped = False
            logger.info("串口已自动重连，继续主循环")
        else:
            if getattr(self._backend, "reconnect_in_cooldown", False):
                self._record_fail_event(
                    FailCode.PORT_COOLDOWN, "串口重连端口冷却中，本轮跳过", now
                )
            logger.warning("本次重连未成功（可能处于节流间隔），下一轮继续尝试")
        return True

    def _wait_next(self, step_interval_sec: float) -> None:
        """分段等待到下一帧截止时间，单次阻塞不超过 20ms（铁律 3）。

        慢帧分级降频在这里生效：慢帧期间按倍率拉长步间隔，优先保住主循环节流。
        """
        interval = max(0.0, float(step_interval_sec)) * self._slow_interval_scale
        deadline = time.monotonic() + interval
        while not self._stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            self._stop_event.wait(min(remaining, MAX_POLL_INTERVAL_SEC))

    # ---------------- 兜底与黑匣子 ----------------

    def _handle_fatal(self, exc: BaseException) -> None:
        reason = f"主循环异常：{type(exc).__name__}: {exc}"
        logger.exception("主循环异常退出，立即急停、全释放并导出黑匣子")
        now = time.monotonic()
        self._watchdog.trigger_estop(reason)
        lock = getattr(self._backend, "lock", None)
        try:
            if callable(lock):
                lock(reason)
            else:
                self._backend.release_all()
        except Exception:  # 致命路径上的硬件失败只上报，不得掩盖原始异常
            logger.exception("致命停机全释放失败")
        self._record_fail_event(FailCode.UNKNOWN, reason, now)
        self._dump_blackbox("fatal_exception", now, force=True, critical=True)

    def _dump_blackbox(
        self,
        reason: str,
        now: float,
        force: bool = False,
        critical: bool | None = None,
    ) -> None:
        recorder = self._blackbox
        if recorder is None:
            return
        if self._blackbox_dir is None:
            logger.error("黑匣子已挂载但未配置导出目录，跳过落盘（原因：%s）", reason)
            return
        if not force and (now - self._last_dump_at) < self._dump_cooldown_sec:
            logger.warning("黑匣子落盘冷却中，本次跳过（原因：%s）", reason)
            return
        is_critical = reason in CRITICAL_DUMP_REASONS if critical is None else bool(critical)
        self._last_dump_at = now
        try:
            recorder.request_dump(self._blackbox_dir, reason, critical=is_critical)
        except Exception:
            logger.exception("黑匣子异步落盘请求失败（原因：%s），异常已显式上报", reason)
