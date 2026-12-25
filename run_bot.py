"""单机实机总装入口：把采集、感知、裁决、执行、看门狗与热键串成可运行程序。

用法示例：
    python run_bot.py --window-title "MapleStory" --serial-port COM3 --mode standard
    python run_bot.py --dry-run            # 安全演练：不发送任何真实键鼠
    python run_bot.py --config-ui          # 打开五步可视化配置页
    python run_bot.py --version            # 打印版本号后退出
    python run_bot.py --offline            # 离线自检（不连接游戏/控制板）后退出

配置加载优先级（从高到低）：
    1. 命令行显式参数（--window-title / --serial-port / --hp-roi 等）；
    2. --config 指定的配置文件（提供后不再加载 config/user_config.json）；
    3. config/user_config.json（python run_bot.py --config-ui 生成）；
    4. 内置默认值 / config/default_bot.json。
    非技术用户配置步骤见 docs/config_ui.md。

血蓝配置（血量未知会触发 P0 停手，必须先配置）：
    默认自动加载 config/default_bot.json（1280x720 预设）；
    也可用 --hp-roi x,y,w,h --hp-hsv h,s,v,h,s,v 与 --mp-roi/--mp-hsv 覆盖，
    或 --config 指定自己的统一配置文件（含 vitals 与 detect_interval）。
    若血条读不到，日志会给出可照抄的校准命令，而不是静默急停。

识别器加载优先级：
    1. --model 指定的 YOLO 模型，或自动探测 models/best.pt；
    2. 否则自动探测 models/templates/（或用 --template-dir 指定）内的怪物截图，
       降级启用模板匹配，仅支持基础打怪；
    3. 两者都没有时不会主动攻击，日志会给出醒目警告。
    把模型放到 models/best.pt，或把怪物截图（png/jpg/bmp）放到 models/templates/ 即可。

档案默认路径（缺失时给中文提示并安全降级，不会静默用猜测值）：
    config/physics_profile.json  物理参数（tools/calibrate_physics.py --write 生成）
    config/skills/warrior.json   技能射程/锁定/恢复（未实测项标「待实机标定」）
    maps/default_map.json        平台/绳子/传送门骨架（未实机标定坐标已显式标注）
    标定步骤见 docs/calibration_guide.md。

固件版本：
    连接 Leonardo 后自动发送 V 查询并校验最低版本；
    --firmware-policy warn（默认，告警并降级兼容）或 block（全释放+硬锁输入），
    刷机与真机验证方法见 docs/firmware_flashing.md。

热键：
    F9  暂停 / 恢复挂机（物理急停锁存时按 F9 解除并恢复）
    F10 优雅退出（收尾释放所有按键）
    F12 瞬时急停：调用 BotRunner.request_estop()，立即全释放并停止主循环
    F11 手动抓拍黑匣子

⚠️ 权限提醒：若游戏是以「管理员身份」启动的，本程序也必须用管理员身份打开终端运行，
否则 Windows 会拦截读取全局热键（F9/F10/F11/F12），按了也没反应。

本文件只做装配与进程生命周期管理，不含任何业务决策逻辑。
"""

from __future__ import annotations

import argparse
import atexit
import json
import logging
import random
import signal
import sys
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from arbiter.arbiter import Arbiter, ArbiterContext
from capture.source import FrameSource
from capture.threaded_source import ThreadedFrameSource
from capture.window_source import WindowFocusGuard, WindowFrameSource
from config.bot_config import BotConfig
from config.physics_profile import (
    DEFAULT_PHYSICS_PATH,
    PhysicsProfile,
    load_physics_profile,
)
from config.skill_profile import (
    DEFAULT_SKILL_PATH,
    SKILL_STATUS_MEASURED,
    AttackKind,
    AttackSkillSpec,
    JobSkillProfile,
    load_job_profile,
)
from config.user_config import (
    DEFAULT_USER_CONFIG_PATH,
    UserConfig,
    is_user_config_mapping,
    load_user_config,
    read_config_mapping,
)
from config.vitals import (
    DEFAULT_VITALS,
    VitalsProfile,
    parse_hsv_range,
    parse_roi,
)
from core.contracts import DetectionBox, FramePacket
from core.version import APP_VERSION, version_text
from executor.executor import Executor
from hardware.backend import InputBackend, MockInputBackend
from hardware.leonardo_serial import (
    FIRMWARE_MIN_VERSION,
    FIRMWARE_POLICIES,
    FIRMWARE_POLICY_WARN,
    LeonardoSerialBackend,
    format_firmware_version,
)
from perception.kinematics_fusion import KinematicsFusionLocator
from perception.minimap import (
    MinimapScrollTracker,
    WhiteFrameDetector,
    YellowDotTracker,
)
from perception.target_detector import (
    AsyncTargetDetector,
    DEFAULT_ASYNC_RESULT_TTL_SEC,
    DetectorConfig,
    HybridTargetDetector,
    LieBannerProbe,
    TemplateTargetDetector,
)
from runtime.alerts import DesktopAlertNotifier
from runtime.blackbox import BlackboxRecorder
from runtime.hotkeys import HotkeyToggle, check_hotkey_accessibility
from runtime.paths import ensure_workdir, resolve_resource
from runtime.runner import BotRunner, DefaultPerceptionAdapter, PerceptionAdapter
from runtime.watchdog import SafetyWatchdog
from spatial.calibration import CalibrationProfile, MinimapCalibrator
from spatial.memory import MapExperienceMemory
from spatial.motion_memory import DEFAULT_MOTION_MEMORY_PATH, MotionPriorMemory
from spatial.topology import ConnectivityReport, MapTopology, apply_override
from spatial.tour_route_cache import TourRouteCache
from spatial.ws_map_import import DEFAULT_WS_ROOT

logger = logging.getLogger("run_bot")

DEFAULT_WINDOW_TITLE = "MapleStory"
DEFAULT_LOG_DIR = "logs"
DEFAULT_BLACKBOX_DIR = "logs/blackbox"
DEFAULT_BLACKBOX_INTERVAL_SEC = 300.0
DEFAULT_LOG_RETENTION_DAYS = 3
DEFAULT_MAP_ID = "default"
DEFAULT_MODEL_PATH = Path("models/best.pt")
DEFAULT_TEMPLATE_DIR = Path("models/templates")
DEFAULT_CONFIG_PATH = Path("config/default_bot.json")
DEFAULT_MAP_PATH = Path("maps/default_map.json")
DEFAULT_MAP_OVERRIDE_NAME = "map_override.json"
VALID_MODES = ("standard", "advanced")


TargetDetectorFn = Callable[[FramePacket], tuple[DetectionBox, ...]]


@dataclass(frozen=True, slots=True)
class LaunchOptions:
    """启动参数解析结果：把「命令行 / --config / 配置页文件 / 内置默认」合成一份。"""

    window_title: str
    serial_port: str | None
    map_path: str | None
    skill_path: str | None
    config_path: str | None
    vitals: VitalsProfile | None
    hp_roi: tuple[int, int, int, int] | None
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None
    mp_roi: tuple[int, int, int, int] | None
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None
    detect_interval: int | None
    safety_overrides: dict[str, float] | None
    user_config: UserConfig | None = None


def load_effective_user_config(
    cli_config: str | Path | None = None,
    *,
    default_path: str | Path = DEFAULT_USER_CONFIG_PATH,
) -> UserConfig | None:
    """读取配置页文件：--config 是配置页格式时优先，否则回落到默认 user_config.json。

    返回 None 表示 --config 是旧版统一配置（只含 vitals/detect_interval），
    或本机还没有配置页文件；调用方继续沿用既有默认逻辑。
    """
    if cli_config is not None:
        path = Path(cli_config)
        if not path.is_file():
            return None  # 不存在时交给 build_runner 统一报错，避免重复中文提示
        data = read_config_mapping(path, label="配置文件")
        if not is_user_config_mapping(data):
            return None
        return UserConfig.from_mapping(data, label=str(path))
    return load_user_config(default_path)


def resolve_launch_options(
    *,
    window_title: str | None = None,
    serial_port: str | None = None,
    map_path: str | None = None,
    skill_path: str | None = None,
    config_path: str | None = None,
    hp_roi: tuple[int, int, int, int] | None = None,
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
    mp_roi: tuple[int, int, int, int] | None = None,
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None = None,
    detect_interval: int | None = None,
    user_config_path: str | Path = DEFAULT_USER_CONFIG_PATH,
) -> LaunchOptions:
    """按「命令行 > --config > config/user_config.json > 内置默认」解析启动参数。

    血蓝按字段级合并：命令行给出的 hp/mp 覆盖配置页对应项，未给出的沿用配置页。
    """
    user = load_effective_user_config(config_path, default_path=user_config_path)
    if user is not None:
        merged_vitals, _source = _resolve_vitals(
            hp_roi=hp_roi,
            hp_hsv_range=hp_hsv_range,
            mp_roi=mp_roi,
            mp_hsv_range=mp_hsv_range,
            file_vitals=user.vitals,
            file_label=str(user_config_path),
        )
        effective_vitals = merged_vitals
        resolved_hp_roi = resolved_hp_hsv = resolved_mp_roi = resolved_mp_hsv = None
        resolved_config_path = None
    else:
        effective_vitals = None
        resolved_hp_roi, resolved_hp_hsv = hp_roi, hp_hsv_range
        resolved_mp_roi, resolved_mp_hsv = mp_roi, mp_hsv_range
        resolved_config_path = config_path

    return LaunchOptions(
        window_title=(
            window_title
            or (user.window_title if user is not None else None)
            or DEFAULT_WINDOW_TITLE
        ),
        serial_port=(
            serial_port
            or (user.serial_port if user is not None and user.serial_port else None)
        ),
        map_path=(map_path or (user.map_path if user is not None else None)),
        skill_path=(skill_path or (user.skill_path if user is not None else None)),
        config_path=resolved_config_path,
        vitals=effective_vitals,
        hp_roi=resolved_hp_roi,
        hp_hsv_range=resolved_hp_hsv,
        mp_roi=resolved_mp_roi,
        mp_hsv_range=resolved_mp_hsv,
        detect_interval=(
            detect_interval
            if detect_interval is not None
            else (user.detect_interval if user is not None else None)
        ),
        safety_overrides=user.safety_overrides() if user is not None else None,
        user_config=user,
    )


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

    def update(self, frame, roi=None, bg_delta=None):
        return self._dot_tracker.update(frame, roi=roi, bg_delta=bg_delta)

    def reset_dot(self) -> None:
        """传送门过图后玩家黄点位置会瞬移，清空旧模板让下一帧全局重新锁定。"""
        self._dot_tracker.reset()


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


def _make_estop_alert(notifier: DesktopAlertNotifier) -> Callable[[str], None]:
    def alert(message: str) -> None:
        notifier.notify("MapleBot 急停", message)

    return alert


class PhysicalEstopRelay:
    """把控制板 E:physical_estop 回话转成 BotRunner.request_estop。

    读线程可能在运行器装配完成前就收到急停，这里先缓存 pending，等 bind 后补发，
    既不丢事件，也不让读线程触碰主循环私有状态。
    """

    def __init__(self, hotkeys: HotkeyToggle | None = None) -> None:
        self._lock = threading.Lock()
        self._hotkeys = hotkeys
        self._runner: BotRunner | None = None
        self._pending: str | None = None

    def bind(self, runner: BotRunner) -> None:
        with self._lock:
            self._runner = runner
            pending = self._pending
            self._pending = None
        if pending is not None:
            logger.warning("物理急停在运行器就绪前到达，补发锁存：%s", pending)
            self._dispatch(runner, pending)

    def __call__(self, line: str) -> None:
        message = str(line)
        with self._lock:
            runner = self._runner
            if runner is None:
                self._pending = message
                logger.error("物理急停早于运行器就绪，已缓存待补发：%s", message)
                return
        self._dispatch(runner, message)

    def _dispatch(self, runner: BotRunner, line: str) -> None:
        hotkeys = self._hotkeys
        if hotkeys is not None:
            # 强制进入暂停态，使下一次 F9 成为明确的恢复上升沿
            hotkeys.force_pause()
        logger.error("收到控制板物理急停回话：%s，立即锁存并全释放", line)
        runner.request_estop(f"物理急停：{line}")


def _load_bot_config(path: str | Path) -> dict:
    """读取旧版统一配置 JSON；路径缺失或结构非法一律显式报错。"""
    config_path = Path(path)
    data = read_config_mapping(config_path, label="配置文件")
    unknown = sorted(set(data) - {"vitals", "detect_interval"})
    if unknown:
        raise ValueError(
            f"配置文件含未知字段：{unknown}（旧版配置只支持 vitals/detect_interval；"
            "配置页文件请用 --config-ui 生成）"
        )
    return data


def _load_runtime_config(path: str | Path) -> tuple[dict, UserConfig | None]:
    """读取运行配置：自动识别配置页格式与旧版统一格式。"""
    config_path = Path(path)
    data = read_config_mapping(config_path, label="配置文件")
    if is_user_config_mapping(data):
        user_config = UserConfig.from_mapping(data, label=str(config_path))
        return (
            {
                "vitals": user_config.vitals.to_mapping(),
                "detect_interval": user_config.detect_interval,
            },
            user_config,
        )
    return _load_bot_config(config_path), None


def _resolve_vitals(
    *,
    hp_roi: tuple[int, int, int, int] | None,
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None,
    mp_roi: tuple[int, int, int, int] | None,
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None,
    file_vitals: VitalsProfile | None,
    file_label: str | None,
) -> tuple[VitalsProfile, str]:
    """按「命令行 > 配置文件 > 内置预设」合并血蓝配置；半套参数显式报错。"""
    if (hp_roi is None) != (hp_hsv_range is None):
        raise ValueError("--hp-roi 与 --hp-hsv 必须同时提供")
    if (mp_roi is None) != (mp_hsv_range is None):
        raise ValueError("--mp-roi 与 --mp-hsv 必须同时提供")

    base = file_vitals if file_vitals is not None else DEFAULT_VITALS
    from_cli = any(
        value is not None
        for value in (hp_roi, hp_hsv_range, mp_roi, mp_hsv_range)
    )
    if from_cli:
        source = "命令行参数"
    elif file_vitals is not None:
        source = f"配置文件 {file_label}"
    else:
        source = "内置 1280x720 预设"
    return (
        VitalsProfile(
            hp_roi=hp_roi if hp_roi is not None else base.hp_roi,
            hp_hsv_range=hp_hsv_range if hp_hsv_range is not None else base.hp_hsv_range,
            mp_roi=mp_roi if mp_roi is not None else base.mp_roi,
            mp_hsv_range=mp_hsv_range if mp_hsv_range is not None else base.mp_hsv_range,
        ),
        source,
    )


def _resolve_detect_interval(
    detect_interval: int | None, config_data: dict
) -> int:
    """解析怪框推理间隔：命令行优先，其次配置文件，最后默认 1。"""
    value: object = detect_interval
    if value is None:
        value = config_data.get("detect_interval", 1)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"detect_interval 必须是整数：{value!r}")
    if value < 1:
        raise ValueError(f"detect_interval 必须 >= 1：{value}")
    return int(value)


def _spawn_world_position(topology: MapTopology) -> tuple[float, float, str] | None:
    """出生平台中心 (x, y, node_id)：运动学定位必须以它为起点才能对上地图坐标。"""
    nodes = list(topology.nodes)
    if not nodes:
        return None
    spawns = [node for node in nodes if getattr(node, "spawn", False)]
    node = spawns[0] if spawns else max(nodes, key=lambda item: (item.y, item.node_id))
    return ((node.x_min + node.x_max) / 2.0, float(node.y), node.node_id)


def _relabel_template_boxes(
    infer: Callable[[Any], list[DetectionBox]],
) -> Callable[[Any], list[DetectionBox]]:
    """把模板识别的标签改成裁决层认识的类名。

    模板标签是「文件夹/文件名」：
    - player 文件夹（角色截图）→ 保留成 player，用作把怪框换算成世界坐标的锚点；
    - 其余（怪物截图）→ 统一成 monster，裁决层只认 monster/mob/target/enemy，
      不映射的话识别结果会全部被丢掉，表现为「有怪但永远不打」。
    """

    def wrapped(image: Any) -> list[DetectionBox]:
        boxes: list[DetectionBox] = []
        for box in infer(image):
            is_player = box.label.split("/", 1)[0].lower().startswith("player")
            boxes.append(replace(box, label="player" if is_player else "monster"))
        return boxes

    return wrapped


class _CombinedTargetDetector:
    """把「玩家名字锚点快线程」与「怪物慢扫描后台线程」合并成主循环可调用的识别器。

    关键：玩家框在每次主循环调用时实时读取（最多 ~80ms 旧），不会跟着怪物全屏
    慢扫描的结果一起保鲜过期，从而保证移动中玩家锚点仍然准确。
    """

    def __init__(
        self,
        monster: AsyncTargetDetector,
        player: AsyncTargetDetector | None = None,
    ) -> None:
        self._monster = monster
        self._player = player

    def __call__(self, frame: FramePacket) -> tuple[DetectionBox, ...]:
        player_boxes = self._player(frame) if self._player is not None else ()
        monster_boxes = self._monster(frame)
        return (*player_boxes, *monster_boxes)

    def close(self) -> None:
        self._monster.close()
        if self._player is not None:
            self._player.close()


def _resolve_target_detector(
    *,
    model_path: str | Path | None,
    template_dir: str | Path | None,
    target_detector: TargetDetectorFn | None,
    has_external_perceiver: bool,
    detector_config: DetectorConfig | None = None,
    map_mobs: Collection[str] | None = None,
) -> TargetDetectorFn | None:
    """按「显式/默认模型 → 模板降级 → 无识别器」优先级解析怪框识别器。"""
    if target_detector is not None:
        logger.debug("使用外部注入的怪框识别器，detect_interval 由外部实现自行控制")
        return target_detector

    detector: TargetDetectorFn | None = None
    if model_path is not None:
        detector = HybridTargetDetector(config=detector_config, model_path=model_path)
    else:
        default_model = resolve_resource(DEFAULT_MODEL_PATH)
        if default_model is not None:
            logger.info("自动加载默认 YOLO 模型：%s", default_model)
            detector = HybridTargetDetector(config=detector_config, model_path=default_model)
    if detector is not None:
        return detector

    resolved_templates = Path(template_dir) if template_dir is not None else DEFAULT_TEMPLATE_DIR
    template_search = (
        Path(template_dir) if template_dir is not None else resolve_resource(DEFAULT_TEMPLATE_DIR)
    )
    if template_search is not None and template_search.is_dir():
        # 启用全部动画帧，否则怪物换帧就会漏检；只保留本地图 mobs 分组以控制耗时
        template_detector = TemplateTargetDetector(
            template_dir=template_search,
            max_per_folder=99,
            allowed_groups=map_mobs,
            include_player=False,  # 玩家名字锚点由单独的快速异步检测器负责，避免跟着怪物慢扫描一起过期
        )
        if template_detector.has_templates:
            logger.warning(
                "未指定 YOLO 模型，已降级启用模板识别（目录：%s，%d 个模板，地图怪物=%s），仅支持基础打怪",
                template_search,
                len(template_detector.labels),
                ",".join(sorted(map_mobs)) if map_mobs else "未过滤",
            )
            return HybridTargetDetector(
                config=detector_config, infer_fn=_relabel_template_boxes(template_detector)
            )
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


def _load_map_override(override_path: str | Path) -> dict:
    """读取 map_override.json；文件缺失或格式非法显式报错。"""
    path = Path(override_path)
    if not path.is_file():
        raise ValueError(f"map_override 文件不存在：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"map_override JSON 解析失败：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"map_override JSON 顶层必须是对象：{path}")
    return data


def _apply_default_override_if_present(
    map_data: dict, map_path: str | Path, override_path: str | Path | None
) -> tuple[dict, Path | None]:
    """按显式路径或地图同目录的 map_override.json 叠加覆写；不存在则跳过。"""
    if override_path is not None:
        resolved = Path(override_path)
        logger.info("叠加地图覆写：%s", resolved)
        return apply_override(map_data, _load_map_override(resolved), label=str(resolved)), resolved
    sibling = Path(map_path).resolve().parent / DEFAULT_MAP_OVERRIDE_NAME
    if not sibling.is_file():
        return map_data, None
    logger.info("叠加地图覆写：%s", sibling)
    return apply_override(map_data, _load_map_override(sibling), label=str(sibling)), sibling


def _parse_bounds(raw: object) -> tuple[float, float, float, float] | None:
    """解析 [min_x, min_y, max_x, max_y]；长度/类型/大小关系非法返回 None。"""
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        min_x, min_y, max_x, max_y = (float(value) for value in raw)
    except (TypeError, ValueError):
        return None
    if max_x <= min_x or max_y <= min_y:
        return None
    return (min_x, min_y, max_x, max_y)


def _resolve_camera_bounds(
    map_data: object,
    calibrator: MinimapCalibrator | None,
    topology: MapTopology | None,
) -> tuple[float, float, float, float] | None:
    """镜头夹取边界优先级：解包 VR 边界 > 标定 bounds > 拓扑节点包围盒。

    客户端限制镜头移动用的是地图 info 的 VRLeft/VRTop/VRRight/VRBottom，
    与 miniMap.width/height 换算出的小地图世界范围并不相同；必须优先用 VR。
    """
    if isinstance(map_data, dict):
        raw = map_data.get("camera_bounds")
        parsed = _parse_bounds(raw)
        if parsed is not None:
            return parsed
        if raw is not None:
            logger.warning("地图 camera_bounds 非法，已忽略并回退标定边界：%r", raw)
    if calibrator is not None and calibrator.profile.bounds is not None:
        return calibrator.profile.bounds
    if topology is not None:
        return _topology_bounds(topology)
    return None


def _topology_bounds(topology: MapTopology) -> tuple[float, float, float, float] | None:
    """从拓扑节点推算地图边界，供没有标定档案时兜底镜头夹取换算。"""
    nodes = list(topology.nodes)
    if not nodes:
        return None
    min_x = min(node.x_min for node in nodes)
    max_x = max(node.x_max for node in nodes)
    min_y = min(node.y_min if node.y_min is not None else node.y for node in nodes)
    max_y = max(node.y_max if node.y_max is not None else node.y for node in nodes)
    if max_x <= min_x or max_y <= min_y:
        return None
    return (min_x, min_y, max_x, max_y)


def _enforce_map_connectivity(topology: MapTopology, map_label: str) -> ConnectivityReport:
    """启动时连通性自检：ERROR 阻断启动并给中文修复提示，WARNING 全部落日志。"""
    report = topology.validate_connectivity()
    for issue in report.warnings:
        logger.warning("地图连通性 WARNING [%s]：%s", issue.code, issue.message)
    if report.ok:
        logger.info(
            "地图 %s 连通性自检通过：%d 个平台/强连通分量 %d 个，锚点 %s",
            map_label,
            len(topology.nodes),
            len(report.sccs),
            report.spawn_node_id,
        )
        return report
    details = "\n".join(
        f"  - [{issue.level}] {issue.code}：{issue.message}" for issue in report.errors
    )
    raise ValueError(
        f"地图 {map_label} 连通性自检失败（{len(report.errors)} 个 ERROR）：\n{details}\n"
        f"修复办法：运行 python tools/map_check.py {map_label} 定位缺失的爬绳/跳跃/传送边，"
        "改地图 JSON 或写入 maps/map_override.json（可用 maps/map_override.example.json 起步）"
    )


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
            marker_offset_x=float(data.get("marker_offset_x", 0.0)),
            marker_offset_y=float(data.get("marker_offset_y", 0.0)),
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
        logger.warning(
            "地图未附带完整小地图美术资源（minimap_image 缺失）：滚动小地图配准已关闭，"
            "滚动/切图后会丢失定位；请用 python tools/calibrate_map.py 生成小地图 PNG，"
            "并在地图 JSON 中填写 minimap_image"
        )
        return None
    candidates = [Path(map_path).resolve().parent / raw, Path(raw)]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        image = cv2.imread(str(candidate), cv2.IMREAD_UNCHANGED)
        if image is None:
            logger.error("完整小地图图片读取失败：%s", candidate)
            return None
        if image.ndim == 2:
            image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
        elif image.ndim == 3 and image.shape[2] == 4:
            # 带透明通道的小地图需先合成到游戏小地图暗色背景上：
            # 直接丢掉 alpha 会把 69% 透明区读成纯黑，滚动配准相关系数被拉低到阈值以下。
            alpha = image[:, :, 3:4].astype(np.float32) / 255.0
            background = np.array([46.0, 56.0, 36.0], dtype=np.float32)  # BGR 暗绿
            image = (
                image[:, :, :3].astype(np.float32) * alpha + background * (1.0 - alpha)
            ).astype(np.uint8)
        elif image.ndim == 3 and image.shape[2] == 3:
            pass
        else:
            logger.error("完整小地图图片通道数不支持：%s shape=%s", candidate, image.shape)
            return None
        return MinimapScrollTracker(image)
    logger.warning("地图配置的 minimap_image 不存在：%s", raw)
    return None


@dataclass(frozen=True, slots=True)
class _PerceptionChain:
    """感知链装配结果：主循环需要的定位器、小地图追踪器与感知适配器。"""

    tracker: MinimapTracker
    locator: KinematicsFusionLocator
    perceiver: PerceptionAdapter


def _build_perception_chain(
    *,
    topo: MapTopology,
    map_id: str,
    map_path: Path,
    map_data: dict | None,
    minimap_roi: tuple[int, int, int, int] | None,
    model_path: str | Path | None,
    template_dir: str | Path | None,
    target_detector: TargetDetectorFn | None,
    perceiver: PerceptionAdapter | None,
    detect_interval: int,
    vitals: VitalsProfile,
    vitals_source: str,
    physics: PhysicsProfile,
    lie_template_path: str | Path | None,
    notifier: DesktopAlertNotifier,
) -> _PerceptionChain:
    """装配「抓屏之后、裁决之前」的整条感知链：定位、血蓝、小地图几何、怪框识别。"""
    locator = KinematicsFusionLocator()
    spawn_anchor = _spawn_world_position(topo)
    if spawn_anchor is not None:
        # 运动学定位默认从 (0,0) 起步，而地图坐标是按平台给出的；不对齐到出生平台，
        # 裁决层永远判断不出「我站在哪个平台」，实测表现为有怪也只会原地待机。
        locator.reanchor(spawn_anchor[0], spawn_anchor[1])
        logger.info(
            "运动学定位起点已对齐到出生平台 %s（%.1f, %.1f）",
            spawn_anchor[2],
            spawn_anchor[0],
            spawn_anchor[1],
        )
    tracker = MinimapTracker(minimap_roi=minimap_roi)

    # 模板识别一次全屏约 1.5s（9 张模板 × 1280x720 带掩码匹配），塞进主循环必然触发硬超时。
    # 但只扫玩家身边 240x160 又看不到屏幕边缘的怪（实测怪在 x=1200）。
    # 解法：模板模式把识别整体挪到后台线程，且每次检测都做全屏扫描——
    # 主循环只投入最新帧、读取最新结果，永不等待（识别结果约 1.5s 刷新一次）。
    # 后台不能保留"中央凹扫空就清空结果"的调度，否则主循环会在有目标/无目标之间抖动。
    template_mode = model_path is None and resolve_resource(DEFAULT_MODEL_PATH) is None
    detector_config = (
        DetectorConfig(
            detect_interval=detect_interval,
            attention_enabled=not template_mode,
        )
        if detect_interval != 1 or template_mode
        else None
    )
    detector = _resolve_target_detector(
        model_path=model_path,
        template_dir=template_dir,
        target_detector=target_detector,
        has_external_perceiver=perceiver is not None,
        detector_config=detector_config,
        map_mobs=(
            tuple(str(item) for item in map_data.get("mobs") or ())
            if isinstance(map_data, dict)
            else None
        ),
    )
    if template_mode and target_detector is None and detector is not None:
        monster_async = AsyncTargetDetector(detector, name="monster-template-detector")
        atexit.register(monster_async.close)
        player_search = (
            Path(template_dir) if template_dir is not None else resolve_resource(DEFAULT_TEMPLATE_DIR)
        )
        player_async: AsyncTargetDetector | None = None
        if player_search is not None and player_search.is_dir():
            player_detector = TemplateTargetDetector(
                template_dir=player_search,
                max_per_folder=99,
                only_groups=("player",),
            )
            if player_detector.has_templates:
                player_relabel = _relabel_template_boxes(player_detector)

                def _player_infer(frame: FramePacket) -> tuple[DetectionBox, ...]:
                    return tuple(player_relabel(frame.image))

                player_async = AsyncTargetDetector(_player_infer, name="player-template-detector")
                atexit.register(player_async.close)

        if player_async is not None:
            combined = _CombinedTargetDetector(monster_async, player_async)
            atexit.register(combined.close)
            detector = combined
        else:
            detector = monster_async
        logger.info(
            "模板识别已切到后台线程：主循环不再等待识别；怪物全屏扫描保鲜 %.1fs，"
            "玩家名字锚点由独立快速线程实时更新（过期按无目标处理）",
            DEFAULT_ASYNC_RESULT_TTL_SEC,
        )
    lie_probe = (
        LieBannerProbe(template_path=lie_template_path)
        if lie_template_path is not None
        else None
    )

    calibrator: MinimapCalibrator | None = None
    scroll_tracker: MinimapScrollTracker | None = None
    if map_data is not None:
        calibrator = _build_calibrator(map_id, map_data.get("calibration"))
        scroll_tracker = _load_scroll_tracker(map_data, map_path)
        calibration_source = str(map_data.get("calibration_source") or "").strip()
        if calibrator is None:
            logger.warning(
                "⚠️ 地图 %s 未提供可用标定（calibration 缺失或非法）：小地图像素→世界坐标换算已关闭，"
                "只靠运动学推算；请用 python tools/calibrate_map.py 重新标定并写回地图 JSON",
                map_id,
            )
        elif calibration_source and calibration_source != "实测":
            logger.warning(
                "⚠️ 地图 %s 的标定来源为「%s」：平台/绳子/传送门坐标未实机标定，"
                "小地图内容尺寸不匹配时会触发脱图保护；请用 tools/calibrate_map.py 重新标定",
                map_id,
                calibration_source,
            )

    map_bounds = _resolve_camera_bounds(map_data, calibrator, topo)
    if map_bounds is None:
        logger.warning(
            "地图缺少边界信息（camera_bounds、calibration.bounds 与拓扑节点均不可用）："
            "玩家锚点兜底仍只能回退画面中心"
        )
    else:
        logger.info(
            "玩家锚点兜底已启用：镜头边界 %s（名字被遮挡时按镜头夹取推算屏幕位置）",
            map_bounds,
        )

    if perceiver is None:
        logger.info(
            "血蓝配置来源：%s；hp_roi=%s hp_hsv=%s mp_roi=%s mp_hsv=%s",
            vitals_source,
            vitals.hp_roi,
            vitals.hp_hsv_range,
            vitals.mp_roi,
            vitals.mp_hsv_range,
        )
        if vitals_source.startswith("内置"):
            logger.warning(
                "⚠️ 正在使用内置 1280x720 血蓝预设。若游戏分辨率/UI 缩放不同，"
                "血条会读取失败并停手；请用 --hp-roi x,y,w,h --hp-hsv h,s,v,h,s,v "
                "或 --config config/default_bot.json 校准"
            )
        perceiver = DefaultPerceptionAdapter(
            tracker=tracker,
            bars=None,
            locator=locator,
            map_id=map_id,
            calibrator=calibrator,
            scroll_tracker=scroll_tracker,
            hp_roi=vitals.hp_roi,
            hp_hsv_range=vitals.hp_hsv_range,
            mp_roi=vitals.mp_roi,
            mp_hsv_range=vitals.mp_hsv_range,
            target_detector=detector,
            lie_detect_probe=lie_probe,
            map_bounds=map_bounds,
            pixel_scale_x=physics.pixel_scale,
            pixel_scale_y=physics.pixel_scale,
            stand_check=lambda x, y: topo.locate_node(x, y, y_tolerance=24.0) is not None,
            # 小地图几何（白框/黄点/滚动配准）实测每帧 8ms 左右，串在主循环里会吃掉
            # 60fps 档一半的步长预算；这里交给后台视觉线程，主循环只读最新结果，
            # 并按结果自带的 captured_at 把坐标外推到 now（延迟补偿）。
            async_vision=True,
        )
    else:
        logger.info("使用外部注入感知适配器，跳过血蓝 ROI 注入")
    logger.info(
        "感知流水线：抓屏线程 → 视觉线程（小地图白框/黄点/滚动配准）→ 主循环（融合/裁决/执行）"
    )
    logger.info("怪框推理间隔 detect_interval=%d", detect_interval)
    return _PerceptionChain(tracker=tracker, locator=locator, perceiver=perceiver)


@dataclass(frozen=True, slots=True)
class _RunInputs:
    """命令行与配置文件解析后的运行输入：配置覆写、血蓝、地图与识别间隔。"""

    overrides: dict[str, Any]
    vitals: VitalsProfile
    vitals_source: str
    detect_interval: int
    map_data: dict | None
    map_id: str
    map_path: Path


def _resolve_run_inputs(
    *,
    config_path: str | Path | None,
    config_overrides: dict[str, Any] | None,
    hp_roi: tuple[int, int, int, int] | None,
    hp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None,
    mp_roi: tuple[int, int, int, int] | None,
    mp_hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]] | None,
    vitals: VitalsProfile | None,
    detect_interval: int | None,
    map_id: str,
    map_path: str | Path | None,
    map_override_path: str | Path | None,
    topology: MapTopology | None,
) -> _RunInputs:
    """解析配置文件、血蓝参数与地图文件；任一项非法都在这里显式报错，不猜默认值。"""
    if config_path is not None:
        resolved_config_path = Path(config_path)
    elif DEFAULT_USER_CONFIG_PATH.is_file():
        resolved_config_path = DEFAULT_USER_CONFIG_PATH
    else:
        resolved_config_path = DEFAULT_CONFIG_PATH

    config_data: dict = {}
    file_user_config: UserConfig | None = None
    if resolved_config_path.is_file():
        config_data, file_user_config = _load_runtime_config(resolved_config_path)
        logger.info(
            "已加载%s：%s",
            "配置页文件" if file_user_config is not None else "统一配置",
            resolved_config_path,
        )
    elif config_path is not None:
        raise ValueError(f"配置文件不存在：{resolved_config_path}")

    merged_overrides: dict[str, Any] = {}
    if file_user_config is not None:
        merged_overrides.update(file_user_config.safety_overrides())
        merged_overrides.update(file_user_config.performance_overrides())
    if config_overrides:
        merged_overrides.update(config_overrides)

    file_vitals: VitalsProfile | None = None
    raw_vitals = config_data.get("vitals")
    if raw_vitals is not None:
        file_vitals = VitalsProfile.from_mapping(raw_vitals)
    if vitals is not None:
        if any(
            value is not None
            for value in (hp_roi, hp_hsv_range, mp_roi, mp_hsv_range)
        ):
            raise ValueError("vitals 与 hp_roi/hp_hsv/mp_roi/mp_hsv 不可同时提供")
        effective_vitals, vitals_source = vitals, "显式 VitalsProfile"
    else:
        effective_vitals, vitals_source = _resolve_vitals(
            hp_roi=hp_roi,
            hp_hsv_range=hp_hsv_range,
            mp_roi=mp_roi,
            mp_hsv_range=mp_hsv_range,
            file_vitals=file_vitals,
            file_label=str(resolved_config_path),
        )
    resolved_detect_interval = _resolve_detect_interval(detect_interval, config_data)

    resolved_map_path = Path(map_path) if map_path is not None else DEFAULT_MAP_PATH
    map_data = _load_map_data(resolved_map_path) if map_path is not None else None
    if map_data is None and topology is None:
        if resolved_map_path.is_file():
            map_data = _load_map_data(resolved_map_path)
            logger.info("已加载默认地图：%s", resolved_map_path)
        else:
            logger.warning(
                "⚠️ 默认地图不存在：%s，已降级为单平台占位地图（0~1000），不会爬绳或换层！"
                "请先用 tools/calibrate_map.py 标定并放到该路径，或用 --map 指定真实地图",
                resolved_map_path,
            )
    resolved_map_id = map_id
    if map_data is not None:
        map_data, applied_override = _apply_default_override_if_present(
            map_data, resolved_map_path, map_override_path
        )
        if applied_override is not None:
            logger.info("地图覆写已生效：%s（禁用→节点覆写→边微调→手动补边）", applied_override)
        raw_map_id = str(map_data.get("map_id") or "").strip()
        if raw_map_id:
            resolved_map_id = raw_map_id
    elif map_override_path is not None:
        raise ValueError(
            f"指定了地图覆写 {map_override_path} 但没有加载任何地图文件；"
            "请同时用 --map 指定地图，或去掉 --map-override"
        )

    return _RunInputs(
        overrides=merged_overrides,
        vitals=effective_vitals,
        vitals_source=vitals_source,
        detect_interval=resolved_detect_interval,
        map_data=map_data,
        map_id=resolved_map_id,
        map_path=resolved_map_path,
    )


def _resolve_physics(
    physics: PhysicsProfile | None, physics_path: str | Path | None
) -> PhysicsProfile:
    """物理档案：显式入参优先，否则按路径加载；未实测项在日志里逐条列出。"""
    resolved = (
        physics
        if physics is not None
        else load_physics_profile(physics_path if physics_path is not None else DEFAULT_PHYSICS_PATH)
    )
    measured_fields = resolved.measured_fields()
    logger.info(
        "物理档案：%d/%d 字段已实测（obs_lag=%.3fs pixel_scale=%.3f 世界单位/像素）%s",
        len(measured_fields),
        len(resolved.values),
        resolved.obs_lag,
        resolved.pixel_scale,
        (
            "；未实测量：" + ",".join(sorted(set(resolved.values) - set(measured_fields)))
            if len(measured_fields) < len(resolved.values)
            else ""
        ),
    )
    return resolved


def _resolve_skill_profile(
    skills: JobSkillProfile | None, skill_path: str | Path | None
) -> JobSkillProfile:
    """技能档案：缺失时降级为内置单技能，并对未实测项给出中文告警。"""
    if skills is not None:
        return skills
    resolved_skill_path = Path(skill_path) if skill_path is not None else DEFAULT_SKILL_PATH
    if resolved_skill_path.is_file():
        profile, skill_statuses = load_job_profile(resolved_skill_path)
        logger.info(
            "已加载技能档案：%s（%d 个攻击技能）",
            resolved_skill_path,
            len(profile.attacks),
        )
        unverified = sorted(
            skill_id
            for skill_id, status in skill_statuses.items()
            if status != SKILL_STATUS_MEASURED
        )
        if unverified:
            logger.warning(
                "⚠️ 技能档案 %s 中 %d 个技能标注为「待实机标定」：%s；"
                "射程/施法锁定/恢复时间均为估计值，请按 docs/calibration_guide.md 实测后改为「实测」",
                resolved_skill_path,
                len(unverified),
                ",".join(unverified),
            )
        return profile
    if skill_path is not None:
        raise ValueError(f"技能档案不存在：{resolved_skill_path}；请检查 --skills 路径")
    logger.warning(
        "⚠️ 默认技能档案不存在：%s，已降级为内置单技能（a_default，射程为估计值）；"
        "请放入职业档案或参考 docs/calibration_guide.md",
        resolved_skill_path,
    )
    return _default_skills()


def _resolve_topology(
    topology: MapTopology | None,
    map_data: dict | None,
    map_id: str,
    map_path: Path,
) -> MapTopology:
    """拓扑：显式注入 > 地图文件 > 单平台占位；三者都要做连通性检查。"""
    if topology is not None:
        _enforce_map_connectivity(topology, map_id or "注入拓扑")
        return topology
    if map_data is not None:
        topo = MapTopology.from_dict(map_data)
        _enforce_map_connectivity(topo, str(map_path))
        return topo
    topo = MapTopology.from_dict(_default_topology_data(map_id))
    _enforce_map_connectivity(topo, "单平台占位地图")
    return topo


def _build_input_backend(
    *,
    dry_run: bool,
    serial_port: str | None,
    firmware_policy: str,
    estop_relay: PhysicalEstopRelay,
) -> InputBackend:
    """键鼠后端：dry_run 走 Mock（绝不触碰真实键鼠），实机必须给串口。"""
    if dry_run:
        return MockInputBackend()
    if not serial_port:
        raise ValueError("实机模式必须提供串口（--serial-port），或改用 --dry-run")
    backend = LeonardoSerialBackend(
        serial_port,
        on_physical_estop=estop_relay,
        firmware_policy=firmware_policy,
    )
    logger.info(
        "串口已连接：%s；已发出固件版本查询 V（最低要求 v%s，策略 %s），"
        "握手结果由后台读线程异步打印",
        serial_port,
        format_firmware_version(FIRMWARE_MIN_VERSION),
        firmware_policy,
    )
    return backend


def _load_map_memory(
    map_id: str, memory_path: str | Path | None
) -> tuple[MapExperienceMemory, Path]:
    """加载地图经验记忆；缺失/损坏时用空记忆继续并显式告警，绝不猜测历史数据。"""
    resolved_memory_path = (
        Path(memory_path)
        if memory_path is not None
        else Path("data") / "map_memory" / f"{map_id}.json"
    )
    if not resolved_memory_path.is_file():
        logger.info("地图经验记忆文件不存在，将从零开始积累：%s", resolved_memory_path)
        return MapExperienceMemory(map_id=map_id), resolved_memory_path
    try:
        memory = MapExperienceMemory.load(resolved_memory_path, expected_map_id=map_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning(
            "地图经验记忆加载失败，将使用空记忆继续（%s）：%s",
            resolved_memory_path,
            exc,
        )
        return MapExperienceMemory(map_id=map_id), resolved_memory_path
    logger.info(
        "已加载地图经验记忆：%s（平台=%d，格子=%d）",
        resolved_memory_path,
        len(memory.platform_spawns()),
        memory.zone_count,
    )
    return memory, resolved_memory_path


def _load_motion_memory(
    motion_path: str | Path | None,
) -> tuple[MotionPriorMemory, Path]:
    """加载跨地图动作记忆；缺失/损坏时用空记忆继续并显式告警（不阻塞主循环）。"""
    resolved = Path(motion_path) if motion_path is not None else DEFAULT_MOTION_MEMORY_PATH
    return MotionPriorMemory.load_or_empty(resolved), resolved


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
    vitals: VitalsProfile | None = None,
    minimap_roi: tuple[int, int, int, int] | None = None,
    map_path: str | Path | None = None,
    map_override_path: str | Path | None = None,
    config_path: str | Path | None = None,
    detect_interval: int | None = None,
    physics_path: str | Path | None = None,
    skill_path: str | Path | None = None,
    physics: PhysicsProfile | None = None,
    firmware_policy: str = FIRMWARE_POLICY_WARN,
    config_overrides: dict[str, Any] | None = None,
    tour_mode: bool = False,
    memory_path: str | Path | None = None,
    motion_memory_path: str | Path | None = None,
) -> BotRunner:
    """按参数装配完整 BotRunner；dry_run 时使用 MockInputBackend 不触碰真实键鼠。

    血蓝配置优先级：显式 vitals > 命令行 hp/mp 参数 > --config 文件 > 内置预设；
    未命中血条时感知层会给出可照抄的中文校准提示，而不是静默急停。
    config_overrides 复用 BotConfig.advanced 的 "分组.字段" 覆盖（配置页安全阈值走这里）。
    """
    if mode not in VALID_MODES:
        raise ValueError(f"未知模式：{mode}，可选 {VALID_MODES}")

    inputs = _resolve_run_inputs(
        config_path=config_path,
        config_overrides=config_overrides,
        hp_roi=hp_roi,
        hp_hsv_range=hp_hsv_range,
        mp_roi=mp_roi,
        mp_hsv_range=mp_hsv_range,
        vitals=vitals,
        detect_interval=detect_interval,
        map_id=map_id,
        map_path=map_path,
        map_override_path=map_override_path,
        topology=topology,
    )
    merged_overrides = inputs.overrides
    effective_vitals = inputs.vitals
    vitals_source = inputs.vitals_source
    resolved_detect_interval = inputs.detect_interval
    map_data = inputs.map_data
    resolved_map_id = inputs.map_id
    resolved_map_path = inputs.map_path

    resolved_physics = _resolve_physics(physics, physics_path)
    profile = _resolve_skill_profile(skills, skill_path)
    topo = _resolve_topology(topology, map_data, resolved_map_id, resolved_map_path)
    config = (
        BotConfig.standard(resolved_map_id, profile)
        if mode == "standard" and not merged_overrides
        else BotConfig.advanced(resolved_map_id, profile, overrides=merged_overrides or None)
    )

    estop_relay = PhysicalEstopRelay(hotkeys=hotkeys)
    backend = _build_input_backend(
        dry_run=dry_run,
        serial_port=serial_port,
        firmware_policy=firmware_policy,
        estop_relay=estop_relay,
    )

    focus_guard: WindowFocusGuard | None = None
    if frame_source is not None:
        source = frame_source
    else:
        # 抓屏实测 22ms（mss BitBlt）+ 4.5ms 转换，串在主循环里会把周期顶到 30ms 以上。
        # 这里把它放进后台线程，主循环只取容量 1 的覆盖式最新帧（铁律 3），抓屏与感知并行。
        source = ThreadedFrameSource(WindowFrameSource(window_title=window_title))
        # 前台焦点守卫：HID 按键只会送到前台窗口，别的窗口抢走焦点时机器人动作会全部落空
        focus_guard = WindowFocusGuard(window_title)
        focus_guard.start()
    notifier = alert_notifier if alert_notifier is not None else DesktopAlertNotifier()
    perception = _build_perception_chain(
        topo=topo,
        map_id=resolved_map_id,
        map_path=resolved_map_path,
        map_data=map_data,
        minimap_roi=minimap_roi,
        model_path=model_path,
        template_dir=template_dir,
        target_detector=target_detector,
        perceiver=perceiver,
        detect_interval=resolved_detect_interval,
        vitals=effective_vitals,
        vitals_source=vitals_source,
        physics=resolved_physics,
        lie_template_path=lie_template_path,
        notifier=notifier,
    )
    tracker = perception.tracker
    locator = perception.locator
    perceiver = perception.perceiver

    memory, resolved_memory_path = _load_map_memory(resolved_map_id, memory_path)
    motion_memory, resolved_motion_path = _load_motion_memory(motion_memory_path)

    arbiter = Arbiter()
    context = ArbiterContext(
        topology=topo,
        skills=profile,
        config=config,
        physics=resolved_physics,
        memory=memory,
        motion_memory=motion_memory,
        tour_mode=tour_mode,
        tour_route=(
            TourRouteCache(
                Path(resolved_memory_path).with_name(
                    f"{Path(resolved_memory_path).stem}.route.json"
                )
            )
            if tour_mode
            else None
        ),
    )
    if tour_mode:
        logger.info(
            "全图巡游测试模式已启用：依次经过所有平台、绳索与同图传送门，不主动攻击，精力不足时就地休息后继续"
        )
    arbiter.bind(context)
    executor = Executor(
        profile, config, obs_lag_sec=context.obs_lag_sec, rng=random.Random()
    )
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

    runner = BotRunner(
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
        estop_alert=_make_estop_alert(notifier),
        manual_pause_probe=pause_probe,
        manual_dump_probe=hotkeys.consume_snapshot_request if hotkeys is not None else None,
        periodic_dump_interval_sec=periodic_interval,
        # 本机实测：1280x720 抓屏 + 视觉的基础循环本身就要约 50ms，默认 35ms 阈值必然
        # 每 2 秒误判一次并触发停手保护。这里按实测放宽到 70ms；看门狗软/硬超时不变。
        slow_step_ms=70.0,
        sustained_slow_sec=4.0,
        target_step_interval_sec=config.performance.step_interval_sec,
    )
    logger.info(
        "主循环目标帧率：%d fps（步长 %.1f ms，可在配置页切换 30/60）",
        config.performance.target_fps,
        config.performance.step_interval_sec * 1000.0,
    )
    runner._map_memory = memory  # type: ignore[attr-defined]
    runner._map_memory_path = resolved_memory_path  # type: ignore[attr-defined]
    runner._motion_memory = motion_memory  # type: ignore[attr-defined]
    runner._motion_memory_path = resolved_motion_path  # type: ignore[attr-defined]
    runner._map_topology = topo  # type: ignore[attr-defined]
    estop_relay.bind(runner)
    return runner


def _arg_roi(text: str) -> tuple[int, int, int, int]:
    try:
        return parse_roi(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _arg_hsv(text: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    try:
        return parse_hsv_range(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"必须是整数：{text!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"必须 >= 1：{value}")
    return value


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="MapleStory 单机自动化实机入口",
        epilog=(
            "热键：F9 暂停/恢复、F10 优雅退出、F11 手动抓拍黑匣子、F12 瞬时急停；"
            "若游戏以管理员权限运行，本程序也必须用「管理员身份」启动终端，"
            "否则 Windows 会拦截全局热键读取。"
        ),
    )
    parser.add_argument(
        "--window-title",
        default=None,
        help="游戏窗口标题关键词；不传则取 config/user_config.json，最后回退 MapleStory",
    )
    parser.add_argument("--serial-port", default=None, help="Leonardo 串口，如 COM3")
    parser.add_argument(
        "--version",
        action="version",
        version=version_text(),
        help="打印版本号后退出",
    )
    parser.add_argument(
        "--config-ui",
        action="store_true",
        help="启动五步可视化配置页（tkinter），保存到 config/user_config.json 后退出",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="只做离线自检（依赖/资源/档案/日志路径）后退出，不启动主循环、不连接控制板",
    )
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
        "--config",
        default=None,
        help="统一配置文件 JSON（默认先加载 config/user_config.json，"
        "不存在时回退 config/default_bot.json）",
    )
    parser.add_argument(
        "--hp-roi",
        type=_arg_roi,
        default=None,
        help="血条 ROI：x,y,w,h（像素，相对游戏客户区）",
    )
    parser.add_argument(
        "--hp-hsv",
        type=_arg_hsv,
        default=None,
        help="血条 HSV 上下界：h_min,s_min,v_min,h_max,s_max,v_max",
    )
    parser.add_argument(
        "--mp-roi",
        type=_arg_roi,
        default=None,
        help="蓝条 ROI：x,y,w,h（像素，相对游戏客户区）",
    )
    parser.add_argument(
        "--mp-hsv",
        type=_arg_hsv,
        default=None,
        help="蓝条 HSV 上下界：h_min,s_min,v_min,h_max,s_max,v_max",
    )
    parser.add_argument(
        "--detect-interval",
        type=_positive_int,
        default=None,
        help="怪框推理间隔帧数（>=1；未传则取配置文件或默认 1）",
    )
    parser.add_argument(
        "--map",
        default=None,
        help="地图 JSON 路径（含拓扑与标定，可选 minimap_image 滚动小地图；"
        "不传则自动加载 maps/default_map.json）",
    )
    parser.add_argument(
        "--map-id",
        default=None,
        help="按解包地图 ID 加载（如 104040000）：自动从 --ws-root 解包数据生成 "
        "maps/ws/<ID>.json 后使用；与 --map 互斥",
    )
    parser.add_argument(
        "--ws-root",
        default=str(DEFAULT_WS_ROOT),
        help=f"WingsMS 解包根目录（默认 {DEFAULT_WS_ROOT}），仅 --map-id 时使用",
    )
    parser.add_argument(
        "--map-override",
        default=None,
        help="地图覆写 JSON 路径（禁用/覆写/微调/补边；不传则尝试加载地图同目录的 "
        "map_override.json，示例见 maps/map_override.example.json）",
    )
    parser.add_argument(
        "--skills",
        default=None,
        help="职业技能档案 JSON；不传则自动加载 config/skills/warrior.json",
    )
    parser.add_argument(
        "--physics",
        default=None,
        help="物理参数档案 JSON；不传则自动加载 config/physics_profile.json",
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
    parser.add_argument(
        "--firmware-policy",
        choices=FIRMWARE_POLICIES,
        default=FIRMWARE_POLICY_WARN,
        help=(
            "控制板固件版本不匹配时的策略：warn=中文告警并降级为兼容模式（默认），"
            "block=中文报错并全释放+硬锁输入；版本查询见 docs/firmware_flashing.md"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="安全演练：不发送真实键鼠")
    parser.add_argument(
        "--tour",
        action="store_true",
        help="全图巡游测试：依次经过所有平台与绳索，受击/掉落偏离后自动回归路线",
    )
    return parser


def _make_estop_handler(
    holder: dict[str, BotRunner],
) -> Callable[[], None]:
    """F12 瞬时急停：只走 BotRunner 公开接口，不再触碰私有 _backend。"""

    def _estop() -> None:
        runner = holder.get("runner")
        if runner is None:
            logger.error("F12 急停早于运行器初始化，无法立即全释放")
            return
        logger.error("收到 F12 瞬时急停，立即全释放并停止主循环")
        try:
            runner.request_estop("F12 瞬时急停")
        except Exception:  # 硬件边界失败必须上报，且仍要停止主循环
            logger.exception("F12 急停请求失败")
        runner.stop()

    return _estop


def _make_resume_handler(
    holder: dict[str, BotRunner],
) -> Callable[[], None]:
    """F9 恢复：若处于物理急停锁存则解除并恢复挂机。"""

    def _resume() -> None:
        runner = holder.get("runner")
        if runner is not None:
            runner.clear_estop("F9 恢复热键")

    return _resume


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    # 冻结（exe）运行时把工作目录切到 exe 同目录，保证 logs/config/models/maps 外置生效
    ensure_workdir()
    if args.offline:
        try:
            from tools.selfcheck import main as run_selfcheck
        except ImportError as exc:
            print(
                f"[离线自检无法启动] 找不到自检模块：{exc}\n"
                "请确认 tools/selfcheck.py 与 run_bot.py 在同一程序目录下。",
                file=sys.stderr,
            )
            return 2
        return run_selfcheck(["--offline", "--log-dir", str(args.log_dir)])
    if args.config_ui:
        if args.config:
            print(
                "提示：--config-ui 固定编辑 config/user_config.json，已忽略 --config。",
                file=sys.stderr,
            )
        try:
            from tools.config_ui import launch_config_ui
        except ImportError as exc:
            print(
                f"[配置页无法启动] 找不到配置页模块：{exc}\n"
                "请确认 tools/config_ui.py 与 run_bot.py 在同一程序目录下。",
                file=sys.stderr,
            )
            return 2
        return launch_config_ui(DEFAULT_USER_CONFIG_PATH)
    configure_logging(args.log_dir, args.log_retention_days)
    logger.info("ZDH v%s 启动（Python %s）", APP_VERSION, sys.version.split()[0])
    if args.map_id is not None:
        if args.map is not None:
            parser.error("--map 与 --map-id 只能指定一个")
        try:
            from spatial.ws_map_import import (
                DEFAULT_IMPORT_DIR as WS_IMPORT_DIR,
                import_ws_map,
                normalize_map_id,
            )

            map_path = WS_IMPORT_DIR / f"{normalize_map_id(args.map_id)}.json"
            if not map_path.is_file():
                logger.info("按地图 ID %s 从解包数据生成地图：%s", args.map_id, map_path)
                map_path = import_ws_map(args.ws_root, args.map_id, WS_IMPORT_DIR)
            args.map = str(map_path)
        except (FileNotFoundError, ValueError) as exc:
            parser.error(f"地图 ID 加载失败：{exc}")
    try:
        options = resolve_launch_options(
            window_title=args.window_title,
            serial_port=args.serial_port,
            map_path=args.map,
            skill_path=args.skills,
            config_path=args.config,
            hp_roi=args.hp_roi,
            hp_hsv_range=args.hp_hsv,
            mp_roi=args.mp_roi,
            mp_hsv_range=args.mp_hsv,
            detect_interval=args.detect_interval,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if options.user_config is not None:
        logger.info(
            "已加载配置页文件（窗口=%r，地图=%s，技能=%s，喝药阈值=%.2f，紧急血量=%.2f）",
            options.user_config.window_title,
            options.user_config.map_path,
            options.user_config.skill_path,
            options.user_config.potion_hp_threshold,
            options.user_config.emergency_hp_threshold,
        )
    if not args.dry_run and not options.serial_port:
        parser.error("实机模式必须提供 --serial-port，或改用 --dry-run")

    accessible, hint = check_hotkey_accessibility()
    if not accessible:
        logger.warning(hint)

    holder: dict[str, BotRunner] = {}

    hotkeys = HotkeyToggle(
        on_estop=_make_estop_handler(holder),
        on_resume=_make_resume_handler(holder),
    )

    def _pause_probe() -> bool:
        paused = hotkeys.poll()
        if hotkeys.is_exit_requested():
            runner = holder.get("runner")
            if runner is not None:
                logger.warning("收到 F10 退出热键，开始优雅停止")
                runner.stop()
        return paused

    try:
        runner = build_runner(
            window_title=options.window_title,
            serial_port=options.serial_port,
            model_path=args.model,
            template_dir=args.template_dir,
            lie_template_path=args.lie_template,
            map_path=options.map_path,
            map_override_path=args.map_override,
            blackbox_dir=args.blackbox_dir,
            log_dir=args.log_dir,
            blackbox_interval_sec=args.blackbox_interval,
            mode=args.mode,
            dry_run=args.dry_run,
            hotkeys=hotkeys,
            manual_pause_probe=_pause_probe,
            config_path=options.config_path,
            hp_roi=options.hp_roi,
            hp_hsv_range=options.hp_hsv_range,
            mp_roi=options.mp_roi,
            mp_hsv_range=options.mp_hsv_range,
            vitals=options.vitals,
            detect_interval=options.detect_interval,
            skill_path=options.skill_path,
            physics_path=args.physics,
            firmware_policy=args.firmware_policy,
            config_overrides=options.safety_overrides,
            tour_mode=args.tour,
        )
    except ValueError as exc:
        parser.error(str(exc))
    holder["runner"] = runner

    previous_handlers: dict[int, object] = {}

    def _handle_signal(signum, _frame) -> None:
        logger.warning("收到信号 %s，开始优雅停止", signum)
        runner.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.signal(sig, _handle_signal)

    try:
        hotkeys.start_monitor(0.01)
        runner.run()
        logger.info("主循环已退出，按键已全释放、串口与抓屏已关闭")
        return 0
    finally:
        if focus_guard is not None:
            focus_guard.stop()
        hotkeys.stop_monitor()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        memory = getattr(runner, "_map_memory", None)
        memory_path = getattr(runner, "_map_memory_path", None)
        if memory is not None and memory_path is not None:
            try:
                memory.save(memory_path)
                logger.info("地图经验记忆已保存：%s", memory_path)
            except OSError as exc:
                logger.error("地图经验记忆保存失败：%s（%s）", memory_path, exc)
        motion = getattr(runner, "_motion_memory", None)
        motion_path = getattr(runner, "_motion_memory_path", None)
        if motion is not None and motion_path is not None:
            try:
                motion.save(motion_path)
                logger.info("跨图动作记忆已保存：%s", motion_path)
            except OSError as exc:
                logger.error("跨图动作记忆保存失败：%s（%s）", motion_path, exc)


if __name__ == "__main__":
    sys.exit(main())
