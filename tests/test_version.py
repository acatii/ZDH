"""1.0.0 发布打包一致性：版本号唯一来源、UI 标题、spec 与构建脚本/工作流齐备。

这些测试只做「声明与配置是否一致」的静态校验，不构建 exe，也不伪造任何 SHA256。
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

import run_bot
from core.version import APP_VERSION, APP_NAME, VERSION_TEXT, version_text
from tools import config_ui

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = ROOT / "packaging" / "zdh.spec"
BUILD_BAT = ROOT / "packaging" / "build_exe.bat"
SMOKE_BAT = ROOT / "packaging" / "smoke_test.bat"
WINDOWS_WORKFLOW = ROOT / ".github" / "workflows" / "build-windows.yml"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _pyproject_version() -> str:
    return tomllib.loads(_read(ROOT / "pyproject.toml"))["project"]["version"]


# ---------------- 版本号唯一来源 ----------------


def test_version_is_one_zero_zero():
    assert APP_NAME == "ZDH"
    assert APP_VERSION == "1.0.0"
    assert VERSION_TEXT == "ZDH 1.0.0"
    assert version_text() == VERSION_TEXT


def test_pyproject_version_matches_core_version():
    assert _pyproject_version() == APP_VERSION, "pyproject.toml 与 core/version.py 版本号必须一致"


def test_config_ui_title_exposes_version():
    assert APP_VERSION in config_ui.WINDOW_TITLE
    assert "配置向导" in config_ui.WINDOW_TITLE


@pytest.mark.parametrize(
    "relative",
    [
        "README.md",
        "docs/packaging_plan.md",
        "docs/handover.md",
        "docs/support.md",
        "docs/known_limits.md",
        "acceptance/release_checklist.md",
        "acceptance/signoff.md",
    ],
)
def test_release_docs_carry_current_version(relative):
    assert APP_VERSION in _read(ROOT / relative), f"{relative} 未更新到版本 {APP_VERSION}"


def test_no_stale_0_5_0_release_claims():
    stale = []
    for relative in (
        "README.md",
        "pyproject.toml",
        "docs/packaging_plan.md",
        "docs/handover.md",
        "docs/support.md",
        "docs/known_limits.md",
        "acceptance/release_checklist.md",
        "acceptance/signoff.md",
    ):
        if "0.5.0" in _read(ROOT / relative):
            stale.append(relative)
    assert not stale, "仍残留 0.5.0 版本声明：" + "、".join(stale)


# ---------------- CLI 入口 ----------------


def test_cli_supports_version_help_offline_and_config_ui():
    text = run_bot._build_arg_parser().format_help()
    for flag in ("--version", "--help", "--offline", "--config-ui"):
        assert flag in text, f"命令行缺少 {flag}"


def test_cli_version_action_prints_version(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_bot.main(["--version"])
    assert excinfo.value.code == 0
    assert APP_VERSION in capsys.readouterr().out


# ---------------- PyInstaller spec ----------------


def _spec_source() -> str:
    return _read(SPEC_PATH)


def _excludes_block(source: str) -> str:
    match = re.search(r"excludes=\[(.*?)\]", source, re.S)
    assert match is not None, "spec 缺少 excludes 列表"
    return match.group(1)


def test_spec_is_onefile_and_keeps_resources_external():
    source = _spec_source()
    assert "COLLECT(" not in source, "必须是 onefile（不能生成 COLLECT 目录）"
    assert "analysis.binaries" in source and "analysis.datas" in source
    assert "datas=[]" in source, "资源必须外置，不得塞进 exe"


def test_spec_bundles_tkinter_and_config_ui_entry():
    source = _spec_source()
    assert "tools.config_ui" in source, "配置页入口必须打包"
    assert "tools.selfcheck" in source, "离线自检入口必须打包（--offline）"
    assert '"tkinter"' in source
    assert "tkinter" not in _excludes_block(source), "tkinter 不得被排除，否则配置页无法启动"


def test_spec_keeps_yolo_optional_and_excluded():
    excludes = _excludes_block(_spec_source())
    assert '"torch"' in excludes
    assert '"ultralytics"' in excludes


# ---------------- Windows 构建/冒烟脚本与工作流 ----------------


def test_windows_build_script_covers_required_steps():
    assert BUILD_BAT.is_file(), "缺少 packaging/build_exe.bat"
    text = _read(BUILD_BAT)
    for token in ("3.13", "venv", "requirements.txt", "pyinstaller", "zdh.spec", "ZDH.exe", "SHA256", "pause"):
        assert token.lower() in text.lower(), f"build_exe.bat 缺少关键步骤：{token}"


def test_windows_smoke_script_covers_required_checks():
    assert SMOKE_BAT.is_file(), "缺少 packaging/smoke_test.bat"
    text = _read(SMOKE_BAT)
    for token in ("--version", "--help", "--offline", "--config-ui", "ZDH.exe", "pause"):
        assert token in text, f"smoke_test.bat 缺少检查项：{token}"


def test_windows_workflow_is_manual_or_tag_triggered():
    assert WINDOWS_WORKFLOW.is_file(), "缺少 .github/workflows/build-windows.yml"
    text = _read(WINDOWS_WORKFLOW)
    for token in ("workflow_dispatch", "tags:", "windows-latest", "actions/upload-artifact"):
        assert token in text, f"Windows 构建工作流缺少：{token}"
