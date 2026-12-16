# 常见问题（FAQ）

按现象查。每条都给出「先看什么」与「怎么修」；本文没覆盖的，按 [support](support.md) 收集材料再提交。

---

## 一、启动与环境

**Q1：`ModuleNotFoundError: No module named 'numpy'`（或 cv2 / serial / mss）**
依赖没装或装到了别的 Python。执行 `pip install -r requirements.txt`，并确认
`python -V` 是 3.13.x、`pip -V` 指向同一个解释器。用 `python tools/selfcheck.py --offline` 可一次看清缺哪些。

**Q2：`selfcheck` 里「Python 版本」失败**
本项目固定 Python 3.13.x。装 3.13 后建虚拟环境再装依赖，不要用 3.11/3.12 强行运行。

**Q3：提示「当前未以管理员权限运行」**
游戏以管理员启动时，Windows 会拦截全局热键。关掉终端，右键「以管理员身份运行」后重开。

**Q4：启动就报「实机模式必须提供 --serial-port，或改用 --dry-run」**
这是保护：实机模式必须明确串口。先 `--dry-run` 演练，或加 `--serial-port COM3`。

**Q5：`config/user_config.json` 报「schema_version 不兼容 / 含未知字段」**
配置损坏或来自旧版本。备份后删除该文件，运行 `python run_bot.py --config-ui` 重新生成；
不要手改 `schema_version`。

---

## 二、热键与停止

**Q6：F9/F10/F11/F12 没反应**
按顺序排查：① 终端是否管理员；② 游戏是否独占全屏（改窗口化）；③ 输入法/安全软件是否占用 F 键；
④ 用 `python tools/selfcheck.py --full` 看「热键接口」结论。

**Q7：按了 F12 之后程序没退出**
F12 会先急停锁存再停止主循环；若日志有「收到 F12 瞬时急停」但进程仍在，说明卡在收尾，
用任务管理器结束进程，并确认固件在 400ms 内已自动全释放（游戏里按键应已松开）。

**Q8：急停后怎么恢复？**
按 **F9**：解除锁存、清理瞬态、重新锚定定位后恢复挂机。1.3.0 固件已没有物理急停按钮，
若日志里是旧固件上报的「物理急停：`E:physical_estop`」，没有按钮可按：直接按 F9 解除，
再把 1.3.0 固件刷回去（见 [固件刷机](firmware_flashing.md)）。

**Q9：退出后游戏里还有按键卡住**
正常退出会全释放。若仍卡键：① 再按一次 F12；② 拔掉 Leonardo（固件 400ms 无心跳会自动全释放）；
③ 检查日志是否有「全释放失败」。把该日志片段提交，这是必须修复的问题。

---

## 三、串口与固件

**Q10：`selfcheck` 显示「未发现任何串口」**
换一根**数据线**（很多线只能充电）、换 USB 口、装 Arduino 驱动；设备管理器应出现
「Arduino Leonardo (COMx)」。仍不行参考 [firmware_flashing](firmware_flashing.md) 第 6 节。

**Q11：日志「固件版本校验未通过」**
板子里不是本仓库固件或版本过低（最低 v1.1.0）。按 [firmware_flashing](firmware_flashing.md) 重刷。
默认 `warn` 策略只告警并兼容运行；要严格锁死用 `--firmware-policy block`。

**Q12：日志完全没有 `V:` 回话**
可能是旧固件不认识 `V` 查询。主机已重发 8 次并判为「无版本固件」，按策略告警或锁死；
升级固件后重启即可。

**Q13：运行中串口断了（拔线/松动）**
会记录失败码 `F005_SERIAL_DISCONNECT`、全释放并自动重连（默认每 0.5s 一次，最多 10 次）。
插回后日志出现「串口重连成功」。连续 10 次失败会致命停机，需要人工重启并检查线材/供电。

---

## 四、感知与标定

**Q14：一开跑就停手，日志说「血量未知 / 读不到血条」**
血蓝 ROI/HSV 与当前分辨率不匹配。按 [calibration_guide](calibration_guide.md) 第 2 步重标，
或用配置页「抓屏预览 + 自动取色」。校准命令会打印在日志里可直接照抄。

**Q15：日志「脱图 / 定位丢失 / 小地图标定失效」**
小地图配准失败（走出标定范围、换了地图、UI 缩放变了）。这是**安全保护**：会停手而不是乱走。
重新标定地图，或换回已标定地图；换图后先跑 `python tools/map_check.py --map maps/xxx.json`。

**Q16：不会攻击 / 日志「本次运行不会主动攻击」**
没有 `models/best.pt` 也没有 `models/templates/*.png`。放入模型或模板后重启；
模板模式只支持基础打怪，见 [known_limits](known_limits.md) 第 3 节。

**Q17：角色卡墙 / 到不了目标平台**
地图缺边（爬绳、跳跃、传送）。跑 `python tools/map_check.py --map maps/xxx.json` 看 ERROR，
补边或写 `map_override`（见 [map_schema](map_schema.md)）。

**Q18：画面全黑/被遮挡后停手不恢复**
这是 P0「画面冻结」保护。恢复画面后会自动恢复；若长时间不恢复，查看日志是否有
「游戏窗口或画面已恢复」，必要时按 F9。

---

## 五、配置页

**Q19：`--config-ui` 打不开，提示没有 tkinter**
Windows 官方 Python 自带 tkinter；Linux 需要 `sudo apt install python3-tk`。
没有图形环境时只能手改 `config/default_bot.json` 或用命令行参数。

**Q20：配置页里「枚举窗口」是灰的**
窗口枚举只在 Windows 可用；其它系统请手动填标题关键词（如 `MapleStory`）。

**Q21：保存配置时提示「地图体检未通过」**
地图存在 ERROR（断开的平台/缺边）。先修图：`python tools/map_check.py --map <地图>`，
按提示补边或写 override，再回配置页保存。

---

## 六、日志、黑匣子与长跑

**Q22：日志在哪？**
`logs/bot.log`（按小时切分，默认保留 3 天）；自检报告在 `logs/selfcheck/`。

**Q23：黑匣子是什么、怎么看？**
平时只在内存滚动 60 秒，急停/脱图/串口断连/手动 F11 时才落盘 `logs/blackbox/*.jsonl`。
每行是一帧：坐标、血量、意图、按键、step_ms、失败码。用文本编辑器或
`python tools/soak_report.py` 汇总查看。

**Q24：8h/24h 长跑怎么记录、怎么判定？**
按 [acceptance/soak_test.md](../acceptance/soak_test.md) 的记录表每 2 小时记一次，
结束后跑 `python tools/soak_report.py --log-dir logs --require-hours 8 --out reports/soak_8h.md`。
报告里出现「数据不足」就不能写通过。

**Q25：报告显示「未采集进程资源」**
需要 Windows 且在运行时提供 PID：
`python tools/soak_report.py --log-dir logs --pid 12345`。

**Q26：日志涨得太快**
检查是否开启 DEBUG、是否频繁脱图/急停；调整 `--log-retention-days`，长跑前预留磁盘。

---

## 七、打包

**Q27：现在有 exe 吗？**
没有。M7 只做验收与移交准备，最终构建在交付阶段执行；
`python packaging/build_exe.py --check-only` 可先做静态检查。见 [packaging_plan](packaging_plan.md)。

**Q28：exe 启动后读不到 config/maps/models**
资源必须和 exe 同目录（外置），不要把 exe 单独拷走；`runtime/paths.py` 会以 exe 同目录为准。

**Q29：杀毒软件报毒**
PyInstaller 产物常见启发式误报。项目已关闭 UPX 降低误报；请把型号与扫描结果按
[support](support.md) 提交，并在发布检查表记录。

---

## 八、还想问

- 已知限制：[known_limits](known_limits.md)
- 移交步骤：[handover](handover.md)
- 提交问题：[support](support.md)
