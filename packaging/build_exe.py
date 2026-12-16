"""打包脚本：单文件绿色版 ZDH.exe（onefile + 资源外置）。

用法：
    python packaging/build_exe.py --check-only     # 任意平台：只做 spec 语法与关键节点检查
    python packaging/build_exe.py                  # 仅 Windows：真正构建 dist/ZDH.exe

Windows 一键构建请优先双击 `packaging/build_exe.bat`（会检查 Python 3.13、建独立 venv、
装依赖、构建、校验产物并计算 SHA256）。构建完成后会把 config/ maps/ docs/ 复制到 exe
同目录，并创建 models/ logs/ 空目录；models/best.pt 等大文件不随包分发，由用户按
docs/packaging_plan.md 放置。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = Path(__file__).resolve().parent / "zdh.spec"
#: onefile 产物直接落在 dist/，外置资源与 exe 同目录
DIST_DIR = ROOT / "dist"
EXE_NAME = "ZDH.exe"
EXE_PATH = DIST_DIR / EXE_NAME

#: 复制到 exe 同目录的可编辑资源（models 体积大且用户自备，只建空目录）
STAGED_RESOURCE_DIRS = ("config", "maps", "docs")
CREATED_DIRS = ("models", "models/templates", "logs")

#: spec 必须包含的关键节点，缺任何一个都说明打包配置被改坏
REQUIRED_SPEC_TOKENS = (
    "run_bot.py",
    "Analysis(",
    "PYZ(",
    'name="ZDH"',
    "excludes=",
    "hiddenimports=",
    # 配置页入口与 tkinter 必须进包，否则 exe 里 --config-ui 无法启动
    "tools.config_ui",
    "tkinter",
    # 可选 YOLO 必须默认排除（缺失时降级为不攻击）
    '"torch"',
    '"ultralytics"',
)


def check_spec(spec_path: Path = SPEC_PATH) -> list[str]:
    """静态检查 spec：语法可编译 + 关键节点齐全；返回中文问题列表（空表示通过）。"""
    problems: list[str] = []
    if not spec_path.is_file():
        return [f"缺少 PyInstaller spec：{spec_path}"]
    source = spec_path.read_text(encoding="utf-8")
    try:
        compile(source, str(spec_path), "exec")
    except SyntaxError as exc:
        problems.append(f"spec 语法错误：{exc}")
        return problems
    for token in REQUIRED_SPEC_TOKENS:
        if token not in source:
            problems.append(f"spec 缺少关键节点：{token}")
    return problems


def stage_resources(dist_dir: Path = DIST_DIR, project_root: Path = ROOT) -> list[str]:
    """把外置资源摆到 exe 同目录；返回中文步骤说明（缺资源只跳过，不静默失败）。"""
    notes: list[str] = []
    dist_dir.mkdir(parents=True, exist_ok=True)
    for name in STAGED_RESOURCE_DIRS:
        source = project_root / name
        target = dist_dir / name
        if not source.is_dir():
            notes.append(f"跳过缺失资源目录：{source}")
            continue
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target)
        notes.append(f"已复制 {name}/ -> {target}")
    for name in CREATED_DIRS:
        target = dist_dir / name
        target.mkdir(parents=True, exist_ok=True)
        notes.append(f"已准备可写目录：{target}")
    return notes


def build(dist_dir: Path = DIST_DIR) -> int:
    """调用 PyInstaller 构建单文件 exe（仅 Windows）。"""
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("缺少打包工具：请先执行 pip install -e \".[build]\"（安装 pyinstaller）")
        return 2
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(ROOT / "build"),
        str(SPEC_PATH),
    ]
    print("执行：" + " ".join(command))
    result = subprocess.run(command, cwd=str(ROOT), check=False)
    if result.returncode != 0:
        print(f"PyInstaller 构建失败，退出码 {result.returncode}；请把完整输出发给开发者")
        return result.returncode
    if not (dist_dir / EXE_NAME).is_file():
        print(f"构建结束但未找到 {dist_dir / EXE_NAME}，请检查 PyInstaller 输出")
        return 1
    for note in stage_resources(dist_dir):
        print(note)
    print(f"构建完成：{dist_dir / EXE_NAME}")
    print("把 models/best.pt（可选）放进 exe 同目录的 models/ 即可启用 YOLO；详见 docs/packaging_plan.md")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ZDH 单文件 exe 打包脚本（资源外置）")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只检查 spec 语法与关键节点，不构建（Linux 上验证打包准备用）",
    )
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="不构建，只把 config/maps/docs 复制到 dist/ 并预建 models/logs（构建脚本调用）",
    )
    args = parser.parse_args(argv)

    problems = check_spec()
    if problems:
        for problem in problems:
            print(f"[打包检查失败] {problem}")
        return 1
    print(f"spec 检查通过：{SPEC_PATH}")

    if args.check_only:
        print("仅检查模式：未构建 exe（最终打包请在 Windows 构建机执行 build_exe.bat）")
        return 0

    if args.stage_only:
        if not EXE_PATH.is_file():
            print(f"[打包失败] 未找到 {EXE_PATH}，请先完成 PyInstaller 构建")
            return 1
        for note in stage_resources():
            print(note)
        print(f"外置资源已就绪：{DIST_DIR}")
        return 0

    if sys.platform != "win32":
        print("当前系统不是 Windows：PyInstaller 无法产出可用的 ZDH.exe。")
        print("请在 Windows 构建机执行 packaging\\build_exe.bat，或先用 --check-only 做静态检查。")
        return 2
    return build()


if __name__ == "__main__":
    sys.exit(main())
