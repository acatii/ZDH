# 支持流程（问题怎么报、材料怎么收）

目标：让每一次问题反馈都**可复现、可定位**，避免来回追问「日志呢？」。
提交前请先查 [FAQ](faq.md) 与 [已知限制](known_limits.md)。

---

## 1. 报障前自查（3 分钟）

1. 跑一次自检，确认不是环境问题：

   ```bash
   python tools/selfcheck.py --full --serial-port COM3
   ```

2. 看 `logs/bot.log` 最后 200 行，找最上面的中文告警/ERROR。
3. 对照 [known_limits](known_limits.md)：是不是已知限制（例如没有模型不会攻击）。
4. 确认能用 F12 软急停停手（1.3.0 固件已无物理急停；F12 也无效时立即拔掉 Leonardo 的 USB，
   固件 400ms 无心跳会自动全释放）；停不住请立即停止使用并直接报「安全阻断」。

---

## 2. 需要收集的材料

| 材料 | 位置/命令 | 说明 |
| --- | --- | --- |
| 自检报告 | `logs/selfcheck/selfcheck_*.json` 与 `.md` | 最近一次实机自检（**必须**） |
| 运行日志 | `logs/bot.log`（含 `bot.log.*` 轮转文件） | 出问题时间段前后各 10 分钟 |
| 黑匣子 | `logs/blackbox/*.jsonl` | 急停/脱图/断连/手动 F11 产生的文件（**必须**） |
| 用户配置 | `config/user_config.json` | 可脱敏（见第 4 节） |
| 地图与档案 | `maps/*.json`、`config/skills/*.json`、`config/physics_profile.json` | 与运行时一致的那份 |
| 长跑报告 | `python tools/soak_report.py --log-dir logs --require-hours 8 --out reports/soak.md` | 长跑/性能类问题（**必须**） |
| 环境信息 | 系统版本、Python 版本、显示器分辨率与缩放、是否管理员、Arduino 型号/端口 | 文字即可 |
| 录屏/截图 | 故障发生前后 30 秒 | 卡键、热键、急停、抓屏类问题（**必须**） |

打包命令（Windows PowerShell）：

```powershell
$stamp = Get-Date -Format "yyyyMMdd_HHmm"
$out = "zdh_report_$stamp"
New-Item -ItemType Directory -Path $out | Out-Null
Copy-Item logs\bot.log* $out -ErrorAction SilentlyContinue
Copy-Item logs\blackbox $out -Recurse -ErrorAction SilentlyContinue
Copy-Item logs\selfcheck $out -Recurse -ErrorAction SilentlyContinue
Copy-Item config\user_config.json $out -ErrorAction SilentlyContinue
Compress-Archive -Path $out -DestinationPath "$out.zip"
```

> 报告里**不要**包含游戏账号、角色名、私聊内容、支付信息。

---

## 3. 提交模板

```text
【问题标题】一句话说明现象（例：拔插串口后 10 秒内出现两次心跳超时急停）

【严重级别】安全阻断 / 功能缺陷 / 体验问题 / 文档问题
【版本】1.0.0，commit ____________
【环境】Windows 11 23H2 / Python 3.13.5 / 1920x1080@100% / 管理员 / Leonardo COM3
【复现步骤】
1.
2.
3.
【期望行为】
【实际行为】
【发生时间】2026-__-__ __:__
【已收集材料】selfcheck.json/md、bot.log、blackbox、soak.md、录屏
【已尝试的排查】查过 FAQ Qxx / known_limits 第 x 节
```

---

## 4. 脱敏要求

- `config/user_config.json`：只保留窗口标题、串口、ROI/HSV、阈值、路径；不要包含个人信息。
- 截图/录屏：裁掉角色名、公会、聊天框、好友列表。
- 黑匣子/日志：只包含坐标、血量、意图与按键，一般无需处理；如出现聊天内容请删除对应行。
- 地图文件：包含地图 ID 与坐标，可保留。

---

## 5. 问题分级与响应

| 级别 | 定义 | 处理要求 |
| --- | --- | --- |
| 安全阻断 | 按键卡住、无法停止、进程崩溃且未全释放、误急停导致角色死亡 | 立即停止使用；当天定位；修复后重跑相关故障注入项 |
| 功能缺陷 | 不攻击、不走位、喝药异常、固件握手失败、配置无法保存 | 收集材料后提交；修复后跑全量单测 + 对应验收项 |
| 体验问题 | 日志难懂、提示不准确、配置页易用性 | 记录到改进清单，评估是否进下一里程碑 |
| 文档问题 | 步骤过时、命令写错、链接失效 | 直接提文档修改；`tests/test_acceptance_docs_m7.py` 会校验链接与合规表述 |

---

## 6. 修复后的回归要求

1. `python -m pytest -q` 全量通过（UI smoke 可按环境 skip）；
2. 与问题相关的验收项重跑，并在证据目录更新文件；
3. 涉及急停/串口/窗口/配置的修复，必须重跑对应故障注入项（FI-xx）；
4. 修复记录写进提交说明：现象、根因、改动、验证方式、未覆盖风险。

---

## 7. 不想透露的信息怎么办

- 只提供「最小复现材料」：对应时间段日志 + 一个黑匣子文件 + 自检报告；
- 可以用 `maps/example_map.json`、`config/skills/warrior.json` 等示例替代你的私有配置，
  但要在提交里说明替换过；
- 仍无法提供时，至少给出：自检报告、复现步骤、发生时间、期望/实际行为。

---

## 8. 相关文档

- [FAQ](faq.md)
- [已知限制](known_limits.md)
- [移交手册](handover.md)
- [验收包](../acceptance/README.md)
- [发布检查表](../acceptance/release_checklist.md)
