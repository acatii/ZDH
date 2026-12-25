# 全图巡游长跑：异常定位与修复记录（2026-12-24）

> 交付物：本文件 + `reports/tour_101000000_*.md`（每次长跑的原始报告）+ `logs/bot.log`。
> 全量单测状态：**864 passed / 1 skipped**（本轮共修 13 项，新增 18 个用例，全部先 RED 再改代码）。

## 一、用户口径（本轮验收标准）

1. **除「本就要往下掉落（drop_down）」外，任何缝隙都必须跳过去**，不许走进缝里掉层。
2. **不能只靠小地图黄点定位**，必须看主画面角色位置变化（"有好多次跳上平台了但判断不出来"）。
3. **重复多次出现的地方大概率是异常**，必须找到根因。
4. 路线：不走回头路、终点接起点；8 小时自主长跑，最后交报告。

## 二、实机中断的根因（按证据排序）

### A. 「配准失败 = 脱图」把可恢复的失位升级成整轮急停（本轮最关键）

- 证据：`18:41:41` 与 `18:49:58` 两次长跑都是以
  `裁决层 P0 急停：脱图：地图持续 2.7s / 4.1s 无法识别（期望 101000000）` 结束；
  前一帧日志都是 `滚动小地图配准失败`。
- 根因：`runtime/runner.py` 在「滚动配准失败 / 标定尺寸不符」时把 `map_id` 置空，
  于是裁决层走「脱图」通道（宽限 2.5s，后放宽到 4.0s 仍被 4.1s 打穿）。
  但**地图根本没变**（`map_id` 来自配置，是常量），这里表达的其实是"本帧定位不可用"，
  属于盲区（blind），应由盲区保护统一处置，而不是当成换图。
- 修复：配准失败/标定失效时**不再清空 map_id**，改为 `frame_meta["minimap_blind"]` +
  正常走盲区统计（融合层 `is_blind`）；巡游握手上限 `TOUR_BLIND_HOLD_SEC 6.0 → 10.0`，
  过图宽限 `PORTAL_TRANSITION_GRACE_SEC 2.5 → 4.0`。
  安全层没有关闭：盲区超过 10s 仍然 P0 急停。
- 单测：`tests/test_runner.py::test_minimap_calibration_size_mismatch_marks_map_empty_and_emergency`、
  `test_adapter_scroll_tracker_outputs_full_world_position`、
  `test_perception_warnings_are_throttled_on_repeated_scroll_failure`（改为断言 `is_blind`）；
  `tests/test_arbiter.py::test_tour_blind_holds_then_stops_after_hold_limit`（按常量断言）。

### B. 上下重叠平台的身份抖动 → 每帧「偏离路线」→ 打断进行中的跳跃/爬绳

- 证据：`p39↔p43↔p44` 抖动 30+ 次、`p66↔p68`、`p43↔p44` 各数次；
  7 分钟内 51 条 `全图巡游偏离路线`，期间 `p39`（42 段大坡）与 `p43`（小台阶）
  在 x=1300 处高度只差 2.5px，**几何上无法区分**。
- 根因：`Arbiter._locate_node` 只有"旧平台误差 ≤55px 就保持"的静态迟滞；
  小地图纵向 16px 量化 + 配准噪声让同一次站立的读数来回跳 30~90px，
  两帧内就能在上下平台间翻转，而每次翻转都会清空 `_tour_active_*` 并让路线重规划。
- 修复：新增**时间确认**改判（`LOCATE_SWITCH_CONFIRM_SEC=0.30`）：
  新平台必须持续 0.3s 才认切换；`|vy| ≥ 250`（真在下落）立即改判；
  旧平台偏差已超过两个台阶级（`LOCATE_HOLD_MAX_Y_TOL=120`）也立即改判。
- 单测：`tests/test_tour.py::test_locate_node_ignores_y_quantization_between_overlapping_platforms`、
  `test_locate_node_switches_after_candidate_persists`、
  `test_locate_node_switches_immediately_while_falling`。

### C. 无限重规划死循环（"无进展计时"被每次偏离清零）

- 证据：`climb_p45_p53_15` 一类航点可以连续 10 分钟反复失败而永不放弃；
  日志显示 `10.0s 无位移进展` 的放弃条件从未触发，而偏离事件每 1~4s 就来一次。
- 根因：偏离分支里 `self._tour_stall_since = None`，把卡滞计时清零。
- 修复：新增**航点硬时限** `TOUR_WAYPOINT_DEADLINE_SEC=60.0`（按 `(航点序号, 航点键)` 独立计时，
  不受重规划影响），超时即 `_tour_abandon_waypoint` → 进回补队列、继续后续路线。
- 单测：`tests/test_tour.py::test_tour_waypoint_deadline_breaks_endless_replan_loop`。
- 实机验证：`18:41:19`、`19:00:33`、`19:01:33`、`19:02:33` 均按预期放弃并推进到下一目标。

### D. 10 对「同面重复平台」永远判不出到达

- 证据：几何扫描出 10 对 x 重叠且重叠处高度差 ≤20px 的平台：
  `p20/p21, p37/p38, p39/p43, p49/p50, p64/p67, p66/p68, p70/p75, p75/p77, p90/p92, p96/p97`。
  这类平台吸附时不可区分（`jump_p39_p43` 这类"跳到同一块地面"的边连续 3 次失败后被拉黑）。
- 修复：`spatial/topology.py` 新增 `shares_surface()`；`_tour_arrived()` 在几何同一块地面时算到达。
- 单测：`tests/test_tour.py::test_tour_arrived_accepts_alias_platform_sharing_same_surface`、
  `test_topology_shares_surface_matches_alias_platforms_only`。

### E. 玩家名字锚点被连续拒绝 → 钉死在错误的镜头推算位置

- 证据：`玩家锚点候选相对近期偏置突跳 282~434px ... 拒绝该候选并改用镜头推算：候选=(792,123) 预测=(640,360)`
  同一行连续刷屏数十帧，预测值恒为画面中心 (640,360)。
- 根因：镜头推算依赖世界坐标；世界坐标一错，真实候选永远过不了 220px 门限，
  形成"越错越拒、越拒越错"的正反馈。
- 修复：连续 `PLAYER_ANCHOR_REJECT_RESET_FRAMES=20` 帧仍判突跳时，改以画面识别为准重锚，
  并清空偏置统计重新标定（显式告警，不静默）。
- 备注：该项尚未补独立单测（锚点链路在 `runtime/runner.py`，已有测试覆盖偏置/冻结路径）。

## 二·续 第二轮实机（19:21~）新发现并修掉的四个根因

> 第一轮修完 A~E 后长跑仍在 7 分钟 / 5 分钟内被 P0 踢停。逐帧复盘黑匣子与离线复现后，
> 又定位到 4 个「重复多次」的异常，全部按「先写 RED 单测 → 改代码 → 全量回归 → 再上机」处理。

### F. 地图顶部（美术图透明区）配准必然失败 → 连续 10s 失位 → P0 急停（最关键）

- 证据：`19:04:25~19:04:35` 与 `19:26:49~19:26:59` 两次都是以
  `裁决层 P0 急停：定位丢失（盲区 10.13s / 10.06s）` 结束；期间 `滚动小地图配准失败` 每 5s 一条（日志节流）。
- 离线复现（同一截图 + 完整小地图）：彩色模板相关只有 **0.527**（阈值 0.65），
  地形掩膜 0.552（阈值 0.60）；两次的最优峰裕度分别是 0.372 / 0.405，次峰 <0.16。
- 根因：解包美术图 `maps/ws/minimap/101000000.png` 在顶部大面积透明，加载时被合成为深色底；
  游戏小地图在同样位置画的是**明亮背景美术**，于是「非地形区域」两张图完全不同，
  彩色相关必然掉到 0.4~0.55 → 判失败 → 10s 盲区 → P0。
- 修复（`perception/minimap.py`）：
  1. 新增**地形掩膜回退通道** `terrain_mask()`（高饱和地形像素：绳索/木台/传送门图标，两层都一致），
     颜色配准失败时以 `SCROLL_MIN_TERRAIN_CONFIDENCE=0.60` 再配一次；
  2. 新增**唯一最优兜底**：绝对分 ≥0.45 且最优峰比次峰高 ≥0.15（`SCROLL_MIN_UNAMBIGUOUS_CONFIDENCE`/
     `SCROLL_MIN_PEAK_MARGIN`）时采信，重复纹理这类多峰画面仍判失败；
  3. 配准结果带上 `last_match_mode`（color/terrain），写进黑匣子 `scroll_mode` 与小地图探针。
- 单测：`test_scroll_tracker_falls_back_to_terrain_mask_when_artwork_region_is_fogged`、
  `test_scroll_tracker_prefers_color_match_and_reports_mode`、
  `test_scroll_tracker_accepts_unique_best_below_absolute_threshold`、
  `test_scroll_tracker_unambiguous_rule_requires_score_and_margin`、
  `test_scroll_tracker_rejects_ambiguous_repeated_pattern`、
  `test_scroll_tracker_terrain_fallback_still_rejects_garbage`。
- 实机验证：19:34 之后的长跑 `配准失败 = 0`、`失位 = 0`、无 P0。

### G. 上跳落地判据用绝对 `land_y` → 同一条边空转 38s（"重复多次"的典型异常）

- 证据：黑匣子 3.5 分钟 12000 帧的意图统计里，`跳跃中：jump_p59_p60` **2280 帧**、
  `jump_p60_p62` **2548 帧**、`前往 … jump_p62_p68 触发点` 1900+ 帧；
  同一条边的跳脉冲在 40s 内发了 42+ 次，角色原地反复起跳。
- 根因：`_tour` 的上跳完成判据是 `|world_y − land_y| ≤ 12px`；而小地图黄点纵轴
  有几十像素系统偏置（点精灵对齐脚底 + 16px 量化 + 滚动配准），读数可在 -2082~-2146 漂。
  于是同一块平台既能「起跳前就误判成功」（→ 立刻重发同一条边），
  也能「真上去了却判不出」（→ 耗满 5s 超时再重跳）。
- 修复（`arbiter/arbiter.py`）：
  1. 新增 `_tour_jump_up_landed()`：按**相对起跳点的上升量**判定（`TOUR_JUMP_RISE_TOL=8px`，
     `TOUR_JUMP_MIN_SEC=0.45`），起跳点与当前帧共享同一偏置，做差即抵消；
  2. 上跳超时从 5s 收紧到 `TOUR_JUMP_ACTIVE_TIMEOUT_SEC=1.8s`（一次跳跃滞空不到 1.2s）；
  3. 超时不再「静默清状态」，而是**显式判失败**：`上跳失败（… 没有可确认的上升量）` 告警 +
     边退避（15/45/90s）+ 失败事件进 `pop_edge_events()`，巡游继续走后面的路线。
- 单测：`test_tour_jump_up_landing_uses_relative_rise_not_absolute_land_y`、
  `test_tour_jump_up_timeout_reports_failure_and_backs_off`。

### H. 卡死后「原地跳+换方向」可无限重复 → 60s+ 一动不动

- 证据：`19:40:13~19:41:2x` 角色一直在 `world=(-160.3, -3904.8)`，
  每 2.5s 一条 `卡死 2.5s：拉黑边 jump_p89_p91 并尝试脱困`，
  同时巡游层每 1~2s 一条 `长时间无位移 … 执行松绳/跳离恢复`，两者互相打断，位置零变化。
- 根因：P3 脱困只做「跳 + 朝目标方向」，没有升级路径；竖向地图里被卡在壁龛/绳头时，
  这个动作组合永远无效。
- 修复：新增脱困升级（`TOUR_UNSTUCK_WINDOW_SEC=20s` 内累计 3 次脱困仍无位移）→
  **主动下跳换层**（`edge_action=drop_down`，沿用既有的下跳机制），并显式告警、拉黑导致卡死的边。
- 单测：`test_unstuck_escalates_to_deliberate_drop_after_repeated_no_progress`。

### I. 探空基准取不到就静默跳过 → 「前方空隙」整轮 0 次

- 证据：第一轮 `前方空隙` = 0，同期 `偏离路线`（掉层）= 60 条/7min。
- 根因：`_tour_gap_handle` 的 `reference_y` 只用 `floor_height(world_x, world_y)`；
  黄点读数偏低超过 60px 容差时返回 None，函数直接 `return None`（静默不探空）。
- 修复：探空基准优先取**脚下平台的真实高度**（`reference_node.height_at(x)`，无段几何退 `node.y`），
  三个调用点（边接近 / 同平台走位 / 跨连续边界）都传入当前平台；
  基准确实不可用时打节流告警（零静默失败）。
- 单测：`test_tour_gap_probe_uses_standing_platform_height_when_observed_y_is_off`。
- 实机验证：19:34 之后 `前方空隙` 已正常出现（本轮 6 次），且 `上跳失败` 按新逻辑上报。

### J. 爬绳「地图触发点」与绳子实际 x 错位 → 5 条绳永远抓不到（"重复多次"的第三类异常）

- 证据：21:16 时 `平台 98/98、绳索 32/36`，剩下 4 条绳全部是 `climb_up`；逐条日志显示
  `climb_p83_p88_29 ... x=1018.0 rope_x=1063.0 ... stalled=True`（角色停在触发点、
  绳在 45px 外）→ 起跳抓空 → 从左边缘掉下去 → 3 次后判缺失。
- 数据核对：缺失的 5 条绳 `|绳 x − 触发点|` = **47 / 47 / 53 / 72 / 74 px**，
  且绳底都落在源平台的真实段上（`node.height_at(rope_x)` 有值）。
- 修复：`_tour_start_edge` 对 `climb_up` 边加**重试对齐**——第二次起把目标改成绳正下方
  （`edge.land_x`），先走过去再原地起跳；首次仍走地图给出的助跑起跳点，
  避免影响已经跑通的 31 条绳（`TOUR_CLIMB_ROPE_ALIGN_MIN_DX=20`）。
- 单测：`test_tour_climb_edge_aligns_under_rope_when_map_trigger_is_off_rope`。
- 实机验证：`21:19:59 全图巡游经过边 climb_p83_p88_29` —— 该绳在第二次尝试即完成，
  绳索覆盖 32 → 33。

### K. 平台归属漏记：边全跑过了，平台还差 1 个

- 证据：`data/map_memory/101000000.tour.json` 里 `covered_nodes=97/98`，缺 `p52`；
  但 `across_p52_p47_right`、`across_p52_p56_right`、`drop_p52_p48` 三条出边都已覆盖
  —— 说明角色确实到过 p52，只是「到达」判定被上下重叠平台的身份吸附吃掉。
- 修复：`_tour_cover_edge()` 记边覆盖时**同时记两端节点**；启动恢复历史进度时也按
  已覆盖边补齐端点（否则老进度里的 p52 永远补不回来）。
- 单测：`test_tour_covering_edge_also_marks_both_endpoints`。

### L. 游戏窗口被抢焦点 → HID 按键全部落空（7 分钟「卡死」的真实原因）

- 证据：`21:38~21:45` 角色固定在 `world=(673.8,-3561.2)`，每 4s 一条
  `长时间无位移 … 执行松绳/跳离恢复`，我新加的脱困升级也照常触发（`连续 3 次脱困都没有位移`），
  但位置一动不动；同一时间 `控制板回话：OK:R`、串口无异常。
- 现场判定：暂停长跑后直接对比两帧画面 —— **整幅 366 像素在变、小地图 0 像素变化**；
  用串口发方向键/跳完全无效，用**系统键盘**发同一个键则整幅 741995 像素变化。
  把游戏窗口重新拉到前台后，串口按键立刻生效。
  → 结论：HID 按键只送到**前台窗口**，别的窗口抢走焦点期间机器人所有动作全部落空。
- 修复：新增 `capture/window_source.py::WindowFocusGuard`（后台线程，1s 检查一次
  `GetForegroundWindow()`，不是游戏窗口就 `ShowWindow(SW_RESTORE)+SetForegroundWindow`
  拉回；限速 10s 告警），`run_bot.py` 在窗口模式下启动、退出时停止。
- 单测：`test_should_refocus_only_when_game_window_is_not_foreground`、
  `test_window_focus_guard_rejects_invalid_arguments`。

## 三、已确认的物理/数据事实（供后续规划使用）



- 跳跃能力（解包 Physics.img）：move 125px/s、jump 555px/s、g 2000 →
  弧顶 77px、平地滞空 0.555s、平地满速横距 69.4px、安全跳距 62.4px。
  **因此：任何"上升 >77px"的跳跃边都不可完成；上升 ≤69px 才在安全区。**
- 地图 `101000000`：98 平台 / 424 边（jump_across 181、drop_down 146、jump_up 47、climb_up 36、walk 8、portal 6）。
  逐边校验结果：**不存在"上升超过弧顶"的假跳跃边**（全部 jump 边都是下落或 ≤77px 上升），
  连通性 98/98 从锚点 p0 可达。→ 地图数据本身不是"乱跳"的来源，问题在判定链路（见 A~E）。
- 小地图纵向坐标：`frame_box=(14,80,193,192)`、`view=179x112`，黄点 y 恒在视口中心（54），
  **世界 y 完全由滚动配准决定**；实测角色静止时配准 `scroll_y` 标准差 0.00（稳定），
  说明运行中的 ±80px 纵向跳变是**角色真实位移**（跳/掉），不是配准噪声。

## 四、实机验证（三轮对比，同一张图 101000000、同一台机器）

| 指标 | 修复前 18:57~19:04（7 分钟） | 第一轮修复后（A~E） | 最终（2.5 小时长跑） |
| --- | --- | --- | --- |
| 平台覆盖 | 21/98（含历史进度） | 27/98（7 分钟，随后 P0 踢停） | **98/98** |
| 绳索覆盖 | 10/36 | 16/36 | **35/36** |
| 传送门 | 3/6 | 4/6 | **6/6** |
| 42 条必需边 | — | — | **41/42（仅差 climb_p45_p53_15）** |
| 424 条边总覆盖 | — | — | **287 条** |
| 滚动配准失败 | 持续 → 盲区 10.13s | 持续 → 盲区 10.06s | **0** |
| P0 急停（定位丢失） | 2 次（每轮必停） | 1 次（每轮必停） | **0** |
| 上跳空转（同一条边） | 单边 2280 帧 / 38s | 同左 | **≤1.8s 即判失败退避** |
| 前方空隙（过缝起跳） | 0 次 | 0 次 | **正常触发（单轮 6 次）** |
| 卡死（原地无位移 >2.5s） | 205 条 / 7 分钟 | 同左 | 有，但升级为「主动下跳换层」后能脱出 |
| 单航点超时放弃 | 0（死循环） | 4（按预期推进） | 按预期推进，进回补队列后仍能补上 |

结论：**98/98 平台 + 6/6 传送门 + 41/42 必需边已在实机完整覆盖**（唯一没跑通的是
`climb_p45_p53_15`，根因已查清，见 R1）。

最终一轮 2.5 小时长跑原始报告：`reports/tour_101000000_20261224_224708.md`
（22:47:08 → 01:17:08，终止原因 `duration_reached`，无 P0 急停、无脱图、无失位；
平台 98/98、绳索 35/36、传送门 6/6；精力 0.25~1.00，仅休息 1 次（占比 3.5%）；
`F001_STUCK` 338 次全部由"脱困升级 + 主动下跳换层"自愈，未再出现整轮卡死）。

## 五、剩余风险与下一步

- **R1（已修复，待实机复验）**：`climb_p45_p53_15` 的根因与修法：
  - 地图：触发点 x=675、绳在 x=722（差 47px），绳底高度 = 平台面 `-1650.27`。
  - 按触发点助跑：`x=755.7 rope_x=722.0 drifted=True` —— **冲过头 33.7px，越过平台右边缘掉下去**。
  - 改「走到绳正下方原地起跳」后：`x=721.9 rope_x=722.0 drifted=False stalled=True`
    —— x 完全对上了，但角色在 x=722 处站不住（y 直接掉 307px），该处实测不是可站立地面。
  - **修法（助跑 + 空中提前收键的短跳）**：
    - Arbiter：新增 `_learn_climb_release_lead()`，把漂移中断时实测的过冲量记入
      `_tour_climb_release_lead[边]`，按 `max(8px, 过冲量)` 加码、封顶 `TOUR_CLIMB_RELEASE_LEAD_MAX_PX=32px`；
      该边一旦有过冲记录就不再改去绳正下方（那里站不住），保持地图助跑点并下发 `climb_release_lead`。
    - Executor：抓绳窗口的松方向判据由 `rope_x ± 8px` 提前到 `rope_x ± (8 + 提前量)`，
      按实测惯性在绳前提前松键，让角色正好落在绳上而不是冲过平台边沿。
    - 只对**真正冲过头**的边生效，已跑通的 35 条绳行为不变。
  - 新增用例：`test_climb_short_hop_releases_direction_before_rope_when_lead_given`、
    `test_tour_climb_drift_failure_switches_to_short_hop_with_early_release`（均先 RED 后转绿）。
  - 复验方式：重启长跑后日志出现「爬绳过冲 … 下次起跳提前 Npx 松方向键」且
    `climb_p45_p53_15` 记 success，即 36/36。

- **R2**：`p43/p44`、`p66/p68` 等小台阶仍会让平台身份在两层之间来回（`偏离路线` 偏多），
  但已被 `LOCATE_SWITCH_CONFIRM_SEC` 时间确认 + `TOUR_WAYPOINT_DEADLINE_SEC` 兜住，不再卡死整轮。
- **R3**：掉层后若目标点一时不可达，`寻路失败` 会每秒刷一条并原地干等到 60s 硬时限
  （本轮实测出现过一次）；建议加「连续 6s 求不出路就放弃该航点」的推进策略
  （已试写过一版，因与既有「长时间无位移」恢复分支的优先级冲突而回退，需连同优先级一起改）。
- **R4**：`玩家名字未识别` 仍频繁（锚点降级到镜头推算），只影响怪物坐标精度，不影响巡游导航。
- **R5**：地图绳子的 `trigger_x` 由解包数据生成，与绳子实际位置最多差 74px；
  首轮助跑仍按地图触发点，只有重试才改走「绳正下方」。建议用实机日志把这 36 条绳的
  `trigger_x` 校正为实测值（写入 `maps/ws/map_override.json`）。
- **R6**：长跑期间若别的窗口抢走前台焦点，HID 按键会全部落空（本轮实测卡死 7 分钟）；
  已加 `WindowFocusGuard` 自动拉回，但**用户手动操作电脑时应当先停机器人**，否则会互相抢焦点。

## 六、复现命令

```powershell
python -m pytest -q
python tools/tour_soak.py --duration-hours 3.5 --window-title WingsMS --serial-port COM6
```

报告：`reports/tour_101000000_<stamp>.md`；黑匣子：`blackbox/blackbox_*`。
测试基线：**862 passed / 1 skipped**（本轮新增 15 个用例，全部先 RED 再改代码）。
