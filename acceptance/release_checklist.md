# 发布检查表（发布前逐项核对）

本表用于回答「这一版能不能交出去、交出去时哪些话能说、哪些话不能说」。
两栏结论必须分开填：**离线已验证**是 Linux 上的自动化事实；
**必须 Windows 实机确认**是没有实机数据就不能声称的部分。

---

## 1. 版本与构建信息

| 项 | 当前值 | 核对结果 |
| --- | --- | --- |
| 项目版本 | `pyproject.toml` → `version = "1.0.0"`；`core/version.py` → `APP_VERSION = "1.0.0"` | ☐ 一致；`tests/test_version.py` 强制 |
| 代码提交号 | `git rev-parse HEAD` → `______________` | ☐ 已记录到签收表 |
| 固件版本 | `hardware/leonardo_firmware/leonardo_hid.ino` → `FW_VERSION = "1.3.0"`；主机最低要求 `FIRMWARE_MIN_VERSION=(1,1,0)` | ☐ 固件 ≥ 最低要求（`tests/test_firmware_handshake.py`、`tests/test_firmware_no_estop.py` 覆盖） |
| 配置 schema | `user_config.py` / `skill_profile.py` / `physics_profile.py` → `SCHEMA_VERSION = 1` | ☐ 三处一致，改动需迁移说明 |
| 构建产物 | 目标路径 `dist/ZDH.exe`（onefile，资源外置）；SHA256 记录在 `dist/ZDH.exe.sha256.txt` | ☐ **本阶段未执行 Windows 构建**；构建后回填 SHA256 与体积 |
| 文档版本 | 1.0.0 发布打包准备 | ☐ README「当前进度」已更新到 1.0.0 |

> 版本号核查命令：
> `python -c "import tomllib;print(tomllib.load(open('pyproject.toml','rb'))['project']['version'])"`

---

## 2. 依赖版本核对

核心依赖必须与 `requirements.txt` 逐字一致（由 `tests/test_packaging.py` 强制）。

| 依赖 | 固定版本 | 用途 | 核对 |
| --- | --- | --- | --- |
| numpy | 2.5.3 | 数值计算 | ☐ |
| opencv-python-headless | 4.13.0.90 | 视觉感知 | ☐ |
| pyserial | 3.5 | 串口 HID | ☐ |
| mss | 10.1.0 | 抓屏 | ☐ |
| pytest（dev） | 9.1.1 | 单测 | ☐ |
| pyinstaller（build） | ≥ 6.16.0 | 最终打包（未执行） | ☐ |
| ultralytics / torch（可选 yolo） | ≥ 8.3.0 / ≥ 2.6.0 | YOLO 识别，默认不打包 | ☐ |

可选依赖缺失时的行为必须写成「降级」而不是「失败」：

- 无 `PIL`：只影响抓屏兜底（默认 mss 已满足）；
- 无 `ultralytics`/`torch`：降级为模板匹配或「不主动攻击」；
- `psutil` **不是依赖**：长跑分析改用 Windows `tasklist`/PowerShell，缺数据时标注「待实机确认」。

---

## 3. 离线已验证（Linux，可重复执行）

| 项 | 结论 | 证据 |
| --- | --- | --- |
| 全量单元测试 | 通过 | `python -m pytest -q` → 见本次报告（2 例 UI smoke 按环境 skip） |
| 版本一致性（1.0.0） | 通过 | `tests/test_version.py`：pyproject / core/version.py / UI 标题 / 文档 |
| 依赖与打包声明一致性 | 通过 | `tests/test_packaging.py` |
| 打包 spec 静态检查 | 通过 | `python packaging/build_exe.py --check-only` |
| Windows 构建/冒烟脚本齐全 | 通过 | `tests/test_version.py` 检查 `build_exe.bat`、`smoke_test.bat`、CI 工作流关键步骤 |
| 自检工具离线逻辑 | 通过 | `python tools/selfcheck.py --offline`；`tests/test_selfcheck_m7.py` |
| 长跑分析工具（合成数据） | 通过 | `tests/test_soak_report_m7.py` |
| 验收文档完整性与链接 | 通过 | `tests/test_acceptance_docs_m7.py` |
| 无规避检测类宣称 | 通过 | `tests/test_acceptance_docs_m7.py` 关键词检查 |
| 离线沙盒闭环（百倍速） | 通过 | `python tools/rehearse_humanize.py --hours 8`（见 docs/humanize_and_rehearsal.md） |

---

## 4. 必须 Windows 实机确认（没有数据就不能声称通过）

| 项 | 对应验收项 | 当前状态 |
| --- | --- | --- |
| 客户区抓屏与 20ms 主循环真实帧率 | FN-02、PF-01、PF-02 | 待实机确认 |
| 血蓝真实读数与喝药/紧急停手 | FN-03 | 待实机确认 |
| 真实地图走位、爬绳、换层 | FN-04 | 待实机确认 |
| 真实怪物识别与技能节奏 | FN-05 | 待实机确认 |
| 测谎弹窗识别与恢复 | FN-06 | 待实机确认 |
| 脱图/画面冻结保护 | FN-07、FI-04、FI-05 | 待实机确认 |
| F9~F12 全局热键（管理员权限） | FN-09 | 待实机确认 |
| 固件握手、F12 软急停、旧固件 `E:physical_estop` 兼容解析、主机静默 400ms 兜底 | FN-12、FN-09、FI-06、FI-07 | 待实机确认 |
| 串口拔插自动重连 | ST-03、FI-01 | 待实机确认 |
| 窗口关闭/最小化等待恢复 | ST-04、FI-02、FI-03 | 待实机确认 |
| 配置页在 Windows 的窗口枚举/抓屏取色/串口测试 | UI-02、UI-03、UI-04 | 待实机确认 |
| 8h / 24h 长跑（内存/句柄/误急停） | ST-01、ST-02、ST-10、PF-04 | 待实机确认 |
| exe 构建、体积、冷启动、杀毒误报 | PK-02~PK-08 | 未执行（需 Windows 构建机运行 `packaging\build_exe.bat`） |
| 地图/技能/物理档案实测标定 | FN-04、DOC-02 | 待实机确认 |

> 以上任何一项没有证据，就只能在签收表里写「未覆盖」。
> 「代码逻辑看起来没问题」不是证据。

---

## 5. 已知限制核对

发布前确认下列限制已写入 [known_limits](../docs/known_limits.md)，并与实际行为一致：

- [ ] 完整链路仅 Windows 可用（`ctypes.windll`、客户区抓屏、全局热键）
- [ ] 地图/技能/物理档案默认值多为估计，需实机标定
- [ ] YOLO 权重不随仓库 / exe 分发，缺失时降级「不攻击」
- [ ] 固件默认 `warn` 策略只告警；`block` 才锁死输入
- [ ] 未提供 exe 成品（构建包已就绪，需 Windows 构建机执行）
- [ ] 长跑与故障注入数据尚未在实机采集
- [ ] 仅限单机使用；不读内存、不注入、不解析封包

---

## 6. 表述与合规检查（阻断）

- [ ] 文档、日志、界面文案中**没有**「规避/绕过检测」「防封」「过检测」「反检测」等宣称
- [ ] 没有承诺「不会被封号 / 绝对安全」等无法保证的结论
- [ ] 没有把「离线单测通过」写成「实机验收通过」
- [ ] 使用范围与风险提示已写入 README 与 [known_limits](../docs/known_limits.md)
- [ ] 对外说明只描述实现事实（抓屏、视觉、串口 HID），不描述任何检测对抗手段

> 上述关键词由 `tests/test_acceptance_docs_m7.py` 自动扫描；新增文档请一并纳入检查。

---

## 7. 发布结论

| 项 | 结论 |
| --- | --- |
| 离线交付物（源码 + 工具 + 文档 + 补丁 + Windows 构建包） | 可交付 ☐ / 不可交付 ☐ |
| Windows 实机验收 | 已完成 ☐ / 未完成 ☐ |
| exe 构建 | 已完成 ☐ / 未执行（需 Windows 构建机）☐ |
| 阻塞项 | 1）无 Windows 构建机/runner，exe 未产出；2）实机验收未执行；3）模型/标定数据未入库；4）GitHub 工作流需可推送仓库才能运行 |
| 备注 | 本阶段未伪造 exe 或 SHA256；构建后请回填 `dist/ZDH.exe` 的 SHA256、体积与 smoke 结果 |

> 阻塞项未清空前，对外只能表述为「M7 验收与移交材料已就绪，待 Windows 实机验收」。
