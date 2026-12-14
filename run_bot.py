"""单机实机总装入口：把采集、感知、裁决、执行、看门狗与热键串成可运行程序。

用法示例：
    python run_bot.py --window-title "MapleStory" --serial-port COM3 --mode standard
    python run_bot.py --dry-run            # 安全演练：不发送任何真实键鼠

识别器加载优先级：
    1. --model 指定的 YOLO 模型，或自动探测 models/best.pt；
    2. 否则自动探测 models/templates/（或用 --template-dir 指定）内的怪物截图，
       降级启用模板匹配，仅支持基础打怪；
    3. 两者都没有时不会主动攻击，日志会给出醒目警告。
    把模型放到 models/best.pt，或把怪物截图（png/jpg/bmp）放到 models/templates/ 即可。

热键：
    F9  暂停 / 恢复挂机
    F10 优雅退出（收尾释放所有按键）
    F12 瞬时急停：不等待当前帧，立即全释放并停止主循环
    F11 手动抓拍黑匣子

⚠️ 权限提醒：若游戏是以「管理员身份」启动的，本程序也必须用管理员身份打开终端运行，
否则 Windows 会拦截读取全局热键（F9/F10/F11/F12），按了也没反应。

本文件只做装配与进程生命周期管理，不含任何业务决策逻辑。
"""

from __future__ import annotations

import argparse
import json
import logging
import random
import signal
import sys
from collections.abc import Callable
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

import cv2

from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import FrameSource
from capture.window_source import WindowFrameSource
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from core.contracts import DetectionBox, FramePacket
from executor.executor import Executor
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import LeonardoSerialBackend
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import (
    MinimapScrollTracker,
    WhiteFrameDetector,
    YellowDotTracker,
)
from perception.target_detector import (
    HybridTargetDetector,
    LieBannerProbe,
    TemplateTargetDetector,
)
from runtime.alerts import DesktopAlertNotifier
from runtime.blackbox import BlackboxRecorder
from runtime.hotkeys import HotkeyToggle, check_hotkey_accessibility
from runtime.runner import BotRunner, DefaultPerceptionAdapter, PerceptionAdapter
from runtime.watchdog import SafetyWatchdog
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.topology import MapTopology

logger = logging.getLogger("run_bot")

DEFAULT_WINDOW_TITLE = "MapleStory"
DEFAULT_LOG_DIR = "logs"
DEFAULT_BLACKBOX_DIR = "logs/blackbox"
DEFAULT_BLACKBOX_INTERVAL_SEC = 300.0
DEFAULT_LOG_RETENTION_DAYS = 3
DEFAULT_MAP_ID = "default"
DEFAULT_STEP_INTERVAL_SEC = 0.03
DEFAULT_MODEL_PATH = Path("models/best.pt")
DEFAULT_TEMPLATE_DIR = Path("models/templates")
VALID_MODES = ("standard", "advanced")

TargetDetectorFn = Callable[[FramePacket], tuple[DetectionBox, ...]]


def configure_logging(
    log_dir: str | Path = DEFAULT_LOG_DIR,
    retention_days: int = DEFAULT_LOG_RETENTION_DAYS,
) -> Path:
    """统一日志：控制台 + 按小时切分的 logs/bot.log，避免重复挂载 handler。"""
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")

    has_stream = any(type(handler) is logging.StreamHandler for handler in root.handlers)
    if not has_stream:
        stream = logging.StreamHandler()
        stream.setFormatter(formatter)
        root.addHandler(stream)

    log_target = str((directory / "bot.log").resolve())
    has_file = any(
        isinstance(handler, TimedRotatingFileHandler)
        and getattr(handler, "baseFilename", "") == log_target
        for handler in root.handlers
    )
    if not has_file:
        file_handler = TimedRotatingFileHandler(
            directory / "bot.log",
            when="H",
            interval=1,
            backupCount=max(1, int(retention_days) * 24),
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    return directory


class MinimapTracker:
    """组合白框定位与黄点追踪，暴露 detect/update 供 DefaultPerceptionAdapter 串联。"""

    def __init__(self, minimap_roi: tuple[int, int, int, int] | None = None) -> None:
        self._frame_detector = WhiteFrameDetector(search_roi=minimap_roi)
        self._dot_tracker = YellowDotTracker()

    def detect(self, frame):
        return self._frame_detector.detect(frame)

    def update(self, frame, roi=None):
        return self._dot_tracker.update(frame, roi=roi)


def _default_skills() -> JobSkillProfile:
    """未提供职业档案时的最小可运行攻击配置。"""
    return JobSkillProfile(
        attacks=(
            AttackSkillSpec(
                skill_id="a_default",
                key="a",
                kind=AttackKind.CENTERED_AOE,
                range_front=110.0,
                range_back=110.0,
                range_up=60.0,
                range_down=60.0,
                damage_weight=1.0,
                cooldown_sec=0.9,
                cast_lock_sec=0.0,
                can_hold=True,
            ),
        )
    )


def _default_topology_data(map_id: str) -> dict:
    """单平台占位拓扑：实机部署时请替换为真实地图标定数据。"""
    return {
        "map_id": map_id,
        "nodes": [{"node_id": "p0", "x_min": 0, "x_max": 1000, "y": 0}],
        "edges": [],
    }


def _make_lie_alert(notifier: DesktopAlertNotifier) -> Callable[[str], None]:
    def alert(message: str) -> None:
        notifier.notify("MapleBot 测谎接管", message)

    return alert


def _make_blind_alert(notifier: DesktopAlertNotifier) -> Callable[[str], None]:
    def alert(message: str) -> None:
        notifier.notify("定位丢失提醒", message)

    return alert


def _resolve_target_detector(
    *,
    model_path: str | Path | None,
    template_dir: str | Path | None,
    target_detector: TargetDetectorFn | None,
    has_external_perceiver: bool,
) -> TargetDetectorFn | None:
    """按「显式/默认模型 → 模板降级 → 无识别器」优先级解析怪框识别器。"""
    if target_detector is not None:
        return target_detector

    detector: TargetDetectorFn | None = None
    if model_path is not None:
        detector = HybridTargetDetector(model_path=model_path)
    elif DEFAULT_MODEL_PATH.exists():
        logger.info("自动加载默认 YOLO 模型：%s", DEFAULT_MODEL_PATH)
        detector = HybridTargetDetector(model_path=DEFAULT_MODEL_PATH)
    if detector is not None:
        return detector

    resolved_templates = Path(template_dir) if template_dir is not None else DEFAULT_TEMPLATE_DIR
    if resolved_templates.is_dir():
        template_detector = TemplateTargetDetector(template_dir=resolved_templates)
        if template_detector.has_templates:
            logger.warning(
                "未指定 YOLO 模型，已降级启用模板识别（目录：%s），仅支持基础打怪",
                resolved_templates,
            )
            return HybridTargetDetector(infer_fn=template_detector)
    elif template_dir is not None:
        logger.warning("指定的模板目录不存在：%s", resolved_templates)

    if not has_external_perceiver:
        logger.warning(
            "⚠️ 未加载 YOLO 模型（models/best.pt）且无怪物模板（models/templates/），"
            "本次运行不会主动攻击！请通过 --model 指定模型或放入模板截图"
        )
    return None


def _load_map_data(map_path: str | Path) -> dict:
    """读取地图 JSON；路径缺失或格式非法一律显式报错。"""
    path = Path(map_path)
    if not path.is_file():
        raise ValueError(f"地图文件不存在：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"地图 JSON 解析失败：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"地图 JSON 顶层必须是对象：{path}")
    return data


def _build_calibrator(map_id: str, data: object) -> MinimapCalibrator | None:
    """按 JSON 中的 calibration 字段构造标定器；字段非法时跳过并报错日志。"""
    if not isinstance(data, dict):
        return None
    try:
        bounds = data.get("bounds")
        profile = CalibrationProfile(
            map_id=str(data.get("map_id") or map_id),
            content_width=int(data["content_width"]),
            content_height=int(data["content_height"]),
            origin_x=float(data.get("origin_x", 0.0)),
            origin_y=float(data.get("origin_y", 0.0)),
            scale_x=float(data.get("scale_x", 1.0)),
            scale_y=float(data.get("scale_y", 1.0)),
            flip_y=bool(data.get("flip_y", False)),
            bounds=tuple(float(value) for value in bounds) if bounds else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        logger.error("地图标定配置非法，已跳过标定：%s", exc)
        return None
    return MinimapCalibrator(profile)


def _load_scroll_tracker(
    map_data: dict, map_path: str | Path
) -> MinimapScrollTracker | None:
    """按 JSON 中的 minimap_image 加载完整小地图，用于滚动配准。"""
    raw = map_data.get("minimap_image")
    if not isinstance(raw, str) or not raw:
        return None
    candidates = [Path(map_path).resolve().parent / raw, Path(raw)]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        image = cv2.imread(str(candidate), cv2.IMREAD_COLOR)
        if image is None:
            logger.error("完整小地图图片读取失败：%s", candidate)
            return None
        return MinimapScrollTracker(image)
    logger.warning("地图配置的 minimap_image 不存在：%s", raw)
    return None


def build_runner(
    *,
    window_title: str = DEFAULT_WINDOW_TITLE,
    serial_port: str | None = None,
    model_path: str | Path | None = None,
    template_dir: str | Path | None = None,
    lie_template_path: str | Path | None = None,
    blackbox_dir: str | Path | None = None,
    log_dir: str | Path = DEFAULT_LOG_DIR,
    blackbox_interval_sec: float = DEFAULT_BLACKBOX_INTERVAL_SEC,
    mode: str = "standard",
    dry_run: bool = False,
    map_id: str = DEFAULT_MAP_ID,
    skills: JobSkillProfile | None = None,
    topology: MapTopology | None = None,
    hotkeys: HotkeyToggle | None = None,
    manual_pause_probe: Callable[[], bool] | None = None,
    frame_source: FrameSource | None = None,
    perceiver: PerceptionAdapter | None = None,
    target_detector: TargetDetectorFn | None = None,
    alert_notifier: DesktopAlertNotifier | None = None,
    hp_roi: tuple[int, int, int, int] | None = None,
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
    mp_roi: tuple[int, int, int, int] | None = None,
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
    minimap_roi: tuple[int, int, int, int] | None = None,
    map_path: str | Path | None = None,
) -> BotRunner:
    """按参数装配完整 BotRunner；dry_run 时使用 MockInputBackend 不触碰真实键鼠。"""
    if mode not in VALID_MODES:
        raise ValueError(f"未知模式：{mode}，可选 {VALID_MODES}")

    map_data = _load_map_data(map_path) if map_path is not None else None
    resolved_map_id = map_id
    if map_data is not None:
        raw_map_id = str(map_data.get("map_id") or "").strip()
        if raw_map_id:
            resolved_map_id = raw_map_id

    profile = skills if skills is not None else _default_skills()
    if topology is not None:
        topo = topology
    elif map_data is not None:
        topo = MapTopology.from_dict(map_data)
    else:
        topo = MapTopology.from_dict(_default_topology_data(resolved_map_id))
        logger.warning(
            "⚠️ 当前使用单平台占位地图（0~1000），不会爬绳或换层！"
            "请先用 tools/calibrate_map.py 标定并通过 --map 加载真实地图"
        )
    config = (
        BotConfig.standard(resolved_map_id, profile)
        if mode == "standard"
        else BotConfig.advanced(resolved_map_id, profile)
    )

    if dry_run:
        backend: InputBackend = MockInputBackend()
    else:
        if not serial_port:
            raise ValueError("实机模式必须提供串口（--serial-port），或改用 --dry-run")
        backend = LeonardoSerialBackend(serial_port)

    source = frame_source if frame_source is not None else WindowFrameSource(window_title=window_title)
    locator = KinematicsFusionLocator()
    tracker = MinimapTracker(minimap_roi=minimap_roi)

    detector = _resolve_target_detector(
        model_path=model_path,
        template_dir=template_dir,
        target_detector=target_detector,
        has_external_perceiver=perceiver is not None,
    )
    lie_probe = (
        LieBannerProbe(template_path=lie_template_path)
        if lie_template_path is not None
        else None
    )
    notifier = alert_notifier if alert_notifier is not None else DesktopAlertNotifier()

    calibrator: MinimapCalibrator | None = None
    scroll_tracker: MinimapScrollTracker | None = None
    if map_data is not None:
        calibrator = _build_calibrator(resolved_map_id, map_data.get("calibration"))
        scroll_tracker = _load_scroll_tracker(map_data, map_path)

    if perceiver is None:
        if hp_roi is None:
            logger.warning("未配置血蓝 ROI，血量/蓝量将保持默认值，请按分辨率补充配置")
        perceiver = DefaultPerceptionAdapter(
            tracker=tracker,
            bars=None,
            locator=locator,
            map_id=resolved_map_id,
            calibrator=calibrator,
            scroll_tracker=scroll_tracker,
            hp_roi=hp_roi,
            hp_hsv_range=hp_hsv_range,
            mp_roi=mp_roi,
            mp_hsv_range=mp_hsv_range,
            target_detector=detector,
            lie_detect_probe=lie_probe,
        )

    arbiter = Arbiter()
    arbiter.bind(ArbiterContext(topology=topo, skills=profile, config=config))
    executor = Executor(profile, config, rng=random.Random())
    watchdog = SafetyWatchdog(backend)

    pause_probe = manual_pause_probe
    if pause_probe is None and hotkeys is not None:
        pause_probe = hotkeys.poll

    resolved_blackbox_dir = (
        Path(blackbox_dir) if blackbox_dir is not None else Path(log_dir) / "blackbox"
    )
    blackbox_window_sec = max(60.0, float(blackbox_interval_sec))
    blackbox_max_records = max(3600, int(float(blackbox_interval_sec) * 40))
    periodic_interval = float(blackbox_interval_sec) if blackbox_interval_sec > 0 else None

    return BotRunner(
        frame_source=source,
        tracker=tracker,
        bars=None,
        locator=locator,
        arbiter=arbiter,
        executor=executor,
        backend=backend,
        watchdog=watchdog,
        blackbox=BlackboxRecorder(
            window_sec=blackbox_window_sec, max_records=blackbox_max_records
        ),
        blackbox_dir=resolved_blackbox_dir,
        perceiver=perceiver,
        map_id=resolved_map_id,
        lie_alert=_make_lie_alert(notifier),
        blind_alert=_make_blind_alert(notifier),
        manual_pause_probe=pause_probe,
        manual_dump_probe=hotkeys.consume_snapshot_request if hotkeys is not None else None,
        periodic_dump_interval_sec=periodic_interval,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MapleStory 单机自动化实机入口",
        epilog=(
            "热键：F9 暂停/恢复、F10 优雅退出、F11 手动抓拍黑匣子、F12 瞬时急停；"
            "若游戏以管理员权限运行，本程序也必须用「管理员身份」启动终端，"
            "否则 Windows 会拦截全局热键读取。"
        ),
    )
    parser.add_argument("--window-title", default=DEFAULT_WINDOW_TITLE, help="游戏窗口标题关键词")
    parser.add_argument("--serial-port", default=None, help="Leonardo 串口，如 COM3")
    parser.add_argument(
        "--model",
        default=None,
        help="YOLO 模型路径；不传则自动探测 models/best.pt",
    )
    parser.add_argument(
        "--template-dir",
        default=None,
        help="怪物截图模板目录（png/jpg/bmp）；不传则自动探测 models/templates/",
    )
    parser.add_argument(
        "--map",
        default=None,
        help="地图 JSON 路径（含拓扑与标定，可选 minimap_image 滚动小地图）",
    )
    parser.add_argument("--lie-template", default=None, help="可选测谎弹窗模板图路径")
    parser.add_argument(
        "--blackbox-dir",
        default=None,
        help="黑匣子导出目录；不传则自动放在 <--log-dir>/blackbox",
    )
    parser.add_argument("--log-dir", default=DEFAULT_LOG_DIR, help="日志根目录（默认 logs）")
    parser.add_argument(
        "--blackbox-interval",
        type=float,
        default=DEFAULT_BLACKBOX_INTERVAL_SEC,
        help="黑匣子定时落盘间隔秒数，0 表示关闭（默认 300）",
    )
    parser.add_argument(
        "--log-retention-days",
        type=int,
        default=DEFAULT_LOG_RETENTION_DAYS,
        help="按小时切分日志保留天数（默认 3）",
    )
    parser.add_argument("--mode", choices=VALID_MODES, default="standard", help="配置预设")
    parser.add_argument("--dry-run", action="store_true", help="安全演练：不发送真实键鼠")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    configure_logging(args.log_dir, args.log_retention_days)
    if not args.dry_run and not args.serial_port:
        parser.error("实机模式必须提供 --serial-port，或改用 --dry-run")

    accessible, hint = check_hotkey_accessibility()
    if not accessible:
        logger.warning(hint)

    holder: dict[str, BotRunner] = {}

    def _estop() -> None:
        """F12 瞬时急停：不等待当前帧，立刻全释放并停止主循环。"""
        runner = holder.get("runner")
        if runner is None:
            logger.error("F12 急停早于运行器初始化，无法立即全释放")
            return
        logger.error("收到 F12 瞬时急停，立即全释放并停止主循环")
        try:
            runner._backend.release_all()
        except Exception:  # 硬件边界失败必须上报，且仍要停止主循环
            logger.exception("F12 急停全释放失败")
        runner.stop()

    hotkeys = HotkeyToggle(on_estop=_estop)

    def _pause_probe() -> bool:
        paused = hotkeys.poll()
        if hotkeys.is_exit_requested():
            runner = holder.get("runner")
            if runner is not None:
                logger.warning("收到 F10 退出热键，开始优雅停止")
                runner.stop()
        return paused

    runner = build_runner(
        window_title=args.window_title,
        serial_port=args.serial_port,
        model_path=args.model,
        template_dir=args.template_dir,
        lie_template_path=args.lie_template,
        map_path=args.map,
        blackbox_dir=args.blackbox_dir,
        log_dir=args.log_dir,
        blackbox_interval_sec=args.blackbox_interval,
        mode=args.mode,
        dry_run=args.dry_run,
        hotkeys=hotkeys,
        manual_pause_probe=_pause_probe,
    )
    holder["runner"] = runner

    previous_handlers: dict[int, object] = {}

    def _handle_signal(signum, _frame) -> None:
        logger.warning("收到信号 %s，开始优雅停止", signum)
        runner.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.signal(sig, _handle_signal)

    try:
        hotkeys.start_monitor(0.01)
        runner.run(step_interval_sec=DEFAULT_STEP_INTERVAL_SEC)
        logger.info("主循环已退出，按键已全释放、串口与抓屏已关闭")
        return 0
    finally:
        hotkeys.stop_monitor()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
