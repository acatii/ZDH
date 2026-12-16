# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：单文件 exe（onefile）+ 资源外置（最终交付阶段使用）。

构建（仅 Windows 构建机，推荐双击 packaging/build_exe.bat）：
    pyinstaller --clean --noconfirm --distpath dist --workpath build packaging/zdh.spec
或：
    python packaging/build_exe.py

产物：
    dist/ZDH.exe            ← 单文件主程序（含 Python 运行时、numpy、OpenCV、tkinter）
    dist/config|maps|docs   ← 外置资源，由打包脚本复制到 exe 同目录
    dist/models|logs        ← 外置可写目录，由打包脚本预建

入口与 UI：
    run_bot.py 是唯一入口；`ZDH.exe --config-ui` 打开 tkinter 配置页，
    因此 hiddenimports 必须包含 tools.config_ui（及其 tkinter 依赖），
    excludes 中**不得**排除 tkinter，否则配置页在 exe 中无法启动。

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
        # 串口与抓屏
        "serial",
        "serial.tools",
        "serial.tools.list_ports",
        "mss",
        "cv2",
        "numpy",
        # 配置页入口（run_bot.py --config-ui 延迟导入）
        "tools.config_ui",
        # 离线自检入口（run_bot.py --offline 延迟导入）
        "tools.selfcheck",
        # tkinter 配置页：显式声明，避免被静态分析漏掉
        "tkinter",
        "tkinter.ttk",
        "tkinter.filedialog",
        "tkinter.messagebox",
        "tkinter.font",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 可选依赖体积巨大且未实机验证：默认不打包（缺失时感知层自动降级为不攻击）
    # 注意：tkinter 是标准库且配置页必需，绝不能出现在 excludes 里。
    excludes=[
        "torch",
        "torchvision",
        "ultralytics",
        "matplotlib",
        "PyQt5",
        "PySide6",
        "IPython",
        "notebook",
    ],
    noarchive=False,
)

pyz = PYZ(analysis.pure)

# onefile：binaries/datas 直接挂到 EXE 上，不生成 COLLECT 目录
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
