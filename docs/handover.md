# ZDH 移交手册（安装 → 运行 → 维护）

面向接手的人：照着本手册可以从零装好、跑起来、换图、刷固件、升级，并在出问题时知道去哪查。
所有命令都在**程序目录**（源码根目录或 exe 同目录）执行。

---

## 1. 交付物清单

| 类别 | 位置 | 说明 |
| --- | --- | --- |
| 主程序入口 | `run_bot.py` | 唯一入口：装配五层并管理进程生命周期 |
| 源码分层 | `core/ capture/ perception/ arbiter/ executor/ hardware/ runtime/ spatial/ config/` | 严格单向数据流，数据契约只在 `core/contracts.py` |
| 固件 | `hardware/leonardo_firmware/leonardo_hid.ino` | 刷进 Arduino Leonardo R3（最低 v1.1.0） |
| 可编辑资源 | `config/`、`maps/`、`models/` | 血蓝/技能/物理、地图、模型或模板 |
| 工具 | `tools/` | 自检、长跑分析、地图标定、物理标定、地图体检、配置页、离线预演 |
| 验收包 | `acceptance/` | 六维清单、故障注入、长跑流程、签收表、发布检查 |
| 文档 | `docs/` | 配置页、标定、刷机、打包、拟人化、已知限制、FAQ、支持 |
| 打包配置 | `packaging/` | PyInstaller spec、Windows 一键构建 `build_exe.bat`、离线冒烟 `smoke_test.bat` |

当前版本：**1.0.0**（与 `pyproject.toml`、`core/version.py`、UI 标题一致，
由 `tests/test_version.py` 强制）。

依赖与版本：[`requirements.txt`](../requirements.txt)、[`pyproject.toml`](../pyproject.toml)。

---

## 2. 安装

```bash
# 1) Python 3.13（必须是 3.13.x，已验证版本）
python -V

# 2) 安装核心依赖（固定版本）
pip install -r requirements.txt
# 或安装为可编辑包（会注册 zdh 命令）
pip install -e .

# 3) 开发/验收环境（需要跑单测时）
pip install -e ".[dev]"

# 4) 可选：YOLO 识别（数 GB，不装会自动降级）
pip install -e ".[yolo]"
```

> 交互式地图标定需要带 GUI 的 OpenCV，与 headless 版互斥：
> `pip uninstall -y opencv-python-headless && pip install -e ".[gui]"`。

装完先做一次自检：

```bash
python tools/selfcheck.py --offline          # 任何系统：依赖/资源/档案/日志路径
python tools/selfcheck.py --full --serial-port COM3   # Windows 实机：窗口/抓屏/串口/固件/热键
```

自检报告会写到 `logs/selfcheck/`（JSON + Markdown），可直接作为验收证据。
**出现「失败」先修，不要带着失败项去挂机。**

---

## 3. 首次配置

按顺序做四件事（详细步骤见括号内文档）：

1. **血蓝 ROI/HSV**（必须）：默认是 1920×1080 预设，分辨率不同会读不到血量并停手。
   用配置页或 `--hp-roi/--hp-hsv/--mp-roi/--mp-hsv` 设置，见 [config_ui](config_ui.md) 第 4 步。
2. **地图**：`maps/default_map.json` 只是骨架，必须用
   `python tools/calibrate_map.py` 实测标定，见 [calibration_guide](calibration_guide.md) 第 3 步；
   标定后跑一遍 `python tools/map_check.py --map maps/你的图.json` 确认无 ERROR。
3. **技能与物理档案**：`config/skills/warrior.json`、`config/physics_profile.json`，
   未实测字段会标注「待实机标定」，按 [calibration_guide](calibration_guide.md) 第 4、5 步补齐。
4. **模型（可选）**：`models/best.pt`（YOLO）或 `models/templates/*.png`（模板）。
   都没有时**不会主动攻击**，日志会给中文提示。

推荐用配置页一次填完并保存到 `config/user_config.json`：

```bash
python run_bot.py --config-ui
```

---

## 4. 运行

```bash
# 安全演练：Mock 后端，不发送任何真实键鼠（不连接板子）
python run_bot.py --dry-run

# 实机运行
python run_bot.py --window-title "MapleStory" --serial-port COM3
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--mode standard/advanced` | 配置预设（advanced 可局部覆盖 `safety.*` 等参数） |
| `--map maps/xxx.json` | 指定地图 |
| `--map-override maps/xxx_override.json` | 局部改图（禁边/补边/微调，不改原图） |
| `--skills config/skills/xxx.json` | 指定技能档案 |
| `--physics config/physics_profile.json` | 指定物理档案 |
| `--detect-interval 2` | 怪框推理间隔帧 |
| `--firmware-policy warn/block` | 固件不匹配时：只告警 / 全释放并锁死输入 |
| `--blackbox-interval 300` | 黑匣子定时落盘间隔秒（0 关闭） |
| `--log-dir logs` / `--log-retention-days 3` | 日志目录与保留天数 |

日志：`logs/bot.log`（按小时切分，默认保留 3 天）；黑匣子：`logs/blackbox/*.jsonl`。

---

## 5. 停止

| 方式 | 行为 | 适用 |
| --- | --- | --- |
| **F12** | 瞬时急停：立即全释放并停止主循环 | 任何异常，第一反应按它 |
| **物理急停按钮** | 固件立即全释放，主机锁存急停 | F12 无响应/需要离手时 |
| **F10** | 优雅退出：收尾释放所有按键、关闭串口与抓屏 | 正常结束 |
| **F9** | 暂停/恢复；急停锁存时按 F9 解除并恢复 | 临时接管 / 解除急停 |
| **Ctrl+C** | 等同于优雅退出（信号处理） | 终端里操作 |

注意：

- 若游戏以管理员身份运行，终端也必须「以管理员身份运行」，否则 F9~F12 会被系统拦截。
- 急停后先确认屏幕按键已松开，再按 F9 恢复。
- 退出后正常会打印「主循环已退出，按键已全释放、串口与抓屏已关闭」。

---

## 6. 换图（换地图/换角色）

1. 截取新地图小地图（滚动地图截多张），标定平台/绳子/传送门：

   ```bash
   python tools/calibrate_map.py --images 截图1.png 截图2.png --map-id 新图ID --output maps/新图.json
   ```

2. 体检连通性（有 ERROR 必须补边或写 override）：

   ```bash
   python tools/map_check.py --map maps/新图.json
   ```

3. 如只想局部改现有图，写 `maps/新图_override.json`（示例见 `maps/map_override.example.json`），
   用 `--map-override` 加载；Schema 见 [map_schema](map_schema.md)。
4. 在配置页里选新地图保存，或用 `--map` 直接指定。
5. 换图后先 `--dry-run` 观察 1~2 分钟，确认「已加载地图」「连通性通过」再实机。

---

## 7. 刷固件

1. 用 Arduino IDE 打开 `hardware/leonardo_firmware/leonardo_hid.ino`。
2. 板型选 **Arduino Leonardo**，端口选新出现的 COMx，点上传。
3. 上传后打开串口监视器（波特率 115200、换行 LF），应看到版本回话或可发送 `V` 查询。
4. 启动 ZDH，日志应出现「固件握手成功：控制板 v1.1.0」。

完整接线（含物理急停）、常见故障与未验证项见 [firmware_flashing](firmware_flashing.md)。
固件低于最低版本时：默认 `warn` 只告警并兼容运行；验收/生产建议 `block`（锁死输入直到升级）。

---

## 8. 升级

源码运行：

```bash
git pull                 # 或解压新版本源码覆盖（保留 config/ maps/ models/ logs/）
pip install -r requirements.txt
python -m pytest -q      # 回归
python tools/selfcheck.py --offline
```

exe 运行（最终交付形态，构建流程见 [packaging_plan](packaging_plan.md)）：

1. 备份 `config/`、`maps/`、`models/`、`logs/`；
2. 用新的 `ZDH.exe` 覆盖旧 exe（**不要删除同目录资源文件夹**）；
3. 双击启动，确认版本号（1.0.0）与「当前进度」说明一致；
4. 跑 `ZDH.exe --dry-run` 冒烟，再实机。

### 8.1 在 Windows 构建机上生成 1.0.0 exe

```bat
rem 1) 一键构建（检查 Python 3.13、独立 venv、装依赖、运行 spec、校验产物、算 SHA256）
packaging\build_exe.bat

rem 2) 离线冒烟（版本/帮助/--offline 自检/配置页启动/日志落盘）
packaging\smoke_test.bat
```

- 产物：`dist\ZDH.exe`（onefile），外置资源 `dist\config|maps|docs|models|logs`；
- 预期体积：约 110–170 MB（不含 YOLO，需实测回填）；
- SHA256 记录：`dist\ZDH.exe.sha256.txt`，同时打印在构建窗口；
- 常见错误（缺 VC 运行库、杀软误报、tkinter 缺失等）与完整验收顺序见
  [packaging_plan](packaging_plan.md) 第 7、8 节。

> Linux 沙箱只能做静态检查与单测，**不能产出 Windows exe**，也没有伪造任何 SHA256。

升级注意：

- 配置 schema 版本升级时会中文报错要求重新生成（`schema_version` 不匹配），不要手改版本号；
- 固件协议向后兼容（`D/U/P/R/H` 未变），新固件可配旧主机，旧固件在 `warn` 策略下仍可用；
- 升级后首跑请按 `acceptance/checklist.md` 的「功能」维度做一遍快速回归。

---

## 9. 日常运维入口

| 场景 | 命令 |
| --- | --- |
| 开跑前体检 | `python tools/selfcheck.py --full --serial-port COM3` |
| 长跑后分析 | `python tools/soak_report.py --log-dir logs --require-hours 8 --out reports/soak_8h.md` |
| 地图体检 | `python tools/map_check.py --map maps/xxx.json` |
| 物理参数标定 | `python tools/calibrate_physics.py --list` / `--write` |
| 离线预演（百倍速） | `python tools/rehearse_humanize.py --hours 8` |
| 回归单测 | `python -m pytest -q` |
| 打包静态检查 | `python packaging/build_exe.py --check-only` |
| Windows 一键构建 exe | `packaging\build_exe.bat`（仅 Windows 构建机） |
| exe 离线冒烟 | `packaging\smoke_test.bat`（仅 Windows） |

---

## 10. 出问题先看哪里

1. `logs/bot.log` 最后 200 行：中文告警通常已说明原因与修复动作；
2. `logs/blackbox/*.jsonl`：急停/脱图/串口断连时的逐帧现场；
3. `logs/selfcheck/selfcheck_*.md`：环境与资源问题；
4. [known_limits](known_limits.md)：是不是已知限制；
5. [faq](faq.md)：常见现象对照；
6. [support](support.md)：按清单收集材料再提交。

---

## 11. 相关文档

- [项目 README](../README.md)
- [配置页 6 步上手](config_ui.md)
- [标定说明](calibration_guide.md)
- [固件刷机](firmware_flashing.md)
- [打包方案](packaging_plan.md)
- [拟人化与离线预演](humanize_and_rehearsal.md)
- [地图 Schema](map_schema.md)
- [已知限制](known_limits.md) / [FAQ](faq.md) / [支持流程](support.md)
- [验收包](../acceptance/README.md) / [发布检查](../acceptance/release_checklist.md)
