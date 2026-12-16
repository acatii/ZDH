# 地图 Schema 与 map_override 速查（配置者向）

本文只讲“怎么把地图配对、怎么局部改图”。地图 JSON 由 `spatial/topology.py` 加载，
坐标单位与世界坐标一致（y 越大越靠下），平台/边字段一一对应 `PlatformNode` / `TopologyEdge`。

## 1. 加载顺序

| 场景 | 行为 |
| --- | --- |
| `python run_bot.py --map maps/my_map.json` | 加载指定地图 |
| 不传 `--map` | 加载 `maps/default_map.json`；缺失则降级单平台占位图并告警 |
| 地图同目录存在 `map_override.json` | 自动叠加覆写（无需额外参数） |
| `--map-override maps/xxx.json` | 显式指定覆写文件；文件必须存在 |

启动时会先做连通性自检：**有 ERROR 直接阻断启动并给中文提示**，WARNING 只写日志。

## 2. 顶层字段

```json
{
  "schema_version": 1,
  "map_id": "default",
  "description": "给人看的说明",
  "auto_derive_drops": true,
  "nodes": [],
  "edges": [],
  "calibration": { },
  "minimap_image": "default_minimap.png"
}
```

- `schema_version`：可选，当前为 1；旧 JSON 不写也能加载。
- `map_id`：必须与游戏内地图一致，否则仲裁器 P0 会按“脱图”急停。
- `auto_derive_drops`：为 `true` 时按平台几何自动补可穿透下跳边（落差不超 220、重叠 ≥20）。
- `calibration` / `minimap_image`：小地图像素→世界坐标换算与滚动配准，由
  `python tools/calibrate_map.py` 生成。

## 3. 节点（平台）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `node_id` | 是 | 平台唯一 ID |
| `x_min` / `x_max` | 是 | 可站立 x 区间，`x_max > x_min` |
| `y` | 是 | 平台高度（越大越靠下） |
| `pass_through` | 否 | 默认 `true`；可穿透平台才会被自动推导下跳边 |
| `spawn` | 否 | 出生/连通性锚点；多平台地图建议标 1 个，不标会回退到最低平台并告警 |
| `terminal` | 否 | 允许“有去无回”的终点平台（如单向 Boss 房），不因无出边报 ERROR |
| `decoration` | 否 | 装饰平台（浮空摆件），豁免孤立/汇点 ERROR |

## 4. 边（位移）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `edge_id` | 是 | 边唯一 ID |
| `from_node` / `to_node` | 是 | 必须是已存在的平台 |
| `action` | 是 | 执行器认得的动作：`walk` / `climb_up` / `drop_down` / `portal` 等 |
| `edge_type` | 否 | 几何分类，缺省由 `action` 推导，见下表 |
| `trigger_x_min` / `trigger_x_max` | 是 | 走到这个 x 区间内触发该边 |
| `target_x` | 是 | 动作完成后的落点 x |
| `base_cost` | 否 | 寻路代价，默认 1.0，必须为正 |
| `takeoff_x` | 否 | 起跳/起爬的精确 x（跳跃、走崖建议写） |
| `land_x` | 否 | 落点 x；`jump_across` / `walk_off` **必须写** |
| `exit_y` | 否 | 离开平台瞬间的 y（走出边缘/跳出） |
| `y_min` / `y_max` | 否 | 斜坡边的可用高度区间，必须成对且 `y_max >= y_min` |

### action / edge_type 对照

| 类型 | 典型 action | 含义 | 必填附加字段 |
| --- | --- | --- | --- |
| `walk` | `walk` | 同层走位/走桥 | — |
| `climb_up` | `climb_up`（旧 `climb`/`rope` 自动归一） | 向上爬绳 | `takeoff_x`/`land_x` 建议 |
| `climb_down` | `climb_down` | 向下爬绳 | — |
| `drop_down` | `drop_down` | 穿透平台下跳 | — |
| `jump_up` | `jump_up` | 向上跳小台阶 | `takeoff_x`/`exit_y` 建议 |
| `jump_across` | `jump_across` | 跨空隙跳到对岸 | **`land_x`** |
| `walk_off` | `walk_off` | 走出平台边缘自然下落 | **`land_x`**，`exit_y` 建议 |
| `rope_to_rope` | `rope_to_rope` | 绳与绳之间横移换绳 | 建议 `takeoff_x`/`land_x` |
| `teleport` | `teleport` | 传送/瞬移 | — |
| `portal` | `portal` | 地图传送门 | — |

旧地图只写 `action` 也能加载：`climb` 会自动归一化成 `climb_up`，未知动作归为 `other`（保留但不额外校验）。

## 5. 连通性自检

命令：

```bash
python tools/map_check.py --map maps/default_map.json
python tools/map_check.py --map maps/my_map.json --override maps/map_override.json --json
```

退出码：`0` 通过（可有 WARNING）/ `1` 存在 ERROR / `2` 文件缺失或 JSON 非法。

| code | 级别 | 触发条件 | 修法 |
| --- | --- | --- | --- |
| `MAP_EMPTY` | ERROR | 没有任何平台 | 补 `nodes` |
| `ISOLATED_NODE` | ERROR | 多平台地图里既无入边也无出边，且非 `decoration`/`spawn` | 补爬绳/跳跃/传送边，或标 `decoration` |
| `SINK_SCC` | ERROR | 某强连通分量没有对外出边（掉下去上不来），且不含锚点、未标 `terminal`/`decoration` | 补 `climb_up`/`jump_up`/`teleport` 上行边 |
| `NO_SPAWN_DECLARED` | WARNING | 多平台地图没标 `spawn`，已用最低平台做锚点 | 给出生平台加 `"spawn": true` |
| `MULTIPLE_SPAWN` | WARNING | 多个 `spawn` | 只保留 1 个 |
| `UNREACHABLE_NODE` | WARNING | 从锚点正向 BFS 到不了 | 补下行/横移边，或标 `decoration` |
| `NO_RETURN_NODE` | WARNING | 能到但回不到锚点（单向通道） | 补回程边，或把终点标 `terminal` |

## 6. map_override.json（局部改图，不改原文件）

按**固定四步顺序**合并，同样输入必得同样输出：

1. `disable_nodes` / `disable_edges`：先禁用；禁用节点会连带删除所有引用它的边（WARNING 打印）；
2. `node_overrides`：改 `x_min`/`x_max`/`y`/`pass_through`/`spawn`/`terminal`/`decoration`；
3. `edge_overrides`：改 `base_cost`/`trigger_*`/`target_x`/`action`/`edge_type`/`takeoff_x`/`land_x`/`exit_y`/`y_min`/`y_max`；
4. `extra_nodes` / `extra_edges`：手动补节点、补边（引用不存在的平台会被跳过）。

引用了不存在节点/边、重名、未知字段，一律 **WARNING 跳过**，不会静默新建或猜测。
完整可跑示例见 `maps/map_override.example.json`：

```json
{
  "disable_edges": ["portal_p3_p2"],
  "node_overrides": { "p1": { "x_max": 470.0 } },
  "edge_overrides": { "climb_p0_p1": { "base_cost": 1.4 } },
  "extra_nodes": [
    { "node_id": "p_left_ledge", "x_min": 0.0, "x_max": 80.0, "y": 300.0 }
  ],
  "extra_edges": [
    {
      "edge_id": "jump_p0_ledge",
      "from_node": "p0",
      "to_node": "p_left_ledge",
      "action": "jump_up",
      "edge_type": "jump_up",
      "trigger_x_min": 20.0,
      "trigger_x_max": 40.0,
      "target_x": 40.0,
      "takeoff_x": 30.0,
      "land_x": 40.0,
      "exit_y": 560.0
    }
  ]
}
```

## 7. 常见坑

- **掉下去上不来**：`map_check` 报 `SINK_SCC` → 缺上行边。绳地图要同时有 `climb_up` 与回程 `drop_down`（`auto_derive_drops: true` 可自动补下跳，但**不会**自动补爬绳）。
- **原地打转**：边没有进 `trigger_x_min..trigger_x_max` 就不会触发；触发区间别贴平台端点，留出 `edge_margin`。
- **平台标注偏差**：`locate_node` 默认 y 容差 12、x 容差 8；差太多会吸附失败，需回到 `tools/calibrate_map.py` 重标。
- **改动默认地图后**：先跑 `python tools/map_check.py --map maps/default_map.json`，0 退出再开机器人。
