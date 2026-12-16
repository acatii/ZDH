"""辅助工具包：自检、标定、长跑分析、配置页与打包辅助脚本。

显式声明为常规包（而非 PEP 420 命名空间包），确保 PyInstaller 在打包
`tools.config_ui` / `tools.selfcheck` 时能稳定解析模块路径。
"""
