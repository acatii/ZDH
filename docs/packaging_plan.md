# 打包方案（exe 构建留到最后）

> 当前状态（M5）：**打包准备已完成，未构建 exe**。
> 已完成：`packaging/zdh.spec`、`packaging/build_exe.py`、资源外置与 frozen 路径解析
> （`runtime/paths.py`）、依赖声明（`requirements.txt` / `pyproject.toml`）。
> Linux 环境只做了 spec 语法与关键节点的静态检查，**没有也不应该**在该环境产出 exe。

---

## 1. 目标形态

- **单文件绿色版** `ZDH.exe`：双击即用，不需要装 Python。
- **资源外置**：`config/`、`maps/`、`models/`、`logs/`、`docs/` 与 `ZDH.exe` 同目录，
  升级 exe 不会覆盖用户标定/模型/日志。
- 保留控制台窗口：热键提示、中文告警、黑匣子路径都靠它展示。

```text
ZDH/                       ← 整个文件夹可以拷到任意位置（桌面、D:\ZDH）
├── ZDH.exe               ← 单文件主程序（PyInstaller onefile）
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
| Python | 3.13（与运行时一致） |
| 依赖 | `pip install -e ".[build]"`（核心依赖 + pyinstaller） |
| 磁盘 | 至少 3 GB 空闲（build/ 中间产物 + dist/） |

---

## 3. 构建步骤

```powershell
# 1) 在仓库根目录安装依赖（含打包工具）
pip install -e ".[build]"

# 2) 静态检查（任何平台都能跑，确认 spec 没被改坏）
python packaging/build_exe.py --check-only

# 3) 真正构建（仅 Windows）
python packaging/build_exe.py
# 等价于：
# pyinstaller --clean --noconfirm --distpath dist/ZDH --workpath build packaging/zdh.spec
```

构建完成后 `packaging/build_exe.py` 会自动：

1. 断言 `dist/ZDH/ZDH.exe` 存在；
2. 复制 `config/`、`maps/`、`docs/` 到 `dist/ZDH/`；
3. 创建空的 `models/`、`models/templates/`、`logs/` 目录；
4. 打印后续放置模型的提示。

> `models/best.pt` 不随包分发（体积大且因人而异），用户需要时自行放入 `models/`。

---

## 4. 体积预期（估计值，未实测）

| 组成 | 估计体积 | 说明 |
| --- | --- | --- |
| Python 运行时 + 标准库 | 约 15–25 MB | onefile 内嵌 |
| numpy 2.5.3 | 约 25–40 MB | 含 BLAS |
| opencv-python-headless 4.13 | 约 60–90 MB | 比带 GUI 的 opencv-python 小 |
| pyserial + mss | < 1 MB | 纯 Python |
| **精简版合计** | **约 100–160 MB** | 不含 YOLO |
| 追加 ultralytics + torch（CPU 版） | 约 +1.5–2.5 GB | 默认**不打包** |

启动时间：onefile 首次启动需要解包，冷启动估计 2–6 秒；热启动明显更快。
以上数字需在 Windows 构建机实测后写回本文档。

---

## 5. YOLO 裁剪策略

默认 spec 已 `excludes=["torch","torchvision","ultralytics", ...]`，即：

- **精简版（默认交付形态）**：不含 YOLO；感知层自动降级为模板匹配
  （`models/templates/*.png`）或「不主动攻击」，并在日志给出中文提示。
- **完整版（可选，体积大）**：若必须离线使用 YOLO，按下面步骤改 spec：
  1. 从 `excludes` 中删掉 `torch`、`torchvision`、`ultralytics`；
  2. 增加 `collect_all("ultralytics")` 与 `collect_all("torch")` 的 datas/binaries
     （PyInstaller 官方 hooks 已覆盖大部分，仍需实测）；
  3. 构建后在真机验证模型加载与推理耗时，确认 20ms 主循环不被拖慢。
- 推荐做法：**保持不变的精简版 exe**，把 YOLO 作为「有则用、无则降级」的可选项，
  需要 YOLO 的进阶用户按 README 用源码方式运行。

---

## 6. 验证清单（最终打包阶段逐项打勾）

- [ ] 双击 `ZDH.exe` 能启动并打印中文日志，`logs/bot.log` 有内容
- [ ] `ZDH.exe --dry-run` 能完整跑演练（不触碰真实键鼠）
- [ ] 实机：`--serial-port COMx` 日志出现「固件握手成功：控制板 v1.1.0」
- [ ] 固件版本过低时，`warn` 只告警、`block` 全释放并锁死输入
- [ ] F9 暂停/恢复、F10 优雅退出、F11 抓拍、F12 急停全部生效
- [ ] 物理急停按钮触发后日志出现 `E:physical_estop`，按键立即全释放
- [ ] 删除 `models/` → 日志给出「不会主动攻击」中文提示且不崩溃
- [ ] 删除 `maps/default_map.json` → 降级单平台占位地图并有中文提示
- [ ] 删除 `config/` → 血蓝/技能/物理档案缺失有中文提示，程序不崩溃
- [ ] 退出（F10 / Ctrl+C）后无卡键，串口被正确关闭
- [ ] 把整个 `ZDH/` 文件夹换路径（如 U 盘、桌面）后仍能启动
- [ ] 杀毒软件扫描不误报（关闭 UPX 是为了降低误报率）

---

## 7. 留到最后再做的事

- 真正执行 `python packaging/build_exe.py`（Windows 构建机）；
- 实测体积、冷启动时间并回填第 4 节；
- 按第 6 节在 Windows 实机跑完整验收；
- 如有代码签名证书，再补签名与 SmartScreen 说明。

---

## 8. 未验证说明

本阶段所有工作都在 Linux 环境完成：

- spec 只做了 `compile()` 语法检查与关键节点断言，**未运行 PyInstaller**；
- 未验证 onefile 在 Windows 上的解包路径、杀毒误报、启动耗时；
- 未验证 `sys._MEIPASS` 在真实 exe 中的取值（`runtime/paths.py` 的逻辑由单元测试用
  monkeypatch 覆盖）；
- 体积预期为按依赖经验估算，需实测。

因此「打包准备完成」不等于「exe 已验证可用」，最终构建与验收按第 6、7 节执行。

---

## 9. 相关文档

- [移交手册](handover.md)：升级 exe 时如何保留外置资源、冒烟步骤
- [已知限制](known_limits.md)：「未提供 exe」「体积/启动耗时未实测」等状态
- [发布检查表](../acceptance/release_checklist.md)：版本号、依赖版本、未验证项两栏结论
- [验收包](../acceptance/README.md)：打包维度 PK-01~PK-08 与签收流程
- [配置页](config_ui.md)：exe 形态下 `config/user_config.json` 的读写位置
