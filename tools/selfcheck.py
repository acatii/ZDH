"""Windows 实机自检：把「这台机器到底能不能跑」在开跑前一次问清楚。

本工具只做探测与报告，**不发送任何键鼠指令、不改任何配置、不启动主循环**。

用法：
    python tools/selfcheck.py                 # 自动：Windows 走实机探测，其他系统只做离线检查
    python tools/selfcheck.py --offline       # 强制离线（Linux/CI 可跑，只验证逻辑与资源）
    python tools/selfcheck.py --full --serial-port COM3   # 追加真实抓屏与固件版本握手

输出：
    - 控制台打印 Markdown 报告；
    - 同时写入 <log-dir>/selfcheck/selfcheck_<时间戳>.json 与 .md（可用 --json / --markdown 覆盖，
      --no-write 可关闭落盘）。报告即验收证据，请随验收包一起归档。

退出码：
    0  没有 FAIL（允许 WARN / SKIP）
    1  存在 FAIL（阻断验收）
    2  工具自身无法完成（参数或报告落盘错误）

约定（铁律 4：零静默失败）：
- 每一项探测都在独立 try 中执行，异常一律转成显式 FAIL 中文说明，绝不静默跳过；
- 缺能力时给出「怎么修」的中文提示，而不是抛栈崩溃；
- 没有 Windows 实机探测数据的项明确标注「待实机确认」，绝不写通过。
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 允许按文档直接 `python tools/selfcheck.py` 运行（脚本目录不在 sys.path 根上）
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]

STATUS_PASS = "pass"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

STATUS_LABELS: dict[str, str] = {
    STATUS_PASS: "通过",
    STATUS_WARN: "告警",
    STATUS_FAIL: "失败",
    STATUS_SKIP: "跳过",
}

MODE_OFFLINE = "offline"
MODE_FULL = "full"

MODE_LABELS: dict[str, str] = {
    MODE_OFFLINE: "离线（仅逻辑与资源检查）",
    MODE_FULL: "全量（含真实抓屏与固件握手）",
}

#: 核心运行时依赖：缺任何一个都不可能跑起来
REQUIRED_MODULES: dict[str, str] = {
    "numpy": "数值计算",
    "cv2": "OpenCV 视觉感知",
    "serial": "pyserial 串口",
    "mss": "mss 抓屏",
}

#: 可选依赖：缺失只降级，不阻断
OPTIONAL_MODULES: dict[str, str] = {
    "PIL": "Pillow（抓屏兜底）",
    "ultralytics": "YOLO 识别（体积大，不随包分发）",
    "torch": "YOLO 推理后端",
}

MIN_PYTHON: tuple[int, int, int] = (3, 13, 0)
MAX_TESTED_PYTHON: tuple[int, int, int] = (3, 14, 0)
MIN_FREE_DISK_GB = 1.0
DEFAULT_FIRMWARE_TIMEOUT_SEC = 10.0
DEFAULT_LOG_DIR = "logs"


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True, slots=True)
class CheckResult:
    """单项自检结果：状态 + 中文说明 + 可执行修复建议 + 结构化细节。"""

    check_id: str
    label: str
    status: str
    summary: str
    hint: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in STATUS_LABELS:
            raise ValueError(f"未知自检状态：{self.status!r}（可选 {sorted(STATUS_LABELS)}）")

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    def to_mapping(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "label": self.label,
            "status": self.status,
            "status_label": self.status_label,
            "summary": self.summary,
            "hint": self.hint,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True, slots=True)
class SelfCheckReport:
    """一份完整自检报告：环境快照 + 全部检查项 + 结论。"""

    mode: str
    generated_at: str
    environment: dict[str, Any]
    results: tuple[CheckResult, ...]

    def counts(self) -> dict[str, int]:
        counts = {status: 0 for status in STATUS_LABELS}
        for result in self.results:
            counts[result.status] += 1
        return counts

    @property
    def failed(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if result.status == STATUS_FAIL)

    @property
    def warned(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if result.status == STATUS_WARN)

    @property
    def skipped(self) -> tuple[CheckResult, ...]:
        return tuple(result for result in self.results if result.status == STATUS_SKIP)

    @property
    def ok(self) -> bool:
        """无 FAIL 即视为「本机自检未阻断」，不代表实机验收通过。"""
        return not self.failed

    def to_mapping(self) -> dict[str, Any]:
        counts = self.counts()
        return {
            "mode": self.mode,
            "mode_label": MODE_LABELS.get(self.mode, self.mode),
            "generated_at": self.generated_at,
            "environment": dict(self.environment),
            "counts": counts,
            "ok": self.ok,
            "verdict": self.verdict(),
            "results": [result.to_mapping() for result in self.results],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_mapping(), ensure_ascii=False, indent=2)

    def verdict(self) -> str:
        counts = self.counts()
        if counts[STATUS_FAIL]:
            return (
                f"存在 {counts[STATUS_FAIL]} 项失败（阻断），请按「修复建议」处理完再继续验收"
            )
        if counts[STATUS_WARN]:
            return (
                f"未发现阻断项；有 {counts[STATUS_WARN]} 项告警需要人工确认"
                "（告警不代表失败，但要在验收记录里写明判断）"
            )
        return "全部检查通过（离线/本机范围内）"

    def to_markdown(self) -> str:
        counts = self.counts()
        env = self.environment
        lines = [
            "# ZDH 自检报告",
            "",
            f"- 生成时间：{self.generated_at}",
            f"- 自检模式：{MODE_LABELS.get(self.mode, self.mode)}",
            f"- 平台：{env.get('platform_text', '未知')}",
            f"- Python：{env.get('python_version', '未知')}（{env.get('python_executable', '')}）",
            f"- 结论：**{self.verdict()}**",
            "",
            "| 结果 | 数量 |",
            "| --- | --- |",
        ]
        for status, label in STATUS_LABELS.items():
            lines.append(f"| {label} | {counts[status]} |")
        lines.extend(
            [
                "",
                "| 编号 | 检查项 | 结果 | 说明 |",
                "| --- | --- | --- | --- |",
            ]
        )
        for result in self.results:
            lines.append(
                "| `{}` | {} | {} | {} |".format(
                    result.check_id,
                    _escape_cell(result.label),
                    result.status_label,
                    _escape_cell(result.summary),
                )
            )

        problems = [result for result in self.results if result.status in (STATUS_FAIL, STATUS_WARN)]
        lines.extend(["", "## 需要处理的问题", ""])
        if problems:
            for index, result in enumerate(problems, start=1):
                lines.append(
                    f"{index}. `{result.check_id}`（{result.status_label}）：{result.summary}"
                )
                if result.hint:
                    lines.append(f"   修复建议：{result.hint}")
        else:
            lines.append("无。")

        skipped = self.skipped
        lines.extend(["", "## 本次跳过的检查（不代表通过）", ""])
        if skipped:
            for result in skipped:
                lines.append(f"- `{result.check_id}`：{result.summary}")
        else:
            lines.append("无。")

        lines.extend(
            [
                "",
                "## 使用说明",
                "",
                "- 本报告只覆盖「本机能探测到的部分」：离线模式下所有实机项都会列为跳过。",
                "- 需要实机数据才能判定的项目，必须按 `acceptance/checklist.md` 在 Windows 实机逐项打勾，",
                "  报告中不会用离线结果冒充实机通过。",
                "- 自检与长跑分析的分工见 [验收包说明](../acceptance/README.md)。",
                "",
            ]
        )
        return "\n".join(lines)


# ---------------------------------------------------------------- 默认探测


def probe_dependencies() -> dict[str, str | None]:
    """探测依赖可导入性与版本；未安装返回 None（不抛异常）。"""
    versions: dict[str, str | None] = {}
    for name in (*REQUIRED_MODULES, *OPTIONAL_MODULES):
        versions[name] = _module_version(name)
    return versions


def _module_version(name: str) -> str | None:
    try:
        module = __import__(name)
    except Exception:  # 导入失败即视为缺失（例如缺少系统库），由上层给中文提示
        return None
    version = getattr(module, "__version__", None)
    if version:
        return str(version)
    if name == "serial":
        return getattr(module, "VERSION", None) and str(module.VERSION)
    if name == "tkinter":
        return str(getattr(module, "TkVersion", "")) or "内置"
    return "已安装"


def platform_text() -> str:
    """人类可读的平台描述：Windows 版本 / 其他系统发行版。"""
    try:
        text = platform.platform()
    except Exception:  # 平台探测属系统边界，失败不得打断自检
        text = sys.platform
    return text


def _probe_admin() -> bool:
    """Windows 下判断是否具备管理员权限；非 Windows 恒为 False。"""
    if sys.platform != "win32":
        return False
    return bool(__import__("ctypes").windll.shell32.IsUserAnAdmin() != 0)


def _probe_windows() -> list[str]:
    """枚举可见顶层窗口标题（复用配置页实现，避免第二份系统调用）。"""
    from tools.config_ui import list_window_titles

    return list(list_window_titles())


def _probe_serial_ports() -> list[str]:
    """列出本机串口（pyserial 缺失时由上层给出中文提示）。"""
    from tools.config_ui import list_serial_ports

    return list(list_serial_ports())


def _probe_capture(window_title: str) -> tuple[str, str]:
    """抓一帧窗口客户区验证抓屏能力；返回（ok/warn/fail, 中文说明）。"""
    if sys.platform != "win32":
        return "fail", "当前系统不是 Windows，无法验证客户区抓屏"
    if not window_title:
        return "warn", "未提供 --window-title，只检查抓屏依赖，未做真实抓屏"
    from capture.window_source import WindowFrameSource

    source: Any = None
    try:
        source = WindowFrameSource(window_title=window_title)
        packet = source.read_frame()
    finally:
        if source is not None:
            try:
                source.close()
            except Exception:  # 关闭失败只影响句柄回收，不改变自检结论
                pass
    if packet is None:
        return "fail", "抓取窗口失败：窗口可能未打开、已最小化或标题不匹配"
    if packet.is_black:
        return "warn", f"抓到 {packet.width}x{packet.height} 但画面全黑（可能被遮挡或未渲染）"
    return "ok", f"抓屏成功：{packet.width}x{packet.height}，未全黑"


def _probe_firmware(port: str, timeout: float = DEFAULT_FIRMWARE_TIMEOUT_SEC) -> tuple[str, str]:
    """打开串口做一次固件版本握手；返回（固件状态, 中文说明）。

    状态取值与 `hardware.leonardo_serial` 一致：ok / outdated / unversioned / invalid / pending。
    本函数只查询版本与关闭端口，绝不发送任何键鼠指令。
    """
    from hardware.leonardo_serial import (
        FIRMWARE_STATUS_PENDING,
        LeonardoSerialBackend,
        format_firmware_version,
    )

    backend: LeonardoSerialBackend | None = None
    try:
        backend = LeonardoSerialBackend(port=port, firmware_policy="warn")
        deadline = time.monotonic() + max(0.1, float(timeout))
        while time.monotonic() < deadline:
            if backend.firmware_status != FIRMWARE_STATUS_PENDING:
                break
            time.sleep(0.05)
        status = backend.firmware_status
        version = backend.firmware_version
        minimum = format_firmware_version(backend.min_firmware_version)
    finally:
        if backend is not None:
            backend.close()
    if status == FIRMWARE_STATUS_PENDING:
        return status, f"串口 {port} 已打开，但 {timeout:.0f}s 内未收到版本回话"
    if status == "ok":
        return status, f"控制板 {port} 固件 v{version}（最低要求 v{minimum}）"
    if status == "outdated":
        return status, f"控制板 {port} 固件 v{version} 低于最低要求 v{minimum}，需按文档升级"
    if status == "unversioned":
        return status, f"控制板 {port} 不认识 V 查询（旧固件，未提供版本号）"
    return status, f"控制板 {port} 版本回话无法解析，请检查固件是否为本仓库版本"


def _probe_tkinter() -> tuple[bool, str]:
    from tools.config_ui import tkinter_available

    return tkinter_available()


def _probe_hotkeys() -> tuple[bool, str]:
    from runtime.hotkeys import check_hotkey_accessibility

    return check_hotkey_accessibility()


def probe_writable(directory: Path) -> str:
    """真实写一个探针文件验证可写；返回空串表示可写，否则返回中文原因。"""
    probe = directory / f".zdh_selfcheck_{int(time.time() * 1000)}.tmp"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        probe.write_text("zdh selfcheck\n", encoding="utf-8")
    except OSError as exc:
        return f"目录不可写：{directory}（{exc}）"
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return ""


# ---------------------------------------------------------------- 自检上下文


@dataclass(frozen=True, slots=True)
class SelfCheckContext:
    """自检所需的全部输入与探测器；测试可整体替换，无需真实平台。

    frozen + 显式依赖注入，保证每个检查函数都是纯函数式（输入固定 → 结论固定）。
    """

    mode: str = MODE_OFFLINE
    root: Path = ROOT
    python_version: tuple[int, int, int] = tuple(sys.version_info[:3])  # type: ignore[assignment]
    python_executable: str = sys.executable
    platform_name: str = sys.platform
    os_text: str = ""
    window_title: str = ""
    serial_port: str = ""
    firmware_timeout_sec: float = DEFAULT_FIRMWARE_TIMEOUT_SEC
    map_path: Path = Path("maps/default_map.json")
    map_override_path: Path | None = None
    skill_path: Path = Path("config/skills/warrior.json")
    physics_path: Path = Path("config/physics_profile.json")
    user_config_path: Path = Path("config/user_config.json")
    log_dir: Path = Path(DEFAULT_LOG_DIR)
    blackbox_dir: Path = Path(DEFAULT_LOG_DIR) / "blackbox"
    model_path: Path = Path("models/best.pt")
    template_dir: Path = Path("models/templates")
    deps: dict[str, str | None] = field(default_factory=dict)
    admin_probe: Callable[[], bool] = _probe_admin
    window_lister: Callable[[], list[str]] = _probe_windows
    capture_probe: Callable[[], tuple[str, str]] = lambda: ("warn", "未配置抓屏探测")
    serial_lister: Callable[[], list[str]] = _probe_serial_ports
    firmware_probe: Callable[[str], tuple[str, str]] = _probe_firmware
    tkinter_probe: Callable[[], tuple[bool, str]] = _probe_tkinter
    hotkey_probe: Callable[[], tuple[bool, str]] = _probe_hotkeys
    writable_probe: Callable[[Path], str] = probe_writable
    disk_usage: Callable[[Path], Any] = shutil.disk_usage

    @property
    def is_windows(self) -> bool:
        return self.platform_name == "win32"


def make_context(args: argparse.Namespace) -> SelfCheckContext:
    """按命令行参数构建上下文；默认值来自统一配置文件，避免第二套路径常量。"""
    from config.user_config import (
        DEFAULT_MAP_PATH,
        DEFAULT_PHYSICS_PATH,
        DEFAULT_SKILL_PATH,
        DEFAULT_USER_CONFIG_PATH,
    )

    mode = args.mode
    window_title = args.window_title or ""
    deps = probe_dependencies()
    return SelfCheckContext(
        mode=mode,
        root=ROOT,
        python_version=tuple(sys.version_info[:3]),  # type: ignore[arg-type]
        python_executable=sys.executable,
        platform_name=sys.platform,
        os_text=platform_text(),
        window_title=window_title,
        serial_port=args.serial_port or "",
        firmware_timeout_sec=float(args.firmware_timeout),
        map_path=Path(args.map or DEFAULT_MAP_PATH),
        map_override_path=Path(args.map_override) if args.map_override else None,
        skill_path=Path(args.skills or DEFAULT_SKILL_PATH),
        physics_path=Path(args.physics or DEFAULT_PHYSICS_PATH),
        user_config_path=Path(args.config or DEFAULT_USER_CONFIG_PATH),
        log_dir=Path(args.log_dir or DEFAULT_LOG_DIR),
        blackbox_dir=(
            Path(args.blackbox_dir)
            if args.blackbox_dir
            else Path(args.log_dir or DEFAULT_LOG_DIR) / "blackbox"
        ),
        model_path=Path(args.model or "models/best.pt"),
        template_dir=Path(args.template_dir or "models/templates"),
        deps=deps,
        capture_probe=lambda: _probe_capture(window_title),
        firmware_probe=lambda port: _probe_firmware(port, float(args.firmware_timeout)),
    )


# ---------------------------------------------------------------- 单项检查


def check_python(ctx: SelfCheckContext) -> CheckResult:
    version = ".".join(str(part) for part in ctx.python_version)
    detail = {"version": version, "executable": ctx.python_executable}
    if ctx.python_version < MIN_PYTHON:
        return CheckResult(
            "env.python",
            "Python 版本",
            STATUS_FAIL,
            f"当前 Python {version}，低于要求的 3.13",
            hint="请安装 Python 3.13（与已验证版本一致），并确认 `python -V` 输出 3.13.x",
            detail=detail,
        )
    if ctx.python_version >= MAX_TESTED_PYTHON:
        return CheckResult(
            "env.python",
            "Python 版本",
            STATUS_WARN,
            f"当前 Python {version} 高于已验证范围（3.13.x）",
            hint="新版本可能改变依赖行为；建议用 Python 3.13 建虚拟环境后复验",
            detail=detail,
        )
    if not ctx.python_executable:
        return CheckResult(
            "env.python",
            "Python 版本",
            STATUS_FAIL,
            "无法确定当前 Python 解释器路径",
            hint="请用 `python -V` 与 `where python`（Windows）确认解释器可用",
            detail=detail,
        )
    return CheckResult(
        "env.python", "Python 版本", STATUS_PASS, f"Python {version}，符合要求", detail=detail
    )


def check_dependencies(ctx: SelfCheckContext) -> CheckResult:
    deps = dict(ctx.deps) if ctx.deps else probe_dependencies()
    missing = [name for name in REQUIRED_MODULES if not deps.get(name)]
    optional_missing = [name for name in OPTIONAL_MODULES if not deps.get(name)]
    installed = {
        name: deps.get(name) for name in REQUIRED_MODULES if deps.get(name)
    }
    detail = {
        "required": installed,
        "required_missing": missing,
        "optional_missing": optional_missing,
    }
    if missing:
        names = "、".join(missing)
        return CheckResult(
            "env.deps",
            "第三方依赖",
            STATUS_FAIL,
            f"缺少核心依赖：{names}",
            hint="在程序目录执行 `pip install -r requirements.txt`（固定版本，勿随意升级）",
            detail=detail,
        )
    summary = "、".join(f"{name} {version}" for name, version in installed.items())
    if optional_missing:
        summary += f"（可选未装：{'、'.join(optional_missing)}，会按文档降级）"
    return CheckResult("env.deps", "第三方依赖", STATUS_PASS, summary, detail=detail)


def check_admin(ctx: SelfCheckContext) -> CheckResult:
    if not ctx.is_windows:
        return CheckResult(
            "env.admin",
            "管理员权限",
            STATUS_SKIP,
            "非 Windows：无管理员权限概念，完整链路需在 Windows 实机确认",
        )
    try:
        is_admin = bool(ctx.admin_probe())
    except Exception as exc:  # 权限探测失败必须显式报告
        return CheckResult(
            "env.admin",
            "管理员权限",
            STATUS_FAIL,
            f"管理员权限探测异常：{type(exc).__name__}: {exc}",
            hint="请检查是否被杀软/组策略拦截；可先手动确认能否右键「以管理员身份运行」",
        )
    if is_admin:
        return CheckResult(
            "env.admin", "管理员权限", STATUS_PASS, "已具备管理员权限，全局热键不会被拦截"
        )
    return CheckResult(
        "env.admin",
        "管理员权限",
        STATUS_WARN,
        "当前不是管理员权限：若游戏以管理员运行，F9/F10/F12 会被系统拦截",
        hint="关掉本窗口，右键终端选择「以管理员身份运行」后重新自检",
    )


def check_os(ctx: SelfCheckContext) -> CheckResult:
    text = ctx.os_text or platform_text()
    detail = {"platform": ctx.platform_name, "text": text}
    if not ctx.is_windows:
        return CheckResult(
            "env.os",
            "操作系统",
            STATUS_SKIP,
            f"当前系统不是 Windows（{text}）：只能验证离线逻辑，抓屏/热键/串口 HID 不可用",
            hint="完整链路请在 Windows 10/11 实机验收（见 acceptance/README.md）",
            detail=detail,
        )
    return CheckResult("env.os", "操作系统", STATUS_PASS, f"Windows：{text}", detail=detail)


def check_windows(ctx: SelfCheckContext) -> CheckResult:
    if not ctx.is_windows:
        return CheckResult(
            "platform.window",
            "窗口枚举",
            STATUS_SKIP,
            "非 Windows：窗口枚举由系统 API 提供，本机不可用",
        )
    try:
        titles = list(ctx.window_lister())
    except Exception as exc:
        return CheckResult(
            "platform.window",
            "窗口枚举",
            STATUS_FAIL,
            f"窗口枚举失败：{type(exc).__name__}: {exc}",
            hint="请确认当前是交互式桌面会话（远程桌面最小化/服务会话下枚举会失败）",
        )
    detail = {"window_count": len(titles), "sample": titles[:10]}
    if not titles:
        return CheckResult(
            "platform.window",
            "窗口枚举",
            STATUS_WARN,
            "未枚举到任何可见窗口（可能没有桌面会话或全部最小化）",
            hint="在正常桌面登录后重试；并确认游戏窗口未最小化",
            detail=detail,
        )
    if ctx.window_title:
        keyword = ctx.window_title.lower()
        matched = [title for title in titles if keyword in title.lower()]
        detail["matched"] = matched[:5]
        if not matched:
            return CheckResult(
                "platform.window",
                "窗口枚举",
                STATUS_WARN,
                f"已枚举 {len(titles)} 个窗口，但没有标题包含「{ctx.window_title}」",
                hint="先启动游戏并保持窗口化；标题只需包含关键词（见 docs/config_ui.md 第 2 步）",
                detail=detail,
            )
        return CheckResult(
            "platform.window",
            "窗口枚举",
            STATUS_PASS,
            f"已匹配游戏窗口：{matched[0]}",
            detail=detail,
        )
    return CheckResult(
        "platform.window",
        "窗口枚举",
        STATUS_PASS,
        f"已枚举 {len(titles)} 个可见窗口（未指定 --window-title，未做匹配）",
        detail=detail,
    )


def check_capture(ctx: SelfCheckContext) -> CheckResult:
    if not ctx.is_windows:
        return CheckResult(
            "platform.capture",
            "抓屏能力",
            STATUS_SKIP,
            "非 Windows：客户区抓屏依赖 Win32 API，本机不可用",
            hint="在 Windows 实机用 `--full --window-title MapleStory` 复验",
        )
    try:
        status, message = ctx.capture_probe()
    except Exception as exc:
        return CheckResult(
            "platform.capture",
            "抓屏能力",
            STATUS_FAIL,
            f"抓屏探测异常：{type(exc).__name__}: {exc}",
            hint="请确认已安装 mss（或 pillow），且游戏窗口未最小化、未被遮挡",
        )
    if status == "ok":
        return CheckResult("platform.capture", "抓屏能力", STATUS_PASS, message)
    if status == "warn":
        return CheckResult(
            "platform.capture",
            "抓屏能力",
            STATUS_WARN,
            message,
            hint="用 --full --window-title <游戏窗口标题> 做一次真实抓屏，确认画面不是全黑",
        )
    return CheckResult(
        "platform.capture",
        "抓屏能力",
        STATUS_FAIL,
        message,
        hint="确认游戏窗口已打开且未最小化；必要时改用窗口化模式并检查抓屏依赖",
    )


def check_serial(ctx: SelfCheckContext) -> CheckResult:
    try:
        ports = list(ctx.serial_lister())
    except Exception as exc:
        return CheckResult(
            "hardware.serial",
            "串口列表",
            STATUS_FAIL,
            f"串口枚举失败：{type(exc).__name__}: {exc}",
            hint="请执行 `pip install -r requirements.txt` 确认 pyserial 已安装",
        )
    detail = {"ports": ports, "platform": ctx.platform_name}
    if not ports:
        return CheckResult(
            "hardware.serial",
            "串口列表",
            STATUS_WARN,
            "未发现任何串口（控制板可能没插、数据线只能充电或驱动未装）",
            hint="换一根数据线并确认设备管理器出现「Arduino Leonardo」后重试",
            detail=detail,
        )
    note = "（本机非 Windows：端口名与驱动需在实机确认）" if not ctx.is_windows else ""
    return CheckResult(
        "hardware.serial",
        "串口列表",
        STATUS_PASS,
        f"发现串口：{'、'.join(ports)}{note}",
        detail=detail,
    )


def check_firmware(ctx: SelfCheckContext) -> CheckResult:
    if ctx.mode != MODE_FULL:
        return CheckResult(
            "hardware.firmware",
            "固件握手",
            STATUS_SKIP,
            "未启用 --full：固件握手会真正打开串口，默认不做（避免与运行中的 ZDH 抢端口）",
            hint="实机验收时执行 `python tools/selfcheck.py --full --serial-port COM3`",
        )
    if not ctx.serial_port:
        return CheckResult(
            "hardware.firmware",
            "固件握手",
            STATUS_SKIP,
            "未提供 --serial-port：无法做固件握手",
            hint="先插好 Leonardo，确认端口号（如 COM3）后重试",
        )
    try:
        status, message = ctx.firmware_probe(ctx.serial_port)
    except Exception as exc:
        return CheckResult(
            "hardware.firmware",
            "固件握手",
            STATUS_FAIL,
            f"串口 {ctx.serial_port} 打开失败：{type(exc).__name__}: {exc}",
            hint="确认端口号正确、未被 ZDH/串口监视器占用，并已安装驱动",
            detail={"port": ctx.serial_port},
        )
    detail = {"port": ctx.serial_port, "firmware_status": status}
    if status == "ok":
        return CheckResult("hardware.firmware", "固件握手", STATUS_PASS, message, detail=detail)
    if status in ("outdated", "unversioned", "invalid"):
        return CheckResult(
            "hardware.firmware",
            "固件握手",
            STATUS_WARN,
            message,
            hint="按 docs/firmware_flashing.md 重新刷入本仓库固件（最低 v1.1.0）后复验",
            detail=detail,
        )
    return CheckResult(
        "hardware.firmware",
        "固件握手",
        STATUS_FAIL,
        message,
        hint="可能是旧固件、板子被复位或波特率不符；先按刷机文档重刷固件再试",
        detail=detail,
    )


def check_map(ctx: SelfCheckContext) -> CheckResult:
    try:
        from config.user_config import inspect_map_file

        inspection = inspect_map_file(ctx.map_path, ctx.map_override_path)
    except ImportError as exc:
        return CheckResult(
            "config.map",
            "地图体检",
            STATUS_FAIL,
            f"地图检查模块不可用：{exc}",
            hint="确认在 ZDH 程序目录下运行本工具（spatial/ 与 config/ 必须齐全）",
        )
    except ValueError as exc:
        message = str(exc)
        if "不存在" in message:
            return CheckResult(
                "config.map",
                "地图体检",
                STATUS_WARN,
                f"地图文件缺失：{ctx.map_path}（运行时会降级为单平台占位地图）",
                hint="运行 `python tools/calibrate_map.py` 标定，或先用默认地图演练",
                detail={"map_path": str(ctx.map_path)},
            )
        return CheckResult(
            "config.map",
            "地图体检",
            STATUS_FAIL,
            f"地图体检未通过：{message}",
            hint=f"运行 `python tools/map_check.py --map {ctx.map_path}` 查看具体缺失边",
            detail={"map_path": str(ctx.map_path)},
        )
    detail = {
        "map_id": inspection.map_id,
        "nodes": inspection.node_count,
        "edges": inspection.edge_count,
        "warnings": list(inspection.warnings),
    }
    summary = (
        f"地图 {inspection.map_id}：{inspection.node_count} 个平台 / "
        f"{inspection.edge_count} 条边"
    )
    if inspection.warnings:
        return CheckResult(
            "config.map",
            "地图体检",
            STATUS_WARN,
            summary + f"，{len(inspection.warnings)} 条 WARNING",
            hint="WARNING 不阻断，但请确认是否为预期（详见 docs/map_schema.md）",
            detail=detail,
        )
    return CheckResult("config.map", "地图体检", STATUS_PASS, summary, detail=detail)


def check_skills(ctx: SelfCheckContext) -> CheckResult:
    try:
        from config.user_config import inspect_skill_file

        inspection = inspect_skill_file(ctx.skill_path)
    except ImportError as exc:
        return CheckResult(
            "config.skills",
            "技能档案",
            STATUS_FAIL,
            f"技能档案模块不可用：{exc}",
            hint="确认在 ZDH 程序目录下运行本工具（config/ 必须齐全）",
        )
    except ValueError as exc:
        message = str(exc)
        if "不存在" in message or "找不到" in message:
            return CheckResult(
                "config.skills",
                "技能档案",
                STATUS_WARN,
                f"技能档案缺失：{ctx.skill_path}",
                hint="从 config/skills/warrior.json 复制一份并按职业修改（见 docs/calibration_guide.md 第 5 步）",
            )
        return CheckResult(
            "config.skills",
            "技能档案",
            STATUS_FAIL,
            f"技能档案校验失败：{message}",
            hint="按报错指出的字段名修正 JSON；不要留 TODO 或非数字值",
        )
    detail = {
        "attack_count": inspection.attack_count,
        "unverified": list(inspection.unverified),
    }
    if inspection.unverified:
        return CheckResult(
            "config.skills",
            "技能档案",
            STATUS_WARN,
            f"{inspection.attack_count} 个攻击技能，{len(inspection.unverified)} 个仍为「待实机标定」："
            + "、".join(inspection.unverified),
            hint="按 docs/calibration_guide.md 实测射程/锁定后把 calibration_status 改为「实测」",
            detail=detail,
        )
    return CheckResult(
        "config.skills",
        "技能档案",
        STATUS_PASS,
        f"{inspection.attack_count} 个攻击技能，全部已实测",
        detail=detail,
    )


def check_physics(ctx: SelfCheckContext) -> CheckResult:
    try:
        from config.physics_profile import load_physics_profile

        messages: list[str] = []
        profile = load_physics_profile(ctx.physics_path, warn=messages.append)
    except ImportError as exc:
        return CheckResult(
            "config.physics",
            "物理档案",
            STATUS_FAIL,
            f"物理档案模块不可用：{exc}",
            hint="确认在 ZDH 程序目录下运行本工具（config/ 必须齐全）",
        )
    except ValueError as exc:
        return CheckResult(
            "config.physics",
            "物理档案",
            STATUS_FAIL,
            f"物理档案校验失败：{exc}",
            hint="按报错字段修正，或运行 `python tools/calibrate_physics.py --write` 重新生成",
        )
    resolved = Path(ctx.physics_path)
    if not resolved.is_file():
        return CheckResult(
            "config.physics",
            "物理档案",
            STATUS_WARN,
            f"物理档案不存在：{resolved}（运行时会使用内置估计值）",
            hint="运行 `python tools/calibrate_physics.py --write` 生成，或按 docs/calibration_guide.md 第 4 步实测",
            detail={"messages": messages},
        )
    detail = {
        "degraded_fields": list(profile.degraded_fields),
        "warnings": messages,
    }
    if profile.degraded_fields:
        return CheckResult(
            "config.physics",
            "物理档案",
            STATUS_WARN,
            f"物理档案缺少字段，已降级为内置估计：{list(profile.degraded_fields)}",
            hint="按 docs/calibration_guide.md 第 4 步补齐后重新生成",
            detail=detail,
        )
    if messages:
        return CheckResult(
            "config.physics",
            "物理档案",
            STATUS_WARN,
            f"物理档案可加载，但有 {len(messages)} 条提示",
            hint="请逐条确认（多为「内置估计」提示）",
            detail=detail,
        )
    return CheckResult("config.physics", "物理档案", STATUS_PASS, "物理档案加载正常", detail=detail)


def check_config_ui(ctx: SelfCheckContext) -> CheckResult:
    try:
        available, message = ctx.tkinter_probe()
    except Exception as exc:
        return CheckResult(
            "config.ui",
            "配置页可用性",
            STATUS_FAIL,
            f"配置页可用性探测异常：{type(exc).__name__}: {exc}",
            hint="确认 Python 自带 tkinter（Windows 官方安装包默认包含）",
        )
    if available:
        return CheckResult("config.ui", "配置页可用性", STATUS_PASS, message)
    return CheckResult(
        "config.ui",
        "配置页可用性",
        STATUS_WARN,
        message,
        hint="没有图形环境时无法开配置页；可在 Windows 实机运行 `python run_bot.py --config-ui`",
    )


def check_user_config(ctx: SelfCheckContext) -> CheckResult:
    path = Path(ctx.user_config_path)
    if not path.is_file():
        return CheckResult(
            "config.user",
            "用户配置文件",
            STATUS_WARN,
            f"尚未生成 {path}（启动时会回退 config/default_bot.json）",
            hint="运行 `python run_bot.py --config-ui` 按向导生成（见 docs/config_ui.md）",
            detail={"path": str(path)},
        )
    try:
        from config.user_config import load_user_config

        config = load_user_config(path, require_exists=True)
    except ImportError as exc:
        return CheckResult(
            "config.user",
            "用户配置文件",
            STATUS_FAIL,
            f"用户配置模块不可用：{exc}",
            hint="确认在 ZDH 程序目录下运行本工具",
        )
    except ValueError as exc:
        return CheckResult(
            "config.user",
            "用户配置文件",
            STATUS_FAIL,
            f"用户配置损坏：{exc}",
            hint="删掉或备份 config/user_config.json 后运行 `python run_bot.py --config-ui` 重新生成",
            detail={"path": str(path)},
        )
    assert config is not None  # require_exists=True 时不会返回 None
    return CheckResult(
        "config.user",
        "用户配置文件",
        STATUS_PASS,
        f"配置可加载：窗口「{config.window_title}」/ 地图 {config.map_path} / 技能 {config.skill_path}",
        detail={
            "path": str(path),
            "window_title": config.window_title,
            "serial_port": config.serial_port,
            "map_path": config.map_path,
            "skill_path": config.skill_path,
            "detect_interval": config.detect_interval,
        },
    )


def check_hotkeys(ctx: SelfCheckContext) -> CheckResult:
    if not ctx.is_windows:
        return CheckResult(
            "safety.hotkeys",
            "热键接口",
            STATUS_SKIP,
            "非 Windows：全局热键读取依赖 Win32 API，本机不可用",
            hint="在 Windows 实机按 F9/F10/F11/F12 实测（见 acceptance/checklist.md）",
        )
    try:
        accessible, message = ctx.hotkey_probe()
    except Exception as exc:
        return CheckResult(
            "safety.hotkeys",
            "热键接口",
            STATUS_FAIL,
            f"热键自检异常：{type(exc).__name__}: {exc}",
            hint="检查输入法/安全软件是否占用 F9~F12，并确认以管理员身份运行",
        )
    if accessible:
        return CheckResult("safety.hotkeys", "热键接口", STATUS_PASS, message)
    return CheckResult(
        "safety.hotkeys",
        "热键接口",
        STATUS_WARN,
        message,
        hint="右键终端「以管理员身份运行」；仍失败请记录到验收报告",
    )


def check_storage(ctx: SelfCheckContext) -> CheckResult:
    log_dir = Path(ctx.log_dir)
    try:
        error = ctx.writable_probe(log_dir)
    except Exception as exc:  # 探针自身异常也要显式暴露
        error = f"日志目录探测异常：{type(exc).__name__}: {exc}"
    if error:
        return CheckResult(
            "storage.logs",
            "日志与磁盘",
            STATUS_FAIL,
            error,
            hint="把程序放到有写入权限的目录（如桌面、D:\\ZDH），不要放在 Program Files 根下",
            detail={"log_dir": str(log_dir)},
        )
    try:
        usage = ctx.disk_usage(log_dir)
        free_gb = float(usage.free) / (1024**3)
    except Exception as exc:
        return CheckResult(
            "storage.logs",
            "日志与磁盘",
            STATUS_WARN,
            f"日志目录可写，但读取磁盘剩余空间失败：{type(exc).__name__}: {exc}",
            hint="请手动确认磁盘剩余空间充足（8h/24h 长跑建议预留 5GB 以上）",
            detail={"log_dir": str(log_dir)},
        )
    detail = {
        "log_dir": str(log_dir),
        "blackbox_dir": str(ctx.blackbox_dir),
        "free_gb": round(free_gb, 2),
    }
    if free_gb < MIN_FREE_DISK_GB:
        return CheckResult(
            "storage.logs",
            "日志与磁盘",
            STATUS_WARN,
            f"日志目录可写，但磁盘仅剩 {free_gb:.2f}GB",
            hint="长跑前清理磁盘；日志默认按小时切分并保留 3 天",
            detail=detail,
        )
    return CheckResult(
        "storage.logs",
        "日志与磁盘",
        STATUS_PASS,
        f"日志目录可写（{log_dir}），剩余 {free_gb:.1f}GB",
        detail=detail,
    )


def check_models(ctx: SelfCheckContext) -> CheckResult:
    model = Path(ctx.model_path)
    # 与模板识别保持一致：支持 models/templates/<怪物ID>/*.png 这种按怪物分文件夹存放
    templates = sorted(
        path
        for pattern in ("*.png", "*.jpg", "*.jpeg", "*.bmp")
        for path in Path(ctx.template_dir).rglob(pattern)
        if path.is_file()
    )
    detail = {
        "model": str(model),
        "model_exists": model.is_file(),
        "template_count": len(templates),
    }
    if model.is_file():
        return CheckResult(
            "resources.models", "模型与模板", STATUS_PASS, f"已找到 YOLO 权重：{model}", detail=detail
        )
    if templates:
        return CheckResult(
            "resources.models",
            "模型与模板",
            STATUS_PASS,
            f"已找到 {len(templates)} 个怪物模板（模板匹配模式）",
            detail=detail,
        )
    return CheckResult(
        "resources.models",
        "模型与模板",
        STATUS_WARN,
        "未找到 YOLO 权重与怪物模板：程序会降级为「不主动攻击」",
        hint="把 best.pt 放到 models/，或把怪物截图放到 models/templates/（见 README 第 4 节）",
        detail=detail,
    )


#: 检查注册表：顺序即报告顺序，新增检查只需追加一行
CHECKS: tuple[Callable[[SelfCheckContext], CheckResult], ...] = (
    check_python,
    check_dependencies,
    check_admin,
    check_os,
    check_windows,
    check_capture,
    check_serial,
    check_firmware,
    check_map,
    check_skills,
    check_physics,
    check_config_ui,
    check_user_config,
    check_hotkeys,
    check_storage,
    check_models,
)


# ---------------------------------------------------------------- 编排与报告


def _run_one(check: Callable[[SelfCheckContext], CheckResult], ctx: SelfCheckContext) -> CheckResult:
    """执行单项检查；任何未预期异常都转成 FAIL，绝不中断整份报告。"""
    try:
        return check(ctx)
    except Exception as exc:
        return CheckResult(
            getattr(check, "__name__", "unknown"),
            getattr(check, "__name__", "unknown"),
            STATUS_FAIL,
            f"检查执行异常（已捕获，不影响其他项）：{type(exc).__name__}: {exc}",
            hint="这是自检工具内部异常，请把本报告与 `logs/bot.log` 一起反馈",
        )


def run_selfcheck(ctx: SelfCheckContext) -> SelfCheckReport:
    """按注册表顺序执行全部检查并返回报告（纯函数，不做任何落盘）。"""
    results = tuple(_run_one(check, ctx) for check in CHECKS)
    environment = {
        "platform": ctx.platform_name,
        "platform_text": ctx.os_text or platform_text(),
        "python_version": ".".join(str(part) for part in ctx.python_version),
        "python_executable": ctx.python_executable,
        "mode": ctx.mode,
        "root": str(ctx.root),
        "log_dir": str(ctx.log_dir),
        "map_path": str(ctx.map_path),
        "skill_path": str(ctx.skill_path),
        "physics_path": str(ctx.physics_path),
        "user_config": str(ctx.user_config_path),
    }
    return SelfCheckReport(
        mode=ctx.mode,
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        environment=environment,
        results=results,
    )


def default_report_paths(log_dir: Path) -> tuple[Path, Path]:
    """默认落盘位置：<log-dir>/selfcheck/selfcheck_<时间戳>.json/.md。"""
    stamp = time.strftime("%Y%m%dT%H%M%S")
    base = Path(log_dir) / "selfcheck" / f"selfcheck_{stamp}"
    return base.with_suffix(".json"), base.with_suffix(".md")


def write_report(
    report: SelfCheckReport,
    json_path: Path | None,
    markdown_path: Path | None,
) -> tuple[Path | None, Path | None]:
    """把报告写入 JSON 与 Markdown；返回实际写入路径（None 表示未写）。"""
    written: list[Path | None] = []
    payloads: tuple[tuple[Path | None, str], ...] = (
        (json_path, report.to_json()),
        (markdown_path, report.to_markdown()),
    )
    for path, content in payloads:
        if path is None:
            written.append(None)
            continue
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content + ("\n" if not content.endswith("\n") else ""), encoding="utf-8")
        written.append(target)
    return written[0], written[1]


def _escape_cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


# ---------------------------------------------------------------- CLI


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ZDH 自检：检查依赖、权限、抓屏、串口、固件、地图、档案、配置页、热键与日志路径",
        epilog=(
            "退出码：0=没有失败项（允许告警/跳过）；1=存在失败项；2=工具自身错误。"
            "报告会同时写入 logs/selfcheck/，可作为验收证据。"
        ),
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--offline",
        action="store_true",
        help="强制离线模式：只做逻辑与资源检查，不探测窗口/抓屏/热键/固件",
    )
    mode_group.add_argument(
        "--full",
        action="store_true",
        help="全量模式：追加真实抓屏与固件握手（后者需 --serial-port）",
    )
    parser.add_argument("--window-title", default=None, help="游戏窗口标题关键词（如 MapleStory）")
    parser.add_argument("--serial-port", default=None, help="Leonardo 串口（如 COM3），--full 时用于固件握手")
    parser.add_argument("--firmware-timeout", type=float, default=DEFAULT_FIRMWARE_TIMEOUT_SEC,
                        help=f"固件握手最长等待秒数（默认 {DEFAULT_FIRMWARE_TIMEOUT_SEC:g}）")
    parser.add_argument("--map", default=None, help="地图 JSON 路径（默认 maps/default_map.json）")
    parser.add_argument("--map-override", default=None, help="地图覆写 JSON 路径")
    parser.add_argument("--skills", default=None, help="技能档案（默认 config/skills/warrior.json）")
    parser.add_argument("--physics", default=None, help="物理档案（默认 config/physics_profile.json）")
    parser.add_argument("--config", default=None, help="用户配置（默认 config/user_config.json）")
    parser.add_argument("--log-dir", default=DEFAULT_LOG_DIR, help="日志根目录（默认 logs）")
    parser.add_argument("--blackbox-dir", default=None, help="黑匣子目录（默认 <log-dir>/blackbox）")
    parser.add_argument("--model", default=None, help="YOLO 权重路径（默认 models/best.pt）")
    parser.add_argument("--template-dir", default=None, help="怪物模板目录（默认 models/templates）")
    parser.add_argument("--json", default=None, help="JSON 报告输出路径（默认 <log-dir>/selfcheck/）")
    parser.add_argument("--markdown", default=None, help="Markdown 报告输出路径（默认 <log-dir>/selfcheck/）")
    parser.add_argument("--no-write", action="store_true", help="只打印，不落盘")
    parser.add_argument("--quiet", action="store_true", help="不打印 Markdown（仅落盘）")
    return parser


def resolve_mode(args: argparse.Namespace, platform_name: str | None = None) -> str:
    """确定自检模式：显式参数优先，否则 Windows 走全量、其他系统走离线。"""
    if args.offline:
        return MODE_OFFLINE
    if args.full:
        return MODE_FULL
    current = sys.platform if platform_name is None else platform_name
    return MODE_FULL if current == "win32" else MODE_OFFLINE


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    args.mode = resolve_mode(args)
    try:
        ctx = make_context(args)
    except Exception as exc:  # 构建上下文失败（如模块缺失）也要给中文提示
        print(f"[自检无法开始] 初始化失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    report = run_selfcheck(ctx)

    json_path: Path | None
    markdown_path: Path | None
    if args.no_write:
        json_path = markdown_path = None
    else:
        defaults = default_report_paths(Path(args.log_dir or DEFAULT_LOG_DIR))
        json_path = Path(args.json) if args.json else defaults[0]
        markdown_path = Path(args.markdown) if args.markdown else defaults[1]

    try:
        written_json, written_markdown = write_report(report, json_path, markdown_path)
    except OSError as exc:
        print(
            f"[报告落盘失败] {exc}\n"
            "自检结果仍会打印到屏幕；请把程序放到有写入权限的目录后重试。",
            file=sys.stderr,
        )
        written_json = written_markdown = None

    if not args.quiet:
        print(report.to_markdown())
    for label, path in (("JSON", written_json), ("Markdown", written_markdown)):
        if path is not None:
            print(f"{label} 报告：{path}")

    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover - 手工入口
    raise SystemExit(main())
