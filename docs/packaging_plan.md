# 打包方案（1.0.0：Windows 一键构建，Linux 不产出 exe）

> 当前状态（1.0.0 发布打包准备）：**打包包已就绪，尚未在 Windows 构建机实际产出 exe**。
> 已交付：`packaging/zdh.spec`、`packaging/build_exe.py`、`packaging/build_exe.bat`、
> `packaging/smoke_test.bat`、`.github/workflows/build-windows.yml`。
> Linux 沙箱只做静态与逻辑校验（spec 语法、compileall、全量 pytest、版本一致性），
> **不能也不应该**在该环境产出 Windows exe；没有伪造 exe 或 SHA256。

---

## 1. 目标形态

- **单文件绿色版** `dist/ZDH.exe`：双击即用，不需要装 Python。
- **资源外置**：`config/`、`maps/`、`models/`、`logs/`、`docs/` 与 `ZDH.exe` 同目录，
  升级 exe 不会覆盖用户标定/模型/日志。
- 保留控制台窗口：热键提示、中文告警、黑匣子路径都靠它展示。
- 配置页随主程序走：`ZDH.exe --config-ui`（tkinter 已打包，不是第二个 exe）。

```text
dist/                      ← 整个文件夹可以拷到任意位置（桌面、D:\ZDH）
├── ZDH.exe               ← 单文件主程序（PyInstaller onefile）
├── ZDH.exe.sha256.txt    ← 构建机生成的 SHA256 记录
├── config/               ← 血蓝/技能/物理参数（可编辑）
├── maps/                 ← 地图 JSON 与覆写（可编辑）
├── models/               ← 可选：best.pt 或 templates/ 怪物截图
│   └── templates/
├── logs/                 ← 运行时日志与黑匣子（自动创建、可删）
└── docs/                 ← 标定/刷机/打包文档
```

程序启动时会执行 `runtime.paths.ensure_workdir()`：冻结运行时把工作目录切到 exe 同目录，
因此 `logs/`、`config/default_bot.json`、`maps/default_map.json`、`models/best.pt`
都以 exe 同目录为准；`sys._MEIPASS` 只作为「资源被误打包进 exe」时的兜底查找位置。

---

## 2. 构建前提（Windows 构建机）

| 项 | 要求 |
| --- | --- |
| 操作系统 | Windows 10/11 x64（PyInstaller 不能交叉编译，Linux 上无法产出可用 exe） |
| Python | **3.13.x**（与运行时一致；`build_exe.bat` 会强制检查） |
| 依赖 | 由构建脚本自动安装：核心依赖 + `pyinstaller>=6.16.0` |
| 磁盘 | 至少 3 GB 空闲（`.venv-build/` + `build/` 中间产物 + `dist/`） |
| 网络 | 首次构建需要联网安装依赖（pip） |
| 权限 | 仓库目录可写；如杀毒软件拦截，需临时加白名单 |

> 构建使用独立 venv：`.venv-build/`。它不会污染你日常使用的 Python 环境，
> 也不会被提交（`.gitignore` 已忽略 `.venv/`、`build/`、`dist/`）。

---

## 3. Windows 一键构建（推荐）

在资源管理器里双击：

```bat
packaging\build_exe.bat
```

脚本会依次执行并逐步打印中文进度：

1. 检查 Python 3.13（找不到或版本不符会中文报错并暂停）；
2. 创建/复用独立构建 venv `.venv-build`；
3. `pip install -r requirements.txt` + `pip install "pyinstaller>=6.16.0"`；
4. `python packaging\build_exe.py --check-only` 静态检查 spec；
5. `python -m PyInstaller --clean --noconfirm --distpath dist --workpath build packaging\zdh.spec`；
6. 校验 `dist\ZDH.exe` 存在，并复制 `config/`、`maps/`、`docs/`、预建 `models/`、`logs/`；
7. 计算 SHA256 写入 `dist\ZDH.exe.sha256.txt` 并打印冒烟步骤。

任何一步失败都会打印中文原因、常见错误与处理建议，并 `pause` 等待，**不会静默退出**。

### 3.1 手动等价命令（PowerShell）

```powershell
cd <仓库根目录>
py -3.13 -m venv .venv-build
.\.venv-build\Scripts\python.exe -m pip install --upgrade pip
.\.venv-build\Scripts\python.exe -m pip install -r requirements.txt "pyinstaller>=6.16.0"
.\.venv-build\Scripts\python.exe packaging\build_exe.py --check-only
.\.venv-build\Scripts\python.exe -m PyInstaller --clean --noconfirm `
    --distpath dist --workpath build packaging\zdh.spec
.\.venv-build\Scripts\python.exe packaging\build_exe.py --stage-only
Get-FileHash -Algorithm SHA256 .\dist\ZDH.exe
```

也可以直接运行 `python packaging\build_exe.py`（Windows 下等价于构建 + 复制资源），
但一键脚本额外做了 Python 版本检查、独立 venv 与 SHA256 记录。

---

## 4. 构建后离线冒烟（不需要游戏）

双击：

```bat
packaging\smoke_test.bat
```

逐项检查（每项独立判定，失败累计，最终非 0 退出码）：

| 序号 | 检查 | 判定 |
| --- | --- | --- |
| 1 | `dist\ZDH.exe` 存在 | 存在即通过 |
| 2 | `ZDH.exe --version` | 退出码 0，输出含 `1.0.0` |
| 3 | `ZDH.exe --help` | 退出码 0，含 `--config-ui`、`--offline` |
| 4 | `ZDH.exe --offline` | 退出码 0；`logs\selfcheck\*.json` 的 `ok=true`、`counts.fail=0` |
| 5 | `ZDH.exe --config-ui` | 进程能启动（8 秒后脚本自动关闭） |
| 6 | 日志/报告落盘 | `logs\selfcheck` 下 JSON/Markdown 非空 |

冒烟通过只代表「离线范围可用」，**不代表实机链路已验证**。实机验收见第 8 节。

---

## 5. 体积预期（估计值，必须由 Windows 构建机实测回填）

| 组成 | 估计体积 | 说明 |
| --- | --- | --- |
| Python 运行时 + 标准库 + tkinter/tcl | 约 18–30 MB | onefile 内嵌 |
| numpy 2.5.3 | 约 25–40 MB | 含 BLAS |
| opencv-python-headless 4.13 | 约 60–90 MB | 比带 GUI 的 opencv-python 小 |
| pyserial + mss + tools 脚本 | < 2 MB | 纯 Python |
| **精简版合计（默认交付形态）** | **约 110–170 MB** | 不含 YOLO |
| 追加 ultralytics + torch（CPU 版） | 约 +1.5–2.5 GB | 默认**不打包** |

启动时间：onefile 首次启动需要解包，冷启动估计 2–6 秒；热启动明显更快。
以上数字需在 Windows 构建机实测后写回本文档与 [release_checklist](../acceptance/release_checklist.md)。

---

## 6. SHA256 与需要回传的信息

构建脚本会输出并落盘：

```text
dist\ZDH.exe.sha256.txt   ← 内容形如：<64 位小写十六进制>  ZDH.exe
```

请把以下四项回传给开发者，用于发布检查表与签收表：

1. `dist\ZDH.exe.sha256.txt` 的内容（或构建窗口里的 SHA256 行）；
2. `dist\ZDH.exe` 的文件大小（字节，构建脚本已打印）；
3. `packaging\build_exe.bat` 的**完整**构建日志（不要只发最后一行）；
4. `packaging\smoke_test.bat` 的**完整**输出与 `logs\selfcheck\selfcheck_*.json`。

> 不要手工编造 SHA256，也不要把别的构建产物哈希写进发布检查表。
> 校验方式：`certutil -hashfile dist\ZDH.exe SHA256`。

---

## 7. 常见错误与处理

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `未找到 Python` 或版本不是 3.13 | 未安装 / 未加 PATH / 版本不符 | 安装 python.org 官方 3.13 x64，勾选 Add python.exe to PATH |
| 构建成功但启动报 `缺少 VCRUNTIME140.dll` | 目标机器缺 VC 运行库 | 安装 Microsoft Visual C++ 2015-2022 Redistributable (x64)，或换已装运行库的机器 |
| 杀毒软件报毒/直接删除 exe | PyInstaller onefile 启发式误报（UPX 已在 spec 关闭） | 加入白名单；记录杀软型号与处理方式；必要时做代码签名 |
| 启动报 `No module named tkinter` / 配置页打不开 | 构建机 Python 未带 tcl/tk，或 spec 误把 tkinter 排除 | 用官方安装包重装 Python 3.13（含 tcl/tk）；确认 `zdh.spec` 的 excludes 不含 tkinter |
| `--offline` 退出码非 0 | 自检发现依赖/资源问题 | 打开 `logs\selfcheck\selfcheck_*.json`，按每项 `hint` 修复后重跑 |
| PyInstaller 报 `RecursionError` / 缺 hidden import | 新增模块未声明 | 在 spec 的 `hiddenimports` 补模块名，并跑 `python packaging\build_exe.py --check-only` |
| 文件被杀软锁住导致 `Access denied` | 实时扫描占用 `dist\ZDH.exe` | 关闭扫描/加白名单，删除 `dist\` 后重跑 |
| 体积远超 170 MB | 误把 torch/ultralytics 打进包 | 确认 spec 的 `excludes` 仍含 `"torch"`、`"ultralytics"` |

---

## 8. 构建后验收顺序（Windows 实机）

1. `packaging\smoke_test.bat` 全绿（版本/帮助/离线自检/配置页/日志）；
2. 把 `dist/` 整个文件夹拷到另一台**未装 Python** 的机器，双击 `ZDH.exe` 能启动；
3. `ZDH.exe --dry-run` 跑安全演练，确认 `logs/bot.log` 有中文日志；
4. `ZDH.exe --config-ui` 完成窗口/串口/血蓝/地图/阈值配置并保存；
5. 接 Leonardo：`ZDH.exe --serial-port COMx`，日志出现「固件握手成功：控制板 v1.1.0」；
6. F9 暂停/恢复、F10 优雅退出、F11 抓拍、F12 软急停逐项验证（1.3.0 固件已无物理急停，不再验证急停按钮）；
7. 删除 `models/`、`maps/`、`config/` 分别验证中文降级提示且不崩溃；
8. 8h 长跑与故障注入按 [acceptance/README](../acceptance/README.md) 执行；
9. 把第 6 节要求的四项材料回填到 [release_checklist](../acceptance/release_checklist.md) 与
   [signoff](../acceptance/signoff.md)，未执行的项目不得写「通过」。

---

## 9. GitHub Actions Windows 构建（可选，需可推送仓库）

`.github/workflows/build-windows.yml` 支持：

- `workflow_dispatch` 手动触发；
- 推送 `v*` tag 触发（例如 `v1.0.0`）。

流程：`windows-latest` → Python 3.13 → 安装依赖 → 全量 pytest → spec 静态检查 →
`python packaging/build_exe.py` → 校验产物与 SHA256 → 离线冒烟 → 上传 artifact。

> **当前阻塞**：本任务环境没有可推送的 GitHub 仓库与 Windows runner，因此该工作流
> **未实际运行**。需要用户把仓库推到 GitHub（或配置自托管 Windows runner）后才能使用。
> GitHub 的 Windows runner 没有交互式桌面，配置页弹窗检查只能由本地
> `smoke_test.bat` 完成，工作流中已明确跳过该项。

---

## 10. YOLO 裁剪策略

默认 spec 已 `excludes=["torch","torchvision","ultralytics", ...]`，即：

- **精简版（默认交付形态）**：不含 YOLO；感知层自动降级为模板匹配
  （`models/templates/*.png`）或「不主动攻击」，并在日志给出中文提示。
- **完整版（可选，体积大）**：若必须离线使用 YOLO，按下面步骤改 spec：
  1. 从 `excludes` 中删掉 `torch`、`torchvision`、`ultralytics`；
  2. 增加 `collect_all("ultralytics")` 与 `collect_all("torch")` 的 datas/binaries
     （PyInstaller 官方 hooks 已覆盖大部分，仍需实测）；
  3. 构建后在真机验证模型加载与推理耗时，确认 20ms 主循环不被拖慢。
- 推荐做法：**保持不变的精简版 exe**，把 YOLO 作为「有则用、无则降级」的可选项。

---

## 11. Linux 侧已验证 / 未验证边界

已在 Linux 沙箱完成（可重复执行）：

```bash
python packaging/build_exe.py --check-only   # spec 语法 + 关键节点
python -m compileall -q .                    # 全仓语法编译
python -m pytest -q                          # 全量逻辑单测
```

未验证（必须在 Windows 构建机完成）：

- PyInstaller 真实构建、onefile 解包路径、`sys._MEIPASS` 取值；
- exe 体积、冷启动耗时、杀毒误报；
- 配置页在 exe 中的 tkinter/tcl 资源是否完整；
- 真实串口/热键/抓屏链路。

因此「打包包就绪」不等于「exe 已验证可用」。

---

## 12. 相关文档

- [移交手册](handover.md)：升级 exe 时如何保留外置资源、冒烟步骤
- [已知限制](known_limits.md)：「未提供 exe 成品」「体积/启动耗时未实测」等状态
- [发布检查表](../acceptance/release_checklist.md)：版本号、依赖版本、未验证项两栏结论
- [验收包](../acceptance/README.md)：打包维度 PK-01~PK-08 与签收流程
- [配置页](config_ui.md)：exe 形态下 `config/user_config.json` 的读写位置
