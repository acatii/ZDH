"""五步可视化配置页（tkinter 标准库，无第三方依赖）。

面向完全不懂电脑的用户：按「窗口 → 串口 → 血蓝 ROI → 地图与技能 → 安全阈值」五步填写，
最后汇总保存。所有字段校验统一走 config/user_config.py，本文件只负责界面与交互。

重要边界：
- 模块导入不要求 tkinter 存在（Linux CI 可正常 import 纯逻辑函数）；
- 没有图形界面/显示环境时 launch_config_ui() 返回非 0 并打印中文提示，不抛异常；
- 抓屏预览与窗口枚举只在 Windows 实机可用，其余系统明确提示手动填写；
- 保存走 UserConfig.save_user_config 的“先校验、临时文件、原子替换”，不会写坏原配置。
"""

from __future__ import annotations

import base64
import ctypes
import logging
import math
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from config.user_config import (
    DEFAULT_TARGET_FPS,
    DEFAULT_USER_CONFIG_PATH,
    UserConfig,
    default_user_config,
    inspect_map_file,
    inspect_skill_file,
    load_user_config,
    save_user_config,
)
from config.bot_config import SUPPORTED_TARGET_FPS
from config.vitals import VitalsProfile, parse_hsv_range, parse_roi
from core.version import APP_VERSION

try:  # tkinter 是标准库，但部分 Linux 发行版拆成可选包，缺失时必须能降级
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
except ImportError as exc:  # pragma: no cover - 取决于运行环境
    tk = None  # type: ignore[assignment]
    ttk = None  # type: ignore[assignment]
    filedialog = None  # type: ignore[assignment]
    messagebox = None  # type: ignore[assignment]
    TK_IMPORT_ERROR: ImportError | None = exc
else:
    TK_IMPORT_ERROR = None

logger = logging.getLogger(__name__)

STEP_TITLES: tuple[str, ...] = (
    "第 1 步 / 5：游戏窗口",
    "第 2 步 / 5：控制板串口",
    "第 3 步 / 5：血条与蓝条位置",
    "第 4 步 / 5：地图与技能",
    "第 5 步 / 5：安全阈值",
)
STEP_HINTS: tuple[str, ...] = (
    "只填游戏窗口标题的一部分即可，例如 MapleStory。Windows 可点「枚举窗口」直接选择。",
    "选择 Arduino Leonardo 的串口（例如 COM3）。不确定时先插好控制板再点「刷新」。",
    "填写血条/蓝条的像素矩形与颜色范围；Windows 可抓屏预览并自动取色，其他系统请手动填写。",
    "选择地图 JSON 与职业技能 JSON，并点「地图体检」确认平台之间能互相到达。",
    "设置喝药阈值、紧急血量、检测间隔与画面帧率；紧急血量必须低于喝药阈值。",
)
PERCENT_LABEL_HINT = "按百分数填写，例如 45 表示 45%"
#: 窗口标题（含版本号，便于用户报障时确认版本）
WINDOW_TITLE = f"ZDH 配置向导 v{APP_VERSION}（5 步完成）"


def tkinter_available() -> tuple[bool, str]:
    """返回（是否可用, 中文说明）；供 CLI 与测试在不创建窗口时判断。"""
    if tk is None:
        detail = f"（{TK_IMPORT_ERROR}）" if TK_IMPORT_ERROR else ""
        return (
            False,
            "当前 Python 未安装 tkinter" + detail + "；"
            "Windows 官方 Python 默认自带，Linux 请安装 python3-tk 后重试",
        )
    return True, "tkinter 可用"


# ---------------- 纯逻辑辅助（可在无显示环境单测） ----------------


def parse_percent_text(text: Any, label: str) -> float:
    """把 "45" / "45%" / "45％" 解析为 0.45；非法输入抛中文错误。"""
    raw = str(text).strip().replace("％", "%").rstrip("%").strip()
    if not raw:
        raise ValueError(f"{label}不能为空，请填写百分数（例如 45）")
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{label}必须是数字（例如 45 表示 45%）：{text!r}") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 100.0:
        raise ValueError(f"{label}必须落在 0~100 之间：{text!r}")
    return value / 100.0


def format_percent_text(ratio: float) -> str:
    """把 0.45 格式化为界面上的 "45"。"""
    value = round(float(ratio) * 100.0, 2)
    return f"{value:g}"


def format_roi(roi: tuple[int, int, int, int]) -> str:
    return ",".join(str(int(value)) for value in roi)


def format_hsv(hsv_range: tuple[tuple[int, int, int], tuple[int, int, int]]) -> str:
    lower, upper = hsv_range
    return ",".join(str(int(value)) for value in (*lower, *upper))


def _parse_roi_field(text: Any, label: str) -> tuple[int, int, int, int]:
    try:
        return parse_roi(str(text))
    except ValueError as exc:
        raise ValueError(f"{label}：{exc}") from exc


def _parse_hsv_field(
    text: Any, label: str
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    try:
        return parse_hsv_range(str(text))
    except ValueError as exc:
        raise ValueError(f"{label}：{exc}") from exc


def _parse_detect_interval(text: Any) -> int:
    try:
        value = int(str(text).strip())
    except ValueError as exc:
        raise ValueError(f"检测间隔必须是整数（例如 3）：{text!r}") from exc
    if value < 1:
        raise ValueError(f"检测间隔必须 >= 1：{value}")
    return value


def _parse_target_fps(text: Any) -> int:
    try:
        value = int(str(text).strip())
    except ValueError as exc:
        raise ValueError(f"目标帧率必须是整数：{text!r}") from exc
    if value not in SUPPORTED_TARGET_FPS:
        raise ValueError(
            f"目标帧率只能选 {' 或 '.join(str(v) for v in SUPPORTED_TARGET_FPS)}：{value}"
        )
    return value


def config_from_form(values: Mapping[str, Any]) -> UserConfig:
    """把界面上的文本字段统一转成 UserConfig；所有错误均为中文 ValueError。"""
    hp_roi = _parse_roi_field(values.get("hp_roi", ""), "血条 ROI")
    hp_hsv = _parse_hsv_field(values.get("hp_hsv", ""), "血条 HSV")
    mp_roi = _parse_roi_field(values.get("mp_roi", ""), "蓝条 ROI")
    mp_hsv = _parse_hsv_field(values.get("mp_hsv", ""), "蓝条 HSV")

    return UserConfig(
        window_title=str(values.get("window_title", "")),
        serial_port=str(values.get("serial_port", "")).strip(),
        vitals=VitalsProfile(
            hp_roi=hp_roi,
            hp_hsv_range=hp_hsv,
            mp_roi=mp_roi,
            mp_hsv_range=mp_hsv,
        ),
        map_path=str(values.get("map", "")),
        skill_path=str(values.get("skills", "")),
        physics_path=str(values.get("physics") or default_user_config().physics_path),
        potion_hp_threshold=parse_percent_text(values.get("potion_pct", ""), "喝药阈值"),
        emergency_hp_threshold=parse_percent_text(values.get("emergency_pct", ""), "紧急血量"),
        detect_interval=_parse_detect_interval(values.get("detect_interval", "")),
        target_fps=_parse_target_fps(values.get("target_fps", DEFAULT_TARGET_FPS)),
    )


def format_config_summary(config: UserConfig) -> str:
    """生成给人看的最终汇总（不触发文件校验，避免汇总时弹出错误）。"""
    serial = config.serial_port or "（未填写；实机运行前必须填写）"
    return "\n".join(
        (
            f"游戏窗口标题：{config.window_title}",
            f"控制板串口：{serial}",
            f"血条 ROI：{format_roi(config.vitals.hp_roi)}",
            f"血条 HSV：{format_hsv(config.vitals.hp_hsv_range)}",
            f"蓝条 ROI：{format_roi(config.vitals.mp_roi)}",
            f"蓝条 HSV：{format_hsv(config.vitals.mp_hsv_range)}",
            f"地图文件：{config.map_path}",
            f"技能文件：{config.skill_path}",
            f"喝药阈值：{format_percent_text(config.potion_hp_threshold)}%",
            f"紧急血量：{format_percent_text(config.emergency_hp_threshold)}%",
            f"检测间隔：{config.detect_interval} 帧",
            f"画面帧率：{config.target_fps} fps",
        )
    )


def list_serial_ports() -> list[str]:
    """列出本机串口；pyserial 缺失时返回空列表（界面会提示手动输入）。"""
    try:
        from serial.tools import list_ports
    except ImportError as exc:
        logger.warning("无法列出串口（缺少 pyserial）：%s", exc)
        return []
    try:
        return sorted({port.device for port in list_ports.comports()})
    except Exception as exc:  # 串口枚举属于系统边界，失败要上报而不是崩溃
        logger.warning("枚举串口失败：%s", exc)
        return []


def test_serial_port(
    port: Any,
    *,
    opener: Callable[..., Any] | None = None,
) -> None:
    """测试串口能否打开；只开关端口，不发送任何键鼠指令。"""
    text = str(port or "").strip()
    if not text:
        raise ValueError("请先选择或填写串口（例如 COM3）")
    try:
        import serial
    except ImportError as exc:
        raise RuntimeError("缺少 pyserial，无法测试串口；请先执行 pip install pyserial") from exc

    factory = opener or serial.Serial
    handle: Any = None
    try:
        handle = factory(port=text, baudrate=115200, timeout=0.2)
    except (serial.SerialException, OSError, ValueError) as exc:
        raise RuntimeError(
            f"串口 {text} 无法打开：{exc}；请确认控制板已插好、驱动已安装、"
            "没有被其他程序占用，并检查设备管理器中的端口号"
        ) from exc
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception as exc:  # 关闭失败必须记录，不能静默
                logger.warning("关闭测试串口 %s 失败：%s", text, exc)


def window_enumeration_supported() -> bool:
    return sys.platform == "win32"


def list_window_titles(limit: int = 100) -> list[str]:
    """枚举可见顶层窗口标题；非 Windows 返回空列表（由界面提示手动输入）。"""
    if not window_enumeration_supported():
        return []
    user32 = ctypes.windll.user32
    titles: list[str] = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def _callback(hwnd, _lparam) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if title and title not in titles:
            titles.append(title)
        return len(titles) < limit

    user32.EnumWindows(callback_type(_callback), 0)
    return titles


def capture_support() -> tuple[bool, str]:
    """返回（是否可抓屏取色, 中文说明）。"""
    if sys.platform != "win32":
        return (
            False,
            "当前系统不是 Windows，无法抓屏取色；请手动填写血蓝 ROI 与 HSV（可参考默认值）。",
        )
    try:
        import mss  # noqa: F401  # 仅探测可用性
    except ImportError:
        try:
            from PIL import ImageGrab  # noqa: F401  # 仅探测可用性
        except ImportError:
            return (
                False,
                "未安装抓屏依赖；请执行 pip install mss（推荐）或 pip install pillow 后重开配置页。",
            )
    return True, "可抓屏预览并自动取色；若预览不准，仍可手动微调数值。"


def capture_window_image(
    window_title: str,
    *,
    source_factory: Callable[[str], Any] | None = None,
) -> np.ndarray:
    """抓取一次指定窗口客户区，返回 BGR 图像；失败抛中文错误。"""
    title = str(window_title or "").strip()
    if not title:
        raise ValueError("请先填写游戏窗口标题，再抓屏预览")
    if sys.platform != "win32":
        raise RuntimeError("当前系统不是 Windows，无法抓屏；请手动填写 ROI 与 HSV")

    if source_factory is None:
        from capture.window_source import WindowFrameSource

        source_factory = WindowFrameSource
    source: Any = None
    try:
        source = source_factory(window_title=title)
        packet = source.read_frame()
    except Exception as exc:  # 抓屏属于系统边界：转成中文提示，绝不崩溃
        raise RuntimeError(f"抓屏失败：{exc}；请确认游戏窗口已打开且未最小化") from exc
    finally:
        if source is not None:
            try:
                source.close()
            except Exception as exc:  # 释放失败记录到日志，不影响主流程
                logger.warning("释放抓屏资源失败：%s", exc)
    if packet is None:
        raise RuntimeError(
            f"未能抓到窗口「{title}」的画面；请确认游戏已打开、未最小化，且标题关键词正确"
        )
    return packet.image


def suggest_hsv_from_roi(
    image: np.ndarray,
    roi: tuple[int, int, int, int],
    *,
    min_value: int = 40,
    min_pixels: int = 20,
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """按 ROI 内的高亮像素估算 HSV 上下界；样本不足时显式报错而不是猜。"""
    if image is None or not isinstance(image, np.ndarray) or image.size == 0:
        raise ValueError("没有可用的抓屏图像，无法取色；请手动填写 HSV")
    x, y, w, h = (int(value) for value in roi)
    if w <= 0 or h <= 0:
        raise ValueError(f"取色 ROI 的宽高必须为正：{roi}")
    image_height, image_width = image.shape[:2]
    x1, y1 = max(0, x), max(0, y)
    x2, y2 = min(image_width, x + w), min(image_height, y + h)
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"取色 ROI 完全超出画面范围（画面 {image_width}x{image_height}）：{roi}")

    crop = image[y1:y2, x1:x2]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV).reshape(-1, 3)
    bright = hsv[hsv[:, 2] >= int(min_value)]
    if bright.shape[0] < max(1, int(min_pixels)):
        raise ValueError(
            "ROI 内没有足够亮的像素，无法自动取色；请调整 ROI 或手动填写 HSV"
        )

    hues = bright[:, 0].astype(np.int32)
    angles = hues.astype(np.float64) * (2.0 * math.pi / 180.0)
    mean_angle = math.atan2(float(np.sin(angles).mean()), float(np.cos(angles).mean()))
    center = int(round(mean_angle * 180.0 / (2.0 * math.pi))) % 180
    deltas = ((hues - center + 90) % 180) - 90
    low = int(np.percentile(deltas, 2))
    high = int(np.percentile(deltas, 98))
    h_low = (center + low) % 180
    h_high = (center + high) % 180
    if h_low > h_high:  # 红色跨 0/179 边界：放宽到全色相，避免漏检
        h_low, h_high = 0, 179
    else:
        h_low = max(0, h_low - 2)
        h_high = min(179, h_high + 2)

    saturation = bright[:, 1].astype(np.float64)
    value = bright[:, 2].astype(np.float64)
    s_low = max(0, int(np.percentile(saturation, 5)) - 20)
    v_low = max(0, int(np.percentile(value, 5)) - 30)
    return ((h_low, s_low, v_low), (h_high, 255, 255))


# ---------------- tkinter 向导 ----------------


class ConfigWizard:
    """五步向导主窗口；所有业务校验委托给 config/user_config.py。"""

    def __init__(
        self,
        root: Any,
        config_path: str | Path = DEFAULT_USER_CONFIG_PATH,
    ) -> None:
        if tk is None:
            raise RuntimeError(tkinter_available()[1])
        self.root = root
        self._path = Path(config_path)
        self._tk = tk
        self._ttk = ttk
        self._filedialog = filedialog
        self._messagebox = messagebox
        self._step = 0
        self._dirty = False
        self._preview_window: Any = None
        self._preview_photo: Any = None
        self._preview_factor = 1
        self._preview_selection: tuple[int, int, int, int] | None = None
        self._map_status = tk.StringVar(value="尚未体检")
        self._skill_status = tk.StringVar(value="尚未检查")
        self._status = tk.StringVar(value="")
        self._build_state_vars()
        self._build_layout()
        self._load_initial_config()
        self._attach_dirty_traces()
        self._show_step(0)

    # ---------- 状态 ----------

    def _build_state_vars(self) -> None:
        tk = self._tk
        self.window_title = tk.StringVar()
        self.serial_port = tk.StringVar()
        self.hp_roi = tk.StringVar()
        self.hp_hsv = tk.StringVar()
        self.mp_roi = tk.StringVar()
        self.mp_hsv = tk.StringVar()
        self.map_path = tk.StringVar()
        self.skill_path = tk.StringVar()
        self.physics_path = tk.StringVar()
        self.potion_pct = tk.StringVar()
        self.emergency_pct = tk.StringVar()
        self.detect_interval = tk.StringVar()
        self.target_fps = tk.StringVar(value=str(DEFAULT_TARGET_FPS))

    @property
    def _form_vars(self) -> tuple[Any, ...]:
        return (
            self.window_title,
            self.serial_port,
            self.hp_roi,
            self.hp_hsv,
            self.mp_roi,
            self.mp_hsv,
            self.map_path,
            self.skill_path,
            self.physics_path,
            self.potion_pct,
            self.emergency_pct,
            self.detect_interval,
            self.target_fps,
        )

    def _attach_dirty_traces(self) -> None:
        for variable in self._form_vars:
            variable.trace_add("write", self._on_field_changed)

    def _on_field_changed(self, *_args: Any) -> None:
        self._dirty = True

    def _apply_config(self, config: UserConfig) -> None:
        self.window_title.set(config.window_title)
        self.serial_port.set(config.serial_port)
        self.hp_roi.set(format_roi(config.vitals.hp_roi))
        self.hp_hsv.set(format_hsv(config.vitals.hp_hsv_range))
        self.mp_roi.set(format_roi(config.vitals.mp_roi))
        self.mp_hsv.set(format_hsv(config.vitals.mp_hsv_range))
        self.map_path.set(config.map_path)
        self.skill_path.set(config.skill_path)
        self.physics_path.set(config.physics_path)
        self.potion_pct.set(format_percent_text(config.potion_hp_threshold))
        self.emergency_pct.set(format_percent_text(config.emergency_hp_threshold))
        self.detect_interval.set(str(config.detect_interval))
        self.target_fps.set(str(config.target_fps))
        self._dirty = False

    def _load_initial_config(self) -> None:
        try:
            loaded = load_user_config(self._path)
        except ValueError as exc:
            self._messagebox.showwarning(
                "配置文件无法读取",
                f"{exc}\n\n当前先显示默认值；只有点「保存」后才会覆盖原文件。",
                parent=self.root,
            )
            loaded = None
        self._apply_config(loaded if loaded is not None else default_user_config())
        self._status.set(f"配置文件：{self._path}")

    def _collect(self) -> UserConfig:
        return config_from_form(
            {
                "window_title": self.window_title.get(),
                "serial_port": self.serial_port.get(),
                "hp_roi": self.hp_roi.get(),
                "hp_hsv": self.hp_hsv.get(),
                "mp_roi": self.mp_roi.get(),
                "mp_hsv": self.mp_hsv.get(),
                "map": self.map_path.get(),
                "skills": self.skill_path.get(),
                "physics": self.physics_path.get(),
                "potion_pct": self.potion_pct.get(),
                "emergency_pct": self.emergency_pct.get(),
                "detect_interval": self.detect_interval.get(),
                "target_fps": self.target_fps.get(),
            }
        )

    # ---------- 布局 ----------

    def _build_layout(self) -> None:
        self.root.title(WINDOW_TITLE)
        self.root.geometry("820x620")
        self.root.minsize(720, 540)

        header = self._ttk.Frame(self.root, padding=(16, 12, 16, 4))
        header.pack(fill="x")
        self._step_title = self._ttk.Label(
            header, text="", font=("TkDefaultFont", 14, "bold")
        )
        self._step_title.pack(anchor="w")
        self._step_hint = self._ttk.Label(
            header, text="", wraplength=760, justify="left"
        )
        self._step_hint.pack(anchor="w", pady=(4, 0))

        body = self._ttk.Frame(self.root, padding=(16, 8, 16, 8))
        body.pack(fill="both", expand=True)
        self._frames: list[Any] = []
        builders = (
            self._build_step_window,
            self._build_step_serial,
            self._build_step_vitals,
            self._build_step_map_skills,
            self._build_step_safety,
        )
        for builder in builders:
            frame = self._ttk.Frame(body)
            frame.grid(row=0, column=0, sticky="nsew")
            self._frames.append(frame)
            builder(frame)
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)

        footer = self._ttk.Frame(self.root, padding=(16, 6, 16, 12))
        footer.pack(fill="x")
        self._ttk.Label(footer, textvariable=self._status, foreground="#555").pack(
            side="left"
        )
        self._ttk.Button(footer, text="关闭", command=self._on_close).pack(
            side="right", padx=(6, 0)
        )
        self._save_button = self._ttk.Button(footer, text="保存配置", command=self._on_save)
        self._save_button.pack(side="right", padx=(6, 0))
        self._next_button = self._ttk.Button(footer, text="下一步", command=self._on_next)
        self._next_button.pack(side="right", padx=(6, 0))
        self._prev_button = self._ttk.Button(footer, text="上一步", command=self._on_prev)
        self._prev_button.pack(side="right", padx=(6, 0))
        self._ttk.Button(footer, text="恢复默认", command=self._on_restore_defaults).pack(
            side="right", padx=(6, 0)
        )

    def _labeled_entry(
        self,
        parent: Any,
        row: int,
        label: str,
        variable: Any,
        *,
        width: int = 60,
        hint: str = "",
    ) -> Any:
        self._ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=4)
        entry = self._ttk.Entry(parent, textvariable=variable, width=width)
        entry.grid(row=row, column=1, sticky="we", padx=(8, 0), pady=4)
        if hint:
            self._ttk.Label(parent, text=hint, foreground="#666").grid(
                row=row + 1, column=1, sticky="w", padx=(8, 0)
            )
        parent.columnconfigure(1, weight=1)
        return entry

    def _build_step_window(self, frame: Any) -> None:
        self._ttk.Label(
            frame,
            text="请填写游戏窗口标题（不需要完整标题，包含关键词即可）：",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(4, 8))
        self._labeled_entry(frame, 1, "窗口标题", self.window_title)
        self._enum_button = self._ttk.Button(
            frame, text="枚举窗口…", command=self._on_enum_windows
        )
        self._enum_button.grid(row=2, column=1, sticky="w", padx=(8, 0), pady=8)
        if not window_enumeration_supported():
            self._enum_button.state(["disabled"])
            self._ttk.Label(
                frame,
                text="当前系统无法枚举窗口，请手动输入标题。",
                foreground="#a15c00",
            ).grid(row=3, column=0, columnspan=2, sticky="w")
        else:
            self._ttk.Label(
                frame,
                text="先打开游戏，再点「枚举窗口…」，从列表中选择即可。",
                foreground="#666",
            ).grid(row=3, column=0, columnspan=2, sticky="w")

    def _build_step_serial(self, frame: Any) -> None:
        self._ttk.Label(
            frame, text="选择 Arduino Leonardo 控制板对应的串口："
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(4, 8))
        self._ttk.Label(frame, text="串口").grid(row=1, column=0, sticky="w")
        self._serial_box = self._ttk.Combobox(
            frame, textvariable=self.serial_port, values=list_serial_ports(), width=40
        )
        self._serial_box.grid(row=1, column=1, sticky="we", padx=(8, 0))
        frame.columnconfigure(1, weight=1)
        self._ttk.Button(frame, text="刷新", command=self._on_refresh_ports).grid(
            row=1, column=2, padx=(6, 0)
        )
        self._ttk.Button(frame, text="测试连接", command=self._on_test_serial).grid(
            row=2, column=2, padx=(6, 0), pady=8
        )
        self._ttk.Label(
            frame,
            text="测试连接只检查端口能否打开，不会发送任何键鼠指令。\n"
            "如果只想先演练，可以留空并使用 --dry-run 启动。",
            foreground="#666",
            justify="left",
        ).grid(row=3, column=0, columnspan=3, sticky="w", pady=(8, 0))

    def _build_step_vitals(self, frame: Any) -> None:
        available, reason = capture_support()
        self._ttk.Label(
            frame,
            text="血条/蓝条格式：ROI 为 x,y,w,h；HSV 为 h_min,s_min,v_min,h_max,s_max,v_max。",
            wraplength=760,
            justify="left",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(4, 8))
        self._labeled_entry(frame, 1, "血条 ROI", self.hp_roi)
        self._labeled_entry(frame, 2, "血条 HSV", self.hp_hsv)
        self._labeled_entry(frame, 3, "蓝条 ROI", self.mp_roi)
        self._labeled_entry(frame, 4, "蓝条 HSV", self.mp_hsv)
        buttons = self._ttk.Frame(frame)
        buttons.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 4))
        self._preview_button = self._ttk.Button(
            buttons, text="抓屏预览 / 取色…", command=self._open_preview
        )
        self._preview_button.pack(side="left")
        if not available:
            self._preview_button.state(["disabled"])
        self._ttk.Label(
            frame,
            text=reason,
            foreground="#666" if available else "#a15c00",
            wraplength=760,
            justify="left",
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

    def _build_step_map_skills(self, frame: Any) -> None:
        self._ttk.Label(frame, text="地图 JSON").grid(row=0, column=0, sticky="w", pady=4)
        self._ttk.Entry(frame, textvariable=self.map_path, width=62).grid(
            row=0, column=1, sticky="we", padx=(8, 0)
        )
        self._ttk.Button(frame, text="浏览…", command=self._on_browse_map).grid(
            row=0, column=2, padx=(6, 0)
        )
        self._ttk.Button(frame, text="地图体检", command=self._on_check_map).grid(
            row=1, column=2, padx=(6, 0), pady=4
        )
        self._ttk.Label(frame, textvariable=self._map_status, foreground="#666").grid(
            row=1, column=1, sticky="w", padx=(8, 0)
        )

        self._ttk.Label(frame, text="职业技能 JSON").grid(
            row=2, column=0, sticky="w", pady=(12, 4)
        )
        self._ttk.Entry(frame, textvariable=self.skill_path, width=62).grid(
            row=2, column=1, sticky="we", padx=(8, 0)
        )
        self._ttk.Button(frame, text="浏览…", command=self._on_browse_skills).grid(
            row=2, column=2, padx=(6, 0)
        )
        self._ttk.Button(frame, text="技能检查", command=self._on_check_skills).grid(
            row=3, column=2, padx=(6, 0), pady=4
        )
        self._ttk.Label(frame, textvariable=self._skill_status, foreground="#666").grid(
            row=3, column=1, sticky="w", padx=(8, 0)
        )
        frame.columnconfigure(1, weight=1)
        self._ttk.Label(
            frame,
            text="地图体检不通过（ERROR）时无法保存；请按提示补爬绳/跳跃/传送边，"
            "或参考 maps/default_map.json。",
            foreground="#666",
            wraplength=760,
            justify="left",
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(16, 0))

    def _build_step_safety(self, frame: Any) -> None:
        self._labeled_entry(
            frame,
            0,
            "喝药阈值（%）",
            self.potion_pct,
            hint=PERCENT_LABEL_HINT + "；血量低于此值先喝药",
        )
        self._labeled_entry(
            frame,
            2,
            "紧急血量（%）",
            self.emergency_pct,
            hint="必须低于喝药阈值；血量低于此值立即停手保命，默认 15",
        )
        self._labeled_entry(
            frame,
            4,
            "检测间隔（帧）",
            self.detect_interval,
            hint="每 N 帧识别一次怪物；数值越大越省 CPU，但反应更慢，默认 3",
        )
        fps_row = self._ttk.Frame(frame)
        fps_row.grid(row=5, column=0, columnspan=2, sticky="w", pady=(10, 0))
        self._ttk.Label(fps_row, text="画面帧率").pack(side="left")
        for fps in SUPPORTED_TARGET_FPS:
            self._ttk.Radiobutton(
                fps_row,
                text=f"{fps} fps",
                value=str(fps),
                variable=self.target_fps,
            ).pack(side="left", padx=(12, 0))
        self._ttk.Label(
            fps_row,
            text="电脑性能好选 60（时序更准），较慢的机器选 30（更稳、更省 CPU）",
        ).pack(side="left", padx=(16, 0))
        self._ttk.Label(frame, text="最终汇总", font=("TkDefaultFont", 11, "bold")).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(14, 4)
        )
        self._summary = self._tk.Text(
            frame, height=13, width=78, wrap="word", state="disabled"
        )
        self._summary.grid(row=7, column=0, columnspan=2, sticky="nsew")
        frame.rowconfigure(7, weight=1)
        frame.columnconfigure(1, weight=1)

    # ---------- 步骤切换 ----------

    def _show_step(self, index: int) -> None:
        self._step = max(0, min(index, len(self._frames) - 1))
        self._frames[self._step].tkraise()
        self._step_title.configure(text=STEP_TITLES[self._step])
        self._step_hint.configure(text=STEP_HINTS[self._step])
        self._prev_button.state(["!disabled"] if self._step > 0 else ["disabled"])
        if self._step == len(self._frames) - 1:
            self._next_button.state(["disabled"])
        else:
            self._next_button.state(["!disabled"])
        if self._step == 4:
            self._refresh_summary()

    def _refresh_summary(self) -> None:
        try:
            summary = format_config_summary(self._collect())
        except ValueError as exc:
            summary = f"当前填写尚未通过校验：\n{exc}"
        self._summary.configure(state="normal")
        self._summary.delete("1.0", "end")
        self._summary.insert("1.0", summary)
        self._summary.configure(state="disabled")

    def _validate_step(self, index: int) -> bool:
        try:
            if index == 0:
                if not self.window_title.get().strip():
                    raise ValueError("窗口标题不能为空，请填写游戏窗口标题")
                return True
            if index == 1:
                return True
            if index == 2:
                config = self._collect()
                logger.debug("血蓝字段校验通过：%s", config.vitals)
                return True
            if index == 3:
                config = self._collect()
                map_result = inspect_map_file(config.map_path)
                skill_result = inspect_skill_file(config.skill_path)
                self._map_status.set(
                    f"通过：{map_result.node_count} 个平台 / {map_result.edge_count} 条边"
                )
                self._skill_status.set(
                    f"通过：{skill_result.attack_count} 个攻击技能"
                    + (
                        f"，{len(skill_result.unverified)} 个待标定"
                        if skill_result.unverified
                        else ""
                    )
                )
                return True
            if index == 4:
                self._collect().validate_files()
                return True
        except ValueError as exc:
            self._messagebox.showerror("输入有误", str(exc), parent=self.root)
            self._status.set("请按提示修改后再继续")
            return False
        except Exception as exc:  # 未预期错误也不能让配置页崩溃
            logger.exception("配置页校验出现未预期错误")
            self._messagebox.showerror(
                "发生未预期错误",
                f"{exc}\n\n配置尚未保存，请重试或点「恢复默认」。",
                parent=self.root,
            )
            self._status.set("校验出现未预期错误，配置未保存")
            return False
        return True

    def _on_next(self) -> None:
        if not self._validate_step(self._step):
            return
        self._show_step(self._step + 1)

    def _on_prev(self) -> None:
        self._show_step(self._step - 1)

    # ---------- 第 1 步：窗口 ----------

    def _on_enum_windows(self) -> None:
        if not window_enumeration_supported():
            self._messagebox.showinfo(
                "需要 Windows",
                "当前系统无法枚举窗口，请手动输入游戏窗口标题。",
                parent=self.root,
            )
            return
        try:
            titles = list_window_titles()
        except Exception as exc:  # 系统 API 边界：中文提示而不是崩溃
            self._messagebox.showerror("枚举失败", f"无法枚举窗口：{exc}", parent=self.root)
            return
        if not titles:
            self._messagebox.showinfo(
                "未找到窗口", "没有找到可见窗口，请先打开游戏再试。", parent=self.root
            )
            return
        picker = self._tk.Toplevel(self.root)
        picker.title("选择游戏窗口")
        picker.geometry("560x360")
        self._ttk.Label(picker, text="双击选择窗口：").pack(anchor="w", padx=10, pady=6)
        listbox = self._tk.Listbox(picker)
        listbox.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        for title in titles:
            listbox.insert("end", title)

        def _choose(_event: Any = None) -> None:
            selection = listbox.curselection()
            if not selection:
                return
            self.window_title.set(str(listbox.get(selection[0])))
            picker.destroy()

        listbox.bind("<Double-Button-1>", _choose)
        self._ttk.Button(picker, text="选择", command=_choose).pack(pady=(0, 10))

    # ---------- 第 2 步：串口 ----------

    def _on_refresh_ports(self) -> None:
        ports = list_serial_ports()
        self._serial_box.configure(values=ports)
        if ports:
            self._status.set(f"检测到 {len(ports)} 个串口：{', '.join(ports)}")
            if not self.serial_port.get().strip():
                self.serial_port.set(ports[0])
        else:
            self._status.set("未检测到串口；请插好控制板后点「刷新」，或手动输入 COM 号")
            self._messagebox.showinfo(
                "未检测到串口",
                "没有检测到可用串口。\n\n请确认：\n"
                "1. Arduino 已用数据线插好；\n"
                "2. 驱动已安装（设备管理器能看到 COM 口）；\n"
                "3. 没有其他程序占用串口。\n\n"
                "也可以手动输入端口号，例如 COM3。",
                parent=self.root,
            )

    def _on_test_serial(self) -> None:
        try:
            test_serial_port(self.serial_port.get())
        except (ValueError, RuntimeError) as exc:
            self._messagebox.showerror("串口测试失败", str(exc), parent=self.root)
            return
        except Exception as exc:  # 串口属于系统边界，未预期异常也要中文提示
            logger.exception("串口测试出现未预期错误")
            self._messagebox.showerror("串口测试失败", str(exc), parent=self.root)
            return
        self._messagebox.showinfo(
            "串口可用",
            f"串口 {self.serial_port.get().strip()} 可以打开。\n"
            "注意：这里只验证端口，不会发送按键。",
            parent=self.root,
        )

    # ---------- 第 3 步：血蓝 ----------

    def _on_browse_map(self) -> None:
        path = self._filedialog.askopenfilename(
            parent=self.root,
            title="选择地图 JSON",
            filetypes=(("地图 JSON", "*.json"), ("所有文件", "*.*")),
            initialdir=str(Path(self.map_path.get() or ".").parent),
        )
        if path:
            self.map_path.set(path)
            self._map_status.set("尚未体检")

    def _on_browse_skills(self) -> None:
        path = self._filedialog.askopenfilename(
            parent=self.root,
            title="选择职业技能 JSON",
            filetypes=(("技能 JSON", "*.json"), ("所有文件", "*.*")),
            initialdir=str(Path(self.skill_path.get() or ".").parent),
        )
        if path:
            self.skill_path.set(path)
            self._skill_status.set("尚未检查")

    def _on_check_map(self) -> None:
        try:
            result = inspect_map_file(self.map_path.get())
        except ValueError as exc:
            self._map_status.set("未通过")
            self._messagebox.showerror("地图体检未通过", str(exc), parent=self.root)
            return
        except Exception as exc:
            logger.exception("地图体检出现未预期错误")
            self._map_status.set("未通过")
            self._messagebox.showerror("地图体检未通过", str(exc), parent=self.root)
            return
        detail = f"通过：{result.node_count} 个平台 / {result.edge_count} 条边"
        if result.warnings:
            detail += f"（{len(result.warnings)} 个提示）"
        self._map_status.set(detail)
        self._messagebox.showinfo(
            "地图体检通过",
            f"地图 {result.map_id}：{result.node_count} 个平台 / {result.edge_count} 条边。\n"
            + ("\n".join(result.warnings) if result.warnings else "没有发现问题。"),
            parent=self.root,
        )

    def _on_check_skills(self) -> None:
        try:
            result = inspect_skill_file(self.skill_path.get())
        except ValueError as exc:
            self._skill_status.set("未通过")
            self._messagebox.showerror("技能检查未通过", str(exc), parent=self.root)
            return
        except Exception as exc:
            logger.exception("技能检查出现未预期错误")
            self._skill_status.set("未通过")
            self._messagebox.showerror("技能检查未通过", str(exc), parent=self.root)
            return
        detail = f"通过：{result.attack_count} 个攻击技能"
        if result.unverified:
            detail += f"，{len(result.unverified)} 个待实机标定"
        self._skill_status.set(detail)
        self._messagebox.showinfo(
            "技能检查通过",
            detail
            + (
                "\n\n以下技能仍是估计值，建议按 docs/calibration_guide.md 实测：\n"
                + "、".join(result.unverified)
                if result.unverified
                else ""
            ),
            parent=self.root,
        )

    def _open_preview(self) -> None:
        available, reason = capture_support()
        if not available:
            self._messagebox.showinfo("无法抓屏", reason, parent=self.root)
            return
        try:
            image = capture_window_image(self.window_title.get())
        except (ValueError, RuntimeError, OSError) as exc:
            self._messagebox.showerror("抓屏失败", str(exc), parent=self.root)
            return
        except Exception as exc:
            logger.exception("抓屏预览出现未预期错误")
            self._messagebox.showerror("抓屏失败", str(exc), parent=self.root)
            return
        image_height, image_width = image.shape[:2]
        factor = max(1, int(math.ceil(max(image_width / 780.0, image_height / 520.0))))
        shown = image[::factor, ::factor]
        try:
            photo = self._photo_from_bgr(shown)
        except Exception as exc:  # Tk 图像格式失败：退回手动填写
            self._messagebox.showerror(
                "预览不可用", f"无法显示抓屏图像：{exc}\n请手动填写 ROI 与 HSV。", parent=self.root
            )
            return
        self._preview_factor = factor
        self._preview_selection = None
        window = self._tk.Toplevel(self.root)
        self._preview_window = window
        window.title("抓屏预览：拖拽框选血条/蓝条")
        canvas = self._tk.Canvas(
            window, width=shown.shape[1], height=shown.shape[0], highlightthickness=0
        )
        canvas.pack(padx=8, pady=8)
        self._preview_photo = photo
        canvas.create_image(0, 0, anchor="nw", image=photo)
        canvas.bind("<ButtonPress-1>", lambda event: self._preview_start(canvas, event))
        canvas.bind("<B1-Motion>", lambda event: self._preview_drag(canvas, event))
        canvas.bind("<ButtonRelease-1>", lambda event: self._preview_end(canvas, event))
        self._preview_canvas = canvas
        controls = self._ttk.Frame(window)
        controls.pack(fill="x", padx=8, pady=(0, 8))
        self._ttk.Button(
            controls, text="设为血条 ROI", command=lambda: self._apply_preview_roi("hp")
        ).pack(side="left")
        self._ttk.Button(
            controls, text="设为蓝条 ROI", command=lambda: self._apply_preview_roi("mp")
        ).pack(side="left", padx=(6, 0))
        self._ttk.Button(
            controls, text="按血条 ROI 取色", command=lambda: self._apply_preview_hsv(image, "hp")
        ).pack(side="left", padx=(12, 0))
        self._ttk.Button(
            controls, text="按蓝条 ROI 取色", command=lambda: self._apply_preview_hsv(image, "mp")
        ).pack(side="left", padx=(6, 0))
        self._ttk.Button(controls, text="关闭", command=window.destroy).pack(side="right")
        self._ttk.Label(
            window,
            text="在图上按住左键拖出一个矩形，再点「设为血条/蓝条 ROI」；"
            "取色会自动填入 HSV。",
            foreground="#666",
        ).pack(anchor="w", padx=8, pady=(0, 8))

    def _photo_from_bgr(self, image: np.ndarray) -> Any:
        # Tk 的 -data 选项只对 GIF/PNG 支持 base64，PPM 必须传原始二进制，
        # 因此统一走 PNG 编码，避免 Windows 上出现「couldn't recognize image data」。
        ok, buffer = cv2.imencode(".png", image)
        if not ok:
            raise RuntimeError("图像编码为 PNG 失败，无法生成预览")
        encoded = base64.b64encode(buffer.tobytes()).decode("ascii")
        return self._tk.PhotoImage(data=encoded, format="png")

    def _preview_start(self, canvas: Any, event: Any) -> None:
        self._preview_anchor = (int(event.x), int(event.y))
        if getattr(self, "_preview_rect", None) is not None:
            canvas.delete(self._preview_rect)
        self._preview_rect = canvas.create_rectangle(
            event.x, event.y, event.x, event.y, outline="#ffd400", width=2
        )

    def _preview_drag(self, canvas: Any, event: Any) -> None:
        if getattr(self, "_preview_anchor", None) is None:
            return
        x0, y0 = self._preview_anchor
        canvas.coords(self._preview_rect, x0, y0, event.x, event.y)

    def _preview_end(self, _canvas: Any, event: Any) -> None:
        if getattr(self, "_preview_anchor", None) is None:
            return
        x0, y0 = self._preview_anchor
        x1, y1 = int(event.x), int(event.y)
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        if right - left < 3 or bottom - top < 3:
            self._preview_selection = None
            self._status.set("框选范围太小，请重新拖拽")
            return
        factor = self._preview_factor
        self._preview_selection = (
            left * factor,
            top * factor,
            (right - left) * factor,
            (bottom - top) * factor,
        )
        self._status.set(f"已框选 ROI：{format_roi(self._preview_selection)}")

    def _apply_preview_roi(self, kind: str) -> None:
        if self._preview_selection is None:
            self._messagebox.showinfo(
                "请先框选", "请先在预览图上按住左键拖出一个矩形。", parent=self.root
            )
            return
        text = format_roi(self._preview_selection)
        (self.hp_roi if kind == "hp" else self.mp_roi).set(text)
        self._status.set(f"已填入{'血条' if kind == 'hp' else '蓝条'} ROI：{text}")

    def _apply_preview_hsv(self, image: np.ndarray, kind: str) -> None:
        roi_text = (self.hp_roi if kind == "hp" else self.mp_roi).get()
        if roi_text.strip():
            try:
                roi = parse_roi(roi_text)
            except ValueError as exc:
                self._messagebox.showerror(
                    "ROI 格式错误", f"请先填写正确的 ROI（x,y,w,h）：{exc}", parent=self.root
                )
                return
        elif self._preview_selection is not None:
            roi = self._preview_selection
        else:
            self._messagebox.showinfo(
                "请先框选", "请先在预览图上框选，或先填写 ROI。", parent=self.root
            )
            return
        try:
            hsv_range = suggest_hsv_from_roi(image, roi)
        except ValueError as exc:
            self._messagebox.showerror("自动取色失败", str(exc), parent=self.root)
            return
        (self.hp_hsv if kind == "hp" else self.mp_hsv).set(format_hsv(hsv_range))
        self._status.set(
            f"已按 ROI 取色{'血条' if kind == 'hp' else '蓝条'} HSV：{format_hsv(hsv_range)}"
        )

    # ---------- 保存 / 恢复默认 / 关闭 ----------

    def _on_save(self) -> None:
        try:
            config = self._collect()
            warnings = config.validate_files()
            saved_path = save_user_config(config, self._path)
        except ValueError as exc:
            self._messagebox.showerror("保存失败", str(exc), parent=self.root)
            self._status.set("保存失败，原配置未被修改")
            return
        except Exception as exc:  # 兜底：保存异常不得带崩窗口
            logger.exception("保存配置时出现未预期错误")
            self._messagebox.showerror(
                "保存失败",
                f"{exc}\n\n配置未写入，原文件保持不变。",
                parent=self.root,
            )
            self._status.set("保存失败，原配置未被修改")
            return
        self._dirty = False
        self._status.set(f"已保存：{saved_path}")
        notice = (
            f"配置已保存到：\n{saved_path}\n\n"
            "下次直接运行 run_bot.py 就会自动加载它。\n"
            "如果只想先演练，请使用：python run_bot.py --dry-run"
        )
        if warnings:
            notice += "\n\n提示：\n" + "\n".join(f"- {warning}" for warning in warnings)
        self._messagebox.showinfo("保存成功", notice, parent=self.root)

    def _on_restore_defaults(self) -> None:
        if not self._messagebox.askyesno(
            "恢复默认",
            "确定把所有选项恢复为出厂默认值吗？\n（需要点「保存配置」后才会写入文件）",
            parent=self.root,
        ):
            return
        self._apply_config(default_user_config())
        self._map_status.set("尚未体检")
        self._skill_status.set("尚未检查")
        self._dirty = True
        self._refresh_summary()
        self._status.set("已恢复默认值；点「保存配置」后生效")

    def _on_close(self) -> None:
        if self._dirty:
            if not self._messagebox.askyesno(
                "尚未保存",
                "当前修改尚未保存，确定退出吗？\n（选择「否」可返回继续保存）",
                parent=self.root,
            ):
                return
        self.root.destroy()


def launch_config_ui(config_path: str | Path = DEFAULT_USER_CONFIG_PATH) -> int:
    """启动配置页并阻塞到窗口关闭；任何环境问题都返回非 0，不抛异常。"""
    available, reason = tkinter_available()
    if not available:
        print(f"[配置页无法启动] {reason}", file=sys.stderr)
        return 2
    try:
        root = tk.Tk()
    except Exception as exc:  # TclError：没有桌面/显示环境
        print(
            f"[配置页无法启动] 无法打开图形界面：{exc}\n"
            "请在 Windows 桌面环境运行，或手动编辑 config/user_config.json。",
            file=sys.stderr,
        )
        return 2
    try:
        ConfigWizard(root, config_path=config_path)
        root.mainloop()
        return 0
    except Exception as exc:  # 兜底：绝不让配置页把整个程序带崩
        logger.exception("配置页运行失败")
        print(f"[配置页运行失败] {exc}", file=sys.stderr)
        try:
            messagebox.showerror("配置页运行失败", f"{exc}\n\n配置未保存，原文件未被修改。")
        except Exception as dialog_exc:  # 连弹窗都失败时至少留下控制台信息
            print(f"[配置页弹窗失败] {dialog_exc}", file=sys.stderr)
        return 1
    finally:
        try:
            root.destroy()
        except Exception as exc:  # 清理失败记录到日志，不静默
            logger.debug("关闭配置页窗口时出现非致命错误：%s", exc)


def main(argv: list[str] | None = None) -> int:
    """允许 `python tools/config_ui.py` 直接启动配置页。"""
    import argparse

    parser = argparse.ArgumentParser(description=f"{WINDOW_TITLE}（tkinter）")
    parser.add_argument(
        "--config",
        default=str(DEFAULT_USER_CONFIG_PATH),
        help="要编辑的配置文件路径（默认 config/user_config.json）",
    )
    args = parser.parse_args(argv)
    return launch_config_ui(args.config)


if __name__ == "__main__":  # pragma: no cover - 手工入口
    raise SystemExit(main())
