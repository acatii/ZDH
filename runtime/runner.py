"""主循环总装：把采集 → 感知 → 裁决 → 执行 → 硬件串成端到端闭环。

本模块只做调度与装配，不含任何业务决策：
- 感知适配器只把 FramePacket 融合成 WorldSnapshot（默认串联 tracker / bars / locator）；
- 裁决与执行分别交给注入的 Arbiter 与 Executor；
- 键鼠只经 InputBackend 下发，每帧喂狗，并按需把闭环写入黑匣子；
- 任何未捕获异常都立即急停、全释放并导出黑匣子，绝不静默退出。
"""

from __future__ import annotations

import inspect
import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from statistics import median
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
from core.log_throttle import LogThrottle
from executor.executor import Executor
from hardware.backend import InputBackend
from hardware.leonardo_serial import SerialLinkDown
from perception.bars import read_bar_ratio
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import DOT_HOLD_SOURCE, MinimapScrollTracker
from perception.target_detector import PLAYER_LABELS
from perception.vision_worker import (
    FIRST_RESULT_TIMEOUT_SEC,
    LatestVisionWorker,
    VisionResult,
)
from runtime.blackbox import BlackboxRecorder
from runtime.timing import begin_high_resolution_timer, end_high_resolution_timer
from runtime.watchdog import MAX_POLL_INTERVAL_SEC, SafetyWatchdog
from spatial.calibration import MinimapCalibrator
from spatial.viewport import (
    DEFAULT_SCROLL_MARGIN_PX,
    estimate_player_from_vr_scroll,
    scroll_search_bounds,
    visible_world_rect,
)

logger = logging.getLogger(__name__)

DEFAULT_DUMP_COOLDOWN_SEC = 2.0
DEFAULT_STALE_AFTER_SEC = 1.0
DEFAULT_STEP_INTERVAL_SEC = 1.0 / 60.0
SLOW_STEP_MS = 35.0
DEFAULT_LOG_DEDUP_SEC = 5.0
PORTAL_DOT_RESET_WINDOW_SEC = 2.5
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
#: 名字锚点与镜头预测「相对近期中位偏置」的最大允许突跳（像素）：超过即判定锁错目标。
#: 镜头夹取模型本身有系统偏置（实测 90~105px，随地图位置漂移），传送/瞬移瞬间还会再
#: 跳 150~190px；名字标签是直接观测（且已过字形身份校验），因此这里只当粗网兜底，
#: 只拒绝「跳到画面另一处」的候选（怪物名/地名/NPC 名通常相距 200px 以上）。
PLAYER_ANCHOR_MAX_DEVIATION_PX = 220.0
#: 连续拒绝上限：镜头推算依赖世界坐标，一旦坐标本身错乱，真实候选会永远被判「突跳」，
#: 锚点被钉死在错误的镜头推算位置（实测同一条拒绝日志可连续刷屏数十帧）。
#: 连续这么多帧都判突跳时，改以画面识别为准重锚，并清空偏置统计重新标定。
PLAYER_ANCHOR_REJECT_RESET_FRAMES = 20
#: 用于估计系统偏置的滑窗长度与最少样本数（不足时只记录不判断，避免冷启动误杀）
PLAYER_ANCHOR_BIAS_WINDOW = 60
PLAYER_ANCHOR_BIAS_MIN_SAMPLES = 15
#: 瞬移/大跳变重锚后冻结锚点判定的帧数：此时镜头模型滞后，名字锚点才是可信观测
ANCHOR_REANCHOR_FREEZE_FRAMES = 8
#: 镜头中心在线自标定的最大修正量（像素）：超过说明标定本身有问题，不允许无限拉偏
CAMERA_CENTER_OFFSET_LIMIT_PX = 150.0
PLAYER_ANCHOR_HOLD_SEC = 1.0
DEFAULT_MAX_SLOW_INTERVAL_SCALE = 8.0
#: 小地图换算探针打印间隔（秒）：用于复盘滚动配准/黄点量化导致的坐标偏差
MINIMAP_PROBE_INTERVAL_SEC = 1.0
#: 小地图观测连续落在"无平台区域"超过该时长，判定为地图缺段并改用观测值
MINIMAP_OFFMAP_TOLERATE_SEC = 3.0
#: 黄点距视口边缘小于该像素、且滚动已到上限时，判定为"贴边钳制"，纵轴观测不可信
DOT_CLAMP_MARGIN_PX = 30.0
#: 后台视觉结果的时间延迟告警阈值（秒）：超过即告警（帧号落差受抓屏帧率影响，只作参考）
MAX_VISION_LAG_WARN_SEC = 0.08
#: 后台视觉结果的最大年龄（秒）：超过即把本帧标记为「视觉陈旧」，绝不假装观测是新的
MAX_VISION_AGE_SEC = 0.2
STATS_MAX_SAMPLES = 2048
LIE_EXIT_CONFIRM_SEC = 0.30
LIE_EXIT_CONFIRM_FRAMES = 5
CRITICAL_DUMP_REASONS = frozenset(
    {"emergency_stop", "physical_estop", "serial_disconnect", "fatal_exception"}
)
_FAIL_CODE_VALUES = frozenset(code.value for code in FailCode)


def format_minimap_probe(
    frame_box: tuple[int, int, int, int],
    scroll: tuple[int, int],
    dot_local: tuple[float, float],
    raw_world: tuple[float, float],
    mode: str | None = None,
    score: float | None = None,
) -> str:
    """把一帧小地图换算的关键量格式化成一行，供实机复盘配准/量化偏差。"""
    x1, y1, x2, y2 = frame_box
    view_w, view_h = max(0, x2 - x1), max(0, y2 - y1)
    dot_x, dot_y = dot_local
    canvas_x = scroll[0] + dot_x
    canvas_y = scroll[1] + dot_y
    extra = ""
    if mode is not None:
        extra += f" mode={mode}"
    if score is not None:
        extra += f" score={float(score):.3f}"
    return (
        f"frame_box=({x1},{y1},{x2},{y2}) view=({view_w}x{view_h}) "
        f"scroll=({scroll[0]},{scroll[1]}) dot_local=({dot_x:.1f},{dot_y:.1f}) "
        f"canvas=({canvas_x:.1f},{canvas_y:.1f}) "
        f"raw_world=({raw_world[0]:.1f},{raw_world[1]:.1f})" + extra
    )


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
        self._parts_sum: dict[str, float] = {}
        self._parts_max: dict[str, float] = {}

    def record(
        self,
        now: float,
        step_ms: float,
        target_count: int,
        intent_type: str,
        parts: dict[str, float] | None = None,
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
        for name, value in (parts or {}).items():
            self._parts_sum[name] = self._parts_sum.get(name, 0.0) + float(value)
            self._parts_max[name] = max(self._parts_max.get(name, 0.0), float(value))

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
        parts = " ".join(
            f"{name}={self._parts_sum[name] / frames:.1f}/{self._parts_max[name]:.0f}"
            for name in sorted(self._parts_sum)
        ) if frames else ""
        return (
            f"运行统计 {elapsed:.1f}s frames={frames} fps={fps:.1f} "
            f"step_ms(avg={avg:.1f} p95={p95:.1f} max={peak:.1f}) "
            f"targets(avg={target_avg:.1f} max={self._target_max}) intents[{intents}] "
            f"stage_ms(avg/max)[{parts}]"
        )

    def _reset(self, now: float) -> None:
        self._window_start = now
        self._frames = 0
        self._steps_ms.clear()
        self._target_sum = 0
        self._target_max = 0
        self._intents.clear()
        self._parts_sum.clear()
        self._parts_max.clear()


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
        stand_check: Callable[[float, float], bool] | None = None,
        async_vision: bool = False,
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
        # 偏置恢复提示同样只发一次：避免阈值上下反复导致日志来回刷
        self._anchor_bias_recovered_logged = False
        # 名字锚点相对镜头预测的系统偏置滑窗（分轴，只统计镜头未被夹住的轴）
        self._anchor_bias_x: deque[float] = deque(maxlen=PLAYER_ANCHOR_BIAS_WINDOW)
        self._anchor_bias_y: deque[float] = deque(maxlen=PLAYER_ANCHOR_BIAS_WINDOW)
        # 瞬移/换代标记：镜头模型在这些帧之后短暂失真，冻结锚点判定并重建偏置基线
        self._anchor_jump_marker: tuple[int, int] | None = None
        self._anchor_freeze_frames = 0
        self._anchor_reject_streak = 0
        self._vr_bounds_logged = False
        self._vr_fallback_logged = False
        self._probe_logged_at = 0.0
        self._stand_check = stand_check
        self._offmap_since: float | None = None
        self._dot_clamped_prev = False
        # 黄点宽限计数：感知层已标记陈旧的帧数，仅用于日志/复盘，不参与决策
        self._dot_hold_frames = 0
        # 追踪器是否支持背景位移形参：首次调用时探测一次，逐帧不做反射
        self._tracker_bg_delta_support: bool | None = None
        self._offmap_logged = False
        self._stage_ms: dict[str, float] = {}
        # 后台视觉线程：只由它访问 tracker/scroll_tracker（单属主），主线程只读最新结果。
        # 关闭时保持为 None，走原来的同步路径，行为与改造前完全一致。
        self._vision_worker: LatestVisionWorker | None = None
        if async_vision:
            self._vision_worker = LatestVisionWorker(
                self._compute_vision,
                reset_hook=self._reset_dot_tracking,
                name="minimap-vision",
            )
        self._vision_degraded_logged = False
        # 每帧路径上的告警一律节流：脱图/配准失败会持续几十帧，逐帧打印会淹掉真实告警
        self._log = LogThrottle(DEFAULT_LOG_DEDUP_SEC)

    def _log_throttled(
        self,
        level: int,
        key: str,
        message: str,
        *args: object,
        interval_sec: float = DEFAULT_LOG_DEDUP_SEC,
    ) -> None:
        """同一 key 在 interval_sec 内最多打印一次，供逐帧路径使用。

        感知阶段每帧都会重试失败项（脱图时滚动配准会连续失败几十帧），
        直接 `logger.warning` 会以帧率刷屏并拖慢主循环；这里只保留首个事件，
        保证「现象出现的时刻」可见，同时不牺牲 60 帧预算。
        """
        self._log.log(logger, level, key, message, *args, interval_sec=interval_sec)

    @property
    def last_stage_ms(self) -> dict[str, float]:
        """上一帧感知各阶段耗时（毫秒）：供主循环定位帧率瓶颈，只读。"""
        return dict(self._stage_ms)

    def close(self) -> None:
        """关闭后台视觉线程；未启用时是空操作，可重复调用。"""
        worker = self._vision_worker
        if worker is not None:
            worker.close()

    def _timed(self, name: str, fn, *args, **kwargs):
        """给感知关键阶段计时：只观测耗时，不改变任何数据或决策。"""
        return self._time_into(self._stage_ms, name, fn, *args, **kwargs)

    def observe(
        self, frame: FramePacket | None, last_holds: frozenset[str], now: float
    ) -> WorldSnapshot:
        if frame is None:
            # 帧缺失：不做预测位移，只按原样输出降级快照并标记冻结，交由 Arbiter 保护
            self._stage_ms = {}
            self._locator.update(0.0, last_holds)
            return self._build_snapshot(
                0,
                float(now),
                stale=True,
                dot=None,
                lie_detected=self._probe_lie(None, now),
            )

        self._stage_ms = {}
        vision = self._acquire_vision(frame)
        self._stage_ms.update(vision.stage_ms_dict)
        dt = 0.0
        if self._last_captured_at is not None:
            dt = max(0.0, float(vision.captured_at) - self._last_captured_at)
        self._last_captured_at = float(vision.captured_at)

        frame_box = vision.frame_box
        dot = vision.dot
        self._apply_vitals(vision, frame)

        minimap_pos = None
        map_id = self._map_id
        clamped_y = False
        force_reanchor = False
        scroll = vision.scroll
        visible_rect = vision.visible_rect
        fallback_source: str | None = None
        frame_meta: dict[str, object] = {}
        if visible_rect is not None:
            frame_meta["visible_world_rect"] = visible_rect
            frame_meta["scroll_offset"] = scroll
            if self._map_bounds is not None:
                frame_meta["vr_bounds"] = tuple(self._map_bounds)
        if self._vision_worker is not None:
            frame_meta.update(self._vision_meta(frame, vision, float(now)))
        if vision.bg_delta is not None:
            frame_meta["bg_delta"] = vision.bg_delta
        if vision.scroll_score is not None:
            frame_meta["scroll_score"] = round(float(vision.scroll_score), 3)
        if vision.scroll_mode is not None:
            frame_meta["scroll_mode"] = vision.scroll_mode
        if vision.dot_real_delta is not None:
            # 真实位移 = Δ黄点 − Δ背景：上层判撞墙/脱困时的独立证据
            frame_meta["dot_real_delta"] = (
                round(float(vision.dot_real_delta[0]), 1),
                round(float(vision.dot_real_delta[1]), 1),
            )
        if vision.visual_still is not None:
            frame_meta["visual_still"] = bool(vision.visual_still)

        dot_held = isinstance(dot, DetectionBox) and dot.source == DOT_HOLD_SOURCE
        if dot_held:
            # 黄点短时丢失的宽限期：感知层给的是"陈旧位置"，绝不能当新观测喂给融合层
            # （会把角色钉在原处），改用运动学预测回灌——既不误入盲区急停，也不伪造观测；
            # 感知层超限后立即返回 None，届时自动回落到 VR 回退/盲区保护。
            self._dot_hold_frames += 1
            frame_meta["dot_stale"] = True
            frame_meta["dot_hold_frames"] = self._dot_hold_frames
            if self._locator.initialized:
                minimap_pos = (self._locator.world_x, self._locator.world_y)
            else:
                # 从未有过可信定位时没有"预测"可用，绝不拿 (0,0) 冒充观测
                frame_meta["dot_hold_no_prior"] = True
        elif isinstance(dot, DetectionBox):
            self._dot_hold_frames = 0
            minimap_pos = ((dot.x1 + dot.x2) / 2.0, (dot.y1 + dot.y2) / 2.0)
            if self._calibrator is not None and isinstance(frame_box, DetectionBox):
                offset_x = minimap_pos[0] - frame_box.x1
                offset_y = minimap_pos[1] - frame_box.y1
                if self._scroll_tracker is not None:
                    if scroll is None:
                        # 配准失败只代表「本帧无法定位」，不是「换图」：
                        # 绝不能把 map_id 清空交给脱图急停（实测过图/遮挡时该窗口可连续 4s 以上，
                        # 直接踢停整轮长跑）。交给盲区保护按 blind_timeout 统一处置。
                        self._log_throttled(
                            logging.WARNING, "minimap_scroll_fail", "滚动小地图配准失败，本帧标记失位"
                        )
                        frame_meta["minimap_blind"] = "scroll"
                        minimap_pos = None
                    else:
                        try:
                            minimap_pos = self._calibrator.pixel_to_world(
                                offset_x + scroll[0],
                                offset_y + scroll[1],
                                current_size=self._scroll_tracker.full_size,
                            )
                        except ValueError as exc:
                            # 尺寸不符/越界：拒绝喂错误坐标；同样只算失位，不算换图
                            self._log_throttled(
                                logging.WARNING,
                                "minimap_calib_invalid",
                                "小地图标定失效（%s），本帧标记失位",
                                exc,
                            )
                            frame_meta["minimap_blind"] = "calib"
                            minimap_pos = None
                        else:
                            raw_world = minimap_pos
                            clamped_y = self._is_dot_clamped_y(frame_box, scroll, offset_y)
                            if clamped_y != self._dot_clamped_prev:
                                # 钳制状态切换即观测基准换代：禁止跨基准累计"连续一致"证据
                                self._locator.bump_epoch()
                                self._dot_clamped_prev = clamped_y
                                if clamped_y:
                                    logger.warning(
                                        "小地图黄点贴边钳制：纵轴观测不可信，改为仅横轴纠偏 "
                                        "scroll=(%d,%d) dot_local_y=%.1f",
                                        scroll[0],
                                        scroll[1],
                                        offset_y,
                                    )
                                else:
                                    logger.info("小地图黄点离开钳制区：恢复纵轴观测")
                            if clamped_y:
                                # 钳制帧的 y 是 UI 假值（实测可偏 125px），只保留横轴
                                frame_meta["dot_clamped_y"] = True
                                minimap_pos = (raw_world[0], self._locator.world_y)
                            elif self._stand_check is not None:
                                obs_ok = bool(self._stand_check(raw_world[0], raw_world[1]))
                                pred_ok = bool(
                                    self._stand_check(
                                        self._locator.world_x, self._locator.world_y
                                    )
                                )
                                if pred_ok and not obs_ok:
                                    # 预测在平台上、观测却落在无平台区域：小地图读数不可信
                                    # （快速下落滚动滞后/黄点被视口边缘钳制），先拒绝该帧。
                                    # 偏差过大时更可能是换图/真瞬移/地图缺段，不做拦截。
                                    near_pred = (
                                        abs(raw_world[0] - self._locator.world_x) <= 200.0
                                        and abs(raw_world[1] - self._locator.world_y) <= 200.0
                                    )
                                    if not near_pred:
                                        self._offmap_since = None
                                        self._offmap_logged = False
                                    elif self._offmap_since is None:
                                        self._offmap_since = float(now)
                                    if near_pred and self._offmap_since is not None:
                                        offmap_sec = float(now) - self._offmap_since
                                        if offmap_sec < MINIMAP_OFFMAP_TOLERATE_SEC:
                                            frame_meta["minimap_rejected"] = "off_platform"
                                            logger.debug(
                                                "拒绝小地图观测：落在无平台区域 (%.1f, %.1f)，"
                                                "预测 (%.1f, %.1f) 仍在平台上",
                                                raw_world[0],
                                                raw_world[1],
                                                self._locator.world_x,
                                                self._locator.world_y,
                                            )
                                            # 用预测值回灌，既忽略错误观测又不让定位进入盲区（避免急停）
                                            minimap_pos = (
                                                self._locator.world_x,
                                                self._locator.world_y,
                                            )
                                        elif not self._offmap_logged:
                                            self._offmap_logged = True
                                            logger.warning(
                                                "小地图观测连续 %.1fs 落在无平台区域（world=%.1f,%.1f）："
                                                "疑似地图缺段，改用观测值并请核对地图几何",
                                                offmap_sec,
                                                raw_world[0],
                                                raw_world[1],
                                            )
                                            # 已有独立证据（持续时长 + 观测一致），直接重锚，
                                            # 否则运动学层会把这次大跳变当成可疑瞬跳继续拒绝
                                            self._locator.reanchor(
                                                raw_world[0], raw_world[1]
                                            )
                                else:
                                    self._offmap_since = None
                                    self._offmap_logged = False
                                    # 观测落在合法平台上 = 独立证据，允许运动学层直接重锚
                                    force_reanchor = obs_ok
                            else:
                                force_reanchor = True
                            frame_meta["minimap_probe"] = {
                                "frame_box": (frame_box.x1, frame_box.y1, frame_box.x2, frame_box.y2),
                                "scroll": scroll,
                                "dot_local": (round(offset_x, 1), round(offset_y, 1)),
                                "raw_world": (round(raw_world[0], 1), round(raw_world[1], 1)),
                                "scroll_mode": vision.scroll_mode,
                            }
                            if float(now) - self._probe_logged_at >= MINIMAP_PROBE_INTERVAL_SEC:
                                self._probe_logged_at = float(now)
                                logger.info(
                                    "小地图探针 %s",
                                    format_minimap_probe(
                                        (
                                            frame_box.x1,
                                            frame_box.y1,
                                            frame_box.x2,
                                            frame_box.y2,
                                        ),
                                        scroll,
                                        (offset_x, offset_y),
                                        raw_world,
                                        mode=vision.scroll_mode,
                                        score=vision.scroll_score,
                                    ),
                                )
                else:
                    current_size = (frame_box.x2 - frame_box.x1, frame_box.y2 - frame_box.y1)
                    try:
                        minimap_pos = self._calibrator.pixel_to_world(
                            offset_x, offset_y, current_size=current_size
                        )
                    except ValueError as exc:
                        # 尺寸不符/越界：拒绝喂错误坐标；只算失位，不算换图
                        self._log_throttled(
                            logging.WARNING,
                            "minimap_calib_invalid",
                            "小地图标定失效（%s），本帧标记失位",
                            exc,
                        )
                        frame_meta["minimap_blind"] = "calib"
                        minimap_pos = None
        elif (
            visible_rect is not None
            and self._map_bounds is not None
            and self._calibrator is not None
        ):
            self._dot_hold_frames = 0
            # 黄点丢失：用 VR 镜头边界 + 滚动可见窗口做保守回退定位；
            # 只有未顶到 VR 边界的轴标记为确定，夹边轴不得伪装精确坐标。
            estimate = estimate_player_from_vr_scroll(
                visible_rect,
                tuple(self._map_bounds),
                (self._locator.world_x, self._locator.world_y),
                quantization_world=max(
                    self._calibrator.profile.scale_x,
                    self._calibrator.profile.scale_y,
                ),
            )
            if estimate.determined_x or estimate.determined_y:
                fallback_x = (
                    estimate.x if estimate.determined_x else self._locator.world_x
                )
                fallback_y = (
                    estimate.y if estimate.determined_y else self._locator.world_y
                )
                minimap_pos = (fallback_x, fallback_y)
                fallback_source = estimate.source
                # VR+滚动窗口回退含独立几何证据（镜头边界/可见窗口），允许直接重锚
                force_reanchor = True
                frame_meta["loc_fallback"] = estimate.source
                frame_meta["vr_fallback_uncertainty"] = (
                    estimate.uncertainty_x,
                    estimate.uncertainty_y,
                )
                frame_meta["vr_camera_clamped"] = (
                    estimate.camera_clamped_x,
                    estimate.camera_clamped_y,
                )
                if not self._vr_fallback_logged:
                    logger.warning(
                        "黄点丢失，使用 VR+滚动窗口回退定位：x确定=%s y确定=%s "
                        "不确定度=(%.1f,%.1f) 镜头夹边=(%s,%s)",
                        estimate.determined_x,
                        estimate.determined_y,
                        estimate.uncertainty_x,
                        estimate.uncertainty_y,
                        estimate.camera_clamped_x,
                        estimate.camera_clamped_y,
                    )
                    self._vr_fallback_logged = True
            elif self._vr_fallback_logged:
                logger.info("VR 回退定位不可用（镜头轴信息不足），恢复盲区保护")
                self._vr_fallback_logged = False
        if isinstance(dot, DetectionBox) and self._vr_fallback_logged:
            self._vr_fallback_logged = False
        self._timed(
            "fusion",
            self._locator.update,
            dt,
            last_holds,
            minimap_world_pos=minimap_pos,
            minimap_y_valid=not clamped_y,
            minimap_force_reanchor=bool(force_reanchor and not clamped_y),
        )

        # L3：换代/大跳变重锚后镜头模型短暂失真，冻结锚点判定并重建偏置基线
        jump_marker = (
            int(getattr(self._locator, "observation_epoch", 0)),
            int(getattr(self._locator, "reanchor_count", 0)),
        )
        if jump_marker != self._anchor_jump_marker:
            if self._anchor_jump_marker is not None:
                self._anchor_freeze_frames = ANCHOR_REANCHOR_FREEZE_FRAMES
                self._anchor_bias_x.clear()
                self._anchor_bias_y.clear()
                logger.info(
                    "定位换代或大跳变重锚：冻结锚点判定 %d 帧并重建偏置基线",
                    ANCHOR_REANCHOR_FREEZE_FRAMES,
                )
            self._anchor_jump_marker = jump_marker

        stale = bool(frame.is_black) or (
            frame.captured_at > 0.0
            and (float(now) - float(frame.captured_at)) > self._stale_after_sec
        )
        targets = self._timed("targets", self._detect_targets, frame)
        return self._build_snapshot(
            frame.frame_seq,
            float(frame.captured_at),
            stale=stale,
            dot=dot,
            map_id=map_id,
            targets=targets,
            lie_detected=self._probe_lie(frame, now),
            player_box=self._timed("anchor", self._player_anchor, targets, frame, float(now)),
            meta_extra=frame_meta,
            fallback_source=fallback_source,
            extrapolate_sec=self._vision_extrapolate_sec(vision, float(now)),
            last_holds=last_holds,
        )

    # ---------------- 视觉取数：后台优先，同步兜底 ----------------

    def _acquire_vision(self, frame: FramePacket) -> VisionResult:
        """取本帧视觉结果：后台线程优先，不可用时同步计算（铁律 4：不静默沿用旧值）。

        后台线程与同步路径**不会并发**：只有确认线程已报废（`error` 非空，线程已退出）
        才回落到同步计算，避免两个线程同时改 tracker/scroll_tracker 的内部状态。
        """
        worker = self._vision_worker
        if worker is None:
            return self._compute_vision(frame)
        worker.submit(frame)
        result = worker.latest()
        if result is None and not worker.is_degraded:
            # 启动首帧：短暂等一次结果，保证第一帧就有完整观测
            result = worker.wait_first(FIRST_RESULT_TIMEOUT_SEC)
        if result is not None:
            return result
        if worker.is_degraded:
            if not self._vision_degraded_logged:
                logger.error(
                    "后台视觉线程已失效（%s），本会话回退同步感知（主循环步长会变长）",
                    worker.error,
                )
                self._vision_degraded_logged = True
            return self._compute_vision(frame)
        # 线程还活着但从未产出结果：显式标记视觉不可用，输出空观测进入盲区保护，
        # 绝不拿上一次的旧结果假装还有本帧观测。
        self._log_throttled(
            logging.WARNING,
            "vision_no_result",
            "后台视觉尚无任何结果，本帧视觉观测置空（进入盲区保护）",
        )
        return VisionResult(
            frame_seq=int(frame.frame_seq),
            captured_at=float(frame.captured_at),
            computed_at=time.monotonic(),
        )

    def _vision_meta(
        self, frame: FramePacket, vision: VisionResult, now: float
    ) -> dict[str, object]:
        """记录后台视觉的延迟信息：既用于复盘帧率，也用于上层判断观测新鲜度。

        判定只用时间延迟：`frame_seq` 由抓屏线程推进，抓屏快于主循环时帧号落差会被放大，
        拿它做阈值会把正常延迟误判成异常。
        """
        lag_sec = max(0.0, now - float(vision.captured_at))
        lag_frames = max(0, int(frame.frame_seq) - int(vision.frame_seq))
        meta: dict[str, object] = {"perceive_lag_ms": round(lag_sec * 1000.0, 1)}
        if lag_frames:
            meta["vision_lag_frames"] = lag_frames
        if lag_sec > MAX_VISION_AGE_SEC:
            meta["vision_stale"] = True
            self._log_vision_lag(lag_sec, lag_frames, vision)
        elif lag_sec > MAX_VISION_LAG_WARN_SEC:
            self._log_vision_lag(lag_sec, lag_frames, vision)
        return meta

    def _log_vision_lag(
        self, lag_sec: float, lag_frames: int, vision: VisionResult
    ) -> None:
        self._log_throttled(
            logging.WARNING,
            "vision_lag",
            "后台视觉落后 %d 帧 / %.0fms（结果帧 seq=%d，视觉耗时 %.1fms）："
            "主循环仍按该结果推进，请检查视觉线程是否被抢占",
            lag_frames,
            lag_sec * 1000.0,
            vision.frame_seq,
            (vision.computed_at - vision.captured_at) * 1000.0,
        )

    def _vision_extrapolate_sec(self, vision: VisionResult, now: float) -> float:
        """延迟补偿时长：只在启用后台视觉时生效，把坐标外推到 `now` 时刻。"""
        if self._vision_worker is None:
            return 0.0
        return max(0.0, now - float(vision.captured_at))

    def _compute_vision(self, frame: FramePacket) -> VisionResult:
        """纯视觉计算：只读帧与标定，不读写任何跨帧判定状态。

        既可在后台线程执行，也可在同步兜底路径执行；两条路共用同一份实现，
        保证「并行」与「串行」产出的观测完全一致。
        """
        stage: dict[str, float] = {}
        frame_box = self._time_into(stage, "mm_frame", self._locate_frame_box, frame)
        # 背景位移是"上一帧"被采纳的结果：本帧的黄点鉴伪只能用已知证据，不能自证
        bg_delta = self._background_delta()
        dot = self._time_into(stage, "mm_dot", self._track_player_dot, frame, frame_box, bg_delta)
        hp, mp = self._time_into(stage, "bars", self._read_bars_raw, frame)

        view_size: tuple[int, int] | None = None
        scroll: tuple[int, int] | None = None
        visible_rect: tuple[float, float, float, float] | None = None
        if (
            self._calibrator is not None
            and self._scroll_tracker is not None
            and isinstance(frame_box, DetectionBox)
        ):
            viewport = frame.image[frame_box.y1:frame_box.y2, frame_box.x1:frame_box.x2]
            if viewport.size:
                view_size = (int(viewport.shape[1]), int(viewport.shape[0]))
            search_bounds: tuple[int, int, int, int] | None = None
            if view_size is not None and self._map_bounds is not None:
                try:
                    search_bounds = scroll_search_bounds(
                        self._calibrator.profile,
                        tuple(self._map_bounds),
                        view_size,
                        margin_px=DEFAULT_SCROLL_MARGIN_PX,
                    )
                except ValueError as exc:
                    if not self._vr_bounds_logged:
                        logger.warning("VR 约束滚动范围失败（%s），退回无约束配准", exc)
                        self._vr_bounds_logged = True
            scroll = self._time_into(
                stage,
                "mm_scroll",
                self._scroll_tracker.locate,
                viewport,
                search_bounds=search_bounds,
            )
            if scroll is not None and view_size is not None:
                try:
                    visible_rect = self._calibrator.rect_pixel_to_world(
                        scroll[0], scroll[1], view_size[0], view_size[1]
                    )
                except ValueError as exc:
                    logger.warning("滚动小地图可见区域换算失败：%s", exc)
                    visible_rect = None

        return VisionResult(
            frame_seq=int(frame.frame_seq),
            captured_at=float(frame.captured_at),
            computed_at=time.monotonic(),
            frame_box=frame_box,
            view_size=view_size,
            scroll=scroll,
            visible_rect=visible_rect,
            dot=dot,
            hp_ratio=hp,
            mp_ratio=mp,
            stage_ms=tuple(stage.items()),
            bg_delta=bg_delta,
            scroll_score=getattr(self._scroll_tracker, "last_match_score", None),
            scroll_mode=getattr(self._scroll_tracker, "last_match_mode", None),
            dot_real_delta=getattr(self._tracker, "last_real_delta", None),
            visual_still=getattr(self._tracker, "last_visual_still", None),
        )

    def _background_delta(self) -> tuple[int, int] | None:
        """上一帧被采纳的背景平移量（独立位移源）；无滚动配准器时为 None。"""
        if self._scroll_tracker is None:
            return None
        delta = getattr(self._scroll_tracker, "displacement", None)
        if not isinstance(delta, tuple) or len(delta) != 2:
            return None
        return (int(delta[0]), int(delta[1]))

    @staticmethod
    def _time_into(stage: dict[str, float], name: str, fn, *args, **kwargs):
        """把阶段耗时写进调用方给的局部字典，避免后台线程改主线程的 stats 字典。"""
        started = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            stage[name] = (time.perf_counter() - started) * 1000.0

    # ---------------- 感知串联 ----------------

    def reset_minimap_dot_tracking(self) -> None:
        """供传送门过图后调用：清空黄点旧模板，避免旧位置附近的黄色装饰把追踪器锁死。"""
        worker = self._vision_worker
        if worker is not None:
            # 追踪器状态归后台线程所有：只能由它自己清，绝不能跨线程改
            worker.request_reset()
            return
        self._reset_dot_tracking()

    def _reset_dot_tracking(self) -> None:
        reset = getattr(self._tracker, "reset_dot", None)
        if callable(reset):
            reset()

    def _locate_frame_box(self, frame: FramePacket) -> DetectionBox | None:
        detect = getattr(self._tracker, "detect", None)
        if not callable(detect):
            return None
        return detect(frame)

    def _track_player_dot(
        self,
        frame: FramePacket,
        frame_box: DetectionBox | None,
        bg_delta: tuple[int, int] | None = None,
    ) -> DetectionBox | None:
        """追踪玩家黄点；支持背景位移的追踪器会额外拿到独立位移证据。

        `bg_delta` 只用于剔除"随背景滚动"的装饰物与解算真实位移，
        追踪器不支持该参数时按原样调用，行为与改造前完全一致。
        """
        update = getattr(self._tracker, "update", None)
        if not callable(update):
            return None
        accepts_bg = self._tracker_accepts_bg_delta(update)
        if isinstance(frame_box, DetectionBox):
            roi = (
                frame_box.x1,
                frame_box.y1,
                frame_box.x2 - frame_box.x1,
                frame_box.y2 - frame_box.y1,
            )
            if accepts_bg:
                return update(frame, roi=roi, bg_delta=bg_delta)
            return update(frame, roi=roi)
        if accepts_bg:
            return update(frame, bg_delta=bg_delta)
        return update(frame)

    def _tracker_accepts_bg_delta(self, update: object) -> bool:
        """探测追踪器是否支持 bg_delta 形参（只探测一次，逐帧调用不做反射）。"""
        supported = self._tracker_bg_delta_support
        if supported is None:
            try:
                parameters = inspect.signature(update).parameters
            except (TypeError, ValueError):
                supported = False
            else:
                supported = "bg_delta" in parameters
            self._tracker_bg_delta_support = supported
        return supported

    def _is_dot_clamped_y(
        self,
        frame_box: DetectionBox,
        scroll: tuple[int, int] | None,
        dot_offset_y: float,
    ) -> bool:
        """判定黄点纵轴是否被小地图视口边缘钳制。

        游戏在地图底部时不允许黄点跑出边框，会把它压在窗口顶部固定像素处；
        此时纵轴读数恒定偏高（实测 125px），必须停用纵轴观测。
        """
        if scroll is None or self._scroll_tracker is None:
            return False
        full_h = int(self._scroll_tracker.full_size[1])
        view_h = int(frame_box.y2 - frame_box.y1)
        max_scroll_y = max(0, full_h - view_h)
        return bool(
            dot_offset_y <= DOT_CLAMP_MARGIN_PX and scroll[1] >= max_scroll_y - 1
        )

    def _read_bars_raw(
        self, frame: FramePacket
    ) -> tuple[float | None, float | None]:
        """读出血蓝原始比例（纯函数，可在后台线程执行，不碰任何跨帧状态）。

        优先按 ROI + HSV 直读；未配置时才走 `bars.read(frame)` 兼容路径。
        读不到一律返回 None，由主线程显式标成「未知」，绝不返回猜测值。
        """
        configured = False
        hp: float | None = None
        mp: float | None = None
        if self._hp_roi is not None and self._hp_hsv_range is not None:
            configured = True
            hp = read_bar_ratio(frame, self._hp_roi, self._hp_hsv_range)
        if self._mp_roi is not None and self._mp_hsv_range is not None:
            configured = True
            mp = read_bar_ratio(frame, self._mp_roi, self._mp_hsv_range)
        if configured:
            return hp, mp

        reader = getattr(self._bars, "read", None)
        if not callable(reader):
            logger.debug("血蓝检测器缺少 read(frame) 接口，标记血量未知")
            return None, None
        result = reader(frame)
        if result is None:
            return None, None
        return float(result[0]), float(result[1])

    def _apply_vitals(self, vision: VisionResult, frame: FramePacket) -> None:
        """把视觉线程读到的血蓝应用到本层状态（跨帧状态只允许主线程改）。

        血条读不到一律显式标成「血量未知」并输出 -1.0，绝不沿用旧值假装满血。
        """
        self._update_hp_state(vision.hp_ratio, frame=frame)
        if vision.mp_ratio is None:
            logger.debug("本帧蓝条读取失效，沿用上一帧 mp=%.2f", self._last_mp)
        else:
            self._last_mp = min(1.0, max(0.0, float(vision.mp_ratio)))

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

    def _camera_center_offset(self) -> tuple[float, float]:
        """镜头中心的在线自标定（L2）。

        名字锚点是直接观测且已过字形校验，镜头夹取模型若与它长期存在稳定偏差，
        说明模型的视口中心与实际渲染不一致（实测 dx≈82px）。这里把偏差中位数
        作为模型修正量，让镜头预测贴合实测，而不是让正确的锚点去迁就模型。
        """
        offset_x = 0.0
        offset_y = 0.0
        if len(self._anchor_bias_x) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES:
            offset_x = max(
                -CAMERA_CENTER_OFFSET_LIMIT_PX,
                min(CAMERA_CENTER_OFFSET_LIMIT_PX, median(self._anchor_bias_x)),
            )
        if len(self._anchor_bias_y) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES:
            offset_y = max(
                -CAMERA_CENTER_OFFSET_LIMIT_PX,
                min(CAMERA_CENTER_OFFSET_LIMIT_PX, median(self._anchor_bias_y)),
            )
        return offset_x, offset_y

    def _predicted_player_center(
        self, frame: FramePacket, *, calibrated: bool = True
    ) -> tuple[float, float] | None:
        """用地图边界 + 当前世界坐标推算角色在画面里的像素位置（镜头夹取模型）。

        镜头跟随角色，但到地图边缘会被夹住：镜头左/上边界 = clamp(角色世界坐标 - 半屏, 边界)。
        世界坐标来自小地图黄点 + 标定（或运动学融合），不依赖主画面角色识别。
        没有地图边界或帧尺寸非法时返回 None，由上层退回旧的降级路径。
        calibrated=False 返回未加自标定修正的原始模型值：偏置统计必须以它为基准，
        否则「校准 → 残差归零 → 校准回退」会自我振荡。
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
        offset_x, offset_y = self._camera_center_offset() if calibrated else (0.0, 0.0)
        screen_x = (self._locator.world_x - camera_left) / self._pixel_scale_x + offset_x
        screen_y = (self._locator.world_y - camera_top) / self._pixel_scale_y + offset_y
        return screen_x, screen_y

    def _camera_follow_axes(self, frame: FramePacket) -> tuple[bool, bool]:
        """返回镜头在该轴上是否「跟随角色」（未被地图边界夹住）。

        只有未被夹住时，角色在画面里才真的位于视口中心，`_predicted_player_center`
        的推算才可信；一旦夹住，游戏实际留边与地图边界并不一致，预测会整体偏上百像素，
        此时该轴不能用来否决名字模板锚点。
        """
        bounds = self._map_bounds
        if bounds is None:
            return False, False
        height, width = frame.image.shape[:2]
        if width <= 0 or height <= 0:
            return False, False
        min_x, min_y, max_x, max_y = bounds
        screen_w = width * self._pixel_scale_x
        screen_h = height * self._pixel_scale_y
        free_x = max_x - min_x > screen_w and (
            min_x + screen_w / 2.0 <= self._locator.world_x <= max_x - screen_w / 2.0
        )
        free_y = max_y - min_y > screen_h and (
            min_y + screen_h / 2.0 <= self._locator.world_y <= max_y - screen_h / 2.0
        )
        return free_x, free_y

    @staticmethod
    def _anchored_box(box: DetectionBox) -> DetectionBox:
        """名字标签框按固定偏移换算成角色本体位置；非模板来源保持原样。"""
        if not box.source.startswith("template"):
            return box
        return replace(
            box,
            x1=box.x1 + PLAYER_NAME_TAG_OFFSET_X,
            x2=box.x2 + PLAYER_NAME_TAG_OFFSET_X,
            y1=box.y1 + PLAYER_NAME_TAG_OFFSET_Y,
            y2=box.y2 + PLAYER_NAME_TAG_OFFSET_Y,
        )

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
        anchor = self._template_anchor(targets, frame, width, height)
        if anchor is not None:
            self._remember_anchor(anchor, now)
            return anchor
        return self._fallback_anchor(targets, frame, width, height, now)

    def _template_anchor(
        self,
        targets: tuple[DetectionBox, ...],
        frame: FramePacket,
        width: int,
        height: int,
    ) -> DetectionBox | None:
        """在模板识别结果中挑出玩家名字锚点；无候选或候选不可信时返回 None。"""
        players = [
            box
            for box in targets
            if box.label in PLAYER_LABELS
            and not self._is_hud_name_candidate(box, width, height)
        ]
        if not players:
            return None
        # 偏置统计必须以「未自标定」的原始镜头模型为基准，否则校准会自我振荡
        predicted = self._predicted_player_center(frame, calibrated=False)
        if predicted is None:
            return self._anchored_box(players[0])
        kept, has_prediction = self._filter_anchor_candidates(players, frame, predicted)
        if not kept:
            return None
        if has_prediction:
            self._warn_anchor_bias()
        return self._anchored_box(kept[0])

    def _filter_anchor_candidates(
        self,
        players: list[DetectionBox],
        frame: FramePacket,
        predicted: tuple[float, float],
    ) -> tuple[list[DetectionBox], bool]:
        """按「相对近期偏置的突跳」筛掉锁错的名字候选，返回保留候选与可信度。

        镜头夹取模型本身带系统偏置（实测贴地图边时 90~105px，随位置缓慢漂移），
        所以不能拿「候选与预测的绝对偏差」判锁错：先按可信轴统计中位偏置，
        只有相对该偏置的突跳才说明模板跳到了别的名字标签上。
        """
        free_x, free_y = self._camera_follow_axes(frame)
        frozen = self._anchor_freeze_frames > 0
        if frozen:
            self._anchor_freeze_frames -= 1
        has_prediction = (free_x or free_y) and not frozen

        def _anchor_delta(item: DetectionBox) -> tuple[float, float]:
            cand = self._anchored_box(item)
            dx = (cand.x1 + cand.x2) / 2.0 - predicted[0] if free_x else 0.0
            dy = (cand.y1 + cand.y2) / 2.0 - predicted[1] if free_y else 0.0
            return dx, dy

        def _bias_residual(dx: float, dy: float) -> float:
            if free_x and len(self._anchor_bias_x) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES:
                dx -= median(self._anchor_bias_x)
            if free_y and len(self._anchor_bias_y) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES:
                dy -= median(self._anchor_bias_y)
            return math.hypot(dx, dy) if has_prediction else 0.0

        nearest = min(players, key=lambda item: _bias_residual(*_anchor_delta(item)))
        dx, dy = _anchor_delta(nearest)
        residual = _bias_residual(dx, dy)
        if has_prediction and residual > PLAYER_ANCHOR_MAX_DEVIATION_PX:
            self._anchor_reject_streak += 1
            if self._anchor_reject_streak < PLAYER_ANCHOR_REJECT_RESET_FRAMES:
                self._warn_anchor_jump(nearest, predicted, residual, free_x, free_y)
                return [], has_prediction
            # 连续拒绝：镜头推算是「世界坐标的函数」，坐标本身错乱时真实候选永远过不了门限，
            # 锚点会被钉死在错误的推算位置。此时改以画面识别为准重锚，并清空偏置统计。
            logger.warning(
                "玩家锚点连续 %d 帧被判突跳（残差 %.0fpx）：改以画面识别为准重锚，"
                "清空偏置统计重新标定 候选=(%.0f,%.0f) 预测=(%.0f,%.0f)",
                self._anchor_reject_streak,
                residual,
                (self._anchored_box(nearest).x1 + self._anchored_box(nearest).x2) / 2.0,
                (self._anchored_box(nearest).y1 + self._anchored_box(nearest).y2) / 2.0,
                predicted[0],
                predicted[1],
            )
            self._anchor_reject_streak = 0
            self._anchor_bias_x.clear()
            self._anchor_bias_y.clear()
        else:
            self._anchor_reject_streak = 0
        if free_x:
            self._anchor_bias_x.append(dx)
        if free_y:
            self._anchor_bias_y.append(dy)
        return [nearest], has_prediction

    def _warn_anchor_jump(
        self,
        nearest: DetectionBox,
        predicted: tuple[float, float],
        residual: float,
        free_x: bool,
        free_y: bool,
    ) -> None:
        """模板锚点相对近期偏置突跳时显式告警并说明放弃了哪个候选。"""
        rejected = self._anchored_box(nearest)
        logger.warning(
            "玩家锚点候选相对近期偏置突跳 %.0fpx（阈值 %.0f，可信轴 x=%s y=%s），"
            "拒绝该候选并改用镜头推算：候选=(%.0f,%.0f) 预测=(%.0f,%.0f) "
            "原始框=(%.0f,%.0f,%.0f,%.0f)",
            residual,
            PLAYER_ANCHOR_MAX_DEVIATION_PX,
            free_x,
            free_y,
            (rejected.x1 + rejected.x2) / 2.0,
            (rejected.y1 + rejected.y2) / 2.0,
            predicted[0],
            predicted[1],
            nearest.x1,
            nearest.y1,
            nearest.x2,
            nearest.y2,
        )

    def _warn_anchor_bias(self) -> None:
        """名字锚点与镜头预测的稳定偏置提示（每会话最多各一条，避免刷屏）。"""
        bias_x = (
            median(self._anchor_bias_x)
            if len(self._anchor_bias_x) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES
            else 0.0
        )
        bias_y = (
            median(self._anchor_bias_y)
            if len(self._anchor_bias_y) >= PLAYER_ANCHOR_BIAS_MIN_SAMPLES
            else 0.0
        )
        if max(abs(bias_x), abs(bias_y)) > CAMERA_ANCHOR_DEVIATION_WARN_PX:
            # 偏置会随地图位置缓慢漂移并反复跨过阈值；这里只做「每会话一次」的
            # 标定提示，否则会变成每分钟数条的刷屏告警，把真正的问题淹掉。
            if not self._anchor_deviation_logged:
                logger.warning(
                    "名字锚点与镜头预测存在稳定偏置 (dx=%.0f,dy=%.0f)px："
                    "请检查地图边界/VR 夹取范围或 pixel_scale；"
                    "已按偏置做相对判定，本会话不再重复提示",
                    bias_x,
                    bias_y,
                )
                self._anchor_deviation_logged = True
        elif not self._anchor_bias_recovered_logged:
            logger.info(
                "名字锚点与镜头预测偏置处于可接受范围 (dx=%.0f,dy=%.0f)px，"
                "本会话偏置提示已关闭",
                bias_x,
                bias_y,
            )
            self._anchor_bias_recovered_logged = True

    def _remember_anchor(self, anchor: DetectionBox, now: float) -> None:
        """记下本次可信锚点，并复位降级期的告警状态。"""
        self._anchor_box = anchor
        self._anchor_seen_at = float(now)
        if self._anchor_hold_logged or self._anchor_lost_logged or self._bounds_anchor_logged:
            logger.info("玩家锚点已恢复实时识别")
        self._anchor_hold_logged = False
        self._anchor_lost_logged = False
        self._bounds_anchor_logged = False

    def _fallback_anchor(
        self,
        targets: tuple[DetectionBox, ...],
        frame: FramePacket,
        width: int,
        height: int,
        now: float,
    ) -> DetectionBox | None:
        """名字锚点不可用时的降级链：镜头推算 → 惯性续接 → 画面中心。"""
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
        meta_extra: dict[str, object] | None = None,
        fallback_source: str | None = None,
        extrapolate_sec: float = 0.0,
        last_holds: frozenset[str] = frozenset(),
    ) -> WorldSnapshot:
        locator = self._locator
        if fallback_source is not None:
            loc_source = fallback_source
        elif dot is not None:
            loc_source = str(dot.source)
        elif locator.is_blind:
            loc_source = "blind"
        else:
            loc_source = "kinematics"
        meta: dict[str, object] = dict(meta_extra) if meta_extra else {}
        if not self._hp_known:
            meta["hp_unknown"] = True
        if stale:
            meta["fail_code"] = FailCode.FRAME_STALE.value
        # 感知结果来自 captured_at 时刻的帧，裁决发生在 now：把坐标按当前按键与速度外推到 now，
        # 否则流水线延迟会直接变成裁决侧的坐标滞后（大步长/慢视觉时可达几十像素）。
        world_x, world_y = float(locator.world_x), float(locator.world_y)
        if extrapolate_sec > 0.0:
            world_x, world_y = locator.preview_position(extrapolate_sec, last_holds)
            meta["extrapolate_ms"] = round(float(extrapolate_sec) * 1000.0, 1)
        return WorldSnapshot(
            frame_seq=int(frame_seq),
            captured_at=float(captured_at),
            map_id=self._map_id if map_id is None else map_id,
            world_x=float(world_x),
            world_y=float(world_y),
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
        target_step_interval_sec: float = DEFAULT_STEP_INTERVAL_SEC,
    ) -> None:
        if dump_cooldown_sec < 0:
            raise ValueError(f"黑匣子落盘冷却不得为负：{dump_cooldown_sec}")
        if slow_step_ms <= 0:
            raise ValueError(f"慢帧阈值必须为正：{slow_step_ms}")
        if target_step_interval_sec <= 0:
            raise ValueError(f"目标步长必须为正：{target_step_interval_sec}")
        if sustained_slow_sec <= 0:
            raise ValueError(f"持续慢帧判定时长必须为正：{sustained_slow_sec}")
        if max_slow_interval_scale < 1.0:
            raise ValueError(f"降频倍率上限不得小于 1：{max_slow_interval_scale}")

        self._frame_source = frame_source
        self._target_step_interval_sec = float(target_step_interval_sec)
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
        self._log = LogThrottle(DEFAULT_LOG_DEDUP_SEC)
        self._map_id = map_id
        self._dump_cooldown_sec = float(dump_cooldown_sec)

        self._stop_event = threading.Event()
        self._lie_active = False
        self._lie_exit = _LieExitConfirmation()
        self._manual_paused = False
        self._emergency_active = False
        self._last_dump_at = float("-inf")
        self._last_snapshot: WorldSnapshot | None = None
        self._last_intent: ActionIntent | None = None
        self._last_step_ms = 0.0
        self._last_parts: dict[str, float] = {}
        self._valid_location_seen = False
        self._startup_blind_since: float | None = None
        self._portal_trigger_at: float | None = None
        self._portal_dot_reset_done = False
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
    def arbiter(self):
        """只读裁决器引用，供长跑测试脚本读取巡游覆盖快照。"""
        return self._arbiter

    @property
    def last_intent(self) -> ActionIntent | None:
        """最近一帧裁决意图（只读），供测试监控脱图/断线等急停原因。"""
        return self._last_intent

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
            self._last_intent = intent
            return snapshot, intent, cmd
        self._last_intent = intent

        logger.debug(
            "帧处理完成 step_ms=%.2f targets=%d intent=%s reason=%s",
            step_ms,
            len(snapshot.targets),
            intent.intent_type,
            intent.reason,
        )
        summary = self._stats.record(
            timestamp, step_ms, len(snapshot.targets), intent.intent_type, self._last_parts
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
        self._log.log(logger, level, key, message, *args, interval_sec=interval_sec)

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
        self._last_parts = {}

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
            snapshot = self._grace_startup_blind(snapshot, timestamp)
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
            self._maybe_reset_dot_after_portal(intent, timestamp)
            self._watchdog.feed_main_loop()
            return snapshot, intent, cmd, timestamp, entered_lie, False

        core_started = time.perf_counter()
        frame = self._frame_source.read_frame()
        capture_ms = (time.perf_counter() - core_started) * 1000.0
        if frame is None:
            return self._step_window_lost(timestamp)

        if self._waiting_window:
            self._waiting_window = False
            self._clear_transient_state(timestamp)
            logger.info("游戏窗口或画面已恢复，退出等待状态继续运行")

        perceive_started = time.perf_counter()
        snapshot = self._perceiver.observe(frame, self._backend.held_keys, timestamp)
        perceive_ms = (time.perf_counter() - perceive_started) * 1000.0
        snapshot = self._grace_startup_blind(snapshot, timestamp)
        self._last_snapshot = snapshot
        arbiter_started = time.perf_counter()
        intent = self._arbiter.decide(snapshot, now=timestamp)
        arbiter_ms = (time.perf_counter() - arbiter_started) * 1000.0
        intent, entered_lie = self._prepare_intent(
            snapshot, intent, timestamp, frame_available=not snapshot.frame_stale
        )

        executor_started = time.perf_counter()
        cmd = self._executor.step(intent, snapshot, now=timestamp)
        executor_ms = (time.perf_counter() - executor_started) * 1000.0
        self._last_parts = {
            "capture": capture_ms,
            "perceive": perceive_ms,
            "arbiter": arbiter_ms,
            "executor": executor_ms,
            **getattr(self._perceiver, "last_stage_ms", {}),
        }
        self._consume_edge_events()
        intent = self._merge_fail_codes(
            snapshot, intent, self._executor.pop_fail_codes(), timestamp
        )
        self._backend.apply_command(cmd)
        self._maybe_reset_dot_after_portal(intent, timestamp)
        self._watchdog.feed_main_loop()

        return snapshot, intent, cmd, timestamp, entered_lie, False

    def _consume_edge_events(self) -> None:
        """把裁决层上报的边执行结果写入地图经验，并据此降权/校准。

        只消费事件做学习与寻路代价修正，不反向影响本帧决策，保持单向数据流。
        """
        pop = getattr(self._arbiter, "pop_edge_events", None)
        if not callable(pop):
            return
        events = pop()
        if not events:
            return
        memory = getattr(self, "_map_memory", None)
        motion = getattr(self, "_motion_memory", None)
        topology = getattr(self, "_map_topology", None)
        for event in events:
            if memory is not None:
                memory.record_edge_event(event)
            geom_key = str(event.get("geom_key", "") or "")
            if motion is not None and geom_key:
                motion.record(geom_key, event)
            edge_id = str(event.get("edge_id", "") or "")
            if topology is None or not edge_id:
                continue
            penalty = memory.edge_penalty(edge_id) if memory is not None else 0.0
            if penalty <= 0.0 and motion is not None and geom_key:
                # 单图样本不足时回退用跨图几何桶的失败率先验，给新图冷启动避坑
                penalty = motion.penalty(geom_key)
            topology.set_edge_penalty(edge_id, penalty)
            # 同一边至少两次成功实测后才校准，避免一次巧合落点被当成真值
            if (
                memory is not None
                and event.get("result") == "success"
                and memory.edge_successes(edge_id) >= 2
            ):
                measured = memory.edge_measurement(edge_id)
                topology.calibrate_edge(
                    edge_id,
                    land_x=measured.get("measured_land_x"),
                    land_y=measured.get("measured_land_y"),
                )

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

    def _maybe_reset_dot_after_portal(self, intent: ActionIntent, now: float) -> None:
        """传送门按下 up 后约 0.2s 过图，瞬移会改变黄点全局位置；此时清空旧模板重锁。"""
        action = (intent.debug_meta or {}).get("edge_action")
        if action != "portal":
            self._portal_trigger_at = None
            self._portal_dot_reset_done = False
            return
        if self._portal_trigger_at is None:
            self._portal_trigger_at = float(now)
            self._portal_dot_reset_done = False
            return
        elapsed = float(now) - self._portal_trigger_at
        # 传送门触发时刻受走位/读条影响不确定：接近段到过图宽限结束前持续清模板，
        # 保证过图后第一帧有效画面就全局重锁新位置的玩家黄点。
        if 0.30 <= elapsed <= PORTAL_DOT_RESET_WINDOW_SEC:
            reset = getattr(self._perceiver, "reset_minimap_dot_tracking", None)
            if callable(reset):
                reset()
                if not self._portal_dot_reset_done:
                    logger.info("传送门过图：持续清空小地图黄点旧模板，等待新位置重新锁定")
            self._portal_dot_reset_done = True

    def _grace_startup_blind(self, snapshot: WorldSnapshot, now: float) -> WorldSnapshot:
        """启动首帧尚未锁定小地图时给短宽限，避免刚启动就误触发 P0 盲区急停。

        仅在本次会话从未获得过有效定位时生效，且总宽限不超过 3 秒；之后仍盲区
        则原样交给裁决层执行停手保护。
        """
        if not snapshot.is_blind:
            self._valid_location_seen = True
            self._startup_blind_since = None
            return snapshot
        if self._valid_location_seen:
            return snapshot
        if self._startup_blind_since is None:
            self._startup_blind_since = float(now)
            logger.warning("启动阶段尚未锁定小地图定位，进入最多 3.0s 的首帧定位宽限")
        if float(now) - self._startup_blind_since < 3.0:
            return replace(
                snapshot,
                is_blind=False,
                blind_duration=0.0,
                debug_meta={**snapshot.debug_meta, "startup_blind_grace": True},
            )
        return snapshot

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
        self, max_steps: int | None = None, step_interval_sec: float | None = None
    ) -> None:
        """启动看门狗后循环推进；支持外部 stop() 或 max_steps 优雅退出。

        `step_interval_sec` 为 None 时用构造时给定的目标步长（由配置页的 30/60 帧率档决定）。
        """
        if max_steps is not None and max_steps <= 0:
            raise ValueError(f"max_steps 必须为正：{max_steps}")
        if step_interval_sec is None:
            step_interval_sec = self._target_step_interval_sec
        if step_interval_sec < 0:
            raise ValueError(f"step_interval_sec 不得为负：{step_interval_sec}")

        self._stop_event.clear()
        self._watchdog.start()
        # Windows 默认定时器 15.6ms：不提高精度时 16.7ms 的目标步长会被睡成 31ms
        begin_high_resolution_timer()
        steps = 0
        try:
            while not self._stop_event.is_set():
                step_started = time.monotonic()
                try:
                    self.step_once()
                except SerialLinkDown:
                    if not self._tolerate_link_down():
                        raise
                    steps += 1
                    if max_steps is not None and steps >= max_steps:
                        break
                    self._wait_next(step_interval_sec, step_started)
                    continue
                steps += 1
                if max_steps is not None and steps >= max_steps:
                    break
                if self._stop_event.is_set():
                    break
                self._wait_next(step_interval_sec, step_started)
        except BaseException as exc:  # 任何未捕获异常都必须保护性停机
            self._handle_fatal(exc)
            raise
        finally:
            self._watchdog.stop()
            end_high_resolution_timer()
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
                # 感知自持的后台线程（如视觉线程）必须随主循环一起收尾，避免退出后仍在读帧
                close_perceiver = getattr(self._perceiver, "close", None)
                if callable(close_perceiver):
                    close_perceiver()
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

    def _wait_next(self, step_interval_sec: float, started_at: float | None = None) -> None:
        """分段等待到下一帧截止时间，单次阻塞不超过 20ms（铁律 3）。

        慢帧分级降频在这里生效：慢帧期间按倍率拉长步间隔，优先保住主循环节流。
        `started_at` 为本步开始时刻：步长按「目标周期」补齐，而不是在已耗时之外
        再加一个整周期——否则 40ms 的步长上再睡 30ms，把 25fps 硬压成 14fps。
        """
        interval = max(0.0, float(step_interval_sec)) * self._slow_interval_scale
        base = time.monotonic() if started_at is None else float(started_at)
        deadline = base + interval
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
        self._persist_memories(reason)

    def _persist_memories(self, reason: str) -> None:
        """黑匣子落盘时顺带持久化两层记忆，避免长跑中途崩溃丢失已学到的经验。"""
        for attr, path_attr, label in (
            ("_map_memory", "_map_memory_path", "地图经验记忆"),
            ("_motion_memory", "_motion_memory_path", "跨图动作记忆"),
        ):
            state = getattr(self, attr, None)
            path = getattr(self, path_attr, None)
            if state is None or path is None:
                continue
            try:
                state.save(path)
            except (OSError, ValueError, TypeError) as exc:
                logger.error("%s保存失败（原因：%s）：%s（%s）", label, reason, path, exc)
