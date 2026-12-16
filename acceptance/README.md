# ZDH 验收包（M7）

这套文档回答三个问题：**怎么验、怎么留证据、怎么签收**。
所有条目都按「Windows 实机逐项打勾」设计；离线环境只能完成其中标注「离线已验证」的部分。

> 本阶段（M7）**没有 Windows 实机数据，也没有构建 exe**。因此验收清单里的状态默认是
> 「待实机确认」，任何人不得把离线结果填成「通过」。

---

## 1. 验收顺序（按序执行，不要跳步）

| 步骤 | 做什么 | 用时（预计） | 谁来做 | 产出/证据 |
| --- | --- | --- | --- | --- |
| 0 | 准备环境：Python 3.13、依赖、Leonardo、游戏窗口化、管理员终端 | 30 min | 测试质量工程师 | 环境截图 |
| 1 | 离线自检与单测：`pytest` + `tools/selfcheck.py --offline` | 20 min | 测试质量工程师 | 单测输出、selfcheck JSON/MD |
| 2 | 实机自检：`tools/selfcheck.py --full --serial-port COMx` | 20 min | 测试质量工程师 | selfcheck JSON/MD |
| 3 | 功能验收：按 [checklist](checklist.md) 「功能」维度逐项打勾 | 2–3 h | 测试质量工程师 | 每项的日志片段 + 截图 |
| 4 | 故障注入：按 [fault_injection](fault_injection.md) 10 项逐条注入 | 2–3 h | 测试质量工程师 | 注入方法、期望/实际、黑匣子文件 |
| 5 | 8h 长跑：按 [soak_test](soak_test.md) 执行并记录 | 8 h 无人值守 + 30 min 分析 | 测试质量工程师 | 记录表、`tools/soak_report.py` 报告 |
| 6 | 24h 长跑：同 8h 流程，跑满 24h | 24 h 无人值守 + 30 min 分析 | 测试质量工程师 | 记录表、soak 报告 |
| 7 | 打包验收（留到最后）：构建 exe 并按 [checklist](checklist.md) 「打包」维度验收 | 2–3 h | 开发 + 测试质量工程师 | 构建日志、exe 冒烟日志、体积/耗时 |
| 8 | 文档与发布核对：[release_checklist](release_checklist.md)，再签 [signoff](signoff.md) | 1 h | 测试质量工程师 + 负责人 | 发布核对表、签收表 |

**总计**：约 2 个工作日的人工操作 + 32 小时无人值守长跑（8h + 24h，可夜间执行）。

---

## 2. 谁来做

| 角色 | 职责 |
| --- | --- |
| 测试质量工程师 | 执行全部验收项、留证据、判定通过/不通过；**对「未覆盖风险」负责写明** |
| 开发 | 修复验收中发现的问题；提供复现步骤与修复后回归结论 |
| 项目负责人 | 确认验收范围，签署 [signoff](signoff.md)，决定遗留问题是否带病交付 |

> 一人承担多角色时也必须分两次记录：一次「执行」、一次「复核」，不得自己验自己直接签。

---

## 3. 证据怎么留

统一放在仓库外的验收目录（避免日志/截图污染代码仓库）：

```text
acceptance-evidence/
└── M7_YYYYMMDD/
    ├── 00_env/               # 系统信息、Python 版本、依赖版本、管理员截图
    ├── 01_selfcheck/         # selfcheck_*.json / selfcheck_*.md（离线 + 实机各一份）
    ├── 02_function/          # 每个 FN-xx 的日志片段与截图，文件名带编号
    ├── 03_fault/             # 每个 FI-xx 的注入方法、结果、对应黑匣子 jsonl
    ├── 04_soak_8h/           # 记录表、soak 报告（md/json）、机器人黑匣子抽样
    ├── 05_soak_24h/
    ├── 06_packaging/         # 构建日志、exe 冒烟日志、体积与启动耗时、杀毒扫描结果
    └── 07_release/           # 发布核对表、签收表扫描件
```

留证要求：

1. **每项都要有原始证据**：日志片段要带时间戳，截图要能看清窗口标题与日志行；
   只写「正常」不算证据。
2. **日志与黑匣子成对**：故障注入必须同时留 `logs/bot.log` 片段与 `logs/blackbox/*.jsonl`。
3. **脱敏**：证据里不要放账号、角色名、私聊内容；打包成 zip 前检查一遍。
4. **不得补拍**：凭记忆补写的记录、事后补做的截图都不算证据。

---

## 4. 判定规则

- 任一「阻断项」不通过 → 本次验收 **不通过**，修复后从对应步骤重跑。
- 「告警项」不通过 → 允许带风险交付，但必须在 [signoff](signoff.md) 的遗留风险里写明
  影响、规避方式与复验计划。
- 「待实机确认」未执行 → 视为 **未覆盖**，不得写「通过」。
- 长跑未跑满规定时长 → 只算「冒烟通过」，不算长跑通过。

---

## 5. 文档索引

| 文档 | 用途 |
| --- | --- |
| [checklist.md](checklist.md) | 六维验收清单（功能/稳定性/性能/打包/配置页/文档） |
| [fault_injection.md](fault_injection.md) | 10 项故障注入矩阵与判定标准 |
| [soak_test.md](soak_test.md) | 8h/24h 长跑流程与记录表 |
| [signoff.md](signoff.md) | 签收表模板 |
| [release_checklist.md](release_checklist.md) | 发布检查：版本、依赖、未验证项、两栏结论 |
| [../docs/handover.md](../docs/handover.md) | 移交手册：安装、首次配置、运行、停止、换图、刷固件、升级 |
| [../docs/known_limits.md](../docs/known_limits.md) | 已知限制与「待实机确认」清单 |
| [../docs/faq.md](../docs/faq.md) | 常见问题 |
| [../docs/support.md](../docs/support.md) | 支持流程：日志/黑匣子/配置怎么收集 |

---

## 6. 自动化工具

| 工具 | 作用 | 何时用 |
| --- | --- | --- |
| `python tools/selfcheck.py --offline` | 逻辑与资源自检（任何系统可跑） | 步骤 1 |
| `python tools/selfcheck.py --full --serial-port COMx` | 实机自检：窗口/抓屏/串口/固件/热键 | 步骤 2 |
| `python tools/soak_report.py --log-dir logs --require-hours 8` | 长跑统计：fps、step_ms p95、急停、重连 | 步骤 5、6 |
| `python -m pytest -q` | 回归单测（离线） | 每次改动后 |
| `python tools/map_check.py --map maps/xxx.json` | 地图连通性体检 | 换图后 |
| `python packaging/build_exe.py --check-only` | 打包配置静态检查（不产 exe） | 步骤 7 前 |

> 工具只做统计与初判，**不做验收签收**。疑似误急停、事件合理性必须人工确认。
