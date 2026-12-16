"""运行时资源路径解析：同时兼容源码运行与 PyInstaller 冻结（exe）形态。

资源外置策略（见 docs/packaging_plan.md）：
    models/ maps/ config/ logs/ 一律放在 exe 同目录，方便用户替换模型与地图；
    单文件 exe 解包目录（sys._MEIPASS）只作兜底，优先级低于外置目录。

本模块只做路径计算与中文提示，不做任何 I/O 业务决策；缺失资源抛
ResourceMissingError，消息可直接展示给非技术用户，绝不静默返回猜测路径。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

#: 与 exe 同目录、允许用户直接替换的资源目录（打包时外置，不塞进 exe）
EXTERNAL_RESOURCE_DIRS = ("models", "maps", "config", "logs", "docs")


class ResourceMissingError(FileNotFoundError):
    """资源缺失；消息为面向非技术用户的中文提示。"""


def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 冻结产物中。"""
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """单文件 exe 的解包目录（sys._MEIPASS）；源码运行时返回仓库根目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    return Path(__file__).resolve().parents[1]


def app_dir() -> Path:
    """程序所在目录：冻结时为 exe 目录，源码运行时为当前工作目录。"""
    if is_frozen():
        executable = getattr(sys, "executable", "") or ""
        if executable:
            return Path(executable).resolve().parent
    return Path.cwd().resolve()


def resource_candidates(relative: str | Path) -> tuple[Path, ...]:
    """按「外置目录 → 打包兜底目录」给出候选路径；绝对路径只查自身。"""
    path = Path(relative)
    if path.is_absolute():
        return (path,)
    candidates = [app_dir() / path]
    bundled = bundle_dir()
    if bundled != app_dir():
        candidates.append(bundled / path)
    return tuple(candidates)


def resolve_resource(relative: str | Path) -> Path | None:
    """返回第一个存在的候选路径；都不存在时返回 None（不猜路径）。"""
    for candidate in resource_candidates(relative):
        if candidate.exists():
            return candidate
    return None


def _missing_message(relative: Path, label: str, kind: str) -> str:
    searched = "\n".join(f"  - {candidate}" for candidate in resource_candidates(relative))
    kind_text = "目录" if kind == "dir" else "文件"
    return (
        f"缺少 {label}（{kind_text}）：{relative}\n"
        f"已查找以下位置：\n{searched}\n"
        f"修复办法：把 {relative.parent} 目录放到程序同目录"
        f"（{app_dir()}）下，或按 docs/packaging_plan.md 的「资源外置」说明放置后重试。"
    )


def require_resource(
    relative: str | Path,
    label: str = "",
    *,
    kind: str = "file",
) -> Path:
    """要求资源必须存在；缺失时抛中文 ResourceMissingError。"""
    path = Path(relative)
    found = resolve_resource(path)
    if found is not None:
        valid = found.is_dir() if kind == "dir" else found.is_file()
        if valid:
            return found
    raise ResourceMissingError(_missing_message(path, label or path.name, kind))


def ensure_workdir() -> Path:
    """冻结运行时把工作目录切到 exe 同目录，保证外置 config/models/maps/logs 生效。

    源码运行（未冻结）保持调用方当前目录不变，避免影响开发与测试。
    """
    target = app_dir()
    if not is_frozen():
        return target
    try:
        os.chdir(target)
    except OSError as exc:
        raise ResourceMissingError(
            f"无法切换到程序目录：{target}（{exc}）；"
            "请把程序放在有写入权限的目录（例如桌面或 D:\\ZDH）后重试"
        ) from exc
    return target
