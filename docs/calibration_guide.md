# ZDH 标定说明（给不写代码的使用者）

目标：让机器人"看得准、走得准、打得准"。全部标定只观察游戏画面，不读内存、不改客户端。

## 六步完成标定

### 第 1 步：固定画面
- 游戏用**窗口化**运行，分辨率与 UI 缩放固定后不要再改。
- 若游戏以管理员身份启动，运行 ZDH 的终端也必须用管理员身份打开。
- 建议用录屏软件（如 OBS）录 30 帧/秒，后面测延迟和速度都要逐帧看。

### 第 2 步：标血蓝条（不做会停手保护）
1. 打开 `config/default_bot.json`。
2. 把 `vitals` 里的 `hp_roi` / `mp_roi` 改成血条、蓝条的位置和大小：`[x, y, 宽, 高]`（相对游戏画面左上角）。
3. 把 `hp_hsv` / `mp_hsv` 改成血条/蓝条的颜料范围：`[[H最小,S最小,V最小],[H最大,S最大,V最大]]`。
4. 不确定时先跑 `python run_bot.py --dry-run`，日志会给出可直接照抄的命令行参数。

### 第 3 步：标地图（平台、绳子、传送门）
1. 截 1~2 张小地图截图（滚动大地图要截多张，工具会自动拼接）。
2. 运行 `python tools/calibrate_map.py --images 截图1.png 截图2.png --map-id default --output maps/default_map.json`。
3. 在弹出窗口里：按 `p` 点平台左右两端，按 `e` 点绳子两端，按 `s` 保存，`q` 退出。
4. 保存后地图 JSON 会带 `calibration`、完整小地图 PNG 和 `calibration_source: "实测"`；确认这三项都在即可。

### 第 4 步：标物理参数（延迟、脚底偏移、速度与刹车）
1. 测观测延迟：录屏里记下"按键动画出现的帧号"和"小地图黄点开始移动的帧号"，然后运行
   `python tools/calibrate_physics.py --obs-lag --fps 30 --event-frame 120 --move-frame 123 --write`
2. 测脚底偏移：角色静止站到 2 个以上平台，各记"黄点中心世界 y"和"平台世界 y"，然后运行
   `python tools/calibrate_physics.py --feet-offset --feet-samples "168,180;172,185" --write`
3. 测速度与刹车：已知两点的世界距离 ÷ 全速通过用时；再测"松键到停稳"的用时：
   `python tools/calibrate_physics.py --speed --distance 240 --seconds 1.0 --write`
   `python tools/calibrate_physics.py --brake --full-speed 240 --seconds 0.35 --write`
4. 其余可选：`--accel`（起步）、`--climb`（爬绳）、`--jump`（跳跃）、`--teleport`（瞬移）、`--pixel-scale`（像素比例）。
5. 每次不加 `--write` 就是"只看不写"（dry-run），核对无误再加 `--write`。写完用 `--list` 查看哪些还是"内置估计"。

### 第 5 步：标技能（射程、锁定、恢复、命中框）
1. 打开 `config/skills/warrior.json`。
2. 按实机动画逐技能填 `reach_front` / `reach_back` / `reach_up` / `reach_down`、`cast_lock_sec`、`recovery_sec`、`hitbox_inset`。
3. 填完把该技能的 `calibration_status` 从「待实机标定」改成「实测」；没测过的**不要改**。

### 第 6 步：演练验证
1. 运行 `python run_bot.py --dry-run`，观察日志 1~2 分钟。
2. 看到"物理档案：N/11 字段已实测"、"已加载技能档案"、"已加载默认地图"才说明档案生效。
3. 出现"待实机标定""内置估计""未提供可用标定"等提示，说明对应项目还没测完，回到第 3~5 步。

## 哪些必须实机测、哪些是内置估计

| 项目 | 当前来源 | 是否必须实机测 | 不测的后果 |
| --- | --- | --- | --- |
| `obs_lag` 观测延迟 | 内置估计 0.04 秒 | **必须** | 走位提前/滞后，容易冲过头或撞墙 |
| `max_speed` / `drag_accel` / `push_accel` | 内置估计 | **必须** | 到点刹不住、卡墙、脱困失败 |
| `jump_speed` / `climb_speed` | 内置估计 | **必须** | 跳不上平台、爬绳中断 |
| `teleport_dist` / `teleport_lock` | 内置估计 | **必须**（有位移技能时） | 瞬移落点越界或连发失败 |
| `feet_offset` 脚底偏移 | 内置估计 0 | **必须** | 攻击高度错位、误判同层 |
| `pixel_scale` 像素比例 | 内置估计 1.0 | **必须** | 怪物距离全错，打不到或追过远 |
| 地图平台/绳子/传送门坐标 | 内置估计（`maps/default_map.json`） | **必须** | 不会换层、爬错绳、寻路失败 |
| 技能射程与锁定时间 | 「待实机标定」 | **必须** | 空挥、被怪打断、命中框误判 |
| 血蓝 ROI/HSV | 内置 1920×1080 预设 | **必须**（分辨率不同就一定） | 血量未知 → 直接停手保护 |
| `world_scale` 世界单位/米 | 内置估计 100 | 可选 | 只影响日志里"米/秒"的展示，不影响决策 |

## 安全提醒
- 没标完也可以运行，但只会以"内置估计 + 保守降级"工作：缺模型不攻击、缺血蓝直接停手、缺地图只走单平台。
- 任何档案写错都会在启动时用中文报错并指出字段名，不会静默用错值。
- 标定期间建议一直开着 `--dry-run`，确认日志合理后再接实机串口。

## 相关文档
- [移交手册](handover.md)：完整上手顺序（安装 → 首次配置 → 运行 → 换图 → 升级）
- [配置页](config_ui.md)：不想手改 JSON 时用向导填血蓝/地图/技能
- [地图 Schema](map_schema.md)：地图字段与 `map_override` 写法
- [固件刷机](firmware_flashing.md)：串口刷机步骤（1.3.0 起已无物理急停接线，板子只需插 USB）
- [已知限制](known_limits.md)：哪些标定项属于「待实机确认」
- 标定后体检：`python tools/selfcheck.py --offline`（技能/物理/地图三项会给出中文结论）
- 验收标准：`../acceptance/checklist.md` 的 FN-03/FN-04/FN-05 与 DOC-02
