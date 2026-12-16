# ZDH — 《冒险岛》单机挂机机器人

抓屏 → 感知 → 仲裁 → 执行 → 硬件 的单向数据流，通过 Arduino Leonardo R3 串口 HID 桥
发出**真实**键鼠输入。不读游戏内存、不注入 DLL、不解析网络封包。

> 当前版本：**1.0.0**。M0–M7 已完成（生命体征/急停、安全与可观测性、标定、地图寻路、
> 人性化演练、固件与打包准备、配置页、验收与移交准备），并完成 1.0.0 发布打包准备：
> Windows 一键构建脚本、冒烟脚本与 CI 工作流已就绪。**Linux 沙箱不产出 exe**，
> 最终构建必须在 Windows 构建机执行，见 [packaging_plan](docs/packaging_plan.md)；
> 验收与移交见 [acceptance/README](acceptance/README.md) 与 [handover](docs/handover.md)。

---

## 1. 环境要求

- Python **3.13**
- Windows 10/11（完整链路只在 Windows 实机可用；Linux 仅能跑纯逻辑单测）
- Arduino Leonardo R3（或 Micro 等 ATmega32u4 板子）+ 数据线

## 2. 安装

```bash
# 核心依赖（固定为已验证版本）
pip install -r requirements.txt
# 或安装为可编辑包（推荐，会注册 zdh 命令）
pip install -e .

# 开发：单元测试
pip install -e ".[dev]"

# 可选：YOLO 识别（体积大，数 GB；不装也能用模板匹配或选择不攻击）
pip install -e ".[yolo]"
```

> 抓屏默认用 `mss`；交互式地图标定工具需要带 GUI 的 OpenCV：
> `pip uninstall -y opencv-python-headless && pip install -e ".[gui]"`（二者互斥）。

## 3. 固件（第一次必须做）

把 `hardware/leonardo_firmware/leonardo_hid.ino` 用 Arduino IDE 刷进 Leonardo：
板型选 **Arduino Leonardo**、端口选新出现的 COMx、点上传。

**完整图文步骤、验证方法与常见故障见
[firmware_flashing](docs/firmware_flashing.md)。**（固件 1.3.0 起已移除物理急停，板子只需插 USB）

程序连接板子后会自动查询固件版本（`V` 指令）：

- 版本 ≥ `1.1.0`：正常挂机；
- 版本过低 / 旧固件：默认 `--firmware-policy warn` 只告警并降级兼容；
  需要更严格时用 `--firmware-policy block`（全释放并锁死输入，必须升级固件）。

## 4. 首次配置

1. **血蓝 ROI**（必须）：默认内置 1920x1080 预设，分辨率不同会读不到血条并停手。
   用 `--hp-roi x,y,w,h --hp-hsv ...` 或在 `config/default_bot.json` 里改；
   日志会打印可照抄的校准命令。
2. **地图**：`maps/default_map.json` 是骨架数据，请用
   `python tools/calibrate_map.py` 标定后替换；缺失时降级为单平台占位地图。
   步骤见 [calibration_guide](docs/calibration_guide.md)。
3. **技能/物理档案**：`config/skills/warrior.json`、`config/physics_profile.json`，
   未实测字段会明确标注「待实机标定」。
4. **模型（可选）**：`models/best.pt`（YOLO）或 `models/templates/*.png`（模板匹配）。
   两者都没有时不会主动攻击，日志会给中文提示。

## 5. 热键

| 热键 | 作用 |
| --- | --- |
| F9 | 暂停 / 恢复挂机（急停锁存时按 F9 解除并恢复；1.3.0 固件已无物理急停，仅旧固件的 `E:physical_estop` 会进锁存） |
| F10 | 优雅退出（收尾释放所有按键） |
| F11 | 手动抓拍黑匣子 |
| F12 | 瞬时急停：立即全释放并停止主循环 |

> 若游戏以管理员身份运行，本程序也必须用管理员身份启动终端，否则全局热键会被系统拦截。

## 6. 运行方式

```bash
# 安全演练：使用 Mock 后端，不发送任何真实键鼠（不连接板子）
python run_bot.py --dry-run

# 实机运行
python run_bot.py --window-title "MapleStory" --serial-port COM3

# 配置页 / 版本 / 离线自检
python run_bot.py --config-ui
python run_bot.py --version
python run_bot.py --offline

# 常用参数
#   --mode standard|advanced        配置预设
#   --map maps/xxx.json             指定地图
#   --skills config/skills/x.json   指定技能档案
#   --physics config/physics_profile.json
#   --detect-interval 2             怪框推理间隔帧
#   --firmware-policy warn|block    固件版本不匹配时的策略
```

退出后按键会全释放；日志在 `logs/bot.log`（按小时切分，默认保留 3 天），
黑匣子在 `logs/blackbox/`。

## 7. 目录结构

```text
ZDH/
├── run_bot.py              # 唯一入口：装配五层并管理进程生命周期
├── core/                   # 唯一数据契约（frozen dataclass）与容量 1 覆盖式槽位
├── capture/                # 抓屏（窗口客户区 / 录像 / Mock）
├── perception/             # 纯视觉：小地图、血蓝、怪框、测谎、运动学
├── arbiter/                # 只读 WorldSnapshot → ActionIntent
├── executor/               # ActionIntent → InputCommand
├── hardware/               # InputBackend、Leonardo 串口后端、Arduino 固件
├── runtime/                # 主循环、看门狗、热键、黑匣子、路径解析
├── spatial/                # 地图拓扑、寻路、平台记忆、标定
├── config/                 # 血蓝/技能/物理参数（JSON）
├── maps/                   # 地图与覆写 JSON
├── tools/                  # 自检、长跑分析、标定、地图体检、配置页、离线预演
├── tests/                  # 单元测试（Linux CI 跑纯逻辑部分）
├── acceptance/             # 验收包：六维清单、故障注入、长跑、签收、发布检查
├── docs/                   # 标定、刷机、打包、移交、已知限制、FAQ、支持
└── packaging/              # PyInstaller spec、Windows 一键构建与冒烟脚本（1.0.0）
```

## 8. 自检、验收与移交

```bash
# 开跑前体检（任何系统可跑离线逻辑；Windows 实机加 --full --serial-port COM3）
python tools/selfcheck.py --offline
python tools/selfcheck.py --full --serial-port COM3

# 长跑后分析（8h/24h 记录表见 acceptance/soak_test.md）
python tools/soak_report.py --log-dir logs --require-hours 8 --out reports/soak_8h.md
```

- 验收顺序、预计耗时、证据留法：[acceptance/README](acceptance/README.md)
- 六维验收清单与判定标准：[acceptance/checklist](acceptance/checklist.md)
- 10 项故障注入矩阵：[acceptance/fault_injection](acceptance/fault_injection.md)
- 8h/24h 长跑流程与记录表：[acceptance/soak_test](acceptance/soak_test.md)
- 签收表模板：[acceptance/signoff](acceptance/signoff.md)
- 发布检查（版本/依赖/未验证项）：[acceptance/release_checklist](acceptance/release_checklist.md)
- 移交手册（安装/首次配置/运行/停止/换图/刷固件/升级）：[docs/handover](docs/handover.md)
- 已知限制与未验证项：[docs/known_limits](docs/known_limits.md)
- 常见问题：[docs/faq](docs/faq.md)　支持流程：[docs/support](docs/support.md)

## 9. 已知限制

- **仅 Windows 实机可跑完整链路**：热键、客户区抓屏、权限检查依赖 `ctypes.windll`；
  Linux 上只能验证纯逻辑（CI 只跑这部分）。详见 [known_limits](docs/known_limits.md)。
- **尚未提供 exe 成品**：1.0.0 已交付 Windows 一键构建包（`packaging/build_exe.bat`、
  `packaging/smoke_test.bat`、GitHub Actions 工作流），但 Linux 沙箱无法产出 Windows exe，
  需在 Windows 构建机执行并回填 SHA256/体积/冒烟结果。
- **标定数据未实机验证**：地图/技能/物理档案中的坐标与射程多为估计值，
  首次使用请按 `docs/calibration_guide.md` 实测。
- **YOLO 权重不随仓库分发**：`models/` 缺失时降级为模板匹配或「不攻击」。
- **长跑与故障注入尚无实机数据**：流程与判定标准已就绪，记录默认「待实机确认」。
- 固件刷机、串口时序、主机静默 400ms 自动全释放等硬件相关步骤尚未在真实 Leonardo 上逐条验证
  （1.3.0 固件已移除物理急停，无急停按钮需要验证），详见 [firmware_flashing](docs/firmware_flashing.md) 第 7 节。
- 本工具仅用于单机环境，请自行确认使用场景的合规性；不提供任何规避检测类能力。
