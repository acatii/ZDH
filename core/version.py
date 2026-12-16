"""ZDH 版本号唯一事实来源：pyproject.toml、UI 标题、--version 与文档共用。

本模块只提供常量与格式化函数，不参与任何运行时决策，也不改变数据契约。
版本号必须与 `pyproject.toml` 的 `project.version` 一致（`tests/test_version.py` 强制）。
"""

from __future__ import annotations

APP_NAME = "ZDH"
APP_VERSION = "1.0.0"
__version__ = APP_VERSION

#: 面向用户的完整版本串，例如 `ZDH 1.0.0`
VERSION_TEXT = f"{APP_NAME} {APP_VERSION}"


def version_text() -> str:
    """返回 `ZDH <版本号>`；供 argparse `--version` 与 UI 标题直接使用。"""
    return VERSION_TEXT
