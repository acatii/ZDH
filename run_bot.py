"""单机实机总装入口：把采集、感知、裁决、执行、看门狗与热键串成可运行程序。

用法示例：
    python run_bot.py --window-title "MapleStory" --serial-port COM3 --mode standard
    python run_bot.py --dry-run            # 安全演练：不发送任何真实键鼠

本文件只做装配与进程生命周期管理，不含任何业务决策逻辑。
"""

from __future__ import annotations

import argparse
import logging
import random
import signal
import sys
from collections.abc import Callable
from pathlib import Path

from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import FrameSource
from capture.window_source import WindowFrameSource
from config.bot_config import BotConfig
from config.skill_profile import AttackKind, AttackSkillSpec, JobSkillProfile
from executor.executor import Executor
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import LeonardoSerialBackend
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import WhiteFrameDetector, YellowDotTracker
from perception.target_detector import HybridTargetDetector, LieBannerProbe
from runtime.alerts import DesktopAlertNotifier
from runtime.blackbox import BlackboxRecorder
from runtime.hotkeys import HotkeyToggle
from runtime.runner import BotRunner, PerceptionAdapter
from runtime.watchdog import SafetyWatchdog
from spatial.topology import MapTopology

logger = logging.getLogger("run_bot")

DEFAULT_WINDOW_TITLE = "MapleStory"
DEFAULT_BLACKBOX_DIR = "logs/blackbox"
DEFAULT_MAP_ID = "default"
DEFAULT_STEP_INTERVAL_SEC = 0.03
VALID_MODES = ("standard", "advanced")


class MinimapTracker:
    """组合白框定位与黄点追踪，暴露 detect/update 供 DefaultPerceptionAdapter 串联。"""

    def __init__(self) -> None:
        self._frame_detector = WhiteFrameDetector()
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


def build_runner(
    *,
    window_title: str = DEFAULT_WINDOW_TITLE,
    serial_port: str | None = None,
    model_path: str | Path | None = None,
    lie_template_path: str | Path | None = None,
    blackbox_dir: str | Path = DEFAULT_BLACKBOX_DIR,
    mode: str = "standard",
    dry_run: bool = False,
    map_id: str = DEFAULT_MAP_ID,
    skills: JobSkillProfile | None = None,
    topology: MapTopology | None = None,
    hotkeys: HotkeyToggle | None = None,
    manual_pause_probe: Callable[[], bool] | None = None,
    frame_source: FrameSource | None = None,
    perceiver: PerceptionAdapter | None = None,
    alert_notifier: DesktopAlertNotifier | None = None,
    hp_roi: tuple[int, int, int, int] | None = None,
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
    mp_roi: tuple[int, int, int, int] | None = None,
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
) -> BotRunner:
    """按参数装配完整 BotRunner；dry_run 时使用 MockInputBackend 不触碰真实键鼠。"""
    if mode not in VALID_MODES:
        raise ValueError(f"未知模式：{mode}，可选 {VALID_MODES}")

    profile = skills if skills is not None else _default_skills()
    topo = topology if topology is not None else MapTopology.from_dict(_default_topology_data(map_id))
    config = (
        BotConfig.standard(map_id, profile)
        if mode == "standard"
        else BotConfig.advanced(map_id, profile)
    )

    if dry_run:
        backend: InputBackend = MockInputBackend()
    else:
        if not serial_port:
            raise ValueError("实机模式必须提供串口（--serial-port），或改用 --dry-run")
        backend = LeonardoSerialBackend(serial_port)

    source = frame_source if frame_source is not None else WindowFrameSource(window_title=window_title)
    locator = KinematicsFusionLocator()
    tracker = MinimapTracker()

    detector = HybridTargetDetector(model_path=model_path) if model_path is not None else None
    lie_probe = (
        LieBannerProbe(template_path=lie_template_path)
        if lie_template_path is not None
        else None
    )
    notifier = alert_notifier if alert_notifier is not None else DesktopAlertNotifier()

    if perceiver is None:
        if hp_roi is None:
            logger.warning("未配置血蓝 ROI，血量/蓝量将保持默认值，请按分辨率补充配置")
        perceiver = DefaultPerceptionAdapter(
            tracker=tracker,
            bars=None,
            locator=locator,
            map_id=map_id,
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

    return BotRunner(
        frame_source=source,
        tracker=tracker,
        bars=None,
        locator=locator,
        arbiter=arbiter,
        executor=executor,
        backend=backend,
        watchdog=watchdog,
        blackbox=BlackboxRecorder(),
        blackbox_dir=blackbox_dir,
        perceiver=perceiver,
        map_id=map_id,
        lie_alert=_make_lie_alert(notifier),
        manual_pause_probe=pause_probe,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MapleStory 单机自动化实机入口")
    parser.add_argument("--window-title", default=DEFAULT_WINDOW_TITLE, help="游戏窗口标题关键词")
    parser.add_argument("--serial-port", default=None, help="Leonardo 串口，如 COM3")
    parser.add_argument("--model", default=None, help="可选 YOLO 模型路径")
    parser.add_argument("--lie-template", default=None, help="可选测谎弹窗模板图路径")
    parser.add_argument("--blackbox-dir", default=DEFAULT_BLACKBOX_DIR, help="黑匣子导出目录")
    parser.add_argument("--mode", choices=VALID_MODES, default="standard", help="配置预设")
    parser.add_argument("--dry-run", action="store_true", help="安全演练：不发送真实键鼠")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if not args.dry_run and not args.serial_port:
        parser.error("实机模式必须提供 --serial-port，或改用 --dry-run")

    hotkeys = HotkeyToggle()
    holder: dict[str, BotRunner] = {}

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
        lie_template_path=args.lie_template,
        blackbox_dir=args.blackbox_dir,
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
        runner.run(step_interval_sec=DEFAULT_STEP_INTERVAL_SEC)
        logger.info("主循环已退出，按键已全释放、串口与抓屏已关闭")
        return 0
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
