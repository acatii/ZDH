"""打包准备与依赖一致性验证：frozen 路径解析、资源缺失提示、spec 静态检查、依赖固定。

本文件不构建 exe（最终打包留到交付阶段），只保证打包配置与依赖声明可用。
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

from runtime.paths import (
    ResourceMissingError,
    app_dir,
    bundle_dir,
    ensure_workdir,
    is_frozen,
    require_resource,
    resolve_resource,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = PROJECT_ROOT / "packaging" / "build_exe.py"
SPEC_PATH = PROJECT_ROOT / "packaging" / "zdh.spec"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("zdh_build_exe", BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def build_module():
    return _load_build_module()


# ---------------- frozen（PyInstaller）路径解析 ----------------

def test_source_mode_uses_cwd_and_repo_root(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    monkeypatch.chdir(tmp_path)

    assert is_frozen() is False
    assert app_dir() == tmp_path.resolve()
    assert bundle_dir() == PROJECT_ROOT, "源码运行时 _MEIPASS 兜底目录应为仓库根目录"


def test_frozen_mode_prefers_external_resource_over_bundle(monkeypatch, tmp_path):
    exe_dir = tmp_path / "app"
    bundle = tmp_path / "meipass"
    (exe_dir / "models").mkdir(parents=True)
    (bundle / "models").mkdir(parents=True)
    external = exe_dir / "models" / "best.pt"
    bundled = bundle / "models" / "best.pt"
    external.write_bytes(b"external")
    bundled.write_bytes(b"bundled")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "ZDH.exe"))
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)

    assert is_frozen() is True
    assert app_dir() == exe_dir
    assert bundle_dir() == bundle
    assert resolve_resource("models/best.pt") == external, "外置资源优先级必须高于打包兜底"
    assert resolve_resource(Path("models/best.pt")) == external
    assert resolve_resource("models/missing.pt") is None


def test_frozen_mode_falls_back_to_bundle(monkeypatch, tmp_path):
    exe_dir = tmp_path / "app"
    bundle = tmp_path / "meipass"
    exe_dir.mkdir()
    bundled = bundle / "config" / "default_bot.json"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "ZDH.exe"))
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)

    assert resolve_resource("config/default_bot.json") == bundled


def test_absolute_resource_path_is_checked_directly(tmp_path):
    target = tmp_path / "custom.pt"
    target.write_bytes(b"x")
    assert resolve_resource(target) == target
    assert resolve_resource(tmp_path / "absent.pt") is None


def test_missing_resource_message_is_chinese_and_actionable(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "ZDH.exe"))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    with pytest.raises(ResourceMissingError) as excinfo:
        require_resource("models/best.pt", "YOLO 模型")

    message = str(excinfo.value)
    assert "缺少 YOLO 模型" in message
    # 路径分隔符随平台：Windows 是反斜杠，必须按 Path 语义比较而不是写死 "/"
    assert str(Path("models/best.pt")) in message
    assert "已查找以下位置" in message
    assert str(tmp_path) in message, "提示里必须给出实际查找目录，方便用户放置文件"


def test_require_resource_accepts_existing_dir(tmp_path):
    folder = tmp_path / "templates"
    folder.mkdir()
    assert require_resource(folder, "模板目录", kind="dir") == folder
    with pytest.raises(ResourceMissingError):
        require_resource(folder, "模板目录", kind="file")


def test_ensure_workdir_switches_to_exe_dir_only_when_frozen(monkeypatch, tmp_path):
    exe_dir = tmp_path / "app"
    exe_dir.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert ensure_workdir() == work.resolve()
    assert Path.cwd() == work.resolve(), "源码运行不得改动工作目录"

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_dir / "ZDH.exe"))
    assert ensure_workdir() == exe_dir
    assert Path.cwd() == exe_dir, "冻结运行必须切到 exe 同目录，才能读到外置资源"


# ---------------- PyInstaller spec 与打包脚本 ----------------

def test_spec_passes_static_check(build_module):
    assert build_module.check_spec() == []


def test_spec_syntax_error_is_reported(build_module, tmp_path):
    broken = tmp_path / "broken.spec"
    broken.write_text("analysis = Analysis(\n", encoding="utf-8")
    problems = build_module.check_spec(broken)
    assert problems and "语法错误" in problems[0]


def test_spec_missing_token_is_reported(build_module, tmp_path):
    incomplete = tmp_path / "incomplete.spec"
    incomplete.write_text("a = Analysis(['run_bot.py'])\n", encoding="utf-8")
    problems = build_module.check_spec(incomplete)
    assert any("关键节点" in problem for problem in problems)


def test_check_only_mode_does_not_build(build_module):
    assert build_module.main(["--check-only"]) == 0


def test_build_refuses_non_windows(build_module, monkeypatch):
    monkeypatch.setattr(build_module.sys, "platform", "linux")
    monkeypatch.setattr(build_module, "build", lambda *a, **k: pytest.fail("不得调用构建"))
    assert build_module.main([]) == 2


def test_stage_resources_copies_external_dirs(build_module, tmp_path):
    project = tmp_path / "proj"
    (project / "config").mkdir(parents=True)
    (project / "config" / "default_bot.json").write_text("{}", encoding="utf-8")
    (project / "maps").mkdir()
    (project / "maps" / "default_map.json").write_text("{}", encoding="utf-8")
    dist = tmp_path / "dist"

    notes = build_module.stage_resources(dist, project_root=project)

    assert (dist / "config" / "default_bot.json").is_file()
    assert (dist / "maps" / "default_map.json").is_file()
    assert (dist / "models" / "templates").is_dir(), "必须预建外置模型目录"
    assert (dist / "logs").is_dir(), "必须预建可写日志目录"
    assert any("docs" in note and "跳过" in note for note in notes), "缺失资源必须显式报告"


# ---------------- 依赖声明一致性 ----------------

def _parse_pins(entries) -> dict[str, str]:
    pins: dict[str, str] = {}
    for entry in entries:
        name, sep, version = str(entry).partition("==")
        assert sep == "==", f"依赖必须固定版本：{entry}"
        pins[name.strip().lower()] = version.strip()
    return pins


def _read_requirements_pins() -> dict[str, str]:
    lines = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    entries = [
        line.split("#", 1)[0].strip()
        for line in lines
        if line.split("#", 1)[0].strip()
    ]
    return _parse_pins(entries)


def _read_pyproject() -> dict:
    return tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_requirements_match_pyproject_core_dependencies():
    pyproject = _read_pyproject()
    assert _read_requirements_pins() == _parse_pins(pyproject["project"]["dependencies"])


def test_core_dependencies_are_the_verified_pins():
    assert _read_requirements_pins() == {
        "numpy": "2.5.3",
        "opencv-python-headless": "4.13.0.90",
        "pyserial": "3.5",
        "mss": "10.1.0",
    }


def test_yolo_dependency_is_optional_only():
    pyproject = _read_pyproject()
    core = " ".join(pyproject["project"]["dependencies"]).lower()
    assert "ultralytics" not in core and "torch" not in core, "YOLO 不得成为核心依赖"
    optional = pyproject["project"]["optional-dependencies"]
    assert any("ultralytics" in item for item in optional["yolo"])
    assert pyproject["project"]["optional-dependencies"]["dev"] == ["pytest==9.1.1"]


def test_pyproject_declares_entrypoint_and_metadata():
    pyproject = _read_pyproject()
    assert pyproject["project"]["requires-python"].startswith(">=3.13")
    assert pyproject["project"]["scripts"]["zdh"] == "run_bot:main"
    assert "run_bot" in pyproject["tool"]["setuptools"]["py-modules"]
