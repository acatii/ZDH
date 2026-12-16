# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：单文件 exe + 资源外置（本阶段只做静态检查，不产出 exe）。

构建（仅 Windows 构建机，最终交付阶段执行）：
    pyinstaller --clean --noconfirm packaging/zdh.spec
或：
    python packaging/build_exe.py

资源策略：
    models/ maps/ config/ logs/ docs/ 一律放在 exe 同目录（见 runtime/paths.py），
    不塞进 exe；只有单文件模式无法避免的 Python 运行时才进 _MEIPASS。
"""

from pathlib import Path

# SPECPATH 由 PyInstaller 注入（spec 文件所在目录），其父目录即仓库根目录
ROOT = Path(SPECPATH).resolve().parent

analysis = Analysis(
    [str(ROOT / "run_bot.py")],
    pathex=[str(ROOT)],
    binaries=[],
    # 资源外置：这里刻意不打包 models/maps/config/logs，避免升级 exe 时覆盖用户配置
    datas=[],
    hiddenimports=[
        "serial",
        "serial.tools",
        "serial.tools.list_ports",
        "mss",
        "cv2",
        "numpy",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 可选依赖体积巨大且未实机验证：默认不打包，需要 YOLO 时按 packaging_plan.md 手工加回
    excludes=[
        "torch",
        "torchvision",
        "ultralytics",
        "matplotlib",
        "tkinter",
        "PyQt5",
        "PySide6",
        "IPython",
        "notebook",
    ],
    noarchive=False,
)

pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="ZDH",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,          # UPX 易触发杀毒误报，默认关闭
    console=True,       # 保留控制台：热键/日志/中文告警都靠它展示
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
