# 冒险岛自动化系统 · 总架构与设计文档

> 本文件由 `knowledge_base/冒险岛自动化知识库.db` 全量渲染生成，请勿手工修改。
> 改内容的正确姿势：改 `knowledge_base/kb_data_*.py` → 跑 `python knowledge_base/build_kb.py` → 跑 `python tools/build_arch_doc.py`。
> 库版本 1.2.0 ｜ 构建时间 2026-12-11 09:18:36 ｜ 章节结构来自 topics 表（第 1~18 章，共 18 章）｜ 全库 1766 行。
> 溯源约定：每节尾部标注主题码与 doc_ref；`合并文档#N.M` 指向归档稿 `归档/总架构与设计文档（合并统一版）.md` 对应小节，
> `Q-Hxx` / `续问N-x` 指向顾问问答定稿，`QA_MMDD:文件#小节` 指向群问答原文，`REF_*` 指向外部素材，
> `ROOT_*:文件` 指向仓库根目录专项文档，`CODE_*:相对路径` 指向仓库代码文件（章标题等章级条目保留 `合并文档#第N章`）。

## 目录

- 第 1 章 系统总览：分层架构、坐标系、并发模型（3 节）
- 第 2 章 小地图定位与世界坐标解算（8 节）
- 第 3 章 主视口人物识别与朝向判定（7 节）
- 第 4 章 多尺度怪物识别与时序追踪（8 节）
- 第 5 章 拓扑地图建模与路径规划（8 节）
- 第 6 章 战斗状态机与多层巡逻决策（9 节）
- 第 7 章 梯绳图元提取与主视口视觉伺服对齐（6 节）
- 第 8 章 本地客户端地图元素萃取与原版地图拼装（8 节）
- 第 9 章 怪堆定位算法（AOE 最优落脚）（2 节）
- 第 10 章 测谎仪图形追踪（含多模态自适应融合）（5 节）
- 第 11 章 UnifiedMonitor 共享内存双机方案（LKVM v1）（8 节）
- 第 12 章 北斗（BeiDou.exe）内存只读偏移（7 节）
- 第 13 章 小地图黄点简化检测与卷轴换算对照（3 节）
- 第 14 章 版本差异、冲突与文档-实现偏差清单（5 节）
- 第 15 章 与现有代码/资源的对应关系及落地缺口（4 节）
- 第 16 章 工程实践经验补充（群问答 11.26 ~ 12.6 提炼）（24 节）
- 第 17 章 落地规格与代码契约（群问答规格 22 条提炼）（20 节）
- 第 18 章 拟人化行为体系（设计稿主体 + 源码基础层）（9 节）
- 附录 A 术语表
- 附录 B 代码模块索引
- 附录 C 训练项与地图边
- 附录 D 参数总表
- 附录 E 失败码索引
- 附录 F 术语交叉引用

---

# 第 1 章 系统总览：分层架构、坐标系、并发模型

> 五层架构、四个坐标空间、快照式消费与线程模型。

#### 五层单向依赖架构

底层捕获/驱动 → 视觉感知 → 状态估计 → 规划决策 → 动作执行与业务交互；跨层只通过明确定义的事件或快照通信。

> 为什么：避免视觉线程直接操作输入与 GUI，保证 60FPS 下控制不卡顿。

#### 四个坐标空间严禁混算

主视口像素、小地图内画布像素、完整 Canvas 像素、物理世界坐标四者单位与原点不同，换算必须走标准流水线。

> 为什么：混算会导致越靠边缘误差越大、点击偏移。

#### 快照式消费与双重时效门控

CombatFSM 只读不可变 MainViewResult；攻击判定要求 obs_age<=0.5s 且连续全扫漏检<=20，渲染可使用惯性外推。

> 为什么：兼顾画面连贯与战斗判定的真实性。

*主题 `CH01` ｜ 溯源：合并文档#第1章、合并文档#1.1、合并文档#1.2、合并文档#1.3*

## 1.1 五层架构

系统整体分为五层，各层单向依赖或通过明确定义的回调/事件通信：

#### 流程图：五层架构

```mermaid
graph TD
    subgraph Layer 1: 底层捕获与驱动层
        A1[ScreenCapture: DXGI / BitBlt]
        A2[InputDriver: Win32 ScanCode / PostMessage / SendInput]
        A3[WindowManager: Win32 HWND / ClientRect]
    end

    subgraph Layer 2: 视觉感知与特征提取层
        B1[MinimapTracker: 视口检测 / 黄点提取 / EMA滤波]
        B2[MainViewDetector: 名字牌识别 / 朝向判定 / 攻击盒生成]
        B3[MultiScaleMonsterBackend: 锚点金字塔匹配 / 线程池]
        B4[MapResolver: RapidOCR 地图名解析 / 怪物数据映射]
    end

    subgraph Layer 3: 状态估计与世界建模层
        C1[PlatformGraph: Foothold拓扑 / 梯绳图 / A*寻路]
        C2[WorldCoordinate: 卷轴逆解 / 平台吸附 / 梯绳中轴对齐]
        C3[InputAwareHorizontalKalman: 输入感知水平滤波 / 量化区间校准]
        C4[MOTTracker: 多目标时序滤波 / 阻尼外推 / 攻击新鲜度]
    end

    subgraph Layer 4: 规划与决策控制层
        D1[CombatFSM: 全局战斗状态机 / 索敌 / 靠近 / 攻击 / 拾取]
        D2[PlatformPatrolFSM: 宏观平台巡航 / 边调度 / 验证 / 恢复]
        D3[WorldRoutePlanner: WZ Type=2 跨地图传送门图 / 最优换图]
        D4[WaypointManager: 交互式航点录制 / 稀疏采样]
    end

    subgraph Layer 5: 动作执行与业务交互层
        E1[MotionController: 闭环行走 / 防跌落刹车 / 跑跳接力 / 攀爬]
        E2[GUI App: Tkinter 暗黑控制台 / 实时HUD / 调试仪表盘]
        E3[ReconnectController: 断线视觉识别 / 登录重连 / 状态恢复]
    end

    A1 --> B1 & B2
    B1 --> C2
    B2 --> C4
    C2 & C3 --> C1
    C1 & C4 --> D1
    D1 --> D2 & D3
    D1 & D2 --> E1
    E1 --> A2
    E3 --> A2
    D1 & C1 & B1 & B2 --> E2
```
*主题 `CH01_1` ｜ 溯源：合并文档#1.1*

## 1.2 四个坐标空间（严禁混算）

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| **主游戏视口 (Viewport PX)** | 客户区左上角 `(0,0)`，`[0,W_win]×[0,H_win]` | 物理意义：鼠标点击、主视口人物特征、怪物框、攻击盒；典型变量：`player_pos`, `attack_box`, `det_bbox` |
| **小地图视口 (Minimap Inner PX)** | 小地图暗色画布左上角 `(0,0)`，`[0,visible_w]×[0,visible_h]` | 物理意义：黄点像素位置与归一化基准；典型变量：`inner_box`, `subpixel_pos`, `norm_pos` |
| **小地图完整 Canvas (Canvas PX)** | 完整小地图图片左上角 `(0,0)`，`[0,canvas_w]×[0,canvas_h]` | 物理意义：模板匹配与卷轴逆解基底；典型变量：`canvas_x`, `canvas_y`, `offset_x`, `offset_y` |
| **物理世界 (World Coordinate)** | 官方 Foothold 坐标系，原点近似地图中心，单位 px，Y 向下为正 | 物理意义：平台、梯绳、传送门、寻路、跨图统一基准；典型变量：`raw_wx`, `world_x`, `current_player_world_pos` |

#### 代码：四个坐标空间（严禁混算）

```text
[游戏截图帧]
    │
    ▼
1. 小地图内画布提取: inner_box = (bx, by, visible_w, visible_h)
    │
    ▼
2. 黄色连通域提取: 局部亚像素 (local_x, local_y) → 归一化 (norm_x, norm_y)
    │
    ▼
3. 卷轴逆解 (模板匹配): 完整 Canvas 偏移 (offset_x, offset_y)
    │  canvas_x = offset_x + local_x
    │  canvas_y = offset_y + local_y
    ▼
4. 线性缩放与中心偏移:
    │  world_x = round(canvas_x * (miniMap.width / canvas_w) - miniMap.centerX)
    │  world_y = round(canvas_y * (miniMap.height / canvas_h) - miniMap.centerY)
    ▼
5. 输入感知水平滤波: filtered_x = InputAwareHorizontalKalman.correct_measurement(raw_wx)
   （Y 轴保留 raw 世界坐标；平台/绳索吸附在后续拓扑层处理）
    │
    ▼
6. 拓扑吸附 (Snapping):
    站在平台上: snapped_y = platform.surface_y_at(x) - 45
    在梯绳上: snapped_x = ladder.x, snapped_y = clamp(world_y, ladder.y1, ladder.y2)
```
*主题 `CH01_2` ｜ 溯源：合并文档#1.2*

## 1.3 并发模型与线程架构

为保证 60+ FPS 视觉感知同时避免控制卡顿，采用多线程 + 无锁/细粒度锁设计：

#### 数据一致性约定

1. **快照式消费（Snapshot Isolation）**：`CombatFSM` 只读不可变浅拷贝快照（`MainViewResult`），不直接持有视觉线程正修改的变量。
2. **时效性双重门控**：渲染框允许光流/惯性维持视觉连贯；战斗判定 `is_fresh_attack_observation` 严格检查 `obs_age <= 0.50s` 且 `consecutive_full_scan_misses <= 20`。
3. **攻击瞬时短路**：`MotionController.walk_to_x` 执行中每 10ms 检查 `priority_interrupt_checker()`，怪物进入攻击盒立即松方向键并让出攻击分支。
4. **输入与 UI 线程隔离**：断线重连线程不直接操作 Tk 控件，状态放入 `_reconnect_ui_queue` 由 GUI 主线程消费；拓扑哨兵线程事件唤醒，避免每次按键创建 OCR 线程。
5. **拓扑缓存优先级**：内存缓存 → `assets/topology_cache/*.json` 落盘缓存 → 重新解析；源地图 JSON/标定文件/WZ 签名变化时自动重建。

#### 流程图：并发模型与线程架构

```mermaid
sequenceDiagram
    autonumber
    participant GUI as GUI 线程 (Tkinter)
    participant Vision as 视觉主线程 (60 FPS)
    participant MonsterBackend as 怪物模板工作池 (ThreadPool)
    participant Combat as 战斗决策线程 (CombatFSM)
    participant Driver as 底层输入模拟 (SendInput)

    Note over Vision: 抓取最新帧 ScreenCapture
    Vision->>Vision: MinimapTracker 提取角色世界坐标
    Vision->>Vision: MainViewDetector 计算朝向与名牌
    Vision->>MonsterBackend: 异步分发检测帧 (MonsterDetectionBatch)
    Note over MonsterBackend: 金字塔粗检 + 精检 + NMS
    MonsterBackend-->>Vision: 返回候选框并更新 MOT (TrackedMob)
    Vision-->>Combat: 快照 (player_pos, facing, fresh_monsters)
    Note over Combat: 战斗 FSM 决策轮询 (约 30~50Hz)
    alt 攻击盒内有新鲜怪物 (Priority Interrupt)
        Combat->>Driver: 瞬时攻击键 (Ctrl)
    else 巡航行进中
        Combat->>Combat: PlatformPatrolFSM 计算动作边
        Combat->>Driver: 平走/跳跃序列
    end
    Vision-->>GUI: 带 HUD 标注的调试帧与状态指标
```
*主题 `CH01_3` ｜ 溯源：合并文档#1.3*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 性能计时 | L1 | PerformanceTimingLog | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\performance_timing.py` | 链路耗时打点 |
| 手动录制 | L1 | ManualInputRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\manual_input_recorder.py` | 人工操作采样，用于拟人参数标定 |
| 抓屏 | L1 | ScreenCapture | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\capture.py` | DXGI/BitBlt 抓帧 |
| 窗口管理 | L1 | WindowManager | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\window.py` | HWND/客户区/DPI 与截图区域 |
| 输入驱动 | L1 | InputDriver | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\input_driver.py` | 按键/鼠标注入、扫描码、按下保持与释放 |
| GUI 控制台 | L5 | MapleBotGUI | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\app.py` | Tk 暗黑控制台/HUD |
| 日志快照 | 工具 | save_log_snapshot | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\log_snapshot.py` | 运行日志快照 |

---

# 第 2 章 小地图定位与世界坐标解算

> inner_box 检测、黄点提取、卷轴逆解、世界坐标映射与拓扑吸附。

#### 自适应小地图画布检测

左上 ROI(40%×35%) → Canny(30,100) → 轮廓几何与深色过滤 → 面积+暗色评分 → 剥边框，得到 inner_box。

> 为什么：小地图位置随分辨率/DPI/标题栏变化，不能写死坐标。

#### 黄点 HSV 阈值与多维评分

HSV lower[22,80,185] upper[32,255,255]；连通域面积 5~60、密度>=0.28；评分含核心比、通道标准差、面积/方形/密度/对称性。

> 为什么：黄色平台线与任务黄灯会干扰，单靠颜色阈值不够。

#### 卷轴逆解必须用独立布尔判定

TM_CCOEFF 求 offset 后用 matched_x/matched_y 判断成功，禁止写 if offset_x（0 是合法的贴边值）。

> 为什么：否则贴左/贴顶时会被误判为匹配失败。

#### 拓扑吸附规则

平台：x 保持 raw，y=surface_y_at(x)-45；梯绳：x=ladder.x，y 夹在 [y1,y2]。严禁把 x 吸到平台中点。

> 为什么：错误吸附会让角色在平台上被横向拉走。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 黄点 HSV lower | 22,80,185 | HSV | — | 代码基线 |
| 黄点 HSV upper | 32,255,255 | HSV | — | 代码基线 |
| 黄点面积 | 5~60 | px² | 5 ~ 60 | 连通域筛选 |
| 黄点填充密度 | 0.28 | 比例 | 0.28 ~ | 连通域筛选 |
| 黄点模板锁定分 | 0.92 | 相关分 | 0.92 ~ 1 | mask TM_CCORR_NORMED |
| 黄点搜索半径 | 20 | px | 20 ~ 20 | 上一帧附近 |
| inner_box x 范围 | 3~18 | px | 3 ~ 18 | 位置约束 |
| inner_box y 范围 | 60~120 | px | 60 ~ 120 | 位置约束 |
| inner_box 最小宽高 | 100×80 | px | — | 尺寸约束 |
| 小地图暗色比例 | 0.40 | 比例 | 0.4 ~ | B/G/R<85 |

#### 公式：世界坐标映射

```text
world_x = round(canvas_x * (miniMap.width / canvas_w) - miniMap.centerX); world_y 同理
```
变量：canvas_x=offset_x+local_x

用途：小地图像素→物理世界

#### 公式：卷轴偏移兜底插值

```text
local_x<=0.45w → offset=0；>=0.55w → offset=canvas_w-visible_w；中间按 10% 区间线性插值
```
变量：local_x,visible_w,canvas_w

用途：模板匹配失败时

#### 公式：黄点评分

```text
S=1.35*CoreRatio+1.00*(1-σ/28)+0.55*AreaFit+0.35*SquareFit+0.45*DensityFit+0.55*Symmetry
```
变量：各归一化分量

用途：候选黄点排序

#### 公式：斜坡插值 y_at

```text
y_at(x)=y1+(x-x1)/(x2-x1)*(y2-y1)
```
变量：x1,y1,x2,y2

用途：平台高度吸附/建图

#### 代码：小地图边框剥离

```python
def _refine_pure_dark_client_rect(roi_img, outer_box):
    x, y, w, h = outer_box
    gray = cv2.cvtColor(roi_img[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
    sh, sw = gray.shape
    edge_scan_y = min(12, max(2, sh // 10))
    top_in = 0
    while top_in < edge_scan_y and np.mean(gray[top_in, :]) >= 90:
        top_in += 1
    bot_in = 0
    while bot_in < edge_scan_y and np.mean(gray[sh - 1 - bot_in, :]) >= 90:
        bot_in += 1
    valid_rows = gray[top_in:max(top_in + 5, sh - bot_in), :]
    edge_scan_x = min(12, max(2, sw // 15))
    left_in = 0
    while left_in < edge_scan_x and np.mean(valid_rows[:, left_in]) >= 90:
        left_in += 1
    right_in = 0
    while right_in < edge_scan_x and np.mean(valid_rows[:, sw - 1 - right_in]) >= 90:
        right_in += 1
    return (x + left_in, y + top_in,
            max(10, w - left_in - right_in), max(10, h - top_in - bot_in))
```
*用途：沿四边剔除浅色描边，得到纯暗色 inner_box*

#### 代码：卷轴逆解

```python
res = cv2.matchTemplate(full_gray, crop_gray, cv2.TM_CCOEFF)
    _, max_val, _, max_loc = cv2.minMaxLoc(res)
    offset_x, offset_y = max_loc
    matched_x = max_val > 0.6   # 独立布尔，禁止 if offset_x
    canvas_x = offset_x + norm_x * visible_w
    canvas_y = offset_y + norm_y * visible_h
    world_x = round(canvas_x * (miniMap.width / canvas_w) - miniMap.centerX)
    world_y = round(canvas_y * (miniMap.height / canvas_h) - miniMap.centerY)
```
*用途：完整 Canvas 与当前视口模板匹配求 offset，再映射世界坐标*

*主题 `CH02` ｜ 溯源：合并文档#第2章、合并文档#2.3、合并文档#2.4、合并文档#2.5、合并文档#2.6、合并文档#16.15.2*

## 2.1 模块职责

主视口会随角色移动而滚动，无法作为全局绝对坐标来源；左上角小地图具备稳定拓扑投影比例与角色黄点，是寻路、跳台对齐与跨层巡航的绝对基准（Ground Truth）。职责：

1. 自适应小地图视口检测（任意分辨率/DPI/1~3 行标题栏）。
2. 高精度黄点提取（含红点其他玩家、蓝圈传送门）。
3. 卷轴逆解（超长/超高地图仅显示局部时求 `(offset_x, offset_y)`）。
4. 世界坐标换算与拓扑吸附。
5. 水平运动学连续滤波（`InputAwareHorizontalKalman`）。

*主题 `CH02_1` ｜ 溯源：合并文档#2.1*

## 2.2 三种关键尺寸（易混淆）

> **警告**：当 `canvas_w > inner_box.w + 5` 或 `canvas_h > inner_box.h + 5` 时小地图发生卷轴，若直接 `norm_x * width` 会导致边缘坐标严重畸变。

#### 追踪结果数据结构 `TrackerResult`

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 物理世界尺寸 `miniMap.width/height` | 地图 JSON `miniMap` | 单位：世界 px；含义：大地图碰撞体边界跨度，如 `1773×2175` |
| 完整 Canvas 尺寸 `canvas_w/canvas_h` | Base64 PNG 解码分辨率 | 单位：像素 px；含义：整图缩略图真实分辨率，如 `110×455`。**禁止**用 `width/magnification` 替代 |
| 可视视口 `inner_box.w/h` | 当前截图识别 | 单位：屏幕 px；含义：当前屏幕实际显示的小地图内容区，如 `110×112` |

#### 代码：三种关键尺寸（易混淆） · 片段1

```json
{
  "miniMap": {
    "centerX": 1819, "centerY": -34,
    "width": 1773, "height": 2175,
    "magnification": 4,
    "canvas": "data:image/png;base64,iVBORw0KGgo..."
  }
}
```
#### 代码：三种关键尺寸（易混淆） · 片段2

```python
@dataclass
class TrackerResult:
    is_detected: bool = False
    pixel_pos: Optional[Tuple[int, int]] = None        # 小地图内部整数像素
    subpixel_pos: Optional[Tuple[float, float]] = None # 亚像素质心
    norm_pos: Optional[Tuple[float, float]] = None     # 视口归一化 (0~1)
    velocity: Tuple[float, float] = (0.0, 0.0)         # 归一化速度 (1/秒)
    speed: float = 0.0
    other_players: List[Tuple[int, int]] = field(default_factory=list)  # 红点
    portals: List[Tuple[int, int]] = field(default_factory=list)        # 蓝圈
    inner_box: Optional[Tuple[int, int, int, int]] = None
    timestamp: float = 0.0
```
*主题 `CH02_2` ｜ 溯源：合并文档#2.2*

## 2.3 自适应小地图画布检测 `find_minimap_inner_box`

流水线：截取左上 ROI（宽 40%、高 35%）→ 灰度 + Canny(30,100) → `findContours` → 几何与深色过滤 → 面积优先 + 暗色比例评分 → `_refine_pure_dark_client_rect` 剥边框 → `inner_box`；无候选时用深色掩码形态学闭运算兜底。

- 位置约束：`3 <= x <= 18`，`60 <= y <= 120`。
- 尺寸约束：`bw >= 100`，`bh >= 80`，宽高比 `0.4 ~ 3.0`。
- 深色验证：`dark_ratio(B<85 & G<85 & R<85) > 0.40` 且 `mean_bgr < 110`。

边框剥离（沿四边向内扫描均值亮度，剔除 ≥90 的浅色描边/分割线）：

#### 代码：自适应小地图画布检测 `find_minimap_inner_box`

```python
def _refine_pure_dark_client_rect(roi_img, outer_box):
    x, y, w, h = outer_box
    gray = cv2.cvtColor(roi_img[y:y+h, x:x+w], cv2.COLOR_BGR2GRAY)
    sh, sw = gray.shape
    edge_scan_y = min(12, max(2, sh // 10))
    top_in = 0
    while top_in < edge_scan_y and np.mean(gray[top_in, :]) >= 90:
        top_in += 1
    bot_in = 0
    while bot_in < edge_scan_y and np.mean(gray[sh - 1 - bot_in, :]) >= 90:
        bot_in += 1
    valid_rows = gray[top_in:max(top_in + 5, sh - bot_in), :]
    edge_scan_x = min(12, max(2, sw // 15))
    left_in = 0
    while left_in < edge_scan_x and np.mean(valid_rows[:, left_in]) >= 90:
        left_in += 1
    right_in = 0
    while right_in < edge_scan_x and np.mean(valid_rows[:, sw - 1 - right_in]) >= 90:
        right_in += 1
    return (x + left_in, y + top_in,
            max(10, w - left_in - right_in), max(10, h - top_in - bot_in))
```
*主题 `CH02_3` ｜ 溯源：合并文档#2.3*

## 2.4 角色黄点与辅助目标提取

#### HSV 阈值（代码基线）

#### 连通域初筛与粘连窗口扫描

`connectedComponentsWithStats(mask, connectivity=8)`；允许尺寸集合 `{(4,4),(4,5),(5,4),(5,5),(6,5),(5,6),(6,6),(6,7),(7,6),(7,7)}`；面积 `5~60`，填充密度 `>= 0.28`。当黄点与同色黄色平台线融合成超长连通域（如 `24×6`）时，在粘连块内部用 `5×5 ~ 6×6` 滑动窗口切割候选分别评分。

#### 多维评分 `dot_score`

- CoreRatio：`S >= 235` 的高饱和核心占比。
- Symmetry：上下/左右镜像一致度（黄点天然对称，平台线翻转重合度低）。
- Channel STD：区域内 BGR 标准差。

#### 掩膜模板动态追踪

首次高分确认缓存切片 + 掩膜，后续帧在上一帧坐标半径 20px 内执行 `TM_CCORR_NORMED` + `mask`，得分 `>= 0.92` 持续锁定。

#### 红点与传送门

- 其他玩家红点：`(R>180) & (G<75) & (B<75)`，面积 `2~60`。
- 传送门蓝圈：`(B>180) & (G>130) & (R<100)`，面积 `4~120`，取外接圆心。

#### 代码：角色黄点与辅助目标提取 · 片段1

```python
lower_yellow = np.array([22, 80, 185], dtype=np.uint8)
upper_yellow = np.array([32, 255, 255], dtype=np.uint8)
mask = cv2.inRange(hsv, lower_yellow, upper_yellow)
```
#### 代码：角色黄点与辅助目标提取 · 片段2

```text
S = 1.35*CoreRatio + 1.00*(1 - σ_BGR/28) + 0.55*AreaFit
  + 0.35*SquareFit + 0.45*DensityFit + 0.55*Symmetry
```
*主题 `CH02_4` ｜ 溯源：合并文档#2.4*

## 2.5 卷轴逆解与世界坐标映射

主方案：完整 Canvas 灰度图 `full_gray` 与当前视口灰度图 `crop_gray` 做 `TM_CCOEFF`：

> **必须**用独立布尔 `matched_x/matched_y` 判定匹配成功，**绝不能**写 `if offset_x:`（`offset_x == 0` 是合法的贴左/贴顶结果）。

匹配失败几何兜底（黄点在视口内的相对位置插值）：

#### 代码：卷轴逆解与世界坐标映射 · 片段1

```python
res = cv2.matchTemplate(full_gray, crop_gray, cv2.TM_CCOEFF)
_, max_val, _, max_loc = cv2.minMaxLoc(res)
offset_x, offset_y = max_loc
canvas_x = offset_x + norm_x * visible_w
canvas_y = offset_y + norm_y * visible_h
world_x = round(canvas_x * (miniMap.width / canvas_w) - miniMap.centerX)
world_y = round(canvas_y * (miniMap.height / canvas_h) - miniMap.centerY)
```
#### 代码：卷轴逆解与世界坐标映射 · 片段2

```python
if local_x <= visible_w * 0.45:
    offset_x = 0
elif local_x >= visible_w * 0.55:
    offset_x = canvas_w - visible_w
else:
    ratio = (local_x - visible_w * 0.45) / (visible_w * 0.10)
    offset_x = (canvas_w - visible_w) * ratio
```
*主题 `CH02_5` ｜ 溯源：合并文档#2.5*

## 2.6 拓扑吸附

- 平台（站立）：`snapped_x = raw_wx`，`snapped_y = platform.surface_y_at(raw_wx) - 45`（45px 为脚底到身体判定中心偏移）。**严禁吸附 X 到平台中点**。
- 梯绳（攀爬）：`snapped_x = ladder.x`，`snapped_y = clamp(raw_wy, ladder.y1, ladder.y2)`。

*主题 `CH02_6` ｜ 溯源：合并文档#2.6*

## 2.7 水平运动学滤波 `InputAwareHorizontalKalman`

小地图黄点是量化观测：同格移动时 `raw_wx` 不变，若每帧当精确坐标会把人吸回格心。当前主模型在 `src/vision/world_filter.py`，状态 `[x, vx]`。

#### 参数

- `v_max = 125.0 * speed_percent/100` px/s（`movement_speed_percent` 来自 `config.json`）。
- `push_accel = 1500 px/s²`，`drag_accel = 900 px/s²`。
- `process_accel_noise = 520 px/s²`，`measurement_noise_floor = 4 px²`。
- `dt ∈ [0, 0.25]s`，`vx` 裁剪到 `[-v_max, +v_max]`。

方向键经 `InputDriver.key_event_callback` 更新 `direction ∈ {-1,0,+1}`，不是坐标观测。

#### 量化区间观测与重锚

以 `measurement_step_px/2` 构造观测区间 `[raw_wx - step/2, raw_wx + step/2]`：

- 预测值在区间内：不移动 X 均值，避免同格 60Hz 重复观测拉回格心。
- 越过区间：仅用最近边界做校正，并把最终 X 投影回区间。
- 区间外创新达到 `max(60, measurement_step_px * 2.25)`：视为传送/坠落/强制位移，直接以 `raw_wx` 重锚并清零速度。
- 松键且量化观测稳定 ≥ `150ms`：施加 `vx=0` 约束，保留格内 X 均值。
> `WorldCoordinateKalman` 仍保留为早期二维常速度实现，导航主链**不调用**；Y 轴也不进入主 Kalman，直接用 `raw_wy` + 平台/绳索吸附。

#### 当前坐标输出链

视觉线程写 `raw_world_pos` → `InputAwareHorizontalKalman` 生成连续 X → `current_player_raw_world_pos` 保留未吸附坐标（供下跳/脱绳/异常位移判断）→ 拓扑图 YOU 标记与导航用「滤波 X + raw Y」→ 平台/绳索吸附生成 `snapped_pos`。

*主题 `CH02_7` ｜ 溯源：合并文档#2.7*

## 2.8 复现避坑

1. **换图重置**：必须 `reset_map_calibration()` 清空 `cached_inner_box`、模板缓存、历史轨迹。
2. **防溢出裁剪**：裁剪 `inner_map` 前检查 `[by:by+bh, bx:bx+bw]` 是否越界。
3. **EMA 只用于速度**：`norm_pos` 保持原始亚像素供坐标/卷轴计算，EMA 仅用于 `velocity`，否则换向相位滞后。
4. **单通道模板匹配**：Canvas 匹配在灰度图执行，保证每帧 `< 2ms`。
5. 精度上限、双锚点标定与「临门一脚切主画面」策略见 **16.8**。

*主题 `CH02_8` ｜ 溯源：合并文档#2.8*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 地图名解析 | L2 | MapResolver | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\map_resolver.py` | OCR/指纹识别当前地图 |
| 小地图画布 | L2 | match_opaque_viewport | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\src\\vision\\minimap_canvas.py` | 完整 Canvas 管理与匹配 |
| 小地图追踪 | L2 | MinimapTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\tracker.py` | inner_box、黄点、红点、蓝圈、卷轴逆解 |
| 世界坐标滤波 | L3 | WorldCoordinateKalman | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\world_filter.py` | 输入感知水平卡尔曼/量化区间校准 |
| 水平运动模型 | L3 | HorizontalMotionModel | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\horizontal_motion_model.py` | 移速/加速度估计 |
| XFeat 后端 | 实验 | XFeatIndex | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\xfeat_backend.py` | 特征点定位 |
| 异步定位实验 | 实验 | AsyncLocalizer | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\async_localizer.py` | 无黄点定位实验 |
| 网页定位服务 | 实验 | Flask Server | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\server.py` | 浏览器标定/定位 |
| 覆盖率试验 | 实验 | CoverageNavigator | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\coverage_trial.py` | 定位覆盖率评估 |
| 诊断录制 | 工具 | DiagnosticRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\diagnostic_recorder.py` | 失败片段记录 |

---

# 第 3 章 主视口人物识别与朝向判定

> 名字牌/角色识别、朝向判定、攻击盒生成与防抖。

#### 人物朝向判定优先级

按键状态记忆为主，头部局部镜像模板/脸部色块质心为辅；出手前 30~50ms 点按校准；爬绳时锁朝向。

> 为什么：纯视觉朝向在特效遮挡时抖动，按键状态最可靠。

#### 攻击盒随朝向镜像生成

以脚底为锚，按 facing 交换前后边界；玩家丢失时保持上一帧朝向，不重置。

> 为什么：重置会造成判定盒闪烁与空挥。

*主题 `CH03` ｜ 溯源：合并文档#第3章、合并文档#3.4、合并文档#3.5*

## 3.1 模块职责

角色本体是索敌、受击判断、近身对齐与技能判定的几何中心。职责：主视口定位（名字牌/勋章）、抗遮挡多部件分解、多玩家防误认、多模态朝向识别、攻击动作锁、动态攻击盒推导。

*主题 `CH03_1` ｜ 溯源：合并文档#3.1*

## 3.2 核心数据结构 `MainViewResult`

#### 代码：核心数据结构 `MainViewResult`

```python
@dataclass
class MainViewResult:
    player_found: bool = False
    player_pos: Optional[Tuple[int, int]] = None
    player_bbox: Optional[Tuple[int, int, int, int]] = None
    feature_bbox: Optional[Tuple[int, int, int, int]] = None
    facing_direction: str = "right"
    facing_confidence: float = 1.0
    is_facing_locked: bool = False
    attack_box: Optional[Tuple[int, int, int, int]] = None
    rear_attack_box: Optional[Tuple[int, int, int, int]] = None
    front_skirmish_box: Optional[Tuple[int, int, int, int]] = None
    rear_skirmish_box: Optional[Tuple[int, int, int, int]] = None
    monsters: List[Any] = field(default_factory=list)
    locked_target: Optional[Any] = None
    proc_time_ms: float = 0.0
    timestamp: float = 0.0
```
*主题 `CH03_2` ｜ 溯源：合并文档#3.2*

## 3.3 名字牌多部件空间分解

用户提供 `assets/templates/player_nametag.png`，按宽高比自适应两种模式：

- **名牌/勋章长条模式**（`w/h >= 1.8` 或 `h <= 50`）：脚底线在名牌顶边，`feet_offset_y = 0`，`char_h = 55`，`char_w = w*0.45`。
- **全身竖框模式**：脚底线在名牌上方 45px，`char_h = h - 45`，`char_w = w`。

#### 动态颜色指纹

HSV 后过滤 `V<35` 阴影与 `S<30 & V>200` 白字，取剩余背景中位数 `H_dom,S_dom,V_dom`：

#### 六分区重叠分解 + 一致性投票

名牌切为 `full / left / right / mid` + 6 个重叠小分区 `top_left/top_mid/top_right/bottom_left/bottom_mid/bottom_right`，每部件绑定相对偏移向量；收集响应极大值点，对预测中心做距离聚类（`<= 6px`），即使 6 个部件被遮挡 4 个，剩余 2 个重合投票仍可重构脚底位置。

#### 多玩家防误认

仅名字牌颜色指纹匹配且距镜头中心合理的候选认定为自身角色。

#### 代码：名字牌多部件空间分解 · 片段1

```text
Hue  = [H_dom-18, H_dom+18]
Sat  = [max(25, S_dom-75), 255]
Val  = [max(35, V_dom-75), 255]
```
#### 代码：名字牌多部件空间分解 · 片段2

```text
Cost = λ1*(1 - TemplateScore) + λ2*ColorProfileMismatch
     + λ3*(DistanceToScreenCenter / ScreenDiagonal)
```
*主题 `CH03_3` ｜ 溯源：合并文档#3.3*

## 3.4 多模态朝向判定

四模态：视觉特征互相关、硬件按键采样、运动学 vx 方向、攻击保护锁。仲裁器 + 双门限滞后滤波：

硬件按键介入（`GetAsyncKeyState(0x25/0x27)`）在起步瞬间提高对应方向权重，攻击盒即刻翻转。

#### 代码：多模态朝向判定

```python
FACING_FEATURE_VISIBLE_SCORE = 0.60
FACING_SWITCH_MIN_SCORE = 0.60
FACING_SWITCH_MIN_MARGIN = 0.025
FACING_SWITCH_IMMEDIATE_SCORE = 0.75
FACING_SWITCH_IMMEDIATE_MARGIN = 0.10

score_diff = abs(S_left - S_right)
if best_score >= FACING_SWITCH_IMMEDIATE_SCORE and score_diff >= FACING_SWITCH_IMMEDIATE_MARGIN:
    self.current_facing = "left" if S_left > S_right else "right"   # 强置信瞬时翻转
elif best_score >= FACING_SWITCH_MIN_SCORE and score_diff >= FACING_SWITCH_MIN_MARGIN:
    candidate = "left" if S_left > S_right else "right"             # 常规滞后，连续 2 帧确认
    ...
```
*主题 `CH03_4` ｜ 溯源：合并文档#3.4*

## 3.5 攻击动作保护锁

挥刀/施法时光效覆盖面部使匹配骤降，易伪翻转：

锁定期间跳过视觉翻转，`is_facing_locked = True`。

#### 代码：攻击动作保护锁

```python
def lock_facing_during_attack(self, facing=None, duration_sec=0.45):
    now = time.perf_counter()
    if facing in ("left", "right"):
        self.current_facing = facing
    self._facing_pending_direction = None
    self._facing_pending_count = 0
    self.facing_lock_until = max(self.facing_lock_until, now + max(0.0, float(duration_sec)))
```
*主题 `CH03_5` ｜ 溯源：合并文档#3.5*

## 3.6 攻击盒与游击拉扯盒

设角色中心 `(Px, Py)`，`reach_x` 横距、`reach_y_up/down` 上下跨度、`behind_x` 身后盲区：

- 朝右：`Box_x = Px - behind_x`，`Box_w = reach_x + behind_x`。
- 朝左：`Box_x = Px - reach_x`，`Box_w = reach_x + behind_x`。
- `Box_y = Py - reach_y_up`，`Box_h = reach_y_up + reach_y_down`。

扩展盒：`rear_attack_box`（单向技能回身）、`skirmish_box`（远程贴脸后退再射）。

*主题 `CH03_6` ｜ 溯源：合并文档#3.6*

## 3.7 复现建议

1. 模板分辨率必须与游戏运行分辨率对应。
2. 主视口检测与小地图同处视觉主线程；结果打包为不可变 `MainViewResult`。
3. `player_found = False` 时 `player_pos = None`，但保持上一帧 `facing_direction`，禁止重置造成判定盒闪烁。
4. 朝向防抖与「按键状态优先」的工程实现见 **16.4.1 `PlayerGuard`**；技能期丢框兜底见 **16.4.4**。

*主题 `CH03_7` ｜ 溯源：合并文档#3.7*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 主视口识别 | L2 | MainViewDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\main_view_detector.py` | 人物/名字牌/朝向/攻击盒 |

---

# 第 4 章 多尺度怪物识别与时序追踪

> 模板金字塔 + MOT 跟踪 + 攻击新鲜度。

#### 多尺度锚点金字塔匹配

粗检降采样 + 精检，多线程池并发；输出候选框后交 MOT 融合。

> 为什么：单尺度无法同时覆盖远近怪与不同分辨率。

#### MOT 阻尼外推与新鲜度

按 track_id 维护轨迹，短时漏检用阻尼外推补位；攻击只消费新鲜观测。

> 为什么：避免把历史位置当实时目标导致空挥。

*主题 `CH04` ｜ 溯源：合并文档#第4章、合并文档#4.4、合并文档#4.5*

## 4.1 模块职责

解决多帧动画、尺寸形变、分辨率缩放导致的低帧率、高漏检、受击闪白丢失与幽灵框问题。体系 = 多尺度模板粗精双层匹配 + MOT 时序追踪 + 攻击时效硬门控。

*主题 `CH04_1` ｜ 溯源：合并文档#4.1*

## 4.2 数据模型

#### 代码：数据模型

```python
@dataclass
class TrackedMob:
    track_id: int
    name: str
    bbox: Tuple[int, int, int, int]
    cx: float; cy: float; w: float; h: float
    score: float
    vx: float = 0.0; vy: float = 0.0
    hits: int = 1
    time_since_update_sec: float = 0.0
    last_update_ts: float = field(default_factory=time.perf_counter)
    last_track_ts: float = field(default_factory=time.perf_counter)
    consecutive_full_scan_misses: int = 0
    attack_observation_hard_timeout_sec: float = 0.50
    attack_observation_hard_timeout_enabled: bool = True

@dataclass
class MonsterTarget:
    name: str
    bbox: Tuple[int, int, int, int]
    center: Tuple[int, int]
    score: float
    distance: float
    is_in_attack_range: bool = False
    relative_direction: str = "right"
    track_id: Optional[int] = None
    last_update_ts: float = 0.0
    consecutive_full_scan_misses: int = 0
    is_fresh_for_attack: bool = False
```
*主题 `CH04_2` ｜ 溯源：合并文档#4.2*

## 4.3 模板规范与不变锚点自动提取

`auto_extract_anchor_feature`：Alpha 掩膜腐蚀 3×3 → Sobel `Gx/Gy` → 梯度幅值 → 限制上半身(0~75%) → 均值卷积能量图 → `minMaxLoc` 取峰值 → 锚点切片（特征窗约 `0.32w × 0.32h`）。

#### 代码：模板规范与不变锚点自动提取

```text
templates/
└── 3210800/
    ├── mob_global.png   # 带 Alpha 全身 Sprite
    └── mob.png          # 局部高反差面部切片（可选，缺失则自动提取）
```
*主题 `CH04_3` ｜ 溯源：合并文档#4.3*

## 4.4 金字塔粗精双层匹配

- **排除区域**：匹配前将小地图、血条、技能栏、聊天框等固定 UI 置零。
- **NMS**：IoU 阈值 `0.35`，保留最高分。
- 单帧耗时目标 `< 4ms`。

#### 代码：金字塔粗精双层匹配

```text
原图(1920×1080) → 粗检(0.6x，掩码模板并行，CUDA/4~8线程)
→ 粗检 NMS 去重 → 映射回原图裁局部 ROI → 精检(原分辨率) → MOT 追踪
```
*主题 `CH04_4` ｜ 溯源：合并文档#4.4*

## 4.5 MOT 时序追踪

关联：中心距离门限 `< 65px` + IoU（贪心/匈牙利）。

失活回收：`time_since_update_sec > tracker_buffer_time_sec`（`tracker_buffer_ms` 控制，GUI 允许 `0~400ms`，代码默认 `120ms`，`config.json` 设 `100ms` 则按 `100ms`）或 `consecutive_full_scan_misses >= 3`。

#### 代码：MOT 时序追踪

```python
def predict(self, dt_sec: float):
    decay = max(0.2, 1.0 - dt_sec * 3.0)          # 阻尼率 3.0，最小保留 0.2
    self.cx += self.vx * dt_sec * 60.0 * decay
    self.cy += self.vy * dt_sec * 60.0 * decay
    self.bbox = (int(self.cx - self.w/2), int(self.cy - self.h/2), int(self.w), int(self.h))
    self.time_since_update_sec += dt_sec

def update(self, det_bbox, det_score, det_name, current_ts):
    new_w, new_h = float(det_bbox[2]), float(det_bbox[3])
    new_cx = det_bbox[0] + new_w/2; new_cy = det_bbox[1] + new_h/2
    dt = max(0.005, current_ts - self.last_update_ts)
    inst_vx = (new_cx - self.cx) / (dt * 60.0)
    inst_vy = (new_cy - self.cy) / (dt * 60.0)
    self.vx = 0.35*self.vx + 0.65*inst_vx        # EMA
    self.vy = 0.35*self.vy + 0.65*inst_vy
    self.cx = 0.75*new_cx + 0.25*self.cx
    self.cy = 0.75*new_cy + 0.25*self.cy
    self.w  = 0.7*new_w + 0.3*self.w
    self.h  = 0.7*new_h + 0.3*self.h
    self.bbox = (int(self.cx - self.w/2), int(self.cy - self.h/2), int(self.w), int(self.h))
    self.score = det_score; self.hits += 1
    self.time_since_update_sec = 0.0
    self.last_update_ts = current_ts; self.last_track_ts = current_ts
    self.consecutive_full_scan_misses = 0
```
*主题 `CH04_5` ｜ 溯源：合并文档#4.5*

## 4.6 攻击时效硬门控 `is_fresh_attack_observation`

> 视觉连贯性与攻击判定解耦：追踪缓冲只用于短时遮挡/闪白保持框，不把目标变成新的模板命中；怪物死亡后 0.5s 消散动画期间若外推继续生效会导致对着空气挥刀。

#### 代码：攻击时效硬门控 `is_fresh_attack_observation`

```python
ATTACK_OBSERVATION_MAX_AGE_SEC = 0.50
ATTACK_OBSERVATION_MAX_MISSES = 20

def is_fresh_attack_observation(target, now=None):
    current = time.perf_counter() if now is None else float(now)
    obs_age = current - target.last_update_ts
    if obs_age > ATTACK_OBSERVATION_MAX_AGE_SEC:
        return False
    track_age = current - getattr(target, "last_track_ts", 0.0)
    if track_age <= 0.30 and obs_age <= ATTACK_OBSERVATION_MAX_AGE_SEC:
        return True
    misses = getattr(target, "consecutive_full_scan_misses", 0)
    return misses <= ATTACK_OBSERVATION_MAX_MISSES and obs_age <= ATTACK_OBSERVATION_MAX_AGE_SEC
```
*主题 `CH04_6` ｜ 溯源：合并文档#4.6*

## 4.7 最优目标锁定与 Hold Latch

优先级：必须在攻击盒内 → 与朝向一致优先 → 距离最近。锁定保持窗口：

#### 代码：最优目标锁定与 Hold Latch

```python
if self._locked_target_id is not None and now < self._locked_target_until:
    prev = find_target_by_id(self._locked_target_id)
    if prev and prev.is_fresh_for_attack:
        return prev
self._locked_target_id = best_target.track_id
self._locked_target_until = now + 0.15   # 150ms 防抖
```
*主题 `CH04_7` ｜ 溯源：合并文档#4.7*

## 4.8 复现建议

1. **模板尺度校准**：官方 WZ Sprite 与客户端渲染可能有固定缩放（如 1080p 相对经典版放大 1.41 倍），初始化 `MonsterTemplateMatcher` 时设全局 `scale=1.41`。
2. **线程池隔离**：模板匹配在后台 `max_workers=4` 执行，用 generation 标号丢弃切图晚到批次。
3. **透明通道掩模必选**：`matchTemplate` 必须传 Alpha `mask` + `TM_CCORR_NORMED`，否则透明区被当纯黑匹配导致置信度下降。

*主题 `CH04_8` ｜ 溯源：合并文档#4.8*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| CUDA 模板峰值 | L2 | CudaTemplatePeaks | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\cuda_template_peaks.py` | GPU 模板匹配峰值 |
| 怪物多尺度后端 | L2 | MultiScaleMonsterBackend | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\multi_scale_monster_backend.py` | 金字塔粗检+精检+NMS |
| 黄点/HP 检测 | L2 | CudaHpBarDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\cuda_hp_bar_detector.py` | GPU 血条检测 |
| 怪物跟踪 | L3 | MonsterMultiTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\multi_scale_monster_tracker.py` | MOT、阻尼外推、新鲜度 |
| 边缘检测对照 | 实验 | EdgeDetect | `边缘检测` | CPU/GPU 双门槛检测 |
| 模板编辑器 | 工具 | MobTemplateEditor | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\mob_template_editor.py` | 怪物模板标注/裁切 |

---

# 第 5 章 拓扑地图建模与路径规划

> Foothold 拓扑、A*、跳落边与跨层代价。

#### Foothold 拓扑建图

按 prev/next 串联平台，保留斜坡分段与 y_at(x)；梯绳独立节点；边分平走/跳/落/爬/传送。

> 为什么：平台中心点建图会导致回头路与错层。

#### 跨层边必须做遮挡与落差校验

下跳要做射线遮挡校验，中间平台截获则截断；起跳预留 15~25px 安全边距。

> 为什么：否则会跳进夹层或滑落。

*主题 `CH05` ｜ 溯源：合并文档#第5章、合并文档#5.3、合并文档#5.8*

## 5.1 模块职责

数据驱动平台/梯绳建模、动作转移边自动生成（下跳/跳跃/攀爬）、平台级 A*、闭环巡航生成、跨图传送门图、航点录制、拓扑持久化缓存。

*主题 `CH05_1` ｜ 溯源：合并文档#5.1*

## 5.2 核心数据结构

#### 代码：核心数据结构

```python
@dataclass
class PlatformNode:
    id: int
    x_min: int; x_max: int; y: int; length: int
    layer: int = 0
    foothold_ids: List[int] = field(default_factory=list)
    raw_lines: List[Dict[str, int]] = field(default_factory=list)

    def surface_y_at(self, x: float) -> float:
        candidates = []
        for line in self.raw_lines:
            x1, y1 = float(line['x1']), float(line['y1'])
            x2, y2 = float(line['x2']), float(line['y2'])
            dx = x2 - x1
            if abs(dx) < 1e-9:
                continue
            if min(x1, x2) <= x <= max(x1, x2):
                ratio = (float(x) - x1) / dx
                candidates.append(y1 + ratio * (y2 - y1))
        return min(candidates, key=lambda v: abs(v - self.y)) if candidates else float(self.y)

@dataclass
class LadderRopeNode:
    id: int; x: int; y1: int; y2: int
    is_ladder: bool = False
    bottom_platform_id: Optional[int] = None
    top_platform_id: Optional[int] = None

@dataclass
class PlatformEdge:
    from_id: int; to_id: int; action: str; cost: float
    trigger_x: Optional[int] = None
    trigger_x_range: Optional[Tuple[int, int]] = None
    landing_x: Optional[float] = None
    target_y: Optional[int] = None
    ladder_id: Optional[int] = None
    is_rope: bool = False
    description: str = ""
    # 短段级微动作计划
    takeoff_x: Optional[float] = None
    takeoff_x_range: Optional[Tuple[float, float]] = None
    landing_x_range: Optional[Tuple[float, float]] = None
```
*主题 `CH05_2` ｜ 溯源：合并文档#5.2*

## 5.3 构图主流程

聚类规则：

1. 剔除垂直墙体（`|x2-x1| < 2`），存 `foothold_lines_by_id` 备用。
2. 按 `next/prev` 指针串联连续地形。
3. 同层水平重叠合并：高度差 `ΔY <= 12` 且水平重合或缝隙 `<= 20`。
4. 所有线段保留在 `raw_lines` 供 `surface_y_at` 实时求值。

`merge_short_platforms` 只影响宏观节点数，不删除原始线段；短段起跳通过 `source_foothold_id / target_foothold_id` 回溯。

#### 代码：构图主流程

```python
def build_graph(map_data, merge_short_platforms=True,
                enable_teleport=False, teleport_distance_px=150):
    graph = PlatformGraph(map_id=map_data.id, map_name=map_data.name,
                          vr_bounds=map_data.vrBounds, minimap_meta=map_data.miniMap)
    raw_lines = extract_foothold_lines(map_data.footholds)     # 原始 Foothold 永远保留
    graph.foothold_lines_by_id = index_by_id(raw_lines)
    standable = [line for line in raw_lines if is_standable(line)]
    for platform in cluster_and_merge(standable, topology_lines=raw_lines,
                                      merge_short_platforms=merge_short_platforms):
        graph.add_node(platform)
    graph.ladder_ropes = bind_ladders_to_platforms(map_data.ladderRopes, graph.nodes)
    generate_platform_edges(graph)            # 下跳、普通跳、爬梯、自然下落
    generate_foothold_edges(graph)            # 长平台内部短 Foothold 跳跃
    generate_same_map_portal_edges(graph)     # 同图成对传送点
    graph.portals = copy_raw_portals(map_data.portals)
    return graph
```
*主题 `CH05_3` ｜ 溯源：合并文档#5.3*

## 5.4 动作转移边生成

#### 下跳 `DOWN_JUMP`

条件：目标在源下方 `35 <= ΔY <= 320`，共同区间 `>= 50px`；`cost = 0.18 + ΔY/1000`。对同源深层下跳做垂直通道遮挡过滤（中间平台截获则删除）。

#### 跳跃 `JUMP_LEFT / JUMP_RIGHT`

`v_y0 = -555 px/s`，`g = 2000 px/s²`，水平基准 `125 px/s`，空中推进最多 `0.5s`：

起跳门控由源 Foothold 有效线段计算，落点须在目标 Foothold 安全区间且中间平台不截获；`confidence` 综合起跳区宽度、落点余量、间隙与反向 force。

#### 攀爬 `CLIMB_UP / CLIMB_DOWN`

底部相交：梯底 `y2` 与平台表面差在 `[-35, +35]` 且 X 落在平台范围；顶部相交：梯顶 `y1` 差在 `[-20, +40]`。

`CLIMB_UP cost = 2.0 + len/80`；`CLIMB_DOWN cost = 1.5 + len/100`；`trigger_x = ladder.x`。

#### 长距离自然下落

重力 `2000 px/s²`，终端速度 `~670 px/s`：

目标平台预留 `8~16px` 边距；`ΔY > 300px` 且边缘下落被截获时尝试 `JUMP_*_LONG_DROP`（按下降时间计算轨迹在各中间平台高度的 `x_at_mid`）。

#### 代码：动作转移边生成 · 片段1

```text
X_overlap = [max(S.x_min, T.x_min), min(S.x_max, T.x_max)]
X_trigger = [X_overlap.min + 10, X_overlap.max - 10]
```
#### 代码：动作转移边生成 · 片段2

```python
def jump_landing_x(launch_x, source_y, target_y, direction):
    g, vy0, vx = 2000.0, -555.0, 125.0
    dy = target_y - source_y
    disc = vy0*vy0 + 2*g*dy
    if disc < 0:
        return None
    air_time = (-vy0 + sqrt(disc)) / g
    travel = vx * min(0.5, air_time)
    return launch_x + (travel if direction == "right" else -travel)
```
#### 代码：动作转移边生成 · 片段3

```python
def natural_fall_time(drop_y, gravity=2000, terminal=670):
    t_term = terminal / gravity
    y_term = 0.5 * gravity * t_term ** 2
    if drop_y <= y_term:
        return sqrt(2 * drop_y / gravity)
    return t_term + (drop_y - y_term) / terminal
```
*主题 `CH05_4` ｜ 溯源：合并文档#5.4*

## 5.5 寻路

#### 平台级 A*

#### 当前字典序代价（代码基线）

实际优先队列比较键为：

每条边可通过 `edge_penalty_fn(edge)` 加入运行时失败惩罚：实机某边连续失败后临时提高其代价即可让下一轮规划切换备用边，无需改地图 JSON；导航失败计数清空或换图后恢复。

#### 代码：寻路 · 片段1

```python
def find_path(self, start_pid, target_pid):
    if start_pid == target_pid:
        return []
    open_set = [(0.0, 0.0, start_pid, [])]
    visited_costs = {start_pid: 0.0}
    while open_set:
        f, cost, cur, path = heapq.heappop(open_set)
        if cur == target_pid:
            return path
        for edge in self.get_outgoing_edges(cur):
            nc = cost + edge.cost
            if edge.to_id not in visited_costs or nc < visited_costs[edge.to_id]:
                visited_costs[edge.to_id] = nc
                h = self._heuristic_distance(edge.to_id, target_pid) / 125.0
                heapq.heappush(open_set, (nc + h, nc, edge.to_id, path + [edge]))
    return None
```
#### 代码：寻路 · 片段2

```python
metric = (
    round(total_cost * 100),  # 1. 预计动作时间/代价
    rope_count,               # 2. 相同代价少走绳梯
    hop_count,                # 3. 相同前两项少分段
)
```
#### 代码：寻路 · 片段3

```python
def find_path(start, target, allow_run_jump=True):
    queue = [(metric(0,0,0), start, [])]
    best = {start: metric(0,0,0)}
    while queue:
        cur_metric, node, path = heappop(queue)
        if node == target:
            return path
        if cur_metric != best[node]:
            continue
        for edge in graph.edges[node]:
            if not allow_run_jump and is_outside_source_platform(edge):
                continue
            nxt = add_metric(cur_metric, edge)
            if nxt < best.get(edge.to_id, INFINITY):
                best[edge.to_id] = nxt
                heappush(queue, (nxt, edge.to_id, path + [edge]))
    return []
```
*主题 `CH05_5` ｜ 溯源：合并文档#5.5*

## 5.6 跨地图传送门图 `WorldRoutePlanner`

- `graph.portals` 保留全部原始字段（含 `type/pt`）。
- 拓扑图绘制 `type/pt=1` 隐藏门与 `type/pt=2` 普通门；`type=0` 出生点不绘制为可触发传送点。
- 跨图 `WorldRoutePlanner` **只**筛选 `type == 2` 普通可见门（隐藏 `type=1` 不纳入，出生点排除）。

换图执行：宏观图 Dijkstra 求最短跳数 → 图内 A* 走到出口平台 → `walk_to_x(portal.x)` 到位后瞬时 `Up` → 监控小地图 Canvas 尺寸或 OCR 地图名确认。靠近 `portal_ocr_trigger_range_px`（默认 `200px`）的跨图门发送 `UP` 后请求 OCR 加速，由哨兵线程消费。

#### 拓扑缓存与失效

加载顺序：进程内缓存 → `assets/topology_cache/{mapid}_{merged/raw}[_tpN].json` → 重新解析。外层版本 `2`，`cache_schema = 2`。缓存含：平台/梯绳/动作边/同图传送边、原始传送点、`miniMap` Canvas 元数据、Foothold 线段、最近 X/Y 标定样本、`merge_short_platforms`、传送边模式与数据源签名。签名含 `data/maps/<MapID>.json`、`assets/minimap_x_calibrations.json` 修改时间及 WZ 源签名；写入用临时文件 + `os.replace`。

> 落盘缓存只缓存解析结果，不缓存角色位置/动作状态/怪物框；换图或重启后仍需重新视觉识别。

#### 代码：跨地图传送门图 `WorldRoutePlanner` · 片段1

```python
for portal in graph.portals:
    portal_type = int(portal.get("type", portal.get("pt", -1)))
    if portal_type in (1, 2):
        draw_portal_marker(portal, hidden=(portal_type == 1))
        if portal_type == 2 and portal.get("toMap") not in (None, 999999999):
            world_route.add_edge(source_map=graph.map_id,
                                 target_map=portal["toMap"],
                                 source_portal=portal)
```
#### 代码：跨地图传送门图 `WorldRoutePlanner` · 片段2

```python
def load_or_build_topology(map_id, merge_short_platforms, settings):
    key = (str(map_id), bool(merge_short_platforms))
    if key in memory_cache:
        return memory_cache[key]
    signature = topology_source_signature(map_id)
    path = cache_path(map_id, merge_short_platforms, settings)
    payload = read_json_if_exists(path)
    if cache_is_current(payload, map_id, merge_short_platforms, signature):
        graph = PlatformGraph.from_cache_dict(payload["graph"])
    else:
        map_data = load_local_map_or_wz(map_id)
        graph = PlatformGraphBuilder.build_from_map_dict(
            map_data, merge_short_platforms=merge_short_platforms,
            enable_teleport=settings.enable_teleport)
        atomic_write_json(path, {"cache_version": 2,
                                 "source_signature": signature,
                                 "graph": graph.to_cache_dict()})
    memory_cache[key] = graph
    return graph
```
*主题 `CH05_6` ｜ 溯源：合并文档#5.6*

## 5.7 航点录制 `WaypointManager`

稀疏采样条件：`(|Px-Lx| >= 80) or (|Py-Ly| >= 40) or (Action != "WALK")`；支持 `DOWN_JUMP`/`WAIT` 打标；导出 `data/routes/route_map_<MapID>.json`。

*主题 `CH05_7` ｜ 溯源：合并文档#5.7*

## 5.8 复现建议

1. Foothold Y 向下为正，原点近地图中心，坐标可为负；距离/高差严格带符号运算。
2. 起跳须预留 `15~25px` 安全边距，否则惯性滑落。
3. 下跳边必须做射线遮挡校验，中间平台截获则截断。
4. `map_topology.json` 模板、静态可达矩阵、事件驱动重规划与二段跳建图约束见 **16.9**；换图识别见 **16.10**。

*主题 `CH05_8` ｜ 溯源：合并文档#5.8*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 平台拓扑 | L3 | PlatformGraph | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\platform_graph.py` | foothold 拓扑、A*、边权 |
| 几何加载 | 工具 | GeometryLoader | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\geometry_loader.py` | 几何数据加载 |

---

# 第 6 章 战斗状态机与多层巡逻决策

> CombatFSM + PlatformPatrolFSM + 跨层微执行。

#### 三层状态机协同

CombatFSM 宏观决策 + PlatformPatrolFSM 平台间边调度 + PlatformTransitionState 跨层微执行。

> 为什么：单层 FSM 无法同时处理索敌与跨层动作。

#### 攻击锁时长匹配技能动画

双手剑 450~500ms，单手/拳套 300~350ms；不得写死统一值。

> 为什么：锁太短会打断后摇，太长会罚站。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 双手剑攻击锁 | 450~500 | ms | 450 ~ 500 | 匹配后摇 |
| 单手/拳套攻击锁 | 300~350 | ms | 300 ~ 350 | 匹配后摇 |

*主题 `CH06` ｜ 溯源：合并文档#第6章、合并文档#6.1、合并文档#6.9*

## 6.1 模块职责

将「角色位置/朝向/怪物坐标」与「宏观平台路径」转化为协同决策，驱动键盘完成索敌、走位、歼灭、跑图与脱困。多层 FSM：`CombatFSM`（宏观）+ `PlatformPatrolFSM`（平台间边调度）+ `PlatformTransitionState`（跨层微执行）。

*主题 `CH06_1` ｜ 溯源：合并文档#6.1*

## 6.2 状态定义

`PatrolPhase`：`OBSERVE → PLAN → EXECUTE → VERIFY → RECOVER → ARRIVED → POSITIONING → DWELLING`。

验证不能只看 Y 变化：需同时检查目标平台 ID/站立带、角色 Y 与目标表面高度、动作类型对应的绳梯/下跳证据。

#### 流程图：状态定义 · 片段1

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> PATROLLING: 启动挂机
    PATROLLING --> APPROACHING: 同平台远处发现怪物
    PATROLLING --> ATTACKING: 攻击盒内新鲜怪物 (Priority Interrupt)
    APPROACHING --> ATTACKING: 进入攻击盒
    APPROACHING --> PATROLLING: 怪物消失/被抢
    ATTACKING --> ATTACKING: 连击/技能
    ATTACKING --> LOOTING: 怪物消灭
    ATTACKING --> PATROLLING: 范围内无怪
    LOOTING --> PATROLLING: 拾取完成
    PATROLLING --> UNSTUCK: 位移停滞
    APPROACHING --> UNSTUCK: 走位超时
    UNSTUCK --> PATROLLING: 脱困成功
```
#### 代码：状态定义 · 片段2

```python
class BotState(Enum):
    IDLE = "空闲"
    PATROLLING = "巡逻中"
    APPROACHING = "靠近怪物"
    ATTACKING = "攻击歼灭"
    LOOTING = "拾取物品"
    UNSTUCK = "卡死脱困"
    ATTACK_ONLY_WAIT = "仅攻击待命"
```
#### 代码：状态定义 · 片段3

```python
def patrol_tick():
    pos = get_world_position()
    current = graph.find_player_platform(*pos)
    if current is None:
        recover_from_unknown_location(); return
    target = next_patrol_platform(current.id)
    if current.id == target:
        position_or_dwell(current); return
    path = graph.find_path(current.id, target,
                           allow_run_jump=settings.enable_run_jump_grab,
                           edge_penalty_fn=runtime_failure_penalty)
    if not path:
        mark_navigation_failure(current.id, target)
        enter_recovery("no path"); return
    edge = path[0]
    set_transition_state("EXECUTE", edge)
    ok = execute_edge(edge)
    set_transition_state("VERIFY", edge)
    if ok and verify_arrived(edge.to_id):
        clear_edge_failure(edge); set_transition_state("ARRIVED", edge)
    else:
        record_edge_failure(edge); set_transition_state("RECOVER", edge)
```
*主题 `CH06_2` ｜ 溯源：合并文档#6.2*

## 6.3 高优先级攻击中断

#### 代码：高优先级攻击中断

```python
checker = self.priority_interrupt_checker
if checker is not None and checker():
    self.stop()
    self.last_walk_priority_interrupted = True
    self.log("⚔️ [攻击优先中断] 攻击盒变红，停止地面走位并让行攻击")
    return False
```
*主题 `CH06_3` ｜ 溯源：合并文档#6.3*

## 6.4 物理动作执行器 `MotionController`

#### 闭环地面走位 `walk_to_x`

签名要点：`tolerance=18`、`timeout_sec=3.5`、`platform_bounds`、`safe_margin=25`、`early_takeoff_x`、`speed_scale`、`preserve_direction_on_arrival`。

- **防跌落**：实际刹停边界限制在 `[x_min + safe_margin, x_max - safe_margin]`。
- **提前起跳**：到达 `early_takeoff_x` 立即返回 `True` 且保留方向键，无缝接力跳跃。
- **占空比微调**：梯绳对齐等 `±3px` 场景设 `speed_scale=0.4`，点按（按 30ms/放 45ms）消除超调。

被撞导致 raw X 反向跨格时按外力位移诊断处理，raw X 不直接抢占连续控制坐标。

#### 跑跳接力与原地跳台 `jump_step`

- 跑跳接力：保持方向键，`run_jump_grab` 用 `jump_key` 助跑跳；失败可切换 `run_jump_fallback_to_static_grab` 原地抓绳。
- 顶部脱绳：必须进入闭环后沿目标方向新增水平位移并连续满足落台判定，避免黄点量化偏差误判离绳。
- 原地起跳：先按 Alt，空中轻点方向键，用于垂直窄缝。

#### 平台下跳 `down_jump`（六阶段，时长可由 `config.json`/`timings_override` 覆盖）

代码默认 `50/50/100/100/200/100/450ms`；**当前工作区配置**为首跳 `210ms`、补跳关闭、着陆等待 `350ms`，其余 `50/50/200/100ms`。下跳确认用 raw 世界 Y，不用吸附后 Y。

#### 梯绳对齐与攀爬 `climb_ladder`

1. 水平对齐：`walk_to_x(ladder.x, tolerance=3, speed_scale=0.5)`。
2. 抓梯：按住 `Up` 150ms，`get_is_climbing()` 变 `True` 判定成功。
3. 爬行：保持 `Up`，每 100ms 检查 Y 递减。
4. 梯顶翻越：到 `y1` 附近配合方向键与跳跃落到顶端平台。

`_adaptive_top_exit` 记录进入闭环的 raw X；只有按目标方向新增至少 `max(4, min(12, measurement_step*0.5))px` 并连续落台确认才接受离绳。

#### 代码：物理动作执行器 `MotionController` · 片段1

```python
while not stop_event.is_set():
    if priority_interrupt_checker and priority_interrupt_checker():
        stop(); last_walk_priority_interrupted = True; return False
    if monotonic() - started_at > timeout_sec:
        stop(); return False
    x, y = get_player_pos()
    target = clamp_to_platform(target_x, platform_bounds, safe_margin)
    if early_takeoff_x is not None and crossed_gate(x, early_takeoff_x):
        return True
    if abs(target - x) <= tolerance:
        stop_or_preserve_direction(); return True
    direction = "right" if target > x else "left"
    hold_or_pulse(direction, speed_scale)
    sleep(0.01~0.02)
```
#### 代码：物理动作执行器 `MotionController` · 片段2

```text
阶段1 起跳前中性缓冲：down_jump_pre_neutral_ms
阶段2 按下 DOWN，预压 down_jump_down_prep_ms
阶段3 保持 DOWN，按 Jump down_jump_jump_hold_ms，然后松 Jump
阶段4 若 raw Y 未比基线下降 >3px 且 down_jump_retry_enabled，保持 DOWN 补按一次 Jump
阶段5 等待下落确认，最长保持 DOWN down_jump_post_down_hold_ms；确认后松 DOWN，等 down_jump_post_neutral_ms
阶段6 额外等待着陆 down_jump_wait_land_ms
```
*主题 `CH06_4` ｜ 溯源：合并文档#6.4*

## 6.5 完整战斗循环

#### 代码：完整战斗循环 · 片段1

```python
def _combat_tick(self):
    res = self.detector.last_result
    locked_target = res.locked_target
    if self.state == BotState.PATROLLING:
        if locked_target and locked_target.is_in_attack_range and locked_target.is_fresh_for_attack:
            self.state = BotState.ATTACKING; return
        if self._should_approach_monster(res):
            self.state = BotState.APPROACHING; return
        self.patrol_fsm.tick()
    elif self.state == BotState.ATTACKING:
        if not locked_target or not locked_target.is_fresh_for_attack:
            self.state = BotState.PATROLLING; return
        if locked_target.relative_direction != res.facing_direction:
            turn_key = "left" if locked_target.relative_direction == "left" else "right"
            self.driver.tap_key(turn_key, duration=0.03)
            time.sleep(0.04)
        self.detector.lock_facing_during_attack(locked_target.relative_direction, duration_sec=0.45)
        self.driver.tap_key(self.attack_key, duration=0.06)
        time.sleep(self.config.get("attack_delay_sec", 0.35))
    elif self.state == BotState.APPROACHING:
        self.motion.walk_to_x(locked_target.center[0], tolerance=80)
        self.state = BotState.PATROLLING
```
#### 代码：完整战斗循环 · 片段2

```python
def dispatch(best_target, player, facing, world_pos):
    fresh = [m for m in tracks
             if m.real_template_age() <= tracker_buffer_time
             and m.consecutive_full_scan_misses < max_scan_misses]
    target, in_attack_box = choose_best_target(player, facing, fresh)
    if target and in_attack_box and target.is_fresh_for_attack:
        attack(target); return
    if target and not configured_platform_patrol:
        approach(target); return
    patrol(world_pos)   # 配置了平台巡逻时，范围外目标只记录，不抢方向键
```
*主题 `CH06_5` ｜ 溯源：合并文档#6.5*

## 6.6 卡死检测与逃逸恢复

判定：位移 `|ΔX|<12 且 |ΔY|<12` 持续 `> 3.5s`；同动作边连续失败 `>= 2`；爬梯 `2.0s` 无 Y 上升。

失败按动作边（及跑跳的源平台/目标平台/绳梯 ID）计数，不按平台。恢复后必须重新读取地图位置，不能假定仍在原平台。

#### 流程图：卡死检测与逃逸恢复 · 片段1

```mermaid
graph TD
    A[检测到卡死] --> B{第一级: 微动作脱困}
    B -->|反向走 0.4s + 随机跳| C{脱困?}
    C -- 是 --> D[恢复正常巡逻]
    C -- 否 --> E{第二级: 拓扑避障重寻路}
    E -->|失败边 +50s 惩罚| F[A* 备用绕行]
    F --> G{脱困?}
    G -- 是 --> D
    G -- 否 --> H{第三级: 强制下跳/重置}
    H -->|连续 Down+Alt 掉落最底平台| D
```
#### 代码：卡死检测与逃逸恢复 · 片段2

```python
def execute_edge_with_recovery(edge):
    ok = execute_edge(edge)
    if ok and verify_edge_result(edge):
        edge_failures.pop(edge.key, None); return True
    failures = edge_failures.get(edge.key, 0) + 1
    edge_failures[edge.key] = failures
    add_runtime_penalty(edge, penalty=50.0)
    if edge.is_run_jump_grab and failures >= run_jump_failure_limit:
        if enable_run_jump_fallback:
            return execute_static_rope_grab(edge)
    if failures >= 2:
        return replan_from_current_location()
    return retry_after_safe_reposition(edge)
```
*主题 `CH06_6` ｜ 溯源：合并文档#6.6*

## 6.7 底层输入驱动 `InputDriver`

自实现 Win32 `INPUT` 联合体，不依赖 `pydirectinput`。按 `input_mode`：

- `background`：向目标窗口投递键盘/鼠标消息，适合窗口不在前台。
- `foreground`：必要时切焦点，`SendInput` 发扫描码与鼠标事件。

方向/Jump/攻击用扫描码；Alt 保留 VK/扫描码兼容。额外提供 `click_client()`、`mouse_wheel_client()`、`type_text()`、`replace_text()` 供断线重连操作登录页。密码不进入按键审计日志，配置保存 Windows DPAPI 密文。

`release_all_keys()` 是全局急停边界（退出/F6 切换/断线接管/异常返回）。**当前驱动没有旧版所谓「每次按键固定随机 ±8ms」通用延时**，时序由 `MotionController` 与配置显式控制。

#### 代码：底层输入驱动 `InputDriver`

```python
def key_down(key):
    if key in active_keys: return
    if input_mode == "background":
        post_key_message(hwnd, key, down=True)
    else:
        ensure_focus(); sendinput_scancode(key, up=False)
    active_keys.add(key); notify_motion_model(key, pressed=True)

def release_all_keys():
    for key in list(active_keys):
        key_up(key)
    # 即使 active_keys 不完整，也发送已知方向/修饰键的 KEYUP
```
*主题 `CH06_7` ｜ 溯源：合并文档#6.7*

## 6.8 断线重连 `ReconnectController`

独立于 `CombatFSM`，F6 且 `reconnect_enabled` 时接管：

1. 登录/断线参考图缩放边缘匹配，连续两帧同状态才激活；先释放所有键并停止战斗/巡逻/移动。
2. 支持 `auto`、官方客户端、经典客户端两套登录页；按配置点击确定/登录/区服/频道/人物/开始游戏。
3. 检测「账号仍在线」按 Enter，等待 `reconnect_account_online_wait_sec`。
4. 进人物页后等待地图就绪；主界面恢复后请求恢复 F6，UI 状态经队列回 Tk 主线程。

配置：`reconnect_client_profile`、区服/频道/人物 index 与 total、`reconnect_password_protected`。密码仅通过设置窗口写 DPAPI 密文。

*主题 `CH06_8` ｜ 溯源：合并文档#6.8*

## 6.9 复现建议

1. 状态机 `sleep`/动作执行放独立线程；视觉线程只高频生产 `TrackerResult`/`MainViewResult`，状态机读不可变快照。
2. 移速越高 `safe_margin` 越大（100% 移速 25px，140% 用 35px）。
3. 攻击锁时长必须匹配技能动画（双手剑 450~500ms，单手/拳套 300~350ms），不可写死。
4. 战斗/巡逻抢占仲裁、ATK/primary 双层攻击框与防撞三区，见 **16.5 / 16.6**；爬绳失败恢复与到顶校验见 **16.7**。

*主题 `CH06_9` ｜ 溯源：合并文档#6.9*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 死亡对话框 | L2 | DeathDialogDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\death_dialog_detector.py` | 死亡弹窗识别 |
| 状态栏 | L2 | StatusBarReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\status_bar_reader.py` | HP/MP/状态 |
| 药水库存 | L2 | PotionStockReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\potion_stock_reader.py` | 药水数量读取 |
| 世界巡逻 | L4 | WorldPatrolController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\world_patrol.py` | 跨图/跨区巡逻 |
| 平台巡逻 | L4 | PlatformPatrolFSM | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\platform_patrol_fsm.py` | 平台间边调度与验证 |
| 战斗状态机 | L4 | CombatFSM | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\combat_fsm.py` | 索敌/靠近/攻击/拾取 |
| 攻击停顿保护 | L4 | AttackStallGuard | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\attack_stall_guard.py` | 攻击卡死检测 |
| 攻击技能 | L4 | choose_skill_for_target | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\attack_skills.py` | 技能配置/攻击序列 |
| 死亡恢复 | L4 | DeathRecoveryController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\death_recovery.py` | 死亡对话框/复位 |
| 航点管理 | L4 | WaypointManager | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\waypoint_manager.py` | 交互式航点录制 |
| 断线重连 | L5 | ReconnectController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\reconnect_fsm.py` | 断线识别/登录/状态恢复 |
| 运动控制 | L5 | MotionController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\motion_controller.py` | 闭环行走、防跌落、跑跳、攀爬 |

---

# 第 7 章 梯绳图元提取与主视口视觉伺服对齐

> 梯绳图元、两阶段对齐、微步收敛。

#### 梯绳两阶段对齐

小地图粗导航送到梯绳 35px 内，主视口带掩模模板 1:1 伺服收敛到 1~2px 再按 Up。

> 为什么：小地图 1px≈16px，无法直接精对准。

#### 微步点按收敛

|ΔX|>8px 点按 35ms；2~8px 点按 20ms；每步等 30ms 读下一帧，通常 1~2 次收敛。

> 为什么：长按会过冲，无法稳定在 1~2px。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 粗导航到绳距离 | 35 | px | 35 ~ 35 | 切视觉伺服 |
| 伺服收敛误差 | 1~2 | px | 1 ~ 2 | 再按 Up |
| 微步点按(远) | 35 | ms | 35 ~ 35 | \|ΔX\|>8px |
| 微步点按(近) | 20 | ms | 20 ~ 20 | 2~8px |

*主题 `CH07` ｜ 溯源：合并文档#第7章、合并文档#7.2、合并文档#7.4*

## 7.1 痛点

1. 小地图 `110×112px` 对应物理 `2000~4000px`，1px 量化误差放大到 `15~35px`。
2. 游戏抓梯水平容差仅 `±6~8px`（`rope_x_tolerance=8`）。
3. 第三方全景底图 `render.png` 有动态裁剪/非对称 padding，原点与世界坐标无法稳定映射。

*主题 `CH07_1` ｜ 溯源：合并文档#7.1*

## 7.2 方案

- 从客户端 Bundle 提取官方带 Alpha 纯净梯绳切片（RGBA PNG），建立图元库 `assets/ladder_templates/` + `catalog.json`。
- 加载地图时按 `skeleton.json.ladderRopes` 自动关联，用户无需截图抠图。
- 运行时两阶段对齐：小地图粗导航送至梯绳附近（`|ΔX_world| < 35px`），主视口带掩模模板 1:1 视觉伺服收敛到 `≤1~2px` 后再按 Up。

*主题 `CH07_2` ｜ 溯源：合并文档#7.2*

## 7.3 图元规格

`skeleton.json` 中 `{"x":23,"y1":-53,"y2":135,"isLadder":true}` 只记录碰撞中轴与端点；引擎以 16/32px 切片从 `y1` 到 `y2` 垂直平铺，切片水平中轴与 `ladder.x` 重合。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `ladder_wood_default` | 梯子 | 区域：维多利亚岛城镇/林中之城；尺寸：16×32；特征：深棕立柱，固定横档，1px 高光 |
| `rope_hemp_default` | 绳索 | 区域：全岛通用；尺寸：8×32；特征：黄褐麻绳，编织斜纹 |
| `ladder_vine_forest` | 梯/绳 | 区域：魔法密林/天空之城/水下；尺寸：16×32；特征：绿藤+叶片 |
| `ladder_metal_pipe` | 梯子 | 区域：废弃都市/矿山/玩具城；尺寸：16×32；特征：银灰钢管，防滑纹横档 |

*主题 `CH07_3` ｜ 溯源：合并文档#7.3*

## 7.4 运行时视觉伺服

- 头顶安全区避开头发/时装/披风/武器遮挡，永远悬空。
- `mask` 只计算梯绳实体像素，天空/浮云/草地权重 0，杜绝亮背景误匹配。
- 微步：`|ΔX| > 8px` 点按 35ms；`2px < |ΔX| <= 8px` 点按 20ms；等待 30ms 读下一帧；通常 1~2 次收敛到 `0~1px`。

#### 代码：运行时视觉伺服

```text
阶段一：walk_to_x(ladder_x, tolerance=25) 到达梯绳宏观邻域
阶段二：循环（上限 1.0s）
        取主视口脚底 (feet_x, feet_y)
        截头顶安全 ROI [feet_x-50, feet_y-120, 100, 70]
        matchTemplate(ROI, template_bgr, TM_CCOEFF_NORMED, mask=template_mask)
        ladder_vp_x = roi_origin_x + max_loc[0] + template_anchor_x
        ΔX = ladder_vp_x - feet_x
        |ΔX| <= 2px → 达标；否则 pulse_horizontal(方向, 25ms)
阶段三：key_down(UP) / (UP+JUMP)，确认进入 Climbing 并持续爬升
```
*主题 `CH07_4` ｜ 溯源：合并文档#7.4*

## 7.5 降级与验收

降级：未配模板 → 回退小地图吸附走位；匹配 `<0.65`（全屏白光）→ 跳过微调；微调 >1.0s 未收敛 → 直接尝试抓附，避免原地抽搐。

验收：切片透明区 Alpha=0 无残留；静止工况中轴偏差 `≤1px`、置信度 `≥0.85`；复杂背景/怪物穿过/天气图层下零误检；50 次连续攀爬，对齐 `≤0.4s`、一次抓绳成功率 `≥98%`。

*主题 `CH07_5` ｜ 溯源：合并文档#7.5*

## 7.6 涉及文件（规划）

`tools/ladder_sprite_fetcher.py`、`src/vision/ladder_aligner.py`、`src/engine/motion_controller.py`、`src/gui/web/cad_canvas.js`、`src/gui/cad_host.py`/`cad_bridge.py`。

*主题 `CH07_6` ｜ 溯源：合并文档#7.6*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 梯绳检测 | L2 | LadderDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\ladder_detector.py` | 梯绳图元提取 |
| 爬绳对齐 | L2 | LadderAligner | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\ladder_aligner.py` | 主视口视觉伺服对齐 |
| 抓绳测试 | 工具 | LadderGrabTestRunner | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\ladder_grab_test_runner.py` | 单绳抓取成功率靶场 |

---

# 第 8 章 本地客户端地图元素萃取与原版地图拼装

> WZ/Unity 解包、Obj/tile 拼图与地图 IMG 生成。

#### WZ/Unity 资源离线萃取

离线解析 Obj/tile/back 与地图 IMG，拼装原版地图并生成运行时只读产物。

> 为什么：运行时解包代价高且易被客户端占用。

#### 专项：本地客户端地图元素萃取与原版地图拼装

> 整理范围：`src/gui/cad_*` CAD 工作台 + 其调用的 `tools/` 离线脚本链。文档性质为机理说明 + SOP，以实现为准。

*主题 `CH08` ｜ 溯源：合并文档#第8章、合并文档#8.1、ROOT_MAPEXTRACT:本地客户端地图元素萃取与原版地图拼装说明.md*

## 8.1 两条链路

链路 B **不**用 `skeleton.json` 的 `miniMap.canvas` 缩略图，只借其 `footholds` 端点参与画幅计算。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| **A · 物理骨架还原** | WZJS v5 二进制 → 同构 `skeleton.json`（碰撞线/梯绳/传送门/刷怪点/小地图） | 主脚本：`tools/wzjs_to_skeleton.py`、`tools/map_calibrator.py`；产物：`assets/maps/<id>/skeleton.json` |
| **B · 视觉原图拼装** | Unity SpriteSheet 切片按 WZJS 图层裁切/排序/贴合 → 1:1 原版 PNG | 主脚本：`tools/map_render_local.py`；产物：`assets/maps/<id>/render_local_clean.png` + `.json` |

*主题 `CH08_1` ｜ 溯源：合并文档#8.1*

## 8.2 前置与环境

- `UnityPy / Pillow / numpy` **只允许存在于 `tools/` 离线子进程**；运行时主循环只读静态 `skeleton.json` 与 PNG。
- 客户端根目录读序：`config.json` 优先，其次 `extract_maps.config.json`；唯一写落点 `extract_maps.config.json.game_dir`。三级解析：配置 → 多盘符嗅探（关键词 `冒险岛/maplestory/mxdclassic/mxd`，深度 ≤3）→ CAD 手动设置。
- `resolve_bundle_dir()` 依次试 `StreamingAssets/aa/w`、`StreamingAssets/aa`、`Maplestory_Classic_Data/...`、`aa/w`、`aa`，再 BFS 兜底；命中判据是含 `*.bundle`。

#### bundle / container 命名（最易踩坑）

> Bundle 文件名是散列 hash，与 map_id 无关，**严禁按文件名遍历**，必须按 Asset Container 名精准匹配：

链路 B 图集前缀 `Assets/WzAssets/SpriteSheet/CN/Map/`，分 `Back/ Tile/ Obj/`：`{PREFIX}{kind}/{set}.asset` + `{PREFIX}{kind}/{set}_{pidx}.png`。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `^(\\d+)\\.wzjson$` | `<id>.wzjson` | 内容：地图拓扑 WZJS v5 二进制（MonoBehaviour） |
| `^(\\d+)\\.wzspritesheet$` | `<id>.wzspritesheet` | 内容：小地图切片元数据（float32 画幅） |
| `^(\\d+)_0\\.png$` | `<id>_0.png` | 内容：小地图图集页（Texture2D 256×256） |
| `Map.json` | 本地中文地图名表 | 内容：`mapName` / `streetName` |

*主题 `CH08_2` ｜ 溯源：合并文档#8.2*

## 8.3 WZJS v5 → 节点树（物理真源）

`read_typetree()` 因缺 TypeTree 必失败，用 `get_raw_data()` 读原始字节：

`WzTree` 索引为扁平路径（如 `foothold/1/0/40/x1`）；`check_containers()` 自检 `first_child..+count-1` 的 parent 均等于自身，失败即拒绝装配。

#### 小地图 Canvas 提取

从 `wzspritesheet` 滑窗找 `float32(1.0,0,0,(cw,ch))` 定画幅；取图集页 `Alpha>0` 墨迹包围盒；按「墨迹右下角 +2px 对齐 Canvas 右下角」定裁剪并夹紧页边界；缺元数据用 `墨迹+(5,11)` 兜底并记 warning。`miniMap.canvas` 必须是**裸 Base64**，严禁 `data:image/png;base64,` 前缀。

#### `.asset` 切片表（地图版与怪物版不同）

精确名失败按前缀模糊补一次。注意 `map_render_local.py` 用游标推进的浮动 `count`，`bundle_sprite_reader.py` 用固定 `count@104`（仅怪物）。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 碰撞刚体 | `foothold/<layer>/<group>/<id>/{x1,x2,y1,y2,next,prev,piece}` | 装配到 `skeleton.json`：`footholds[id]`；`layerId/groupId/id` 从路径反解 |
| 梯/绳 | `ladderRope/<n>/{x,y1,y2,l}` | 装配到 `skeleton.json`：`ladderRopes[] = {x,y1,y2,isLadder:l==1}` |
| 传送门 | `portal/<n>/{pn,tn,pt,tm,x,y}` | 装配到 `skeleton.json`：`portals[]`，**type 0/1/2 全量保留**；`tm==999999999` 记出生/未知出口 |
| 怪点/NPC | `life/<n>/{type,id,fh,x,cy,rx0,rx1,hide}` | 装配到 `skeleton.json`：`mobs[]`/`npcs[]`，内嵌对应 foothold |
| 地图元信息 | `info/{bgm,returnMap,town,mobRate,VRLeft..VRBottom}` | 装配到 `skeleton.json`：`backgroundMusic/returnMap/isTown/vrBounds` |
| 小地图几何 | `miniMap/{width,height,centerX,centerY,mag}` | 装配到 `skeleton.json`：`miniMap`；实测 `mag=4`，`width/height ≈ canvas_px × 16` |

#### 代码：WZJS v5 → 节点树（物理真源） · 片段1

```text
头部偏移 = 32 + align4(len(name))
魔数 b"WZJS" 版本 5，前缀 = 36 × int32 段表
  P[26..28] 键名池  P[29..31] 扁平路径池  P[32..34] 取值串池  P[10..11] 整型数组  P[35] 总长
节点记录区：每 32 字节 = <8i>(type, key_idx, val_idx, first_child, child_count, parent, own_path_idx, pos7)
  type=2 容器 / 6 整型 / 8,11 字符串
```
#### 代码：WZJS v5 → 节点树（物理真源） · 片段2

```text
0..27   固定头
28      <I name_len><name><align4>
        <I path_len><path><align4>           如 "Map/Obj/acc1"
        <I page_count> × (<I 32><32B hash><8B>)
        <I sprite_count>                     实测 112/156/544 等
        × sprite_count: <I name_len><name><align4> + <I6f>
                       = page_idx, rect(x,y,w,h), pivot(px,py)
尾段    别名/link 表（别名 → 主切片索引）
```
*主题 `CH08_3` ｜ 溯源：合并文档#8.3*

## 8.4 装配 `skeleton.json`（链路 A）

`build_local_skeleton()` 内存装配不落盘：`harvest → WzTree(+自检) → load_map_strings → crop_canvas_png → build_skeleton(canvas_b64)`。

落盘经 CAD「比对与标定报告 → 采纳本地真值 / 一键采纳」→ `fuse_local_skeleton()`。**唯一铁律**：miniMap 同源成对——canvas 与其 world 画幅 `(width/height/centerX/centerY)` 是一个整体，不同源会使 `world = canvas_px * (width/canvas_w)` 比例拉错，误差随行号线性放大（2026-10-29「底图整体上移」事故根因）。

`diff_skeleton_struct()` 分 6 模块 `mobs/portals/footholds/miniMap/ladderRopes/names` 多重集比对；`miniMap` 两侧画幅不同且各自满足 16× 不变式时置 `blocked=True` 禁止单向覆盖。

#### 代码：装配 `skeleton.json`（链路 A）

```pseudo
FUNCTION fuse_local_skeleton(map_id, local_sk):
    cur = read(assets/maps/<id>/skeleton.json)
    bak = read(skeleton.json.bak); write(skeleton.json.bak, cur)
    donor = choose_canvas_pair(cur.miniMap, bak.miniMap)   # 优先未被缝合污染的自洽一对
    IF local_sk.miniMap.canvas 非空:
        canvas_source = "local"; 画幅缺项才用 donor 补
    ELSE:
        canvas_source = "inherited"; 整块沿用 donor.canvas + 全部画幅
        本地画幅差异记入 dropped[] 回显
    write canvas_w/canvas_h ← 从 PNG IHDR 解码（严禁 width/magnification 反推）
    IF local_sk.vrBounds 为空: local_sk.vrBounds = cur.vrBounds
    write(skeleton.json, local_sk)
    RETURN {canvas_source, dropped, warnings, pair_source, canvas_px}
```
*主题 `CH08_4` ｜ 溯源：合并文档#8.4*

## 8.5 拼原版地图（链路 B）

#### 切片裁切：`rect.y` 自底向上

硬证据：`Back/dryRock_1.png` 上纯蓝 `back/0` 像素包围盒 `x 633..888, y 768..1023` 正是 `(633,0,256,256)` 的底向上映射；`topdown` 与 `pivot=top` 已否决。

#### 放置：pivot / flip / alpha

#### 层级 order 五元组

绘制序：非 front 背景 → layer 0..7 的 tile/obj（层内 z→zM）→ front 背景。

#### 合成与产物

1 world unit = 1 px，`scale = 1.0`，无缩放/重采样：`px = world_x + offset_x; py = world_y + offset_y`。

`render_map()` 写盘并生成 meta：`map_id/file/size/offset/world_box/scale=1.0`、`convention{atlas_rect_y:"bottomup", pivot:"unity", formula}`、`source{bundle,wzjs_paths,footholds,primitives{back,tile,obj}}`、`modes/missing_sprites/generated_at`。`missing_sprites` 最多记 40 条，是判断拼图完整性的第一手凭据。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `back` 普通 | `(0,0,0,0,idx)` | 含义：最底 |
| `tile` | `(1,layer,zM,0,10000+idx)` | 含义：同层 tile 在 obj 之后 |
| `obj` | `(1,layer,z,zM,idx)` | 含义：z 回退 zM |
| `back front=1` | `(2,0,0,0,idx)` | 含义：前景最后画 |

#### 代码：拼原版地图（链路 B） · 片段1

```pseudo
FUNCTION sprite(kind, set, names):
    meta  = parse_asset(container[PREFIX + kind + "/" + set + ".asset"])
    key   = 精确名 → 别名表 → 前缀模糊匹配
    (pidx, rx, ry, rw, rh, px, py) = meta.sprites[key]
    page  = container[... + "_" + pidx + ".png"].image      # 已是正立 RGBA
    box = (rx, page.height - (ry + rh), rx + rw, page.height - ry)   # Y_MODE=bottomup
    RETURN (page.crop(box), (px, py), key)
```
#### 代码：拼原版地图（链路 B） · 片段2

```pseudo
FUNCTION placement(item):
    crop, (px, py) = item.sp
    IF rec.f: crop = FLIP_LEFT_RIGHT(crop); px = 1 - px
    left = rec.x - px * crop.width
    top  = rec.y - (1 - py) * crop.height
    RETURN (left, top, crop)
```
#### 代码：拼原版地图（链路 B） · 片段3

```pseudo
FUNCTION composite(items, foothold_points, back_mode="clean", pad=60):
    IF back_mode == "clean": items = [仅 back.type==3 平铺天空] + tile + obj
    IF back_mode == "none":  items = 去掉全部 back
    bbox = 包围盒(所有非 back 图元的 (left,top,right,bottom) ∪ footholds 全部端点)
    (ox, oy) = (-bbox.minx + pad, -bbox.miny + pad)
    (W, H) = (ceil(bbox.maxx-bbox.minx)+2*pad, ceil(bbox.maxy-bbox.miny)+2*pad)
    canvas = RGBA(W, H, 透明)
    ① back.type==3 双循环铺满（alpha=rec.a/255）
    ② full 模式 视差天空仅水平平铺
    ③ 其余按 order alpha_composite(crop, left+ox, top+oy)
    RETURN canvas, (W,H), (ox,oy), bbox
```
*主题 `CH08_5` ｜ 溯源：合并文档#8.5*

## 8.6 CAD 1:1 叠加

两道防串图：`setLocalUnderlay()` 用 `_underlayRev` 自增丢弃迟到解码回调并校验 `map_id`；`load_existing()` 另校验 meta 归属、`offset/size` 长度与 `scale==1.0`。偏好文件 `render_local_clean.pref.json` 默认 `{enabled: true}`。

#### 代码：CAD 1:1 叠加 · 片段1

```text
#btn-local-clean → cad_local_clean.js → localRenderBridge.generate(mid, force) [QWebChannel]
 → LocalCleanRenderBridge 后台线程（约 1 分钟，不阻塞 GUI）
 → subprocess tools/map_render_local.py --map <id> --mode clean --json
 → 读产物 → PNG 转 data URL → renderFinished → JS apply()
 → CadCanvas.setLocalUnderlay(data_url, {offset,size,map_id}) → drawImage
```
#### 代码：CAD 1:1 叠加 · 片段2

```pseudo
IF layers.canvasBg AND localUnderlay.meta.map_id == payload.map_id:
    ctx.globalAlpha = 1.0; ctx.imageSmoothingEnabled = false
    ctx.drawImage(img, -offset[0], -offset[1], size[0], size[1])
ELSE:
    ctx.globalAlpha = 0.65
    ctx.drawImage(minimap_img, -centerX, -centerY, width, height)
```
*主题 `CH08_6` ｜ 溯源：合并文档#8.6*

## 8.7 命令与实测

`101040003` 实测：`size=[2491,1187] offset=[1475,643] world_box=[-1415,-583,955,484] scale=1.0`，图元 365（back20/tile276/obj69），`missing_sprites=[]`，footholds 156 条，子进程拼接 43s。

#### 代码：命令与实测

```bash
python tools/wzjs_to_skeleton.py --id 101040003 --probe
python tools/wzjs_to_skeleton.py --id 101040003 --build --write
python tools/wzjs_to_skeleton.py --backfill 101040003 --write
python tools/map_render_local.py --map 101040003 --mode clean
python tools/map_render_local.py --map 101040003 --mode all --force --json
```
*主题 `CH08_7` ｜ 溯源：合并文档#8.7*

## 8.8 红线与已知偏差

**必须遵守**

- 红线 4：`UnityPy` 与二进制反序列化只在 `tools/` 离线子进程。
- 红线 1/2：绝对世界坐标唯小地图解算为 Ground Truth；拼出的 PNG 只是参考显示层，不参与寻路/模板匹配/任何判定，严禁反矫正世界坐标。
- 红线 6/7/8：原始设计文档只读；真机验收为唯一交付标准；产物落 `assets/maps/`、`traces/`、`outputs/`，临时探针进 `.scratch/`。
- `miniMap.canvas` 用裸 Base64、真实物理像素；严禁 `width/magnification` 反推。
- `portals` 全量保留（含 type 0 出生点）；`footholds` 严禁人工编辑。

**文档 ↔ 实现偏差**

1. `diff_report.json` 未落盘：`fuse_local_skeleton()` 只返回内存诊断 dict。
2. 「一键全量萃取」当前不可用：CLI 拦截 `--build` 需 `--id`，`--all` 会尝试全量 1.4 万 id 并 `return 2`。
3. 「无损保留既有 Canvas」措辞已过时：2026-10-29 事故后改为 miniMap 同源成对（`local/inherited/无底图` 三态）。
4. 章节号已重排（旧注释引用 04 文档 §8.x，现行 §3.3.x）。
5. `config.json` 优先但不存在：GUI 走 `map_calibrator.get_client_status()`，与 `resolve_client_source()` 是两套并行实现。
6. UI 文档 04 §4.1 缺「原始 Clean 底图」图层说明。
7. 两套 `.asset` 布局勿混：地图浮动 `count`，怪物固定 `count@104`；`local_ladder_extractor.py` 矩形不翻 y。

**拼图已知限制**：视差层无法在静态单图 1:1 表达（CAD 只接 clean 版）；只取动画第 0 帧，NPC/怪物/特效/天气/光照/HUD 不拼；拼出的是干净背景非真机帧，直接标定视觉门限会偏乐观；复用前必须校验 `meta.map_id`。

*主题 `CH08_8` ｜ 溯源：合并文档#8.8*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| WZ 地图读取 | L2 | WzMapReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\wz_map_reader.py` | foothold/ladderRope/portal 读取 |
| WZ 技能读取 | L2 | load_skill_hitbox | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\wz_skill_reader.py` | 技能数据读取 |
| WZ 解析库 | 工具 | wzpy | `无黄点的定位算法_no_minimap_with_101000000_assets\\wz_python_tool\\wzpy` | WZ 文件/图片/属性解析 |
| 自动建图 | 工具 | AutoMapReader | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\auto_map.py` | 自动地图标定 |

---

# 第 9 章 怪堆定位算法（AOE 最优落脚）

> 密度聚类、AOE 覆盖率最优站位。

#### 怪堆密度与 AOE 最优落脚

对怪物坐标做密度聚类，滑动窗口计算 AOE 覆盖率，选择覆盖最多且可站立的 x。

> 为什么：逐怪追击效率低，AOE 职业应按怪堆站位。

#### 专项：怪堆定位算法（AOE 最优落脚）

用于自动选择最优刷怪平台与最佳落脚点，让角色站在上层放治愈术（AOE）打到最多怪。

*主题 `CH09` ｜ 溯源：合并文档#第9章、合并文档#9.2、ROOT_MOBSTACK:怪堆定位算法说明.md*

## 9.1 四个核心算法

#### 1) 重力射线法——怪物归平台 `map_monsters_to_platforms()`

边界处理：水平范围加 25px padding；重叠平台选下方最高者；漂浮/跳起合法区间 `-15px ~ 100px`。

#### 2) 双清可达关系 `compute_clear_reach()`

条件：下方 `by > py + 1`；垂直距离 `<= reach_down`（默认 130px）；水平范围有交集（`b.x_min <= cx+rx` 且 `b.x_max >= cx-rx`）。用途：站上层时下层怪的收益也计入。

#### 3) 平台评分 `select_best_platform()`

路径代价：同平台 `距离 × 0.3`；跨平台有 planner 用 A* 长度；无 planner 默认 500。特殊惩罚：平台 #202 死胡同绝不选；#229 加 500 让 AI 优先上层。

#### 4) 滑动窗口聚类中心 `calculate_cluster_center()`

遍历每只怪作候选中心，统计 `±rx` 内怪物数，选覆盖最多窗口，返回窗口内怪物几何重心。

#### 代码：四个核心算法 · 片段1

```text
YOLO 检测怪物框 [x,y,w,h]
 → 取框底上移 5px 得「脚踝探测点」（避开阴影/受击抖动）
 → 屏幕坐标转世界坐标（相对玩家位置偏移）
 → 从脚踝向下投射射线，找第一个命中平台
 → 返回 {平台ID: [(世界X, 平台表面Y), ...]}
```
#### 代码：四个核心算法 · 片段2

```text
score = (本层怪数 + 双清借来的下层怪数) × 150 - 路径代价
```
*主题 `CH09_1` ｜ 溯源：合并文档#9.1*

## 9.2 数据流与参数

参考实现：`src/xunlu/patrol_core.py`（原始）、`tools/怪堆定位算法.py`（独立提取版）。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `rx` | 180 | 说明：治愈术水平半宽 |
| `reach_down` | 130 | 说明：垂直可达深度 |
| `x_padding` | 25 | 说明：水平边缘容差 |
| `max_drop_height` | 100 | 说明：向下最大探测距离 |
| `weight_count` | 150 | 说明：每只怪权重分 |

#### 代码：数据流与参数

```text
YOLO 检测 → map_monsters_to_platforms → 平台怪数
 → compute_clear_reach → 双清关系
 → select_best_platform → 最优平台 ID
 → calculate_cluster_center → 最佳落脚点
 → 设置 dynamic_target → 走过去打
```
*主题 `CH09_2` ｜ 溯源：合并文档#9.2*

---

# 第 10 章 测谎仪图形追踪（含多模态自适应融合）

> 形状追踪、多模态融合、小游戏状态机。

#### 图形追踪与多模态融合

形状/颜色/运动多模态打分融合，适配不同小游戏图形；状态机管理进入/进行/结算。

> 为什么：单一特征在动画与滤镜下不稳定。

*主题 `CH10` ｜ 溯源：合并文档#第10章、合并文档#10.4*

## 10.1 业务与三阶段

1. **倒计时（约 3s）**：石盘中央纯白高亮几何图形（圆/叶/星/方块），上方 `3,2,1`。
2. **相变混淆（约 0.3s）**：白色图形瞬间消融变透明（水波折射层），在石盘内起步滑行。
3. **高速追踪（10~15s）**：透明真目标高速滑行/弹射，玩家用绿色准心 `#00FF00` 全程吸附；离开过久判失败。

*主题 `CH10_1` ｜ 溯源：合并文档#10.1*

## 10.2 三套方案复盘

**核心结论**：不能「先识别单帧相似形状再算运动向量」——透明真图形单帧无固定视觉轮廓；唯一物理突破口是「运动差分 + 时空连续性」。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 实时性 | 极高 50~80FPS | 方案二 离线标定评测 `evaluate_tracker`：中 约 30FPS；方案三 独立三步向量 `shape_vector_tracker`：较低 12~16FPS |
| 真目标捕获 | 动量差分 + 空间高斯先验 + 鼠标掩膜 | 方案二 离线标定评测 `evaluate_tracker`：动量差分 + 历史环形缓存；方案三 独立三步向量 `shape_vector_tracker`：模板倒角匹配 + 局域互相关 + 动量平滑 |
| 假图形 | 4 角点岩石补丁（背景补偿） | 方案二 离线标定评测 `evaluate_tracker`：不显式追踪；方案三 独立三步向量 `shape_vector_tracker`：Step2 多角度旋转模板全盘检出 |
| 抗鼠标自激 | 良好（双帧膨胀腐蚀掩膜） | 方案二 离线标定评测 `evaluate_tracker`：良好；方案三 独立三步向量 `shape_vector_tracker`：较差 |
| 抗背景吸附 | 中等 | 方案二 离线标定评测 `evaluate_tracker`：中等（末期滞后）；方案三 独立三步向量 `shape_vector_tracker`：良好（假图形锚定，真图形难捕获） |
| 透明 Shader 鲁棒 | 最强 | 方案二 离线标定评测 `evaluate_tracker`：最强；方案三 独立三步向量 `shape_vector_tracker`：极差 |
| 架构复杂度 | 极高 | 方案二 离线标定评测 `evaluate_tracker`：依赖方案一核心；方案三 独立三步向量 `shape_vector_tracker`：最清晰但算法与物理不符 |

*主题 `CH10_2` ｜ 溯源：合并文档#10.2*

## 10.3 六大底层难点

1. **透明折射破坏表观不变性**：目标内部像素随移动每 33ms 彻底变化（就是下方岩石背景），模板/SIFT/倒角均失效。
2. **弱折射差分与高频石纹信噪比倒挂**：折射差分仅 `5~18` 灰度且集中在边缘，石纹对比 `100~180`，0.5px 微颤或视频压缩假动量即可突破 20~30。
3. **绿色准心自激干扰闭环死锁**：准心差分强度是透明目标 10~20 倍；抗锯齿渐变带无法硬阈值遮盖，虚峰驱动鼠标会正反馈振荡。
4. **相变全屏光爆致盲**：白块淡出瞬间差分 `ΔI≈200+` 全图过曝，滤波器被离群值冲垮，起步 3~8 帧致盲。
5. **石雕真假语义模糊**：石盘浮雕本身具完整几何轮廓，单帧检出 4~30 个假目标，比透明真目标更清晰；真假唯一判别是时序运动连续性。
6. **严苛因果实时性**：每帧只能依赖当前与历史帧，帧延迟 `<15~33ms`；待机几乎零 CPU。

*主题 `CH10_3` ｜ 溯源：合并文档#10.3*

## 10.4 多模态自适应融合（全形状通用方案）

核心思路：**宏观平移能量主导 + 局部自转特征辅助**，无显著旋转能量时自动切换平移质心惯性追踪。

要点：圆形光流弱时自适应下探阈值由宏观位移主导；复杂形保留自转速度分选；空间高斯先验抑制远端假峰。

#### 代码：多模态自适应融合（全形状通用方案）

```python
# 1. 石质画布 ROI：第 100 帧 HSV 石色连通域最大者
# 2. 前 320 帧每 5 帧找面积 2500~30000 的白色目标，按圆形度 4πA/P²>0.78 判定 Circle
# 3. 逐帧：
#    Phase1 白色未消退：局部 110px 内阈值 235 找白块并重置速度
#    Phase2 透明阶段：
#       diff = absdiff(curr, prev)；若 diff.mean() >= 0.35 用 Farneback 光流
#       减去中值背景流 (bg_u,bg_v) 得相对流，GaussianBlur(15)
#       能量阈值自适应：圆形 0.6 / 复杂形 1.2
#       叠加空间高斯先验 exp(-d²/(2·65²))
#       取加权流矩质心 → 单帧位移限幅 15px
#       velocity = 0.65*velocity + 0.35*disp；curr += disp
#    边界裁剪（margin 35）
```
*主题 `CH10_4` ｜ 溯源：合并文档#10.4*

## 10.5 后续破局方向

1. **短程时空扰动张量（STT）**：放弃单帧模板，3~5 帧连续差分时空能量积分，滤除单帧鼠标抗锯齿噪声。
2. **局部稠密光流**：仅在预测点 `120×120` 内跑 `cv2.DISOpticalFlow`，水纹折射呈发散-收敛对称涡流，不受背景深浅影响。
3. **待机唤醒解耦**：待机 2~3FPS 仅监控中央小区域饱和度跳变（CPU `<1%`），触发后升频 60FPS。

*主题 `CH10_5` ｜ 溯源：合并文档#10.5*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 测谎守卫追踪 | L2 | CausalShapeTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\guarded_tracker.py` | 带门控的追踪 |
| 测谎结果框 | L2 | ResultDialogDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\result_dialog.py` | 结算识别 |
| 测谎追踪 | L2 | CausalShapeTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\realtime_tracker.py` | 实时形状追踪（再导出 scale_tracker） |
| 测谎桥接 | L4 | MiniGameBridge | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\bridge.py` | 与主循环互斥/接管 |
| 测谎状态机 | L4 | LieDetectorStateMachine | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\state_machine.py` | 小游戏进入/进行/结算 |
| 测谎会话录制 | 工具 | MiniGameSessionRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\session_recorder.py` | 录像/回放 |

---

# 第 11 章 UnifiedMonitor 共享内存双机方案（LKVM v1）

> 共享内存帧协议、双机解耦。

#### LKVM v1 共享内存帧协议

监控端与执行端通过共享内存交换帧与状态，版本与像素格式必须严格匹配。

> 为什么：双机解耦可把重推理放到副机。

#### 专项：UnifiedMonitor 共享内存双机方案（LKVM v1）

> 适用 `v1.1.0+`，向后兼容 `v1.0.9` 与仅输出 `0/1/2` 的早期写入端。

*主题 `CH11` ｜ 溯源：合并文档#第11章、合并文档#11.4、ROOT_SHM:SHM_COMPATIBILITY_INTERFACE_测谎的双机共享内存方案_搭配1.1.0使用.md*

## 11.1 能力

- **11 种未压缩原始像素格式直通**：YUY2/BGR/NV12/BGRA/RGB/RGBA/UYVY/I420/NV21/YV12/YVYU，涵盖 DXGI/WGC、GDI、采集卡、OBS/FFmpeg、OpenCV、scrcpy 等，无需 CPU 转 BGR。
- **零名称硬编码自动发现**：主动遍历当前会话 `Section`，两阶段只读探测展示源列表。
- **读端硬件级安全**：先映射 64B 校验头 → 检查边界 → 按 `64 + 2*slot_size` 映射，免疫畸形头/越界/伪造断流。

*主题 `CH11_1` ｜ 溯源：合并文档#11.1*

## 11.2 接入红线 10 条

1. 名称匹配 `^[A-Za-z0-9_.\-]{1,128}$`（推荐 `<AppName>_<Channel>_v1`），同会话创建，**严禁** `Global\` 前缀，写读端同账号同 UAC。
2. 硬上限：分辨率 `64<=w<=4096`、`64<=h<=2160`；`slot_size` `6144 ~ 67108864`；`data_len <= 35389440`；`total = 64 + 2*slot_size`。
3. 仅 11 种未压缩格式 `fmt_code 0..10`，自上而下紧凑（Stride=Row Bytes），**严禁** MJPG/JPEG/PNG/H.264。
4. DXGI 去行对齐；GDI `biHeight = -height` 自上而下。
5. 先写非活动槽像素 → 屏障 → 原子覆盖 64B 帧头（`active_slot=next_slot, seq+=1`）。
6. 帧头写后至少延迟 2 帧复用槽位（双缓冲零撕裂）。
7. `timestamp_ns` 用 QPC 单调纳秒（`time.perf_counter_ns()`）。
8. 真实 `writer_pid` 与就绪占位头（`magic="LKVM", version=1, slot_size, seq=0, w=0, h=0`）。
9. 优雅离线写 `writer_pid=0`（保留最后 `seq`）；静止时维持 `<1.0s` 心跳（`2.0s` 无增量判断流）。
10. shm 模式须用 `UGP1` 对外加密输出坐标，本机物理控鼠被安全策略阻止。

*主题 `CH11_2` ｜ 溯源：合并文档#11.2*

## 11.3 Web 接口

所有 `/api/*` 需带 `<meta name="mxd-api-token">` 对应请求头 `X-Unified-Token` 与 Host/Origin。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `GET /api/shm/list` | 无 | 用途：扫描会话内 LKVM v1 源及硬上限 |
| `POST /api/shm` | `{"action":"discover"}` | 用途：刷新扫描 |
| `POST /api/shm` | `{"shm_name":""}`/`"auto"`/名称 | 用途：自动绑定最佳源或定向校验 |
| `POST /api/start` | `{"kind":"shm","shm_name":""}` | 用途：启动实时采集 |
| `GET /api/status` | 无 | 用途：轮询 `shm_status` 健康状态/断流告警 |

*主题 `CH11_3` ｜ 溯源：合并文档#11.3*

## 11.4 二进制布局

`total_size = 64 + 2*slot_size`：`[64B 帧头][Slot 0][Slot 1]`。帧头 `<4sIIIIIIIQQI12x`：

#### 11 种格式 `expected_len`

`YUY2/YVYU/UYVY = w*h*2`（w 偶）；`BGR/RGB = w*h*3`；`NV12/NV21/I420/YV12 = w*h*3//2`（w,h 偶）；`BGRA/RGBA = w*h*4`。

`slot_size` 建议：`<=1440p` 或 4K BGR/YUY2/NV12/I420 用 16MiB；4K BGRA/RGBA 用 36~48MiB（上限 64MiB）。

#### 选型

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 0..3 | `magic` | 约束：`"LKVM"` |
| 4..7 | `version` | 约束：1 |
| 8..11 | `slot_size` | 约束：6144..67108864 |
| 12..15 | `active_slot` | 约束：0/1 |
| 16..19 | `width` | 约束：64..4096（首帧前 0） |
| 20..23 | `height` | 约束：64..2160（首帧前 0） |
| 24..27 | `fmt_code` | 约束：0..10 |
| 28..31 | `data_len` | 约束：`= expected_len <= min(slot_size, 35389440)` |
| 32..39 | `seq` | 约束：单调 1,2,...（0=未出首帧） |
| 40..47 | `timestamp_ns` | 约束：QPC 单调纳秒 |
| 48..51 | `writer_pid` | 约束：正常关闭写 0 |
| 52..63 | reserved | 约束：全 0 |
| DXGI/WGC/GDI/mss | BGRA(3) | 二进制布局 |
| USB HDMI 采集卡 | YUY2(0)/NV12(2)/BGR(1) | 二进制布局 |
| DeckLink/SDI | UYVY(6)/BGRA(3) | 二进制布局 |
| OpenCV VideoCapture | BGR(1) | 二进制布局 |
| Electron/Chromium/Qt/Skia | RGBA(5)/BGRA(3) | 二进制布局 |
| FFmpeg/OBS/WebRTC/scrcpy | NV12(2)/I420(7)/NV21(8) | 二进制布局 |

*主题 `CH11_4` ｜ 溯源：合并文档#11.4*

## 11.5 无锁并发与生命周期

写端 4 步：`next_slot = 1-active_slot` → memcpy 像素 → release 屏障 → memcpy 64B 帧头。

读端 6 步防撕裂：读 `H1` → 拷贝槽位像素进私有内存 → 读 `H2`，满足其一才提交：

- A：`H2[0..47] == H1[0..47]`（静止未切，允许 `writer_pid` 清零）。
- B：正好推进整 1 帧且几何格式完全未变（`seq2==seq1+1 && slot2==1-slot1 && 各尺寸相等`）。

其他情况丢弃本轮重试。

动态切换：新帧 `expected_len <= slot_size` 时无需重建对象，直接写 `next_slot` 并更新 `(w,h,fmt,data_len)`。写入端重启 `seq` 从 1 计，读端发现 `seq < last_seq` 自动归零恢复。

*主题 `CH11_5` ｜ 溯源：合并文档#11.5*

## 11.6 UGP1 控鼠对接

shm 模式下发纯像素矩阵，不掌控目标窗口物理坐标：默认禁止本机直控鼠标（`shm_requires_external_ipc`）；外部上位机经 `UGP1` 加密命名管道接收坐标。解密 JSON 关键字段：`source_kind="shm"`、`client_rect=[0,0,w,h]`、`client_point=[cx,cy]`（贝塞尔平滑后）、`action="MOVE"/"CLICK"/"NONE"`（`action_id` 单调去重）。

转硬件 HID / PiKVM 绝对坐标（`-32768..32767`）：

#### 代码：UGP1 控鼠对接

```python
def frame_pixel_to_pikvm_abs(x, y, width, height):
    nx = max(0.0, min(1.0, (float(x) + 0.5) / float(width)))
    ny = max(0.0, min(1.0, (float(y) + 0.5) / float(height)))
    ax = max(-32768, min(32767, round(nx * 65535.0) - 32768))
    ay = max(-32768, min(32767, round(ny * 65535.0) - 32768))
    return int(ax), int(ay)
```
*主题 `CH11_6` ｜ 溯源：合并文档#11.6*

## 11.7 参考写入端

- Python SDK `UnifiedShmWriter`（支持 DXGI `RowPitch` 去填充）。
- Python ~40 行零依赖精简版（`multiprocessing.shared_memory` + `struct`）。
- C++17 完整 RAII 类（4K + `RowPitch` 去填充 + 防溢出 QPC）。
- C#/.NET `LkvmWriter : IDisposable`。

*主题 `CH11_7` ｜ 溯源：合并文档#11.7*

## 11.8 自检与排错

常见问题：权限/UAC 不匹配或加 `Global\`；容量/分辨率越界（`ShmBoundsError`）；画面斜切撕裂（未去 DXGI/GDI 行填充）；上下倒置（GDI 正 `biHeight`）；红蓝互换（`fmt_code` 对错号）；`data_len` 不匹配（压缩帧或 YUV 奇宽奇高）；频繁断流告警（静止 >2s 未发心跳或 PID 错误）。

#### 代码：自检与排错

```powershell
python SHM_Writer_SDK/shm_writer_sdk.py --scan --json
python SHM_Writer_SDK/shm_writer_sdk.py --demo --name MyCustomFeed_01 --width 1920 --height 1080 --fmt BGRA --fps 60
python SHM_Writer_SDK/shm_writer_sdk.py --check MyCustomFeed_01
```
*主题 `CH11_8` ｜ 溯源：合并文档#11.8*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 监控端 | 外部 | UnifiedMonitor | `UnifiedMonitor_v1.2.4_win64` | LKVM 共享内存监控（仅二进制） |

---

# 第 12 章 北斗（BeiDou.exe）内存只读偏移

> 只读内存偏移获取坐标/状态。

#### 北斗只读偏移

通过 BeiDou.exe 只读偏移读取坐标/状态，使用前校验客户端版本与基址。

> 为什么：版本更新后偏移失效，误读会直接跑飞。

#### 专项：北斗（BeiDou.exe）内存只读偏移

> 目标 `BeiDou.exe`（CMS v079 / GMS v83，32 位 x86，默认基址 `0x00400000`）。仅用于只读审计观测（`PROCESS_VM_READ | PROCESS_QUERY_INFORMATION` + `ReadProcessMemory`）。

*主题 `CH12` ｜ 溯源：合并文档#第12章、合并文档#12.1、ROOT_BEIDOU:beidou_memory_offsets.md*

## 12.1 三大静态基地址（RVA，无 ASLR 时基址固定）

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `TSingleton<CWvsContext>` | `+0x7E7918` | 默认虚拟地址：`0x00BE7918`；用途：HP/MP/MaxHP/MaxMP、等级、职业、经验、地图 ID、角色名 |
| `TSingleton<CUserLocal>` | `+0x7EBF98` | 默认虚拟地址：`0x00BEBF98`；用途：实时世界坐标 `(x,y)`、朝向与动作态 `m_nMoveAction` |
| `TSingleton<CMobPool>` | `+0x7EBFA4` | 默认虚拟地址：`0x00BEBFA4`；用途：存活怪物链表 `ZList<ZRef<CMob>>` |

*主题 `CH12_1` ｜ 溯源：合并文档#12.1*

## 12.2 指针链

#### 代码：指针链

```text
BASE +0x7EBF98 → CUserLocal* → +0x0570 m_nMoveAction；+0x116C/+0x1170 脚底 x/y
BASE +0x7E7918 → CWvsContext* → +0x211C/+0x2128 MaxHP/MaxMP；+0x20B8 CharacterData*
CharacterData* +0x04/+0x33/+0x39/+0x61/+0x71/+0x91/+0xD1 → 名/等级/职业/HP/MP/EXP/MapID
BASE +0x7EBFA4 → CMobPool* → +0x24 count；+0x28 head_data（hdr = head_data-0x10）
hdr +0x04 next_hdr；hdr +0x14 mob_ptr
mob_ptr +0x17C uid；+0x188 CMobTemplate*；+0x510/+0x514 x/y；+0x520 hp_pct
tptr +0x0C template_id；+0x70 level；+0x7C max_hp
```
*主题 `CH12_2` ｜ 溯源：合并文档#12.2*

## 12.3 `CUserLocal` 字段

动作值：`2/3` 走；`4/5` 站；`6/7` 跳/浮空；`10/11` 下趴；`>=16`（16/17）挂绳/爬梯。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `m_nMoveAction` | `+0x570` | 类型：int32；说明：`bit0==1` 为 left，`==0` 为 right |
| 脚底 `x` | `+0x116C` | 类型：int32；说明：精确 foothold 世界 X |
| 脚底 `y` | `+0x1170` | 类型：int32；说明：站平台时即平台面 y |

*主题 `CH12_3` ｜ 溯源：合并文档#12.3*

## 12.4 `CWvsContext` 与 `CharacterData`

- `+0x211C` `nMaxHP`、`+0x2128` `nMaxMP`（`ztl_i32_rotl5`，12B，含装备/Buff，优先读）。
- `+0x20B8` → `CharacterData*`（多字段为 1 字节未对齐，属 Nexon `#pragma pack(1)`）。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `name` | `+0x04` | 编码：`char[13]` GBK |
| `level` | `+0x33` | 编码：`ztl_u8_xor`(6B) |
| `job` | `+0x39` | 编码：`ztl_i16_xor`(8B) |
| `HP` | `+0x61` | 编码：`ztl_i16_xor` |
| 基础 `MaxHP` | `+0x69` | 编码：`ztl_i16_xor`（`+0x211C` 回退） |
| `MP` | `+0x71` | 编码：`ztl_i16_xor` |
| 基础 `MaxMP` | `+0x79` | 编码：`ztl_i16_xor`（`+0x2128` 回退） |
| `EXP` | `+0x91` | 编码：`ztl_i32_rotl5` |
| `map_id` | `+0xD1` | 编码：`ztl_i32_rotl5` |

*主题 `CH12_4` ｜ 溯源：合并文档#12.4*

## 12.5 `CMobPool` / `CMob` / `CMobTemplate`

- `pool+0x24` count（建议 `min(512, max(0,count))`）；`pool+0x28` head_data，`hdr = head_data - 0x10`；`hdr+0x04` next（用 visited 防环）；`hdr+0x14` mob_ptr。
- `CMob`：`+0x17C` uid、`+0x188` tptr、`+0x510/0x514` x/y、`+0x520` hp_pct(0..100)。
- `CMobTemplate`：`+0x0C` template_id、`+0x70` level、`+0x7C` max_hp；`est_hp = round(max_hp * hp_pct / 100)`。

*主题 `CH12_5` ｜ 溯源：合并文档#12.5*

## 12.6 `ZtlSecureTear` 解码

所有加密字段带基于常量 `0xBAADF00D` 的校验；校验失败返回 `None`，调用方跳过该帧。

#### 代码：`ZtlSecureTear` 解码

```python
def _rotl32(v, n):
    v &= 0xFFFFFFFF; n &= 31
    return ((v << n) | (v >> (32 - n))) & 0xFFFFFFFF if n else v

def _rotr32(v, n):
    v &= 0xFFFFFFFF; n &= 31
    return ((v >> n) | (v << (32 - n))) & 0xFFFFFFFF if n else v

def decode_ztl_i32_rotl5(raw12, signed=True):
    key, enc, csum = struct.unpack_from("<III", raw12, 0)
    if ((_rotr32(key ^ 0xBAADF00D, 5) + enc) & 0xFFFFFFFF) != csum:
        return None
    val = (_rotl32(enc, 5) ^ key) & 0xFFFFFFFF
    return int(val - 0x100000000) if (signed and val >= 0x80000000) else int(val)

def decode_ztl_i16_xor(raw8, signed=True):
    b0, b1, c0, c1 = raw8[0], raw8[1], raw8[2], raw8[3]
    csum = struct.unpack_from("<I", raw8, 4)[0]
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    cs = (_rotr32(b1 ^ cs, 5) + c1) & 0xFFFFFFFF
    if cs != csum:
        return None
    raw16 = (b0 ^ c0) | ((b1 ^ c1) << 8)
    return int(raw16 - 0x10000) if (signed and raw16 >= 0x8000) else int(raw16)

def decode_ztl_u8_xor(raw6):
    b0, c0 = raw6[0], raw6[1]
    csum = struct.unpack_from("<I", raw6, 2)[0]
    if ((_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF) != csum:
        return None
    return int((b0 ^ c0) & 0xFF)
```
*主题 `CH12_6` ｜ 溯源：合并文档#12.6*

## 12.7 坐标约定与注意

- **脚底 vs 小地图中心（`feet_offset`）**：内存读的是精确脚底（站平台时 `mem_y == platform.y`）；`PlatformGraph.locate_player()` 内部加 `physics.feet_offset`（默认 56px）。给导航图传内存坐标须 `obs_wx = mem_x`，`obs_wy = mem_y - physics.feet_offset`；给技能/怪物命中箱做脚底距离时直接用 `(mem_x, mem_y)`。
- 挂绳态 `move_action >= 16`，`bit0` 仍可读左右，但不能当站立朝向。
- 任何 `ztl_*` 返回 `None` 丢弃该字段本帧，沿用上一有效帧。
- 副机重启导致 PID 变化需重启/重新附着 `mem_audit_agent.py`。

*主题 `CH12_7` ｜ 溯源：合并文档#12.7*

---

# 第 13 章 小地图黄点简化检测与卷轴换算对照

> 简化黄点方案与卷轴换算对照。

#### 简化黄点与卷轴换算对照

提供低成本黄点方案与完整卷轴换算的对照，按精度需求选用。

> 为什么：低配机器可先跑简化版。

#### 附录：小地图黄点简化检测与卷轴换算对照

> 本章整理自 `小地图黄点检测逻辑.md` 与 `小地图显示不全情况的世界坐标转换伪代码.md`，属早期/简化实现，与第 2 章代码基线存在阈值差异（见第 14 章）。

*主题 `CH13` ｜ 溯源：合并文档#第13章、合并文档#13.3、ROOT_YELLOW:小地图黄点检测逻辑.md*

## 13.1 简化版黄点流程

严格黄：`[18,120,140]~[50,255,255]`；兜底亮黄：`[12,60,180]~[55,255,255]`（不使用宽松黄，避免漂到云/UI）。

#### 代码：简化版黄点流程

```text
屏幕截图 → 裁剪小地图区域 → HSV → 严格黄色 inRange → 开运算
→ connectedComponentsWithStats → 筛选(area>=3, w/h<=14, roundness>=0.4)
→ 打分 score = roundness*(V/255)*(S/255) → 取最高 → 亚像素质心
→ 兜底：亮黄色 (H12-55,S>=60,V>=180)
```
*主题 `CH13_1` ｜ 溯源：合并文档#13.1*

## 13.2 简化版坐标换算

#### 代码：简化版坐标换算

```text
屏幕像素 → 小地图画布像素 → 世界坐标
canvas_x = (sx - left - offset_x)/scale
canvas_y = (sy - top - offset_y)/scale
world_x = (canvas_x + scroll_offset_x)*scale_x - center_x
world_y = (canvas_y + scroll_offset_y)*scale_y - center_y
scale = min(region_w/canvas_w, region_h/canvas_h)   # aspect-fit
scale_x = width/canvas_width；scale_y = height/canvas_height
```
*主题 `CH13_2` ｜ 溯源：合并文档#13.2*

## 13.3 卷轴换算强制约束（与第 2 章一致）

1. 不得把 `miniMap.width/height` 当 canvas 图片尺寸。
2. 有 canvas 时从 Base64 PNG 解码得完整 canvas 宽高。
3. `inner_box` 是当前可视窗口，不等于完整 canvas。
4. 有卷轴时不能直接 `norm_x * miniMap.width`。
5. 正确顺序：黄点局部坐标 → 当前窗口局部 → 加卷轴偏移 → 完整 canvas → 乘世界/canvas 比例 → 减 center → 平台/绳梯吸附。
6. `offset_x==0` 合法，必须用 `matched_x/matched_y` 判定。
7. 记录 `offset_x/offset_y/match_score/match_reason` 便于复盘。

调试 CSV 记录：时间、黄点整数、归一化、raw 世界、吸附后坐标、`inner_box`、`offset_x/y`、模板分数、换算路径。

*主题 `CH13_3` ｜ 溯源：合并文档#13.3*

---

# 第 14 章 版本差异、冲突与文档-实现偏差清单

> 两套设计文档与代码基线冲突裁决。

#### 冲突裁决以代码基线为准

旧版独有内容标为历史/对照；参数冲突记录在 14.4 并给出运行时覆盖项。

> 为什么：避免两套文档各说各话。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 同一参数两套文档说法不一 | 旧版与代码基线未裁决 | 以代码基线为准，运行时覆盖项写入 14.4 对照表 |

*主题 `CH14` ｜ 溯源：合并文档#第14章、合并文档#14.4*

## 14.1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线）

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 输入驱动 | `InputDriver: DirectInput ScanCode / SendInput` | `焚绝_0921`（采用）：`Win32 ScanCode / PostMessage / SendInput`，自实现不依赖 pydirectinput；处理：采用新版 |
| 水平滤波 | `HorizontalMotionModel`（惯性积分/速度估计/量化校准） | `焚绝_0921`（采用）：`InputAwareHorizontalKalman`（输入感知/量化区间校准）为主输出；处理：采用新版；旧模型保留为并行对照 |
| Y 轴 | 进入运动模型 | `焚绝_0921`（采用）：保留 `raw_wy`，交给拓扑吸附，不进主 Kalman；处理：采用新版 |
| 断线重连 | 未在架构图 | `焚绝_0921`（采用）：新增 `ReconnectController`（F6 视觉重连/DPAPI）；处理：采用新版 |
| 拓扑缓存 | 未提及 | `焚绝_0921`（采用）：版本 2 JSON，含传送点/Canvas/标定样本，签名失效重建；处理：采用新版 |
| 传送门 | 未细分 type | `焚绝_0921`（采用）：拓扑绘 type 1/2，跨图只 type 2，type 0 出生点不绘；处理：采用新版 |
| 追踪缓冲 | 固定 `120ms`（`80~220ms`） | `焚绝_0921`（采用）：`tracker_buffer_ms` 控制，GUI `0~400ms`，默认 `120ms`；处理：采用新版 |
| 04/05 文档 | 约 229/302 行 | `焚绝_0921`（采用）：440/469 行，新增长落差、自然下落、字典序代价、六阶段下跳、输入驱动细节、重连状态机；处理：采用新版 |

*主题 `CH14_1` ｜ 溯源：合并文档#14.1*

## 14.2 散落文档与代码基线的阈值/表述差异

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 黄点 HSV | `[18,120,140]~[50,255,255]` + 兜底 `[12,60,180]` | 代码基线（第 2 章）：`[22,80,185]~[32,255,255]` + 连通域尺寸/评分；处理：以代码基线为准；简化版作附录 |
| 小地图区域 | 右上角 `(w-300,20,w-40,180)` | 代码基线（第 2 章）：左上角 ROI（宽 40%、高 35%）+ 自适应内框；处理：以代码基线为准 |
| 角色偏移 | 未明确 | 代码基线（第 2 章）：平台吸附 `-45px`；北斗内存 `feet_offset=56px`；处理：两处语义不同，按场景使用 |
| 输入延时 | 旧版称「每次按键固定随机 ±8ms」 | 代码基线（第 2 章）：**无**通用随机延时，时序由 MotionController/配置控制；处理：以新版为准 |

*主题 `CH14_2` ｜ 溯源：合并文档#14.2*

## 14.3 地图萃取文档-实现偏差（详见第 8.8 节）

1. `diff_report.json` 未落盘。
2. 「一键全量萃取」当前不可用（CLI 拦截 `--all`）。
3. 「无损保留既有 Canvas」措辞已废弃，改为 miniMap 同源成对三态。
4. 章节号已重排。
5. `config.json` 优先但不存在，GUI 走另一套 `get_client_status()`。
6. UI 文档缺「原始 Clean 底图」图层说明。
7. `.asset` 两套布局勿混（地图浮动 `count` vs 怪物固定 `count@104`）。

*主题 `CH14_3` ｜ 溯源：合并文档#14.3*

## 14.4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 角色类 `conf` | 未单列 | 群问答给出的实机值：`0.25 ~ 0.35`（先验高，允许遮挡）；处理：作为运行时覆盖项，怪物保持 `0.35~0.5` |
| 攻击框内缩 | 未明确 | 群问答给出的实机值：实测边界内缩 `10~20px`；处理：第 5、16.5 节均按此执行 |
| 路点容差 | `±3~5px` 级 | 群问答给出的实机值：平地 `±10~20px`，跨层入口 `±5~8px`；处理：平地放宽，入口收紧 |
| 爬绳对位死区 | 早期要求 `±2px` | 群问答给出的实机值：`±6~10px`，熔断后放到 `±12px`；处理：采用群问答值，避免左右乒乓 |
| 换层代价 | 字典序/距离为主 | 群问答给出的实机值：额外 `+0.5~1.0s` 心理惩罚；处理：作为 A* 权重可调项 |
| 拟人延迟 | 旧版「固定 ±8ms」 | 群问答给出的实机值：截断正态，按键重叠 `20~80ms`；处理：与 14.2 结论一致：不用固定随机 |
| 训练轮数 | 早期 `30~50`（快速验证） | 群问答给出的实机值：上机 `100~150`，`patience=20~30`；处理：两套口径并存：先 50 验证，再 100+ 早停 |
| 死亡帧 | 只当负样本 | 群问答给出的实机值：可单列 `mob_dead` 停手；处理：二选一：标 `mob_dead` 或当负样本，禁止标成 `mob` |
| 绝对坐标范围 | `0~65535` | 群问答给出的实机值：`0~32767`（部分盒子/固件）；处理：接入前读固件说明，不能混用 |

*主题 `CH14_4` ｜ 溯源：合并文档#14.4*

## 14.5 使用建议

- 复现优先级：第 1~6 章为运行时主链；第 7~8 章为增强/离线资产链；第 9~12 章为可选专项（AOE、测谎、双机监控、内存只读）。
- 所有「阈值」以 `config.json` 运行时覆盖值 > 代码默认值为准（文档给出的是代码默认值）。
- 涉及真机判定的改动，必须以真机数据验收，不以文档描述为准。

*主题 `CH14_5` ｜ 溯源：合并文档#14.5*

---

# 第 15 章 与现有代码/资源的对应关系及落地缺口

> 目录-章节映射、运行时缺口与建议主干。

#### 目录-章节映射与落地缺口

运行时主链在 无黄点.../src，网页标定在 player_localization，监控端为二进制；缺口含私有权重、WZ 资源、依赖冲突。

> 为什么：换项目复用时先确认资产与依赖是否齐全。

*主题 `CH15` ｜ 溯源：合并文档#第15章、合并文档#15.1*

## 15.1 目录 ↔ 子系统对应

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `无黄点的定位算法_no_minimap_with_101000000_assets/src/vision/*` | 第 2~4 章 | 说明：小地图定位、主视口、怪物后端、卷轴、梯绳对齐 |
| `.../src/engine/*` | 第 5~6 章 | 说明：platform_graph、combat_fsm、motion_controller、patrol、reconnect |
| `.../src/gui/*` | 第 1、6 章 | 说明：Tk 控制台、HUD、模板编辑器 |
| `.../no_minimap_lab/*` | 第 2 章（无黄点变体） | 说明：XFeat/SIFT 定位实验、coverage trial、标定 |
| `.../Map/*` | 第 8 章 | 说明：101000000 地图 IMG + Obj/tile 素材 |
| `player_localization_standalone_withguide/*` | 第 2 章（网页实验端） | 说明：浏览器定位/标定、Flask 服务 |
| `UnifiedMonitor_v1.2.4_win64/*` | 第 11 章 | 说明：已编译成品 + 加密 `.mxdm` 模型 + 内置运行时 |
| `冒险岛资源/*` | 第 3、4、9 章 | 说明：YOLO 模型、怪物精灵、地图包、HUD/血条、怪物名表 |
| `边缘检测/*` | 第 4 章（独立对照） | 说明：CPU/GPU 双门槛怪物检测脚本 |
| 根目录专项 md | 第 7~13 章 | 说明：梯绳、地图萃取、怪堆、测谎、SHM、北斗、黄点 |

*主题 `CH15_1` ｜ 溯源：合并文档#15.1*

## 15.2 运行时缺口（决定能否直接跑通）

1. **私有素材**：XFeat 权重 `xfeat.pt`（README 说明需联网下载）、角色名牌/服饰标定模板、OneOCR 二进制、FFmpeg。
2. **游戏客户端资源**：`Map/Mob/String` 等 WZ 资源需用户自备；仓库仅 101000000 一张完整地图素材。
3. **依赖版本冲突**：`无黄点.../requirements-source.txt`（opencv 5.0.0.93、numpy 2.3.5）与 `player_localization/requirements.txt`（opencv 4.12、numpy 2.2.6）不一致，需统一。
4. **启动路径硬编码**：`启动无小地图定位.cmd` 硬编码 `E:\Python\Python312\python.exe`。
5. **代码重复**：三套人物定位（`player_localization` / `player_localizer` / `no_minimap_lab`）、两套 map_resolver/tracker，需选定主干。
6. **成品化缺失**：尚无单文件绿色版打包脚本（PyInstaller/Nuitka）。
7. **UnifiedMonitor 仅二进制**：无源码、模型 `.mxdm` 加密，只能运行/替换模型，不能重新构建。

#### 代码-文档一致性核对（58 条 modules 的路径与符号）

核查口径：对 modules 表 58 条逐条做「路径存在 + 符号存在」双检；路径按仓库根目录解析（绝对路径原样使用），符号按 Python `ast` 顶层 `class`/`def`/赋值名精确匹配，目录与非 `.py` 目标只校验存在性。结果：**58 条路径全部存在（0 条缺失）**，34 条符号精确命中，4 条按路径放行（`wz_python_tool\wzpy` 与 `UnifiedMonitor_v1.2.4_win64`、`边缘检测` 为目录；`server.py` 的 `Flask Server` 非标识符），**20 条符号名与源码不符，已按实测改正**（下表「原符号 → 实测符号」）。

| 模块 | 原符号 | 实测符号 | 源码相对路径 |
| :--- | :--- | :--- | :--- |
| 性能计时 | PerformanceTiming | PerformanceTimingLog | `src/core/performance_timing.py` |
| 小地图画布 | MinimapCanvas | match_opaque_viewport | `player_localization_standalone_withguide/src/vision/minimap_canvas.py` |
| 世界坐标滤波 | WorldFilter | WorldCoordinateKalman | `src/vision/world_filter.py` |
| 怪物跟踪 | MultiScaleMonsterTracker | MonsterMultiTracker | `multi_scale_monster_tracker.py` |
| 世界巡逻 | WorldPatrol | WorldPatrolController | `src/engine/world_patrol.py` |
| 攻击技能 | AttackSkills | choose_skill_for_target | `src/engine/attack_skills.py` |
| 死亡恢复 | DeathRecovery | DeathRecoveryController | `src/engine/death_recovery.py` |
| 断线重连 | ReconnectFSM | ReconnectController | `src/engine/reconnect_fsm.py` |
| WZ 技能读取 | WzSkillReader | load_skill_hitbox | `src/vision/wz_skill_reader.py` |
| 测谎状态机 | MinigameStateMachine | LieDetectorStateMachine | `src/minigame/state_machine.py` |
| 测谎桥接 | MinigameBridge | MiniGameBridge | `src/minigame/bridge.py` |
| 测谎追踪 | RealtimeTracker | CausalShapeTracker | `src/minigame/realtime_tracker.py` |
| 测谎守卫追踪 | GuardedTracker | CausalShapeTracker | `src/minigame/guarded_tracker.py` |
| 测谎会话录制 | SessionRecorder | MiniGameSessionRecorder | `src/minigame/session_recorder.py` |
| 测谎结果框 | ResultDialog | ResultDialogDetector | `src/minigame/result_dialog.py` |
| GUI 控制台 | App | MapleBotGUI | `src/gui/app.py` |
| 日志快照 | LogSnapshot | save_log_snapshot | `src/gui/log_snapshot.py` |
| XFeat 后端 | XFeatBackend | XFeatIndex | `no_minimap_lab/xfeat_backend.py` |
| 覆盖率试验 | CoverageTrial | CoverageNavigator | `no_minimap_lab/coverage_trial.py` |
| 自动建图 | AutoMap | AutoMapReader | `player_localization_lab/auto_map.py` |

三条易错点：①上表 20 条全部是「符号名写错」，**不是文件搬走**——路径零缺失说明目录结构描述准确，错的只是正文里的类名；②`src/vision/world_filter.py` 内并列两个卡尔曼（`WorldCoordinateKalman` 与 `InputAwareHorizontalKalman`），旧符号 `WorldFilter` 把两者混成一个不存在的类；③`src/minigame/realtime_tracker.py` 只是再导出壳（`from .scale_tracker import CausalShapeTracker, TrackerConfig, TrackResult`），真正的实现与 `guarded_tracker.py` 同名同源，两行出现在索引里不代表两套实现。

*主题 `CH15_2` ｜ 溯源：合并文档#15.2*

## 15.3 建议主干

- **运行时主链**：以 `无黄点的定位算法.../src` 为唯一主干，合并 `player_localization` 的网页标定能力作为可选工具。
- **静态资产链**：`tools/`（离线子进程）负责 WZ/Unity 解析与拼图，运行时只读产物。
- **监控前端**：`UnifiedMonitor` 作为可选外部监控/双机方案，通过 LKVM v1 接收帧。
- **文档**：本文件为唯一总架构说明，旧两套文档与散落 md 作为历史/专项参考保留。

*主题 `CH15_3` ｜ 溯源：合并文档#15.3*

## 15.4 落地缺口补充（来自群问答）

1. **绝对坐标 HID**：若采用绝对鼠标模式，需要下位机固件支持绝对坐标描述符（CH9329 默认相对位移，需切模式或自行实现）。
2. **训练环境**：50 系 N 卡必须 `cu128`；Python 限 `3.10~3.12`，否则依赖安装失败。
3. **采集链路**：需固定 `MS2130 + YUY2 + 720p60`，并关闭 HDR/夜间模式；当前仓库无采集卡抽象层。
4. **模板库**：纯模板匹配路线需要 `assets/templates/mobs/*/meta.json` 与 PNG-32 素材，仓库尚未提供。
5. **地图指纹**：`FastMapRecognizer` 需要小地图标题 ROI 与各图 `.npz` 指纹，尚未离线生成。
6. **HUD 防污染**：PySide6 悬浮窗需在 `show()` 后调用 `SetWindowDisplayAffinity`，双机采集卡场景必须改为副机预览。

*主题 `CH15_4` ｜ 溯源：合并文档#15.4*

---

# 第 16 章 工程实践经验补充（群问答 11.26 ~ 12.6 提炼）

> 群问答 11.26~12.6 提炼的工程经验：控鼠路线、性能工程、训练规范、稳定化、战斗几何、仲裁、爬绳手册、拓扑执行。

*主题 `CH16` ｜ 溯源：合并文档#第16章*

## 16.1 双机鼠标控制的三条路线

> 绝对坐标 HID / 打板归零 / 视觉闭环，及小数残差与权限。

#### 三条控鼠路线按可靠性排序

硬件绝对坐标 HID > 打板归零+相对位移 > 视觉闭环；按是否有绝对鼠标固件与是否能读光标选择。

> 为什么：不同硬件能力差异大，选错会持续过冲。

#### 相对位移必须累加小数残差

每帧 dx/dy 的小数部分保留到下一帧再发，避免 int 截断造成低速微调卡顿。

> 为什么：低速贴合移动目标时尤其明显。

#### 模式切换必须 Release All

切模式、急停、小游戏结束都发一次全释放，防止左键或方向键卡住。

> 为什么：按键粘连会直接毁掉下一局。

#### HID 硬件不知道光标位置

标准鼠标只报相对位移；当前位置由控制端 GetCursorPos、采集卡视觉或归零盲推获得。绝对模式范围 0~65535 或 0~32767。

> 为什么：误以为硬件能回读坐标会导致闭环设计错误。

#### SendInput 受 UIPI 限制

网页本地直控本质是 SendInput 注入；游戏以管理员运行时控制端也必须管理员，检测严格的客户端应改硬件盒子/双机。

> 为什么：权限不足时表现为能移动但不能点击。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| HID 绝对坐标上限（CH9329 类） | 65535 | count | 0 ~ 65535 | 绝对鼠标报文归一化范围 |
| HID 绝对坐标上限（部分盒子） | 32767 | count | 0 ~ 32767 | KMBOX 等固件，接入前确认 |
| 打板归零偏移 | -5000,-5000 | px | — | 撞左上角建立原点 |
| 相对位移输出频率 | 60~125 | Hz | 60 ~ 125 | 与视觉帧率解耦 |
| 系统指针速度档位 | 6 | 档 | 6 ~ 6 | 打板归零方案固定档位 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 鼠标复杂图形命中率掉到 60% | 事后补救式追框、过冲 | 速度前馈 + 内圈软护栏 + 急弯收紧偏移；关系统指针加速 |

*主题 `T16_1` ｜ 溯源：合并文档#16.1、合并文档#16.13*

## 16.2 抓帧、ROI 与推理性能工程

> 最新帧、ROI 分级、耗时基准、采集卡与后端加速。

#### 抓帧只保留最新一帧

抓帧线程与推理线程分离，共享变量覆盖式保存或用 Queue(maxsize=1) 丢旧帧，禁止积压。

> 为什么：积压会让控制层消费几百毫秒前的画面。

#### ROI 分级与频率

小地图每帧(<1ms)；主画面 20~30FPS；血蓝 5~10FPS；Buff/弹窗/测谎哨兵 0.5~1s 或 5~10Hz。

> 为什么：所有区域同频是常见掉帧根因。

#### 720p 核心区裁剪再送 640

裁掉聊天框/技能栏/标题栏后缩放，推理耗时几乎不变但小目标更准、UI 误检更少；主画面 ROI 不宜越切越小。

> 为什么：过度裁剪会看不到远处怪。

#### 推理后端加速顺序

TensorRT FP16(2~4x) → ONNX CUDA/DirectML → 端到端无 NMS → DXGI/WGC 抓屏 → 降 imgsz → 提 conf。

> 为什么：同样模型换后端比换模型收益更大。

#### 耗时基准用于定位瓶颈

OpenCV 0.5~5ms；11n 独显 5~15ms；核显 15~35ms；测谎<35ms；超过 70ms 先查是否掉回 CPU。

> 为什么：没有基准就无法判断是模型还是抓帧问题。

#### 采集卡选型与色彩设置

MS2130+真 USB3.0，UVC 免驱，YUY2/NV12 无压缩，720p60；保持宽高比，关 HDR/夜间模式，Full 0-255。

> 为什么：MJPEG 压缩糊边缘，偏色会让测谎直接 IDLE。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 抓帧队列长度 | 1 | 帧 | 1 ~ 1 | 只保留最新帧 |
| 小地图 ROI 占屏比例 | 40%×35% | 比例 | — | 左上角截取范围 |
| 主画面识别帧率 | 20~30 | FPS | 20 ~ 30 | 打怪链路 |
| 血蓝条读取频率 | 5~10 | FPS | 5 ~ 10 | 固定 ROI 比色 |
| 哨兵抽检周期 | 0.5~1.0 | s | 0.5 ~ 1 | Buff/弹窗/断线/测谎 |
| OpenCV 单次耗时 | 0.5~5 | ms | 0.5 ~ 5 | 黄点/找色/小图标 |
| YOLO 11n 独显耗时 | 5~15 | ms | 5 ~ 15 | CUDA/TensorRT |
| YOLO 11n 核显耗时 | 15~35 | ms | 15 ~ 35 | DirectML |
| 测谎追踪耗时上限 | 35 | ms | ~ 35 | ≥25~30FPS |
| 端到端 conf | 0.35~0.45 | 概率 | 0.35 ~ 0.45 | 减少候选框与误报 |

#### 公式：推理计算量

```text
FLOPs ∝ imgsz^2
```
变量：imgsz

用途：640→480 约减半

#### 代码：最新帧抓取线程

```python
import threading

class LatestFrame:
    def __init__(self):
        self._frame = None
        self._lock = threading.Lock()

    def put(self, frame):
        with self._lock:
            self._frame = frame          # 覆盖旧帧，不排队

    def get(self):
        with self._lock:
            return self._frame
```
*用途：生产者只覆盖最新帧，消费者永远拿最新图*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 采集卡偏色/发灰 | MJPEG 高压缩；像素格式声明不一致；色彩范围/HDR | 改 720p YUY2；LKVM 头与实际流一致；Full 0-255 |

*主题 `T16_2` ｜ 溯源：合并文档#16.2、合并文档#16.2.1、合并文档#16.2.2、合并文档#16.2.3、合并文档#16.2.4、合并文档#2.3、合并文档#16.13*

## 16.3 YOLO 数据集与训练规范

> 类别分层、负样本、数据量、轮数、单图/分组模型。

#### 怪物统一合并为 mob 大类

只刷怪不认名字时把全部小怪合成 mob，类别少、容量集中、泛化更好；需要停手再加 mob_dead。

> 为什么：类别越多越容易互相干扰且后处理更慢。

#### 必学 4 类与可选类

player_left/right/hang + mob 为最小闭环；valuable_drop/meso/mob_dead 提升挂机智商；ladder/rope/portal/boss 按需。

> 为什么：按脚本真正消费的信息决定标签，避免无效标注。

#### 负样本决定误报率

纯背景空图 15%~20%，覆盖宠物（含挂绳）、NPC、路人、怪物卡片、死亡帧、技能特效遮挡。

> 为什么：没有负样本时背景花纹与路人会被大量误检。

#### 死亡帧的两种口径

能稳定标死亡动画就单列 mob_dead 立即停手；不想加类就当纯背景负样本。禁止把死亡帧标成 mob。

> 为什么：否则会持续鞭尸与空挥。

#### 训练参数基线

yolo11n 起步，imgsz 480/512 验证、640 常规、800~960 小目标；fliplr=0；50 系需 cu128；Python 3.10~3.12。

> 为什么：fliplr 会把左右朝向训反；旧 CUDA 报 no kernel image。

#### 数据量与轮数梯度

单图 1000~2500 张、正式 100~150 轮 patience 20~30；多图 3000~6000 张；稀有类至少 120~300 个框；微调 20~40 轮。

> 为什么：图少却硬拉两三百轮会在合成贴图上过拟合。

#### 单图专训/合训/分组模型

常驻一张图单图专训；2~6 张合训；十几张以上按练级阶段 2~4 张分组建模，脚本维护 map_id→模型路径热切换。

> 为什么：避免灾难性遗忘，也避免一个轻量模型装太多类。

#### 单模型通吃多图的排查顺序

先合并类别 → 补负样本与遮挡增强 → 升 n→s→m 并提 imgsz → 加动静过滤丢弃静止误检。

> 为什么：按成本从低到高逐级排查，避免直接上大模型。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 纯背景负样本占比 | 15%~20% | 比例 | 0.15 ~ 0.2 | 覆盖不同色调地图 |
| 空背景概率 empty_bg_prob | 0.08~0.12 | 概率 | 0.08 ~ 0.12 | 合成数据套件 |
| 单图数据量 | 1000~2500 | 张 | 1000 ~ 2500 | 1~2 种怪 + 主角 |
| 多图数据量 | 3000~6000 | 张 | 3000 ~ 6000 | 多地图 + 掉落 + 特效 |
| 稀有类最少实例 | 120~300 | 框 | 120 ~ 300 | 卷轴/爬绳姿态等 |
| 快速验证 epochs | 30~50 | 轮 | 30 ~ 50 | 先确认类别与尺寸 |
| 基线 epochs | 50~80 | 轮 | 50 ~ 80 | 套件合成数据 |
| 正式 epochs | 100~150 | 轮 | 100 ~ 150 | 上机稳定挂机 |
| 正式 patience | 20~30 | 轮 | 20 ~ 30 | 早停 |
| 微调 epochs | 20~40 | 轮 | 20 ~ 40 | 新时装/加 1~2 种怪 |
| 训练 imgsz | 480/640/800~960 | px | 480 ~ 960 | 按小目标数量选择 |
| fliplr | 0 | 开关 | 0 ~ 0 | 含左右朝向必须关闭 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 训练报 no kernel image | 50 系显卡 + 旧 CUDA | 安装 cu128 版本 PyTorch |
| 朝向训反 | 训练时左右翻转增强 | fliplr=0 |
| mAP50 高但 mAP50-95 低 | 框不紧、小目标糊、训练/实机缩放不一致 | 提 imgsz；核对窗口比例；补难例与负样本 |

*主题 `T16_3` ｜ 溯源：合并文档#16.3、合并文档#16.3.1、合并文档#16.3.5、合并文档#16.3.2、合并文档#16.3.3、合并文档#16.3.6、合并文档#16.3.7、合并文档#16.3.4、合并文档#12.2、合并文档#16.13*

## 16.4 识别稳定化：防飞、防抖、防 HUD 自污染

> PlayerGuard、One-Euro、残影、SetWindowDisplayAffinity。

#### PlayerGuard 三道门控

空间邻域选最近候选、单帧位移>100px 判误检、丢检沿用 0.25s；朝向按键优先，视觉需连续 3 帧一致。

> 为什么：怪多贴脸时模型会把怪/特效认成角色，攻击框满屏乱甩。

#### One-Euro 滤波按速度自适应

静止强滤波、高速放开阻尼，再叠加 15~25ms 速度前瞻；普通 EMA 在快速移动时会拖后。

> 为什么：框体跟随既要稳又要不延迟。

#### HUD 自污染导致框闪烁

悬浮窗被截进推理图→画框挡怪→模型认不出→框消失。必须在 show() 后调用 SetWindowDisplayAffinity(0x11)。

> 为什么：采集卡双机下该属性无效，只能副机单独预览。

#### 单帧漏检的残影与阈值

每个 track_id 保留 100~150ms 残影；conf 从 0.5 降到 0.30~0.35；密集同类怪 iou 提到 0.60~0.65 减少 NMS 互杀。

> 为什么：贴脸怪与特效遮挡时最有效。

#### 技能期位置冻结

派出攻击键后打 200~300ms 硬直标记，窗口内丢失沿用上帧坐标与朝向；超过 0.5s 才判真丢。

> 为什么：技能光效覆盖角色是丢框高发场景。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| PlayerGuard 单帧最大位移 | 100 | px | ~ 100 | 超过判误检 |
| PlayerGuard 丢检保持 | 0.25 | s | 0.25 ~ 0.25 | 短暂漏检沿用上帧 |
| 朝向防抖帧数 | 3 | 帧 | 3 ~ 3 | 纯视觉切换确认 |
| player 类 conf | 0.25~0.35 | 概率 | 0.25 ~ 0.35 | 先验高允许遮挡 |
| 框残影时长 | 100~150 | ms | 100 ~ 150 | 漏检不清框 |
| 密集怪 iou | 0.60~0.65 | 阈值 | 0.6 ~ 0.65 | 减少 NMS 互杀 |
| 技能期位置冻结 | 200~300 | ms | 200 ~ 300 | 攻击后硬直 |
| 判定真丢阈值 | 0.5 | s | 0.5 ~ 0.5 | 超过才判角色丢失 |

#### 公式：One-Euro alpha

```text
alpha = dt / (dt + tau), tau = 1/(2π*cutoff); cutoff = min_cutoff + beta*|dx_hat|
```
变量：dt,min_cutoff,beta

用途：框体滤波

#### 代码：PlayerGuard 防飞与朝向

```python
class PlayerGuard:
    def __init__(self, max_jump_px=100.0, lost_hold_sec=0.25):
        self.max_jump_px, self.lost_hold_sec = max_jump_px, lost_hold_sec
        self.last_foot, self.last_ts = None, 0.0
        self.facing, self._pending, self._streak = "right", None, 0

    def update(self, candidates, key_facing=None):
        now = time.perf_counter()
        chosen = None
        if candidates:
            if self.last_foot is None or now - self.last_ts > 0.6:
                chosen = max(candidates, key=lambda c: c.get("conf", 0.0))
            else:
                px, py = self.last_foot
                near = min(candidates, key=lambda c: math.hypot(c["foot"][0]-px, c["foot"][1]-py))
                if math.hypot(near["foot"][0]-px, near["foot"][1]-py) <= self.max_jump_px:
                    chosen = near
        if chosen:
            self.last_foot, self.last_ts = chosen["foot"], now
            self._set_facing(key_facing or chosen.get("facing", self.facing), key_facing is not None)
        elif key_facing:
            self._set_facing(key_facing, True)
        if self.last_foot and now - self.last_ts <= self.lost_hold_sec:
            return self.last_foot, self.facing
        return None, self.facing

    def _set_facing(self, f, immediate):
        if immediate or f == self.facing:
            self.facing, self._streak = f, 0
        elif f == self._pending:
            self._streak += 1
            if self._streak >= 3:
                self.facing, self._streak = f, 0
        else:
            self._pending, self._streak = f, 1
```
*用途：空间邻域门控 + 朝向按键优先 + 3 帧防抖*

#### 代码：One-Euro 滤波

```python
class OneEuroFilter:
    def __init__(self, min_cutoff=1.5, beta=0.05, d_cutoff=1.0):
        self.min_cutoff, self.beta, self.d_cutoff = min_cutoff, beta, d_cutoff
        self.x_prev = None
        self.dx_prev = 0.0
        self.t_prev = None

    @staticmethod
    def _alpha(dt, cutoff):
        tau = 1.0 / (2.0 * math.pi * cutoff)
        return dt / (dt + tau)

    def __call__(self, x, now=None):
        now = now or time.perf_counter()
        if self.t_prev is None:
            self.x_prev, self.t_prev = x, now
            return x, 0.0
        dt = max(1e-4, now - self.t_prev)
        dx = (x - self.x_prev) / dt
        dx_hat = self.dx_prev + self._alpha(dt, self.d_cutoff) * (dx - self.dx_prev)
        cutoff = self.min_cutoff + self.beta * abs(dx_hat)
        x_hat = self.x_prev + self._alpha(dt, cutoff) * (x - self.x_prev)
        self.x_prev, self.dx_prev, self.t_prev = x_hat, dx_hat, now
        return x_hat, dx_hat
```
*用途：静止强滤波、高速放开阻尼的框体平滑*

#### 代码：漏检残影

```python
class MobDisplaySmoother:
    def __init__(self, hold_sec=0.15):
        self.hold_sec, self._cache = hold_sec, {}

    def update_and_get(self, mobs):
        now = time.perf_counter()
        for m in mobs:
            if m.get("id") is not None:
                self._cache[m["id"]] = {"data": m, "ts": now}
        alive, expired = [], []
        for mid, item in list(self._cache.items()):
            if now - item["ts"] <= self.hold_sec:
                alive.append(item["data"])
            else:
                expired.append(mid)
        for mid in expired:
            del self._cache[mid]
        return alive
```
*用途：按 track_id 保留 150ms，避免框闪*

#### 代码：HUD 防截屏

```python
import ctypes
WDA_EXCLUDEFROMCAPTURE = 0x00000011   # Windows 10 2004+
ctypes.windll.user32.SetWindowDisplayAffinity(int(self.winId()), WDA_EXCLUDEFROMCAPTURE)
```
*用途：悬浮窗不被自己的截图/推理捕获*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 攻击框满屏乱甩 | 主角色误检；朝向视觉抖动 | PlayerGuard 空间门控 + 按键朝向优先 + 3 帧防抖 |
| 识别框一闪一灭 | HUD 被截进推理图；单帧漏检；conf 卡阈值 | show() 后防截屏隐藏；150ms 残影；conf 降到 0.35 |
| 贴脸怪漏检 | 名字牌/角色/特效遮挡；同类怪 NMS 互杀 | 降 conf、补遮挡样本、iou 提到 0.60~0.65 |
| 放技能就丢角色 | 光效覆盖 + 动作变形 | 攻击后 200~300ms 位置冻结；名字牌/黄点兜底；补高光样本 |

*主题 `T16_4` ｜ 溯源：合并文档#16.4、合并文档#16.4.1、合并文档#16.4.2、合并文档#16.4.3、合并文档#16.4.4、合并文档#16.13*

## 16.5 战斗几何：ATK / primary 双层攻击框

> 双层框、三区防撞、边缘钳制、远程盲区、投影锚点。

#### ATK/primary 双层框

ATK 前方 155/身后 30 用于索敌转身；primary 前方 115/身后 26 用于停步出手，比 ATK 内缩 25~40px。

> 为什么：单层框不是空挥就是贴脸撞怪。

#### 垂直范围按层高收紧

脚底上 65px、下 30~32px；多层吊桥/斜坡图必须收窄到约一个角色身高。

> 为什么：否则会隔层空挥。

#### 双阈值迟滞与目标粘性

新怪 conf>=0.45，已锁定目标后续>=0.22；漏检 120ms 用坐标外推维持；目标锁定后屏蔽新怪干扰。

> 为什么：避免目标在两个怪之间反复切换。

#### 贴身危险区立即刹停

怪进入水平 25~35px 立即 release_all_movement 并原地出刀/后跳，不再前冲。

> 为什么：继续前冲会穿过怪物或撞进怪堆。

#### 边缘钳制作用于脚底

活动范围限制人物脚底，stand_x 钳到 [min_x,max_x]；站在边界能摸到就打，摸不到才放弃。

> 为什么：直接按怪物坐标判断会误放弃边缘目标。

#### 远程弹道遮挡与贴脸盲区

限制 |Δy|<=25~30px；1.5~2s 无伤害判被挡改跳射/换位；盲区 60px 时撤退线设 90~110px。

> 为什么：远程职业最常见的空放原因。

#### 投影锚点用框底边中点

检测框中心投影会让怪浮空/陷地；取 (cx,y2) 再向下吸附 foothold，飞行怪除外。

> 为什么：这是“人准但怪偏”的常见原因。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| ATK 前向距离 | 155 | px | — | 索敌/转身 |
| ATK 后向距离 | 30 | px | — | 索敌/转身 |
| primary 前向距离 | 115 | px | — | 停步出手 |
| primary 后向距离 | 26 | px | — | 停步出手 |
| 攻击框上边界 | 65 | px | — | 相对脚底 |
| 攻击框下边界 | 30~32 | px | — | 相对脚底 |
| 贴身危险区 | 25~35 | px | 25 ~ 35 | 立即刹停 |
| 可出手距离区间 | 25~135 | px | 25 ~ 135 | 避免贴脸与边缘空挥 |
| 新目标 conf | 0.45 | 概率 | 0.45 ~ 0.45 | 入场阈值 |
| 已锁目标 conf | 0.22 | 概率 | 0.22 ~ 0.22 | 迟滞保留 |
| 漏检坐标外推 | 120 | ms | 120 ~ 120 | 维持锁定 |
| 远程垂直限制 | 25~30 | px | 25 ~ 30 | \|Δy\| 超过易被挡 |
| 弹道无伤害判定 | 1.5~2.0 | s | 1.5 ~ 2 | 改跳射/换位 |
| 远程撤退警戒线 | 90~110 | px | 90 ~ 110 | 盲区 60px 时 |

#### 代码：双层攻击框判定

```python
def calc_rect(foot, facing, front_x, back_x, up_y, down_y):
    px, py = foot
    x1, x2 = (px - back_x, px + front_x) if facing == "right" else (px - front_x, px + back_x)
    return int(x1), int(py - up_y), int(x2), int(py + down_y)

def in_zone(mob_box, mob_foot, zone):
    zx1, zy1, zx2, zy2 = zone
    mx1, my1, mx2, my2 = mob_box
    fx, fy = mob_foot
    if not (zy1 <= fy <= zy2):        # 垂直严格卡脚底，防跨层
        return False
    return (mx2 >= zx1 and mx1 <= zx2) or (zx1 <= fx <= zx2)
```
*用途：生成 ATK/primary 矩形并做脚底垂直校验*

*主题 `T16_5` ｜ 溯源：合并文档#16.5、合并文档#16.5.1、合并文档#16.5.2、合并文档#16.5.3、合并文档#16.5.4*

## 16.6 战斗 / 巡逻抢占式仲裁器

#### 战斗/巡逻抢占式仲裁

STOP→TURN→ATTACK→RECOVERY 四段原子序列，巡逻指令只能经仲裁器下发，战斗态直接丢弃。

> 为什么：解决转身被巡逻覆盖导致的原地抽搐。

#### 先刹停再转身

进入战斗先 release_all_movement 再转向，攻击后 0.2~0.25s 后摇内仍属战斗态。

> 为什么：带着惯性转向会漂移出攻击框。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 转身等待 | 80 | ms | 60 ~ 100 | TURN 状态 |
| 攻击按键保持 | 50 | ms | 40 ~ 70 | ATTACK 状态 |
| 后摇恢复 | 220 | ms | 200 ~ 250 | RECOVERY 状态 |
| 仲裁索敌范围 | 140×60 | px | — | 水平×垂直 |

#### 代码：战斗/巡逻仲裁核心

```python
class S(Enum):
    PATROL, STOP, TURN, ATTACK, RECOVERY = range(5)

def update(self, pos, facing, mobs, patrol_intent):
    now = time.time()
    if self.state == S.STOP:
        self.kc.release_all_movement()
        if facing != self.desired_facing:
            self.kc.tap_key(self.desired_facing, 0.03)
            self._go(S.TURN)
        else:
            self.kc.press_down("ctrl"); self._go(S.ATTACK)
        return
    if self.state == S.TURN:
        if now - self.t0 >= self.turn_wait or facing == self.desired_facing:
            self.kc.press_down("ctrl"); self._go(S.ATTACK)
        return
    if self.state == S.ATTACK:
        if now - self.t0 >= self.attack_hold:
            self.kc.release_key("ctrl"); self._go(S.RECOVERY)
        return
    if self.state == S.RECOVERY:
        if now - self.t0 >= self.recovery:
            self.locked_id, self.desired_facing = None, None
            self._go(S.PATROL)
        return
    target = self._select(*pos, mobs)
    if target is not None:
        self.locked_id = target["id"]
        self.desired_facing = "right" if target["foot"][0] > pos[0] else "left"
        self.kc.release_all_movement()   # 先刹停再转身
        self._go(S.STOP)
```
*用途：四段原子序列 + 目标粘性，节选状态推进部分*

*主题 `T16_6` ｜ 溯源：合并文档#16.6*

## 16.7 爬绳 / 梯子工程手册

> 对位死区、三种抓绳模式、到顶校验、延迟补偿。

#### 对位死区与脉冲

死区 ±6~10px；远距>35px 连续走，中距 15~35px 脉冲 60~90ms，近距 8~15px 脉冲 30~50ms，脉冲后等 100~160ms。

> 为什么：死抠 ±2px 会左右乒乓，连续脉冲会冲过头。

#### 三种抓绳模式

远距跑跳抓(>=70px)、近距微调+垂直跳抓(<70px)、短平台保守模式（禁跑跳与二段跳）。

> 为什么：用同一种抓法无法适配窄台与悬崖边。

#### 到顶三合一校验

player_climb 切回左右 + 高度进入平台范围 + 连续 100~150ms 不再上升；超时=绳长估算+1s。

> 为什么：只看固定 y 阈值会在绳顶挂住时误判。

#### 抓绳延迟补偿与锁定期

eff_x=wx+vx*obs_lag(0.115s)；到位先松左右再按 ↑ 跳；按跳后留 150ms 再判失败；多信号确认后锁 X。

> 为什么：按画面坐标到点才发键必定走过头。

#### 抓空熔断与拉黑

连续 2~3 次抓空或节点停留 2.5~3s，拉黑该边 15~30s 并立即重规划。

> 为什么：原地死磕会拖垮整条巡逻节奏。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 对位死区 | 6~10 | px | 6 ~ 10 | 绳下横向 |
| 远距阈值 | 70 | px | 35 ~ 70 | 跑跳/垂直跳分界 |
| 中距脉冲 | 60~90 | ms | 60 ~ 90 | 15~35px |
| 近距脉冲 | 30~50 | ms | 30 ~ 50 | 8~15px |
| 脉冲后刹停等待 | 100~160 | ms | 100 ~ 160 | 等惯性消失 |
| 微调熔断 | 0.6~0.8 | s | 0.6 ~ 0.8 | 或方向反转>=2 |
| 放宽容差 | 12 | px | 12 ~ 12 | 熔断后直接跳抓 |
| 起跳后按↑延迟 | 30~50 | ms | 30 ~ 50 | 垂直跳抓 |
| 起跳前停稳 | 120~150 | ms | 120 ~ 150 | 近距模式 |
| 到顶停滞确认 | 100~150 | ms | 100 ~ 150 | 连续不上升 |
| 到顶超时缓冲 | 1.0 | s | 1 ~ 1 | 绳长估算 + 缓冲 |
| 换手停顿 | 80~180 | ms | 80 ~ 180 | 到顶后按方向/攻击 |
| 上台视觉确认 | 120~220 | ms | 120 ~ 220 | 有怪时 |
| 爬绳冷却 | 0.3~0.5 | s | 0.3 ~ 0.5 | 防连环误吸 |
| obs_lag | 0.115 | s | 0.08 ~ 0.12 | 抓绳提前量 |
| 抓绳锁定期 | 150 | ms | 150 ~ 150 | 按跳后不判失败 |
| 抓绳横向判定 | 6~8 | px | 6 ~ 8 | 有效抓取宽度 |
| 失败边拉黑 | 15~30 | s | 15 ~ 30 | 连续 2~3 次失败 |

#### 公式：抓绳提前量

```text
eff_x = world_x + vx * obs_lag
```
变量：obs_lag≈0.115s

用途：到位判定

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 爬绳左右蹭、跳早跳晚 | 死区太小、未等刹停、拿小地图做精对位 | 死区 ±6~10px；脉冲后等 100~160ms；临门切主画面 1:1 |
| 抓上绳丢锁 | 抓绳过渡帧变形；局部 ROI 被跳跃甩出；身体遮挡 | 抓绳状态锁存 1~1.5s；ROI 上方放大 1.5~2 倍；绳轴只锁一次 |
| 短平台总掉下去 | 长按冲过头；追边缘怪 | 边界内缩 25~40px；脉冲步进；只站内侧；禁位移技能 |
| 对够不着的绳原地蹦迪 | 建图没卡跳抓极限；执行无失败熔断 | 按 H_max+手部偏移建边；连续 2~3 次失败拉黑 15~30s 重规划 |

*主题 `T16_7` ｜ 溯源：合并文档#16.7、合并文档#16.7.1、合并文档#16.7.2、合并文档#16.7.3、合并文档#16.7.5、合并文档#16.7.4、合并文档#16.13*

## 16.8 小地图精度上限与临门一脚切换

> 亚像素、双锚点、滚动补偿、错位四原因。

#### 亚像素质心与双锚点标定

用 M10/M00 保留小数压到 0.2~0.3px；用两个已知世界坐标参照物拟合 scale/offset，有 WZ 时直接用 miniMap.mag。

> 为什么：死套 ×16 会在右下角累积偏移。

#### 宏微分工：临门切主画面

平地赶路容差 ±25~40px；离目标 30~50px（小地图 2~3px）切主画面 1:1 对位，误差压到 ±3~5px。

> 为什么：小地图精度上限决定它只能做粗导航。

#### 一动就偏的四类原因

滚动未补偿、相机撞 VR 边界、黄点被传送门/NPC 污染、跳跃时 Y 吸附错层。

> 为什么：按“人物和怪是否一起偏”可快速分流。

#### 只怪偏=帧不同步或锚点错

人物点准而怪偏，多半是主画面与定位不同帧（80~120ms）或用了框中心投影。

> 为什么：先查同帧再查锚点。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 亚像素质心抖动 | 0.2~0.3 | px | 0.2 ~ 0.3 | 静态 |
| 平地赶路容差 | 25~40 | px | 25 ~ 40 | 小地图宏导航 |
| 临门切换距离 | 30~50 | px | 30 ~ 50 | 切主画面 1:1 |
| 主画面对位误差 | 3~5 | px | 3 ~ 5 | 切换后目标 |
| 滚动更新共识帧 | 2~3 | 帧 | 2 ~ 3 | 防滚动瞬间抖动 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 出生点准、跑远后整体平移 | 小地图滚动未补偿 | 与完整 Canvas 局部匹配求 scroll_x/scroll_y，2~3 帧共识 |
| 走到地图边缘怪物投影飘走 | 相机撞 VR 边界仍按人物居中反推 | cam=clamp(cam, VRLeft, VRRight-view_w) |
| 移动中人物点瞬移 | 黄点与传送门/NPC/队友点重合 | 上一帧附近限定搜索；单帧跳变超阈值丢弃 |
| 跳跃/过重叠平台后整体错层 | 1px≈16px 下 Y 吸附误切邻近平台 | 空中冻结吸附，落地 2~3 帧再结算 |

*主题 `T16_8` ｜ 溯源：合并文档#16.8、合并文档#16.8.1*

## 16.9 拓扑建模与寻路执行

> map_topology、位置感知代价、Hop 校验、防震荡。

#### 极简 map_topology.json

platforms 含 y/x_min/x_max/y_tol/no_patrol；edges 含 type/entry_x/dir/cost；平台边界内缩 2~3px。

> 为什么：结构化 JSON 让换图不改代码。

#### 规划只在事件触发

平台无怪 0.3~0.5s、落地校验不符、目标平台 1s 无怪+冷却 1.5~2s、脱困/避让/测谎结束。

> 为什么：每帧跑 A* 既慢又会左右横跳。

#### 路径锁存与原子动作

路径锁存+单调 idx 推进；平地可打断、跨层不可打断；赶路只打航线前方或贴脸怪。

> 为什么：每帧找最近路点会导致路线回退。

#### 位置感知代价与 Hop 校验

边上带 takeoff_x/land_x，代价含走到起跳点的时间；Hop 完成比对实际平台，不符立即重规划。

> 为什么：平台中心点建图会产生回头路，全局超时反应太慢。

#### 平走粘性锁与震荡检测

未跳跃且无垂直位移时锁平台；1.2s 内左右切换>=3 次或 0.5s 位移≈0 触发放宽/跳跃/重规划。

> 为什么：根治箱子边左右横跳与卡墙干等。

#### 二段跳三种按法

80~130ms 平跳跨宽沟；180~250ms 顶点斜跳吃高度；280~350ms 滞空远跳只往低处；窄台<80~100px 不建边。

> 为什么：同一种 delay 无法覆盖不同地形。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 平台 y_tol | 4~8 | px | 4 ~ 8 | 斜坡/台阶放宽 |
| 平台边界内缩 | 2~3 | px | 2 ~ 3 | 刹车余量 |
| 平地路点容差 | 10~20 | px | 10 ~ 20 | 路径推进 |
| 跨层入口容差 | 5~8 | px | 5 ~ 8 | 绳口/跳点 |
| 单步超时 | 3.5~4.0 | s | 3.5 ~ 4 | 强制松键重算 |
| 无位移判定 | 1.5~2.0 | s | 1.5 ~ 2 | 触发脱困 |
| 重规划冷却 | 1.5~2.0 | s | 1.5 ~ 2 | 防抖动重算 |
| 震荡切换次数 | 3 | 次 | 2 ~ 3 | 1~1.5s 内左右切换 |
| 卡墙判定 | 0.4~0.6 | s | 0.4 ~ 0.6 | 位移≈0 |
| 失败边重试 | 2~3 | 次 | 2 ~ 3 | 拉高 cost |
| 二段跳平跳 delay | 80~130 | ms | 80 ~ 130 | 跨宽沟 |
| 二段跳顶点 delay | 180~250 | ms | 180 ~ 250 | 吃高度 |
| 二段跳远跳 delay | 280~350 | ms | 280 ~ 350 | 往低处远台 |
| 二段跳最窄平台 | 80~100 | px | 80 ~ 100 | 更窄不建边 |

#### 代码：跳跃轨迹步进仿真

```python
def simulate_jump(x0, y0, vx, vy0=-555.0, g=2000.0, dt=0.016, flash_jump=False):
    traj, x, y, vy, t, fj = [], x0, y0, vy0, 0.0, False
    while t < 1.5:
        if flash_jump and not fj and t >= 0.12:
            vx = 520.0 if vx >= 0 else -520.0
            vy = min(vy, -150.0)
            fj = True
        x += vx * dt
        y += vy * dt
        vy += g * dt
        t += dt
        traj.append((x, y))
    return traj
```
*用途：支持二段跳的离散步进，用于建图可达性*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 换层后卡死或来回爬 | 漏写反向边；目标锁单怪 | 补 drop 反向边；A* 目标设平台/热点区；单步超时熔断 |
| 路过箱子必跳上去再下来 | 箱子被当必经节点；主平台被切碎 | 悬浮小台不切断主平台；起跳/下跳加 0.5~1.0s 惩罚 |
| 箱子边左右摇摆很久才重算 | Y 吸附无粘性 + 只有全局卡死超时 | 平走粘性锁；1.2s 内左右切换>=3 次立即重规划；0.5s 位移≈0 判卡墙 |

*主题 `T16_9` ｜ 溯源：合并文档#16.9、合并文档#16.9.1、合并文档#16.9.2、合并文档#16.9.4、合并文档#16.9.3、合并文档#16.13、合并文档#12.2*

## 16.10 换图识别的毫秒级方案

> 标题 ROI 灰度指纹 + 黑屏 + 邻接图优先。

#### 标题 ROI 灰度指纹识别

32×12 灰度指纹 + 平均绝对差匹配，0.1~0.3ms/次；黑屏触发、邻接图优先；指纹存 npz 启动秒加载。

> 为什么：OCR 50~150ms 无法每帧跑。

#### 识别失败必须挂起告警

全库不中时禁止在陌生图继续走位，先挂起/报警。

> 为什么：陌生图继续跑会直接卡死或掉图。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 指纹尺寸 | 32×12 | px | — | 标题 ROI 灰度 |
| 指纹匹配阈值 | 12 | 灰度差 | ~ 12 | 平均绝对差 |
| 强制识别窗口 | 0.3~1.5 | s | 0.3 ~ 1.5 | 过门/黑屏恢复 |

#### 代码：换图指纹识别

```python
class FastMapRecognizer:
    def __init__(self, title_roi, neighbors=None, diff_threshold=12.0):
        self.rx, self.ry, self.rw, self.rh = title_roi
        self.neighbors = neighbors or {}
        self.diff_threshold = diff_threshold
        self.features = {}
        self.current = None
        self._transition = False

    @staticmethod
    def _feat(roi):
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        return cv2.resize(gray, (32, 12), interpolation=cv2.INTER_AREA).astype(np.int16)

    def register(self, name, frame):
        self.features[name] = self._feat(
            frame[self.ry:self.ry+self.rh, self.rx:self.rx+self.rw])

    def _match(self, feat, names):
        best, best_diff = None, 999.0
        for n in names:
            ref = self.features.get(n)
            if ref is None:
                continue
            diff = float(np.mean(np.abs(feat - ref)))
            if diff < best_diff:
                best, best_diff = n, diff
            if diff < 3.0:
                break
        return (best, best_diff) if best_diff <= self.diff_threshold else (None, best_diff)

    def recognize(self, frame, force=False):
        if float(np.mean(frame[::32, ::32])) < 5.0:
            self._transition = True
            return self.current
        if not force and not self._transition and self.current:
            return self.current
        feat = self._feat(frame[self.ry:self.ry+self.rh, self.rx:self.rx+self.rw])
        priority = ([self.current] if self.current else []) + self.neighbors.get(self.current, [])
        hit, _ = self._match(feat, priority)
        if hit is None:
            hit, _ = self._match(feat, [m for m in self.features if m not in priority])
        if hit:
            self.current, self._transition = hit, False
        return self.current
```
*用途：小地图标题 32×12 灰度指纹，0.1~0.3ms*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 测谎不触发（IDLE） | 开关/区服子开关未开；边框被裁/遮挡；偏色；帧率不足 | 核对国服/国际服开关；保全边框；关 HDR/夜间模式；YUV 无损；>=20FPS |

*主题 `T16_10` ｜ 溯源：合并文档#16.10、合并文档#16.13*

## 16.11 拟人化参数体系

> HumanProfile/DelaySampler/RhythmEngine 与节奏痕迹。

#### 四层拟人结构

HumanProfile 管基准、DelaySampler 统一分布、RhythmEngine 管节奏、行为日志做校准闭环。

> 为什么：分散的 random.uniform 无法形成统一手感。

#### 按键时序细节

单键驻留 50~120ms 截断正态；复合键重叠 20~80ms；反向换向间隙 20~70ms；松方向到攻击 50~140ms。

> 为什么：固定值与串行按键最容易被看出机械感。

#### 宏观节奏与痕迹

专注/平稳/摸鱼三档 tempo 0.85~1.35；安全点短停顿 0.8~3.5s；长间歇 15~60s；路线与休息点定期轮换。

> 为什么：长时间同路线同停顿会形成明显脚本痕迹。

#### 反钓鱼拾取

只捡自己刚杀的怪附近 0.2~1.0s 的掉落；扑空拉黑 ±100px/60s；1~2 分钟内扑空 2 次停拾取。

> 为什么：避免被诱饵引走或反复空捡。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 单键驻留 | 50~120 | ms | 50 ~ 120 | 截断正态 |
| 复合键重叠 | 20~80 | ms | 20 ~ 80 | 前键未松后键已下 |
| 反向换向间隙 | 20~70 | ms | 20 ~ 70 | 左右切换 |
| 技能 CD 抖动 | 50~200 | ms | 50 ~ 200 | 转好不秒按 |
| 松方向到攻击 | 50~140 | ms | 50 ~ 140 | 手指切换 |
| tempo_scale 范围 | 0.85~1.35 | 倍率 | 0.85 ~ 1.35 | 专注→摸鱼 |
| 短停顿 | 0.8~3.5 | s | 0.8 ~ 3.5 | 安全点 |
| 长间歇 | 15~60 | s | 15 ~ 60 | 每 25~50 分钟 |
| 疲劳延迟上浮 | 5%~8% | 比例 | 0.05 ~ 0.08 | 连续 1~2 小时 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 长时间挂机动作太机械 | 固定延迟、固定路线、固定休息点 | 截断正态+按键重叠；路线/停留点轮换；三档 tempo |

*主题 `T16_11` ｜ 溯源：合并文档#16.11、合并文档#16.11.1、合并文档#16.11.2、合并文档#16.11.3*

## 16.12 双机整合与安全边界

> 一帧多用、HID 单调度、强互斥、看门狗与急停。

#### 一帧多用与 HID 单调度

只开一个抓帧线程产出 full_frame；HID 发送统一收口，下位机新包覆盖旧包不排队。

> 为什么：两个程序抢采集卡会断流，排队会造成延迟累积。

#### 强互斥与坐标还原

测谎确认后挂起打怪并 Release All，结束稳定 0.5~1s 交还；局部 ROI 坐标必须加回 roi_x/roi_y。

> 为什么：否则测谎与打怪互相抢键、点击偏移。

#### 看门狗与急停

断流/黑屏/单局超时立即停输出；保留 F7 或硬件微动开关一键切断；每局记录坐标、耗时、命中率。

> 为什么：无人值守必须能在异常时自动停手。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 测谎结束恢复等待 | 0.5~1.0 | s | 0.5 ~ 1 | 交还打怪 |
| 看门狗无位移 | 1.5~2.0 | s | 1.5 ~ 2 | 脱困/告警 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 测谎与打怪互相抢键 | 无强互斥与 Release All | 测谎确认后挂起打怪；结束稳定 0.5~1s 再交还 |

*主题 `T16_12` ｜ 溯源：合并文档#16.12*

## 16.13 故障排查速查表

> 症状→根因→处置的运行时排错表。

#### 罚站与慢半拍的线程根因

切状态同步等 YOLO、抓帧积压消费旧帧、sleep 阻塞、推理与按键绑死。

> 为什么：先从线程与帧新鲜度查，不要先调参数。

#### 路点左右横跳

到位阈值过小+惯性过冲、每帧重算 A*、最近节点切换。改为平地容差 10~20px、路径锁存、冷却重算。

> 为什么：横跳通常不是识别问题而是执行器问题。

#### 框闪烁与贴脸漏检

HUD 自污染、单帧漏检、conf 卡阈值；贴脸时名字牌遮挡与 NMS 互杀。

> 为什么：先排 HUD 再降 conf、补遮挡样本、调 iou。

#### 测谎 IDLE 的检查顺序

开关/区服子开关→边框是否被裁或遮挡→是否偏色（HDR/夜间模式/压缩）→帧率是否>=20FPS。

> 为什么：多数 IDLE 不是算法问题是采集与开关。

#### WZ 读取失败

目录层级选错、分包/魔改加密、文件被客户端占用、资源不全。

> 为什么：选含 Map/Mob/Character/Item.wz 的目录并关客户端。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 打完怪切巡逻原地罚站 | 控制线程同步等 YOLO；切状态空窗太长 | 视觉/控制双线程；攻击结束立即切巡逻，不加 sleep、不等 3~5 帧 |
| 人物动作迟钝、慢半拍 | 抓帧积压消费旧帧；sleep 阻塞；推理与按键绑死 | 只留最新帧；改时间戳状态机；推理降耗时/解耦 |
| 角色在路点左右横跳 | 到位阈值 ±2px + 惯性过冲；每帧重算 A*；最近节点切换 | 平地容差 10~20px；路径锁存+冷却重算；单调 idx 推进 |

*主题 `T16_13` ｜ 溯源：合并文档#16.13*

## 16.14 纯 OpenCV 模板匹配备选路线

> Alpha mask、模板库结构、抽帧与灰度化。

#### 模板匹配只适合静态目标

动态怪物动作帧×朝向×多尺度会把单帧拖到 130~260ms；适合固定 UI、地标、绳结与无 GPU 环境。

> 为什么：选型要先看目标是否高频变形。

#### Alpha mask 与关键帧抽稀

PNG-32 带透明通道，TM_CCORR_NORMED+mask 忽略透明像素；每种怪只留 2~3 个稳定姿态，左右动态翻转。

> 为什么：全动画帧入库会让粗搜不可用。

#### 受击闪白需状态机兜底

分数会瞬间掉到 0.4 以下，仍需 100~200ms 短时跟踪；模板优先从 WZ 解包获取 Alpha 与 origin。

> 为什么：只看单帧分数会疯狂丢目标。

#### 代码：Alpha 掩模模板匹配

```python
def match_with_alpha(scene, tpl_bgr, tpl_alpha, threshold=0.82):
    res = cv2.matchTemplate(scene, tpl_bgr, cv2.TM_CCORR_NORMED, mask=tpl_alpha)
    ys, xs = np.where(res >= threshold)
    return list(zip(xs.tolist(), ys.tolist()))
```
*用途：PNG-32 透明通道忽略背景*

*主题 `T16_14` ｜ 溯源：合并文档#16.14*

## 16.15 建图几何与物理可达性公式

> H_max、t_land、四类边判据、exit_y 与边权。

#### 建图公式离线跑

H_max=v_y0²/2g≈77px、t_peak≈0.28s、t_land 取下落正根；全部用于离线生成边，不进主循环。

> 为什么：在线解抛物线会浪费帧预算。

#### 四类边判据

平台→平台看顶点高度与最大跨距；平台→绳看 dy 是否在站立/跳抓极限内；绳→绳/绳→台反算 exit_y 交集。

> 为什么：凭感觉连边会生成大量不可达边。

#### 真实耗时边权

平走 距离/vx；爬绳 距离/vclimb+0.25s；跳抓 (t_align+t_land)*1.25；绳横跳 *1.5~1.8。

> 为什么：按步数计权会选跨半张图的路。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| v_x | 125~175 | px/s | 125 ~ 175 | 100% 移速按 125 |
| v_rope_x | 105~125 | px/s | 105 ~ 125 | 绳上无助跑横跳 |
| v_y0 | -555 | px/s | -555 ~ -555 | 起跳初速 |
| g | 2000 | px/s² | 2000 ~ 2000 | 重力 |
| v_climb | 100~120 | px/s | 100 ~ 120 | 爬绳速度 |
| H_max | 77 | px | 77 ~ 95 | 100%~123% 跳跃力 |
| t_peak | 0.28 | s | — | 到最高点 |
| 跳跃垂直安全余量 | 8~12 | px | 8 ~ 12 | 顶点高出目标台面 |
| 跳跃水平安全余量 | 10 | px | 10 ~ 10 | 最大跨距内缩 |
| 站立抓绳高度 | 15~25 | px | 15 ~ 25 | dy 直接按↑ |
| 手部抓绳偏移 | 25~35 | px | 25 ~ 35 | 相对脚底 |
| 绳上横跳极限 | 130~170 | px | 130 ~ 170 | 需实测标定 |
| 绳跳安全段内缩 | 10~15 | px | 10 ~ 15 | R.y1/y2 两端 |
| max_drop_dy | 250~350 | px | 250 ~ 350 | 超高图下跳限制 |

#### 公式：最大跳高

```text
H_max = v_y0^2 / (2g)
```
变量：v_y0=-555,g=2000

用途：约 77px

#### 公式：到顶点时间

```text
t_peak = |v_y0| / g
```
变量：v_y0,g

用途：约 0.28s

#### 公式：飞行位移

```text
Δx=v_x*t; Δy=v_y0*t+0.5*g*t^2
```
变量：v_x,v_y0,g,t

用途：抛物线预测

#### 公式：落地时间

```text
t_land = (-v_y0 + sqrt(v_y0^2 + 2g*ΔY)) / g
```
变量：ΔY=目标Y-起跳Y

用途：取正根

#### 公式：起跳可达条件

```text
-ΔY <= H_max - δ_y 且 |Δx| <= v_x*t_land - δ_x
```
变量：δ_y=8~12,δ_x=10

用途：生成跳台边

#### 公式：抓绳高度判据

```text
dy = takeoff_y - R.y2；站立 dy<=15~25；跳抓 dy<=H_max+手部偏移-安全余量
```
变量：takeoff_y=R 下方真实地面

用途：生成 CLIMB_ON

#### 公式：绳跳绳 exit_y 区间

```text
y_min=max(R1.y1+10, R2.y1+15-Δy_fly); y_max=min(R1.y2-10, R2.y2-15-Δy_fly)
```
变量：Δy_fly 由 t_fly=dx/v_rope_x 得

用途：y_min<=y_max 时取中点

#### 公式：绳到台高度上界

```text
t_fly>=t_peak: y_exit<=y_land-8-Δy_fly；否则 y_exit<=y_land-8+H_max
```
变量：t_fly,t_peak

用途：生成 ROPE_TO_PLATFORM

#### 公式：绳到台高度下界

```text
y_exit >= y_land - (v_y0*t_far + 0.5*g*t_far^2)
```
变量：t_far=|x_far-R.x|/v_rope_x

用途：防止落过头

#### 公式：边权-平走

```text
cost = |x2-x1| / v_x * 1.0
```
变量：v_x

用途：Dijkstra

#### 公式：边权-爬绳

```text
cost = |y_end-y_start| / v_climb + 0.25
```
变量：v_climb

用途：含对位时间

#### 公式：边权-跳抓/跳台

```text
cost = (t_align + t_land) * 1.25
```
变量：t_align,t_land

用途：风险系数

#### 公式：边权-绳横跳

```text
cost = (t_climb_to_exit + t_fly) * 1.5~1.8
```
变量：t_climb,t_fly

用途：高风险惩罚

*主题 `T16_15` ｜ 溯源：合并文档#16.15、合并文档#16.15.1、合并文档#16.15.3、合并文档#16.15.4、合并文档#16.16*

## 16.16 超高垂直地图专项

> scroll_y、VR 钳位、max_drop_dy、长绳超时、从上往下。

#### 超高图必须补偿 scroll_y

与完整底图在上一帧偏移附近 1px 步长局部匹配，更新前 2~3 帧共识；cam_y 按 VRTop/VRBottom 钳位。

> 为什么：纵向滚动未补偿会让 wy 瞬间错位。

#### 限制落差与补齐电梯

max_drop_dy 250~350px 并对大落差加惩罚；扫 tm==当前地图的成对传送门建 PORTAL 边。

> 为什么：无限下跳会从顶层摔回一楼。

#### 长绳动态超时与从上往下

超时=绳长/爬速+3s，wy 持续减小就不判卡死；路线优先传送到顶再逐层下打。

> 为什么：写死 3~4s 会在长绳半途松手。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 超长绳爬到一半松手 | 写死 3~4s 超时 | 超时=绳长/爬速+3s；wy 持续减小不判卡死 |
| 从顶层自由落体摔回一楼 | 无限制生成下跳边 | max_drop_dy 250~350px；大落差加高风险惩罚 |

*主题 `T16_16` ｜ 溯源：合并文档#16.16*

## 16.17 角色变换与换装鲁棒性

> 定位解耦、朝向滞回、多外观混训、名字框锚点。

#### 定位与外观解耦

世界坐标走小地图黄点，主画面只负责朝向/爬绳/辅助校准；换装骑宠不影响跑图。

> 为什么：只靠主画面外观定位会在换装或特效时失效。

#### 朝向滞回与多外观混训

漏检时用最近按键+位移速度推朝向；合成数据混入多套时装/职业/宠物，保持三方向分类且 fliplr=0。

> 为什么：单一外观模型遇到换装会掉召回。

#### 免训练锚点：脚底名字框

识别角色脚底固定样式名字黑框/公会名片，配合局部窗口排除怪名与队友名。

> 为什么：不想频繁重训时的省事方案。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 换时装/骑宠后漏检 | 模型只认单一外观 | 定位走小地图；多外观混训；名字框锚点；旧模型微调 20~40 轮 |

*主题 `T16_17` ｜ 溯源：合并文档#16.17*

## 16.18 WZ 解包与纯视觉小地图地形提取

> HaRepacker/WzComparerR2/MapleLib 与 OpenCV 四步。

#### WZ 导出工具分工

HaRepacker 导 JSON/XML 与小地图 PNG；WzComparerR2 预览拼接；MapleLib 批量导出轻量 JSON。

> 为什么：YOLO 套件不提供地形导出，工具要分工。

#### 只需保留 5 块数据

foothold、ladderRope、portal、miniMap、info(VR 边界)；其余全部丢弃。

> 为什么：全量数据体积大且运行时用不到。

#### 无数据时 OpenCV 粗提取

多帧中值去动态图标 → Sobel Y + 5×1 闭运算 + HoughLinesP 提平台；1×5 开运算提竖绳；scale=2^mag，X 加 0.5 格中心。

> 为什么：小地图 1px≈16px，硬抠误差大，只作辅助。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| WZ_YOLO_Generator 读不到 Map.wz | 目录层级选错；分包/魔改加密端；文件被占用；资源不全 | 选含 Map/Mob/Character/Item.wz 的目录；关客户端；全英文短路径 |

*主题 `T16_18` ｜ 溯源：合并文档#16.18、合并文档#16.18.1、合并文档#16.18.2、合并文档#16.13*

## 16.19 独立地图构建 + 抓绳校准工具

> 三件套输出与四模块、两阶段验收。

#### 建图工具三件套输出

map_graph.json（拓扑与边）、map_override.json（人工补丁）、physics_profile.json（标定参数）。

> 为什么：主脚本只读成品包，换图不改代码。

#### 四个模块与两阶段验收

几何清洗/可视化编辑/物理标定/失败回放；先离线建图可视化，再实机标定与单绳靶场。

> 为什么：一次性全写会把建图与手感问题混在一起。

#### 实机靶场复用主脚本动作层

标定工具复用 CharacterActions/GPS，避免工具测得准、主脚本跑起来又偏。

> 为什么：两套按键逻辑手感不同会让标定失效。

*主题 `T16_19` ｜ 溯源：合并文档#16.19*

## 16.20 路径收益规划与落点重寻路

> 反向路由表、顺路折扣、Top-K、两步前瞻、巡逻环路。

#### 落错台本地重寻路

actual_plat != expected_plat 但原终点怪还在时，直接本地跑 (actual, goal) Dijkstra（<7ms），不惊动后台重选怪。

> 为什么：落错台是常态，每次都全量重选会造成 0.33s 顿挫。

#### 反向最短路路由表

后台选定 goal 时从 goal 反向跑一次全图 Dijkstra，生成 next_edge[platform_id]；之后被撞飞到任何台子都 O(1) 查表。

> 为什么：goal 在清完这波怪前固定，没必要每次落地都重算。

#### 后台选怪触发三条件

原终点怪清空/收益不划算、同目标连续落错 2~3 次、正常到达清完；后台异步预计算备选下一站。

> 为什么：收紧触发条件后主控循环不再干等。

#### 通信只传轻量状态包

主程序与后台各自持有只读拓扑，跨进程只传 map_id + player_pos + current_plat_id + 简略怪列表。

> 为什么：打包整帧图像/整张地图是顿挫主因。

#### 顺路怪折扣必须保证边权为正

Cost' = max(0.05, Time + HopPenalty - β·MobValue(v))；刚打空/已走过平台折扣清零。

> 为什么：Dijkstra 遇非正权会算错或死循环。

#### Top-K 候选按总收益重排

先纯耗时求最短路，再临时惩罚空平台重跑凑 2~4 条候选，按 ΣMobValue/(跑路+清怪耗时) 挑最高。

> 为什么：不改边权也能选到「顺路又有怪」的路线。

#### 两步前瞻避开孤岛

枚举 当前→P1→P2 两步组合按总收益/总耗时打分，只执行第一步，到达后重算。

> 为什么：单步贪心容易冲进出去要爬多根绳的死角。

#### 巡逻环路加动态跳点

预建单向大环路，前方平台怪<2 只直接跳过，当前台怪密则驻留清完。

> 为什么：纯贪心会在两个刷怪点间反复横跳。

#### 纯赶路关掉怪物折扣

赶路只留边耗时+换台/窄台惩罚；长途向下把上跳惩罚给重、下跳走落给轻。

> 为什么：带折扣会让赶路途中被旁边的怪吸偏。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 本地重寻路耗时 | <7 | ms | ~ 7 | 落错台本地 Dijkstra |
| 落错台换目标阈值 | 2~3 | 次 | 2 ~ 3 | 同目标连续落错才重选怪 |
| HopPenalty | 0.25~0.5 | s | 0.25 ~ 0.5 | 每次换台惩罚 |
| 边权下限 | 0.05 | s | 0.05 ~ 0.05 | max 保底防非正权 |
| Top-K 候选数 | 2~4 | 条 | 2 ~ 4 | 按 PathScore 重排 |
| 接力跳范围 | 1~2 | 跳 | 1 ~ 2 | 碎台图就近吃怪 |
| 环路跳点怪数阈值 | 2 | 只 | ~ 2 | 前方平台少于此数直接跳过 |

#### 公式：顺路折扣边权

```text
Cost'(u→v) = max(0.05, Time(u→v) + HopPenalty - β·MobValue(v))
```
变量：HopPenalty=0.25~0.5s

用途：有怪平台边权变便宜

#### 公式：路径收益分

```text
PathScore = Σ MobValue(p) / (总跑路耗时 + 顺路清怪耗时)
```
变量：p 为路线途经平台

用途：Top-K 候选重排

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 寻路绕过有怪平台专走空碎台 | 选终点与寻路拆开；边权不知怪分布 | 边权加 MobValue 折扣（保证正权）或 Top-K 按 PathScore 重排 |
| 落错台就卡顿 0.33 秒 | 每次都全量重选怪并打包整张图 | 本地 Dijkstra 或反向路由表 O(1) 查表；通信只传轻量状态包 |

*主题 `T16_20` ｜ 溯源：合并文档#16.20、合并文档#16.20.1、合并文档#16.20.2、合并文档#16.20.3*

## 16.21 动作耗时与边权精算

> 下落两段公式、瞬移/爬绳/下跳惩罚、climb_speed 实测。

#### 下落时间两段公式

Δy<=112px 用 sqrt(2Δy/g)；更高用 t=0.335+(Δy-112)/670（max_fall_speed≈670px/s）。

> 为什么：统一固定秒数会让高台下落边权严重失真。

#### 瞬移成本三件套

tp_cost = tp_lock + settle_wait + soft_penalty；视觉方案 settle_wait 0.35~0.45s，内存读取可砍掉。

> 为什么：瞬移不是 0 秒，漏算硬直会连环吞键。

#### 连续瞬移必须等落地或 CD

要么把上一跳硬直+坐标等待 0.4~0.6s 全额计入再叠 0.3~0.5s，要么只允许落地/CD 转好后接下一次。

> 为什么：空中连瞬容易吞键或瞬歪。

#### 爬绳成本公式

climb_cost = grab_overhead + |Δy|/climb_speed + exit_settle + soft_penalty；难抓悬空短绳软惩罚 +0.5~1.0s。

> 为什么：让寻路在「爬绳 vs 跳/瞬移」间做真实权衡。

#### climb_speed 必须实测

取长绳中段（避开首尾各 0.2s）的 Δy_mid/Δt；经典服 90~120px/s，改速私服可达 200~400。

> 为什么：写死常数会让整张图的爬绳权重失真。

#### 下跳与走落分开计权

JUMP_DROP = 前摇 0.15~0.25 + t_fall + 落地 0.1~0.2 + 软惩罚 0.3~0.5；WALK_DROP 软惩罚 0.2~0.4。

> 为什么：下跳有组合键开销，走落没有，混算会选错边。

#### 边权单位统一秒

若图用像素距离计权，按 0.5s × 125px/s ≈ 60~80px 折算；惩罚别设 +3~5s。

> 为什么：单位不统一是最常见的调参事故。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| max_fall_speed | 670 | px/s | 670 ~ 670 | 下落限速 |
| 达到限速落差 | 112 | px | 112 ~ 112 | 约 0.335s |
| tp_lock（视觉） | 0.30~0.50 | s | 0.3 ~ 0.5 | 瞬移硬直/CD |
| settle_wait（视觉） | 0.35~0.45 | s | 0.35 ~ 0.45 | 等坐标追上；内存版砍掉 |
| 瞬移软惩罚 | 0.2~0.5 | s | 0.2 ~ 0.5 | 防撞墙 |
| 连瞬额外惩罚 | 0.3~0.5 | s | 0.3 ~ 0.5 | 叠加在硬直+等待上 |
| grab_overhead 地面（视觉） | 0.2~0.3 | s | 0.2 ~ 0.3 | 内存版 0.05~0.15 |
| grab_overhead 悬空跳抓 | 0.4~0.6 | s | 0.4 ~ 0.6 | 含滞空与 150ms 确认 |
| exit_settle | 0.1 | s | 0.1 ~ 0.1 | 出顶站稳 |
| 爬绳软惩罚（快绳） | 0.1~0.2 | s | 0.1 ~ 0.2 | 稳定快绳 |
| 爬绳软惩罚（悬空短绳） | 0.5~1.0 | s | 0.5 ~ 1 | 难抓易摔 |
| climb_speed（经典服） | 90~120 | px/s | 90 ~ 120 | 改速私服 200~400 |
| 下跳组合键前摇 | 0.15~0.25 | s | 0.15 ~ 0.25 | 下 40~60ms + 跳 50~80ms |
| 下跳落地稳姿 | 0.1~0.2 | s | 0.1 ~ 0.2 | 消惯性/确认落台 |
| 下跳软惩罚（宽台） | 0.3~0.5 | s | 0.3 ~ 0.5 | 防频繁乱跳 |
| 下跳软惩罚（窄台/深坑） | 0.5~1.0 | s | 0.5 ~ 1 | 叠加 |
| 走落软惩罚 | 0.2~0.4 | s | 0.2 ~ 0.4 | WALK_DROP |

#### 公式：下落时间（限速段）

```text
t_fall = 0.335 + (Δy - 112) / 670
```
变量：Δy>112px 时

用途：下跳边权

#### 公式：瞬移成本

```text
tp_cost = tp_lock + settle_wait + soft_penalty
```
变量：内存读取可砍 settle_wait

用途：TELEPORT 边权

#### 公式：爬绳成本

```text
climb_cost = grab_overhead + |Δy|/climb_speed + exit_settle + soft_penalty
```
变量：climb_speed 实测

用途：CLIMB 边权

#### 公式：下跳成本

```text
JUMP_DROP = 前摇(0.15~0.25) + t_fall + 落地(0.1~0.2) + 软惩罚(0.3~0.5)
```
变量：窄台再叠 0.5~1.0

用途：JUMP_DROP 边权

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 高台下落边权明显偏短 | 全程按自由落体算 | Δy>112px 用 t=0.335+(Δy-112)/670 |

*主题 `T16_21` ｜ 溯源：合并文档#16.21、合并文档#16.21.1、合并文档#16.21.2、合并文档#16.21.3、合并文档#16.21.4*

## 16.22 抓绳执行器补强与断层跨越

> 跨线检测、连败自适应、多重上绳边、平台合并、下跳内缩。

#### 跨线检测替代点窗口

上一帧 eff_wx 在 rope.x 一侧、本帧靠近或越过即触发；触发后松左右按住上 250~400ms。

> 为什么：点窗口会被高速跑跳一帧跨过，一次都不触发。

#### 落地即重规划

起跳缓冲 250~300ms 后检测到已落回平台立即判失败，零等待原地重算，不等固定 1.5~2s 超时。

> 为什么：固定超时是「抓空后原地傻站」的根因。

#### 连败两次换策略

同一根绳连续 2 次失败退后 20~30px 重助跑或切站桩/跑跳模式；仍失败给边加权重绕路。

> 为什么：用同样站位时机硬跳只会连败。

#### 站桩与跑跳边共存

同一 (平台,绳子) 允许多重边：takeoff_x=rope.x 站桩边 + 左右两侧跑跳边；选路按当前 wx 与助跑空间动态挑。

> 为什么：按 (u,v) 去重会把其中一种覆盖掉。

#### 登顶衔接去发呆

eff_wy 预判登顶立即松上；砍掉固定 sleep 与强制 release_all；退出 CLIMB 帧解除 X 锚定；松上到按左右留 40~110ms。

> 为什么：爬绳上台没有落地硬直，等站稳纯属浪费。

#### 平台合并与不断键

prev/next 首尾相连的 foothold 合并成逻辑平台；WALK 边结束时若下一条仍同向平走则保持按键不松。

> 为什么：接缝处切边松键是平地卡顿的来源。

#### 离地防抖窗口

加 150~250ms（3~5 帧）连续离地确认，几帧内重新踩回就继续跑；斜坡按 y(wx) 插值并放宽容差 20~30px。

> 为什么：一帧没踩到就 Replan 会在小地缝上反复抽搐。

#### 下跳点强制内缩

JUMP_DROP 起跳点向当前平台内侧缩 15~25px；内缩后无安全点改 WALK_DROP；贴边候选加惩罚。

> 为什么：贴边下跳加 ±8px 量化误差很容易滑出去甩飞。

#### 瞬移后防回拉缓冲

方向+瞬移原子发出后加 0.35~0.40s 缓冲，期间冻结反向移动与重规划。

> 为什么：否则拿瞬移前旧坐标把角色拉回断层里。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 吸绳按住上时长 | 250~400 | ms | 250 ~ 400 | 跨线触发后 |
| obs_lag 微调步长 | 0.01~0.03 | s | 0.01 ~ 0.03 | 抓绳时机校准 |
| 起跳缓冲（判失败） | 250~300 | ms | 250 ~ 300 | 之后落地即 Replan |
| 连败后退距离 | 20~30 | px | 20 ~ 30 | 重新助跑 |
| 松上到按左右过渡 | 40~110 | ms | 40 ~ 110 | 随机拟人 |
| 离地防抖窗口 | 150~250 | ms | 150 ~ 250 | 3~5 帧 |
| 斜坡垂直容差 | 20~30 | px | 20 ~ 30 | 按 y(wx) 插值 |
| 下跳点内缩 | 15~25 | px | 15 ~ 25 | JUMP_DROP 强制 |
| 窄台崖边安全边距 | 8.5~11.5 | px | 8.5 ~ 11.5 | 起跳前对位 |
| 瞬移防回拉缓冲 | 0.35~0.40 | s | 0.35 ~ 0.4 | 冻结反向与重规划 |

#### 公式：登顶外推

```text
eff_wy = wy + vy * obs_lag_sec
```
变量：obs_lag≈0.115s

用途：脚底进容差立即松上

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 跑跳绳一抓一个准、有的总抓空 | 点窗口被一帧跨过；起跳点无助推；obs_lag 偏小 | 改跨线检测；按抛物线反推起跳点留助跑；obs_lag 调大 0.01~0.03s |
| 抓空后原地傻站一两秒 | 靠固定超时判失败 | 起跳 250~300ms 后落地即 Replan，零等待重算 |
| 爬上平台发呆 0.5 秒 | 登顶判定慢半拍 + 切边前强制等站稳 | eff_wy 预判登顶；砍固定 sleep；退出 CLIMB 解 X 锚定；40~110ms 过渡 |
| 爬绳爬到一半卡住 | 黄点抖动误判偏绳、抢键松开上、feet_offset 没对齐、长图滚动丢帧 | 爬绳 X 锚定禁横向微调；爬绳状态锁禁打怪/捡取抢占；校准 feet_offset；检查滚动匹配 |
| 平地在接缝处反复松键卡顿 | foothold 碎段未合并；切边无脑 release_all | prev/next 相连段合并为逻辑平台；同向 WALK 保持按键不松 |
| 下跳贴边起跳甩飞 | 起跳点贴平台端点 + 量化误差与惯性 | 起跳点内缩 15~25px；无安全点改 WALK_DROP；eff_wx 提前刹车 |
| 瞬移后被拉回掉下断层 | 用瞬移前旧坐标继续规划 | 发后 0.35~0.40s 防回拉缓冲，冻结反向移动与重规划 |

*主题 `T16_22` ｜ 溯源：合并文档#16.22、合并文档#16.22.1、合并文档#16.22.2、合并文档#16.22.3、合并文档#16.22.4、合并文档#16.22.5、合并文档#16.22.6、合并文档#12.4*

## 16.23 分轴滚动判定与两套比例

> can_scroll 分轴、dpi_scale/world_scale、feet_offset 实测。

#### 两套比例严禁混算

dpi_scale = 采集画面宽/游戏逻辑宽；world_scale = 2^mag。禁止用 crop_w/canvas_w 反推 dpi_scale。

> 为什么：长图裁剪与常规图边框会把 1.0 算歪成 2.0。

#### 缩放取整禁 round

缩放回原生像素用 int(math.floor(x+0.5))，不能用 Python round()。

> 为什么：银行家舍入会制造 1px 偏移，换算成世界坐标就是 16px。

#### 分轴判断滚不滚动

can_scroll_x = canvas_w > tpl_w，Y 同理；不滚的轴锁 scroll=0 直接背景差分，只有可滚轴做滑窗+3 帧共识。

> 为什么：常规小图模板尺寸接近底图时 matchTemplate 会失败卡「等待定位」。

#### feet_offset 按 dot_y 算法实测

站在已知平地令 wy==platform.y 反推 feet_offset = platform_y - (dy_native*scale - center_y)，多层取均值；X 轴 +0.5 对齐格心。

> 为什么：黄点取顶边还是质心差 0.5~1.5px（8~24px 世界坐标）。

#### CAD 渲染严格 1:1

统一 scale = min(view_w/world_w, view_h/world_h)，禁止单独拉 Y 轴；地面时显示 Y 吸附 platform.y_at(wx)。

> 为什么：纵向拉伸会把梯子平台扯成细长条。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| feet_offset（经典物理） | 56 | px | 30 ~ 60 | 按 dot_y 算法实测校准 |
| 小地图边框+内缩 | 10~12 | px | 10 ~ 12 | 裁出纯地形区 tpl |

#### 公式：dpi_scale

```text
dpi_scale = 采集画面宽 / 游戏原始逻辑宽
```
变量：未拉伸采集 = 1.0

用途：禁止 crop/canvas 反推

#### 公式：世界坐标还原

```text
wx = (dot_x + scroll_x + 0.5)·world_scale - centerX; wy = (dot_y + scroll_y)·world_scale - centerY + feet_offset
```
变量：world_scale = 2^mag

用途：X 轴 +0.5 对齐格心

#### 公式：分轴滚动判定

```text
can_scroll_x = canvas_w > tpl_w; can_scroll_y = canvas_h > tpl_h
```
变量：tpl 为裁边后的纯地形区

用途：不滚轴锁 scroll=0

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 常规小图卡「等待定位」 | 模板尺寸 ≥ 底图导致 matchTemplate 失败 | 分轴判断滚动；不滚轴锁 scroll=0 中心裁剪对齐后直接背景差分 |
| 坐标整体偏高/偏低 20 来像素 | feet_offset 与 dot_y 取点方式不匹配 | 站平地令 wy==platform.y 反推 feet_offset，多层取均值 |
| CAD 地图被纵向拉长 | 单独给 Y 轴加了拉伸系数 | X/Y 统一 scale=min(view_w/world_w, view_h/world_h) |

*主题 `T16_23` ｜ 溯源：合并文档#16.23、合并文档#16.23.1、合并文档#16.23.2、合并文档#16.23.3*

## 16.24 掉落提示四层漏斗

> UI 屏蔽、类别拆细、多帧去重、二次精判。

UI 死区 Mask → scroll/equip/rare 与垃圾分类 → 多帧时空去重 → 小模板/颜色二次精判。

> 为什么：只靠 YOLO 单帧置信度会把快捷栏图标当掉落疯狂误报。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 掉落提示频繁误报 | 把快捷栏图标当掉落；单帧置信度直接报警 | UI 死区 Mask；垃圾类强负样本；多帧去重+二次精判 |

*主题 `T16_24` ｜ 溯源：QA_1206:哈基米的回答（12.6）.docx#物品掉落提示*

---

# 第 17 章 落地规格与代码契约（群问答规格 22 条提炼）

> 群问答规格 22 条提炼的落地契约：接口与数据结构、标定流程、公式链、模块 DAG、可观测性、部署接管、黑匣子与外部对照。

*主题 `CH17` ｜ 溯源：合并文档#第17章*

## 17.1 接口与数据结构

> 不可变快照 FramePacket/PlayerState/MobState、map_graph.json 四层 Schema、五个动作原语三级原子性、全局状态机 10 状态 P0~P5。

#### 不可变快照 + frozen+slots

FramePacket/PlayerState/MobState 统一 @dataclass(frozen=True, slots=True)；时间戳统一 time.monotonic_ns()（单调时钟，严禁 time.time()）；图像只读零拷贝，严禁跨线程共享 Buffer。

> 为什么：多线程共享可变对象是失控的根源；Python 内建 dataclass 正好满足只读+轻量快照。

#### map_graph.json 四层分离设计

原始几何层（直拷贝 WZ）→ 节点层（合并平台/绳梯）→ 边层（物理可达性校验）→ 补丁层（map_override.json 四步确定性合并）。补丁优先级：节点覆写 → 禁用/微调边 → 手动补边。

> 为什么：把原始 WZ 直接喂给寻路会含大量不可达、漏反向边、死胡同；补丁层让人工修图无需改自动建图逻辑。

#### edge_id 格式 type:src->dst@key_x

每条边格式 type:src->dst@key_x，补丁文件里的 edge_disables/edge_tweaks 用这个字符串精准命中。

> 为什么：用 (type, from_plat, to_plat) 去重会把同一绳的站桩/跑跳多重边覆盖掉；带 key_x 才能区分。

#### 五个动作原语三级原子性分级

WALK_TO 可随时抢占（不保存）、JUMP/DROP 强原子滞空不可断（保存高层目标）、CLIMB 强原子状态机、ATTACK STOP→TURN→CAST→CAST_LOCK 原子序列（CAST_LOCK 硬锁期禁抢占）。

> 为什么：所有动作一刀切打断会导致'刚打到一半被拉回去按跳跃'；一刀切不打断会被撒网技能拖死。

#### 全局状态机 P0~P5 优先级

P0 STOPPED/LIE_OVERRIDE（硬终态）、P1 DISCONNECTED/DEAD_RECOVER（紧急）、P2 INIT/UNSTUCK（辅助）、P3 CLIMBING/TRAVERSING（原子）、P4 COMBAT、P5 PATROL（兜底）。高优先级直接覆盖低优先级，不协商。

> 为什么：低优先级状态如果不直接让位会导致测谎/急停 100ms 以上延迟（游戏检测的红线）。

#### 三处死循环兜底

① 边级临时黑名单 TTL 30~60s；② CAST_LOCK 结束后 3~5 帧接敌滞回不重选；③ STUCK_COUNT 严格计数熔断 → UNSTUCK → STOPPED。

> 为什么：只靠超时兜底会出现'卡死 2 分钟才判死'；边级黑名单让 A* 在下一跳就绕路。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| PlayerState/PlayerState 时间戳 | monotonic_ns | 时钟 | — | 严禁 time.time()（系统时钟可跳） |
| DataClass 装饰器 | frozen=True, slots=True | 开关 | — | 不可变快照 + 低开销字段 |
| edge_id 格式 | type:src->dst@key_x | 字符串 | — | 补丁层精准命中 |
| 边级黑名单 TTL | 30~60 | s | 30 ~ 60 | 同一绳连败后退化 |
| CAST_LOCK 接敌滞回 | 3~5 | 帧 | 3 ~ 5 | 防止刚打完反向冲进怪堆 |
| STUCK_COUNT 熔断阈值 | 同平台3次/同绳2次 | 计数 | 3 ~ 3 | 强制切 UNSTUCK → STOPPED |

*主题 `T17_1` ｜ 溯源：合并文档#17.1、合并文档#17.1.1、合并文档#17.1.2、合并文档#17.1.3、合并文档#17.1.4*

## 17.2 参数标定流程

> 画面内参考系对齐铁律、物理五项实测、feet_offset/obs_lag/HSV 标定、技能范围二分逼近、拟人节奏 5 类事件采样+对数正态拟合。

#### 画面内参考系对齐铁律

三条：①稳态内部取差分（按键不变时 Δpx/Δframes，消延迟）；②画面事件对画面事件（松键到画面停住数帧，不用按键时刻减画面时刻）；③单向延迟专门测（刹车/瞬移用录像数帧）。

> 为什么：小地图 1px≈16wpx 量化台阶下直接拿按键时刻减画面时刻会多出 8~24wpx 系统误差。

#### obs_lag 两种方法交叉验证

方法一：匀速平跑松手减速阶跃法（vx<5wpx/s 时停）；方法二：匀速穿越地标数帧差。单机 0.05~0.06s、双机采集卡+HID 0.115s。

> 为什么：只用一种方法可能被游戏客户端内部定时精度坑；交叉验证互相印证。

#### feet_offset 跨 3~5 层摊平量化

站在已知平地反推 feet_offset = platform_y - (dy_native×scale - center_y)；跨 3~5 层不同高度平台采样摊平。经典物理约 56wpx，但黄点取顶边还是质心差 8~24wpx。

> 为什么：只在一层测会被 16wpx 量化误差抵消 8~16wpx；多层摊平能把误差压到 ±4wpx。

#### 黄点 HSV 通道检查防搞反

源是 RGB 用 COLOR_RGB2HSV，源是 BGR 用 COLOR_BGR2HSV；搞反会把黄青互换，传送门蓝圈识别成黄点。

> 为什么：OpenCV 官方文档没说清楚默认顺序，实际经常有人踩；CI 加一个 assert(H 区间落在黄域)。

#### 技能范围实测值再内缩 10~20px

用二分逼近测伤害数字边界，取最严格实测值后再内缩。三条原因：①延迟+怪移速、②YOLO 框误差、③防擦边空挥。

> 为什么：直接用特效视觉范围会打出大量擦边空挥；延迟补偿 0.1s 里怪能跑 12wpx。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| v_max（满速） | 125×面板% | wpx/s | 125 ~ 125 | 水平满速随面板缩放 |
| a_push（起步加速） | ~1400 | wpx/s² | 1300 ~ 1500 | 面板 100% |
| a_drag（水平阻力） | ~800 | wpx/s² | 700 ~ 900 | 松键后减速 |
| obs_lag 单机 | 0.05~0.06 | s | 0.05 ~ 0.06 | 本机抓帧+SendInput |
| obs_lag 双机 | 0.115 | s | 0.1 ~ 0.13 | 采集卡 MS2130 + CH9329 |
| climb_speed 上下各测次数 | 5 | 次 | 5 ~ 5 | 中段避首尾 0.2s 取均值 |
| feet_offset 跨层采样 | 3~5 | 层 | 3 ~ 5 | 摊平 16wpx 量化误差 |
| 技能范围安全内缩 | 10~20 | px | 10 ~ 20 | 实测值再内缩；延迟+怪移速+YOLO 框误差 |
| cast_lock 余量 | P90+20~30ms | ms | — | 按键探针法实测 + 余量 |
| 拟人录样时长 | 15~20 | 分钟 | 15 ~ 20 | 每类事件 ≥300 条 |
| 疲劳漂移封顶 | 1.15~1.25 | 倍率 | 1.15 ~ 1.25 | 每小时变慢 3~5% 封顶 |

*主题 `T17_2` ｜ 溯源：合并文档#17.2、合并文档#17.2.1、合并文档#17.2.2、合并文档#17.2.3、合并文档#17.2.4*

## 17.3 关键公式链

> 刹车 d_brake=(v·obs_lag+v²/2a_drag)×k、短点按 d≈1.375·a_push·t²、1D 卡尔曼 F/B/H 矩阵+噪声折算、MOT 相机补偿+组合代价 0.5脚/0.2中心/0.3IoU、AOE 双指针滑动窗口。

#### 刹车完整公式含 obs_lag 前瞻

d_brake(v) = (|v|·obs_lag + v²/(2·a_drag)) × k_brake；a_push≈1400、a_drag≈800、v_max=125×面板%。

> 为什么：只算 v²/(2a) 会比实际少 2~3wpx 刹车距离；短距离下 obs_lag 项占 40%。

#### 短点按位移 d≈1.375·a_push·t²

t < 0.1s 时加速到不了满速，位移≈1.375·a_push·t²（积分近似）。50ms 走约 4.8wpx、80ms 走约 12.3wpx。

> 为什么：直接用 d=v_max·t 会高估 2~3 倍导致冲过头；短微调节点按长短比按力度更可控。

#### 卡尔曼噪声折算 R=σ_q²+σ_det²

σ_q²=(1px×16)²/12≈21.33（小地图量化），折算进 R=σ_q²+σ_det²≈25~40 wpx²。跳格/超界更新门控 Δ/2=8wpx。

> 为什么：直接把 R 设成常数会导致满速每帧只走 ~2wpx 被连续报同一个 z_k 时强行拽回格心。

#### MOT 组合代价重权压脚底

Cost=0.5·d_foot/D_gate + 0.2·d_center/D_gate + 0.3·(1-IoU)。水平门控 max(65,1.2×box_w)+180·dt、垂直 40~55px、IoU≥0.15 或 foot≤35px。

> 为什么：重权压脚底因为贴平台线几乎不漂；特效遮挡时中心和 IoU 波动大。

#### AOE 双指针滑动窗口 O(N log N)

垂直过滤 reach_y 范围 → 同一平台水平排序 → 双指针 [l,r] 维护 span ≤ rx+bx → 算可行站位区间 [r-bx, l+rx] → 按 hit_count×100 - 站位距离打分。

> 为什么：暴力枚举像素是 O(W×N) 在大平台+多怪时卡顿；O(N log N) 足够实时且防抖动。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 刹车冰面放大系数 k_brake | ≥2.0 | 倍 | 2 ~ | 冰面刹车距离翻倍 |
| 短点按积分系数 | 1.375 | 系数 | — | t<0.1s 时 a_push*t² 近似乘 1.375 |
| 小地图量化方差 σ_q² | ~21.33 | wpx² | — | (1px×16)²/12 |
| 卡尔曼观测噪声 R | 25~40 | wpx² | 25 ~ 40 | σ_q²+σ_det² |
| 跳格更新门控 | 8 | wpx | 8 ~ 8 | Δ/2=8，满速 5~6 帧才跳格 |
| MOT 水平门控 | max(65, 1.2×box_w)+180·dt | px | — | 随时间线性放宽 |
| MOT 垂直门控 | 40~55 | px | 40 ~ 55 | Y 轴怪物移动幅度小 |
| MOT IoU 下限 | 0.15 | 阈值 | 0.15 ~ 0.15 | 或 foot 距离 ≤35px |
| 漏检外推窗口 | 0.12 | s | ~ 0.12 | 标记 is_extrapolated，超 max_miss 6~10 帧删除 |

#### 公式：刹车完整公式（含 obs_lag 前瞻）

```text
d_brake(v) = (|v|·obs_lag + v²/(2·a_drag)) × k_brake
```
变量：a_push≈1400,a_drag≈800,v_max=125×面板%; 冰面 k_brake≥2.0

用途：决定何时松方向键，根治过冲；obs_lag 项短距离占 40%

#### 公式：短点按位移近似（t<0.1s）

```text
d(T_tap) ≈ 1.375 · a_push · T_tap²
```
变量：a_push≈1400; 50ms≈4.8wpx,80ms≈12.3wpx

用途：微调节点按长短比按力度更可控；加速到不了满速直接积分简化

#### 公式：1D 卡尔曼状态转移

```text
x=[p,v]^T; F=[[1,Δt],[0,1]]; B=[[0.5Δt²],[Δt]]; H=[[1,0]]; z=[p_meas]^T
```
变量：Δt 为两次采样间隔

用途：水平定位平滑；控制量（按键方向）作为 B·d_k 注入

#### 公式：小地图量化噪声折算

```text
σ_q²=(1px×16)²/12≈21.33 → R=σ_q²+σ_det²≈25~40 wpx²
```
变量：σ_det≈4~19 wpx² 视觉误差

用途：跳格/超界更新门控 Δ/2=8wpx；满速 5~6 帧才跳格

#### 公式：MOT 相机运动补偿

```text
x̂_t = x_{t-1} + v_{x,t-1}·Δt - Δx_cam
```
变量：Δx_cam 为角色跑动导致画面卷轴量

用途：静止怪物画面坐标反向平移补偿后才能做预测-匹配

#### 公式：MOT 组合代价（重权压脚底）

```text
Cost(i,j) = 0.5·d_foot/D_gate + 0.2·d_center/D_gate + 0.3·(1-IoU)
```
变量：水平 D_gate=max(65,1.2·box_w)+180·dt; 垂直 D_gate=40~55

用途：贴平台线脚底几乎不漂；特效遮挡时中心/IoU 波动大

#### 公式：AOE 双指针滑动窗口

```text
W=rx+bx; 排序 mob_xs → 双指针 [l,r] 维护 span≤W → st_x∈[r-bx,l+rx] → score=hit×100-dist
```
变量：垂直过滤 py-ry_up≤mob.y≤py+ry_down

用途：O(N log N) 足够实时；防抖动四道闸门（锁定窗 0.4~0.6s、滞回、死区 25px、obs_lag）

*主题 `T17_3` ｜ 溯源：合并文档#17.3、合并文档#17.3.1、合并文档#17.3.2、合并文档#17.3.3、合并文档#17.3.4*

## 17.4 模块划分与代码骨架

> 12 模块 DAG 铁律、4 线程单槽覆盖快照交换、RopeGrabExecutor 227 行骨架（跨线检测+连败自适应）、CombatPatrolArbiter 188 行骨架（STOP→TURN→CAST→CAST_LOCK 原子序列+硬旁路）。

#### 12 模块 DAG 依赖铁律

capture→perception→spatial→decision→behavior→input；safety 可硬中断任何层；input 只暴露逻辑动作内部消化键码差异。

> 为什么：反向依赖（behavior 反问 perception）会导致'执行时读不到最新帧'、写死键码无法双机切换。

#### 4 线程单槽覆盖快照交换

采集线程死循环抓写入 latest_frame 原子槽；视觉线程取快照产出 VisionSnapshot；主控线程立即决策，旧结果立即丢弃。严禁 FIFO Queue。

> 为什么：FIFO Queue 在 YOLO 推理 15~45ms 波动时积压旧帧 → 刹车松键晚 40ms 冲 7wpx、转身点按变按住一直往反方向跑。

#### 跨线检测替代点窗口

跑跳高速时 |eff_wx-rope.x|<几px 点窗口会被一帧跨过；改为 (prev_wx-rope.x)*(cur_wx-rope.x) ≤ 0 且高度接近触发，松左右按住上 350ms。

> 为什么：之前 16.22 节只说跨线检测，这里给出精确判定条件和 hold 时长，直接可抄。

#### 连败 2 次退换模式

同绳连续 2 次失败 → 站桩↔跑跳互换 → 再多一次失败返回 REPLAN 不卡死。

> 为什么：同站位硬跳只会连败；换模式给了新的起跳时机；REPLAN 是熔断不是死循环。

#### 原子序列不可抢占

CombatPatrolArbiter STOP→TURN→CAST→CAST_LOCK 原子序列硬锁期间任何其他原语不抢占；测谎/急停走硬旁路直达底层 release_all + 静音锁。

> 为什么：刚打完反向冲进怪堆是 CAST_LOCK 结束后立即交还巡逻导致的；硬旁路保证毫秒级停手。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| RopeGrabExecutor hold_up 时长 | 350 | ms | 300 ~ 400 | 跨线触发后按住上 |
| RopeGrabExecutor 连败阈值 | 2 | 次 | 2 ~ 2 | 退换站桩/跑跳；再失败 REPLAN |
| 单槽覆盖策略 | latest_frame | 原子槽 | — | 采集线程写入、视觉线程取、主控线程立即决策 |
| FIFO Queue 为什么不行 | YOLO 15~45ms 波动 | ms | 15 ~ 45 | 积压旧帧 → 刹车晚 40ms 冲 7wpx |
| CombatPatrolArbiter 原子序列 | STOP→TURN→CAST→CAST_LOCK | 状态 | — | CAST_LOCK 期间任何其他原语不抢占 |

#### 代码：RopeGrabExecutor 核心 tick（227 行）

```python
class RopeGrabExecutor:
    # 四种模式：STAND_GRAB / RUN_JUMP_GRAB / LOW_ROPE_GRAB / REPLAN
    STATE_APPROACH=0; STATE_JUMP_AND_CROSS=1; STATE_GRAB_HOLD=2
    STATE_CONFIRM_CLIMB=3; STATE_FAILED=4

    def tick(self, now_ns, ps, input_port):
        eff_wx = ps.wx + ps.vx * self.obs_lag
        if self.state==self.STATE_APPROACH:
            if abs(eff_wx - self.rope.rope_x) < 5:
                self.state = self.STATE_JUMP_AND_CROSS
                input_port.press("jump")
        elif self.state==self.STATE_JUMP_AND_CROSS:
            prev_wx = self._prev_eff_wx or ps.wx
            # 跨线检测：(prev_wx - rope.x)*(cur_wx - rope.x) <= 0 且高度接近
            if (prev_wx - self.rope.rope_x)*(eff_wx - self.rope.rope_x) <= 0 \
               and eff_wy >= self.rope.y_bottom - 20:
                input_port.release("left","right"); input_port.press("up")
                self.state = self.STATE_GRAB_HOLD; self._hold_start_ns = now_ns
            else:
                input_port.hold("left" if ps.facing<0 else "right"); input_port.press("jump")
        elif self.state==self.STATE_GRAB_HOLD:
            hold_ms = (now_ns - self._hold_start_ns)//1_000_000
            if hold_ms >= 350: self.state = self.STATE_CONFIRM_CLIMB
            input_port.hold("up")
        elif self.state==self.STATE_CONFIRM_CLIMB:
            if ps.on_rope or abs(eff_wx - self.rope.rope_x) < 3:
                if eff_wy < self.rope.y_top: input_port.hold("up")
                else: input_port.release("up"); return ActionStatus.SUCCEEDED
            else:
                # 落地即判失败
                self.fail_count += 1
                if self.fail_count >= 2:
                    self.mode = "RUN_JUMP_GRAB" if self.mode=="STAND_GRAB" else "REPLAN"
                    self.fail_count = 0
                self.state = self.STATE_APPROACH if self.mode!="REPLAN" else self.STATE_FAILED
                return ActionStatus.INTERRUPTED
        return ActionStatus.RUNNING
```
*用途：跨线检测替代点窗口 + 连败自适应退换模式*

#### 代码：CombatPatrolArbiter 核心 step（188 行）

```python
class CombatPatrolArbiter:
    # 原子序列不可抢占；任何时刻触发急停/测谎立即清键+静音锁
    def step(self, now_ns, ps, combat_intent, patrol_intent):
        # 硬旁路（最高优先级）
        if self.safety_bus.override_requested():
            self.input_port.release_all()
            self.safety_bus.set_muted(True)
            return

        # CAST_LOCK 硬锁期
        if now_ns < self.cast_lock_until_ns:
            self.input_port.hold("ctrl"); self.input_port.release("left","right")
            return

        # 战斗态：STOP→TURN→CAST→CAST_LOCK（原子序列）
        target = combat_intent.pick_best_target(ps)
        if target and self.phase!="TURNING":
            self.locked_mob_id = target.mob_id
            target_facing = +1 if target.foot_x > ps.wx else -1
            self.phase = "STOPPED"
            self.input_port.release("left","right")
            if ps.facing != target_facing:
                self.phase = "TURNING"
                self.input_port.press("left" if target_facing<0 else "right")
            else:
                self.phase = "CASTING"
                self.input_port.press("ctrl")
                self.cast_lock_until_ns = now_ns + int(combat_intent.cast_lock_s * 1e9)
            return

        # 巡逻态：执行 A* 下一条边
        if self.phase=="IDLE" and patrol_intent.has_next_edge():
            edge = patrol_intent.peek_next_edge()
            dx = edge.target_x - ps.wx
            if abs(dx) > 8:
                self.input_port.hold("left" if dx<0 else "right")
            else:
                self.input_port.release("left","right")
```
*用途：STOP→TURN→CAST→CAST_LOCK 原子序列 + 硬旁路直达 release_all + Muted Lock*

*主题 `T17_4` ｜ 溯源：合并文档#17.4、合并文档#17.4.1、合并文档#17.4.2、合并文档#17.4.3*

## 17.5 可观测性与验收体系

> JSONL 9 核心字段+10 条失败原因码、StateRingBuffer+FrameRingBuffer 双通道回放、6 个量化指标合格/优秀双门槛、4 类离线自检+5 阶段灰度放开。

#### JSONL 9 核心字段 + 环形黑匣子

每帧 ts_ns/tick_id/frame_id/wx/wy/plat_id/state/action/target_id/cost_ms/reason_code；量级控制四招：事件级异步落盘、300 帧内存环形、单向无阻塞队列、巡逻心跳 10 帧降频。

> 为什么：每帧同步写盘会拖慢 30ms 主循环；内存环形 10μs 指针交换浅拷贝不阻塞实时控制。

#### 6 个量化指标合格/优秀双门槛

定位丢帧率 ≤1%/0.2%、抓绳首跳成功率 ≥90%/96%、空挥率 ≤5%/2%、卡死自救 ≤2/0.5 次/小时、击杀 ≥75%/85% 人工基准、测谎接管 100% 且停手 ≤50ms。

> 为什么：只有经验没有量化指标意味着换图换服后无法判断自己跑得比人好还是差。

#### 4 类离线自检脚本

① 拓扑合法性（悬空边、Tarjan SCC 强连通）；② 物理参数交叉硬断言（H_max 反算留 15~20% 余量）；③ 寻路战斗单测（FakeWorld + MockInput 跑确定性断言）；④ 通道断线兜底（假死 200ms 触发 release_all）。

> 为什么：不开游戏能扼杀 90% 低级 Bug；上机一上来全功能无人挂机大概率在第一个绳口卡住。

#### 5 阶段灰度放开 Dry-Run→Full-Loop

阶段 1 Dry-Run（静音只打日志）→ 2 Walk-Only → 3 Nav-Only → 4 Combat-Basic → 5 Full-Loop；每阶段跑 5~10 分钟。

> 为什么：一步到位全功能会让定位+爬绳+战斗三个模块同时出错互相干扰；分阶段逐步放开能隔离问题。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| JSONL 环形黑匣子帧数 | 300 | 帧 | 300 ~ 300 | 约 6 秒，失败时指针交换浅拷贝 |
| FrameRingBuffer FPS | 6 | FPS | 6 ~ 6 | 缩到 640×360 压 JPEG |
| 验收：定位丢帧率 合格 | ≤1 | % | ~ 1 | 优秀 ≤0.2% |
| 验收：抓绳首跳成功率 合格 | ≥90 | % | 90 ~ | 优秀 ≥96% |
| 验收：空挥率 合格 | ≤5 | % | ~ 5 | 优秀 ≤2% |
| 验收：卡死自救 合格 | ≤2 | 次/小时 | ~ 2 | 优秀 ≤0.5 |
| 验收：测谎停手延迟 | ≤50 | ms | ~ 50 | 接管必须 ≤50ms 停手 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| ROPE_APPROACH_TIMEOUT（跳不到绳） | 起跳点在安全边界外 / 被 NPC/怪撞退 / obs_lag 与刹车模型不匹配导致预判过冲 | 重标定 obs_lag、起跳前加 20~30px 内缩、加碰撞避让、用 Eff_wx 替代实时 wx |
| ROPE_GRAB_MISSED（跨线后没上绳） | obs_lag 偏小导致 up 按早了；obs_lag 偏大导致 up 按晚了；绳口被平台线遮挡导致跨线检测漏触发 | 用 5 帧窗口校准 obs_lag、把跨线条件改成高度差 + 横向逼近、加绳的单独高置信检测 |
| WHIFF_EMPTY_SWING（空挥） | skills.json 范围标大了 / TURN 点按太短被吞键 / 怪物在 reach_y 上下层超出范围 | 二分逼近重测伤害数字边界再内缩 10~20px、TURN 点按 80~120ms 加 KeyStateGuard、加垂直过滤 |
| NAV_STUCK_NO_PROGRESS（卡住不动） | 撞墙 / 空气墙 / NPC 弹窗挡路 / 小地图失效导致定位漂移 / 同平台来回震荡超过 3 次 | 边级黑名单 TTL 30s 强制 A* 重算、自动关 NPC 弹窗、切视觉兜底定位、STUCK_COUNT 熔断 UNSTUCK→STOPPED |
| TELEPORT_COLLISION（瞬移撞墙被弹回） | 瞬移终点没落在平台内缩安全区 / 瞬移后方向键没松导致穿墙回弹 | 终点强制内缩 15~25px、瞬移后立即 release_all 冻结 0.35~0.40s 再继续 |
| CAST_LOCK_OVERLAP（后摇内又触发攻击） | skills.json cast_lock 设短了 / 仲裁器没有正确进入 CAST_LOCK 硬锁期 | 按键探针法重测 P90+20~30ms 余量、检查 CombatPatrolArbiter 状态机转移 |
| FRAME_STALE（画面冻帧） | 采集卡假死 / 游戏被最小化 / UAC 弹窗导致画面冻结 / UnifiedMonitor 共享内存断连 | 连续 3 帧时间戳无变化自动 release_all + 告警、锁窗口防最小化、UAC 钩子自动恢复 |
| OVERRIDE_TIMEOUT（测谎超时 45~60s 未结束） | 自动答题模型失败 / 卡验证码 / 需人工上号 / 测谎特征被特效误触发导致反复抢管 | 永久静音锁 + 多级告警（蜂鸣+远程推送全屏截图）、外部信号直通零延迟触发、2 分钟内连续 3 次熔断停机 |
| INPUT_CHANNEL_FROZEN（按键通道断开） | 串口线松了 / USB 省电导致 HID 盒子休眠 / 双机网络抖动丢包 / CH9329 固件看门狗超时 | 心跳 200~300ms、连续 2 次 ping 超时切 FROZEN_SAFE、关 USB 省电、重连后第一条强制 release_all |
| DIED_RECOVER_FAILED（死亡复活后定位失败） | 死亡回城了 / 复活点在新地图没加载 / 小地图黑了 / 地图识别失败 | 加全局传送门图自动路由回城、延迟 1~2s 重定位、切视觉兜底、死循环 3 次熔断 STOPPED + 告警 |

*主题 `T17_5` ｜ 溯源：合并文档#17.5、合并文档#17.5.1、合并文档#17.5.3、合并文档#17.5.4、合并文档#17.5.2*

## 17.6 部署与安全接管

> CaptureProvider/InputBackend 抽象接口+config.toml profile 切换、NDJSON over TCP 协议帧+固件看门狗三层防线、测谎双通道触发+COOLDOWN_SETTLE 冷静窗+冷启动恢复忘掉过去。

#### CaptureProvider/InputBackend 抽象 + profile 切换

config.toml [runtime] profile = 'dual_pc' 切 'single_pc'；CaptureProvider 统一吐裁剪好的基准分辨率客户区 BGR + monotonic ts_ns；InputBackend 对外只收逻辑键名和 0~1 归一化客户区坐标。

> 为什么：严禁业务代码写 if is_dual_pc；内部消化 SendInput VK码/HID Usage ID、单机 ClientToScreen/双机 ROI+HID 绝对坐标换算。

#### 固件侧看门狗三层防线

① 固件看门狗 last_alive_ms 600~1000ms 无消息主动发 release_all；② Max-Hold TTL 单键超 6s 自动抬；③ B 侧连续 2 次 ping 超时 → FROZEN_SAFE；重连后第一条强制 release_all。

> 为什么：双机最大噩梦是 B 机崩了 A 机一直按方向键冲悬崖；三层防线从固件到控制端每层都能兜底。

#### 测谎冷启动恢复忘掉过去

测谎结束后 0.8~1.5s COOLDOWN_SETTLE 冷静窗；清空卡尔曼速度位置历史、MOT 旧 mob_id、仲裁器 pending_attack；用最新 2~3 帧重新定位校验地图；废除旧 route_edges，以 IDLE_PATROL 重新 A*。

> 为什么：接管十几秒角色可能被撞掉层或回城；用旧坐标继续跑会立刻冲回悬崖或打到空。

#### HID 分级覆盖队列策略

mouse_abs 队列只留最新一条（新坐标覆盖旧的防过时轨迹）；key_down/key_up 经 KeyStateGuard 去重保序但同状态不入队；release_all 最高权限直接清空一切。

> 为什么：FIFO Queue 在 Wi-Fi 抖动 150ms 时会让角色补执行过时轨迹 300ms；分级覆盖让实时指令真正实时。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 固件看门狗超时 | 600~1000 | ms | 600 ~ 1000 | last_alive_ms 无消息主动发 release_all |
| Max-Hold TTL | 6 | s | 6 ~ 6 | 单键按住超时自动抬起 |
| COOLDOWN_SETTLE 冷静窗 | 0.8~1.5 | s | 0.8 ~ 1.5 | 测谎结束后等 UI 动画消退 |
| OVERRIDE_TIMEOUT 硬超时 | 45~60 | s | 45 ~ 60 | 测谎超时永久静音锁 + 多级告警 |
| HID 绝对坐标范围（KMBOX） | 0~32767 | count | 0 ~ 32767 | 部分盒子 0~65535 |

#### 代码：CaptureProvider / InputBackend 抽象接口

```python
from typing import Protocol

class CaptureProvider(Protocol):
    def get_latest_frame(self) -> FramePacket | None:
        # 吐裁剪好的基准分辨率客户区 BGR + monotonic ts_ns
        ...

class InputBackend(Protocol):
    def key_down(self, key: str) -> None: ...
    def key_up(self, key: str) -> None: ...
    def move_abs(self, norm_x: float, norm_y: float) -> None:  # 0~1 归一化客户区
        ...
    def release_all(self) -> None: ...
```
*用途：双机 profile 工厂切换的关键；业务代码严禁写 if is_dual_pc*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| FIFO Queue 积压导致刹车晚 40ms 冲 7wpx | YOLO 推理 15~45ms 波动 → FIFO 积压 2~3 帧旧结果 → 刹车松键指令延后发出 | 改为单槽覆盖 latest_frame 原子槽 + 不可变快照消费；主控线程立即决策，旧结果立即丢弃 |
| HID 固件看门狗超时 6s 未触发 | Max-Hold TTL 设成了 30s / 固件逻辑 bug / B 机崩了固件收不到任何消息 | 固件侧看门狗 last_alive_ms 600~1000ms 无消息主动发 release_all；Max-Hold TTL 硬编 6s |
| 测谎恢复后用旧坐标继续跑冲悬崖 | COOLDOWN_SETTLE 冷静窗 0.8~1.5s 没等够 / 没清空卡尔曼速度位置历史 / 没重新定位校验地图 / 废除旧 route_edges | 冷启动恢复彻底忘掉过去：清空所有历史状态、用最新 2~3 帧重新定位、以 IDLE_PATROL 重新 A* 寻路 |

*主题 `T17_6` ｜ 溯源：合并文档#17.6、合并文档#17.6.1、合并文档#17.6.2、合并文档#17.6.3*

## 17.7 决策快照黑匣子与动作延迟预算

> 15 条 DecisionSnapshot 环形留存、三层日志分工（逐帧/画面/决策）、输入输出延迟分离计量、5 类动作预算与 p99、达标率+超预算绝对次数双报、decision_trace.jsonl 落盘恢复。

#### 为什么需要第三层日志

逐帧 JSONL 管「看到什么、发了什么键」，画面环管「当时画面」，二者都答不了「这个目标什么时候因为什么定下来的」。决策快照环专门记录跨帧、跨秒的语义事件，是唯一跨会话仍有意义的层。

> 为什么：挂机 30 小时后「刚清过的平台又跑回去」「该换图却一直原地巡逻」，根因在目标层而不在帧层，前两层日志看不见。

#### DecisionSnapshot 字段与写入门槛

必填 ts_ns/top_state/phase/goal_kind/goal_ref/trigger/wx/wy/plat_id/cost_ms；选填 edge_id/hops_left/mob_alive/mob_nearest_wpx/locked_mob_id/fail_code/note。只在意图变化时写，同一意图 2s 内不重复；决策失败或被抢占强制写且 fail_code 必填。

> 为什么：既要能复盘「为什么一直选这条路」，又不能把环刷爆；强制写失败事件保证异常链永远完整。

#### 三层日志分工（不要合并）

逐帧 JSONL：每帧、300 帧/6s；画面环形缓冲：6FPS、300 帧/50s；决策快照环：意图变化时、15 条/数分钟~数小时。三者时间戳同源 monotonic_ns，可按时间对齐复现。

> 为什么：三层采样率与保留策略完全不同，合并会导致要么刷爆磁盘、要么丢掉最关键的目标链。

#### 输入输出延迟必须分开计量

总闭环延迟 = obs_lag（看到→决策就绪，单机 0.05~0.06s / 双机 0.115s）+ action_latency（决策就绪→首个按键送达）。 obs_lag 已有标定流程，action_latency 此前无人统计。

> 为什么：以前把「刹车晚」全算成 obs_lag 的问题，实际有一半出在决策到发键这一段（FIFO 积压、锁竞争、日志 IO）。

#### 5 类动作的延迟预算

刹车松键 ≤1 帧(16.7ms)/p99 25ms；抓绳跨线后按上 ≤20ms/p99 35ms；攻击序列段间 ≤10ms/p99 20ms；测谎 release_all ≤5ms/p99 50ms（走硬旁路）；巡逻换向 ≤20ms/p99 40ms。

> 为什么：不同动作对延迟的容忍度差 4 倍，用统一阈值会让刹车这一类关键动作被平均值掩盖。

#### 达标率必须与 p99、绝对次数同时上报

预算内动作达标率 = 预算内动作数/总动作数，合格 ≥99.5%、优秀 ≥99.9%；同时必须报 p99 与超预算绝对次数（例：99.7% / p99 24ms / 超预算 37 次/小时）。

> 为什么：达标率天然接近 100% 时极具欺骗性，一次 200ms 卡顿会被几千次正常动作平均掉，必须看长尾与绝对次数。

#### 决策快照与失败码联动

NAV_STUCK 触发时 dump 最近 15 条随告警落盘；OVERRIDE_TIMEOUT 时 dump 看测谎前最后一条 goal；重启时读 decision_trace.jsonl 最后一条 PATROL_NODE 直接恢复巡逻目标。

> 为什么：翻 300 帧日志找「为什么一直选这条路」要十分钟，dump 15 条决策链只要十秒；重启恢复也不用从环路起点重跑。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 决策快照环容量 | 15 | 条 | 8 ~ 32 | 只记意图变化；环满覆盖最旧 |
| 同一意图去重窗口 | 2 | s | 1 ~ 5 | 同 goal 2s 内不重复写，避免刷爆 |
| 决策快照 dump 耗时 | 10 | μs | ~ 50 | 浅拷贝返回，与画面环形缓冲同思路 |
| 刹车/松键延迟预算 P50 | 16.7 | ms | ~ 16.7 | 约 1 帧；p99 上限 25ms |
| 刹车/松键延迟 p99 上限 | 25 | ms | ~ 25 | 超了即过冲，直接判失败 |
| 抓绳按上延迟预算 | 20 | ms | ~ 20 | p99 上限 35ms，与跨线窗口共享预算 |
| 攻击序列段间延迟预算 | 10 | ms | ~ 10 | STOP→TURN→CAST 段间空窗；p99 20ms |
| 测谎 release_all 延迟预算 | 5 | ms | ~ 5 | 走硬旁路不经主循环；p99 上限 50ms |
| 巡逻换向延迟预算 | 20 | ms | ~ 20 | 允许比刹车多一帧；p99 40ms |
| 预算内动作达标率 合格 | ≥99.5 | % | 99.5 ~ | 优秀 ≥99.9%，须与 p99 同时报 |
| 动作延迟 p99 合格 | ≤30 | ms | ~ 30 | 优秀 ≤20ms，按动作类别分别出 |

#### 公式：总闭环延迟分解

```text
T_closed = obs_lag + action_latency
```
变量：obs_lag 单机 0.05~0.06s / 双机 0.115s；action_latency 为决策就绪→首键送达

用途：两段必须分开计量，否则刹车晚会被误判为 obs_lag 问题

#### 公式：延迟预算达标率

```text
P_hit = N(动作耗时 ≤ 预算) / N(动作总数)
```
变量：按动作类别分别统计（刹车/抓绳/攻击/接管/换向）

用途：合格 ≥99.5%，优秀 ≥99.9%；须与 p99 和超预算绝对次数同时上报

#### 公式：决策快照压缩比

```text
R = N(决策事件) / N(总帧数)
```
变量：典型 1/300~1/2000

用途：用于判断「换目标是否异常频繁」，R 突增即震荡前兆

#### 代码：DecisionBlackboard 决策快照环

```python
from dataclasses import dataclass
from enum import IntEnum
from collections import deque

class GoalKind(IntEnum):
    IDLE = 0
    PATROL_NODE = 1
    COMBAT_TARGET = 2
    ESCAPE = 3
    RECOVER = 4

@dataclass(frozen=True, slots=True)
class DecisionSnapshot:
    ts_ns: int
    top_state: int
    phase: str
    goal_kind: GoalKind
    goal_ref: str
    trigger: str
    wx: float
    wy: float
    plat_id: str
    cost_ms: float
    edge_id: str = ""
    hops_left: int = -1
    mob_alive: int = 0
    mob_nearest_wpx: float = 1e9
    locked_mob_id: int = -1
    fail_code: int = 0
    note: str = ""

class DecisionBlackboard:
    # 决策快照环：只在意图变化时写，dump 时浅拷贝返回（约 10us）
    def __init__(self, capacity: int = 15):
        self._ring = deque(maxlen=capacity)
        self._last_key = None
        self._since_ns = 0

    def record(self, snap: DecisionSnapshot) -> None:
        key = (snap.goal_kind, snap.goal_ref, snap.edge_id,
               snap.phase, snap.fail_code)
        # 同一意图 2s 内不重复写；失败或被抢占强制写
        if key == self._last_key and snap.fail_code == 0 \
                and snap.ts_ns - self._since_ns < 2_000_000_000:
            return
        self._ring.append(snap)
        self._last_key = key
        self._since_ns = snap.ts_ns

    def dump(self):
        return tuple(self._ring)

    def last_goal(self, kind: GoalKind):
        for s in reversed(self._ring):
            if s.goal_kind == kind:
                return s
        return None
```
*用途：只记意图变化；dump 浅拷贝返回，重启可落盘恢复巡逻目标*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 看平均延迟很漂亮，实际偶发卡 200ms | 只统计 mean，一次长尾被几千次正常动作平均掉 | 同时报 p99 + 超预算绝对次数（例：99.7% / p99 24ms / 超预算 37 次/小时） |
| 决策快照写成了逐帧日志 | 每次 tick 都 record，环里全是同一目标的重复条目 | 只在意图变化时写 + 同 goal 2s 去重 + 失败/抢占强制写 |
| 重启后从环路起点重跑，重复清怪 | 决策链没落盘，重启只能按固定环路重来 | 决策环 dump 成 decision_trace.jsonl，重启读最后一条 PATROL_NODE 恢复目标 |
| 刹车晚了却去调 obs_lag 参数 | 没把输入延迟和输出延迟分开计量 | 先量 action_latency（决策就绪→首键送达），排查 FIFO 积压 / 锁竞争 / 日志 IO |

*主题 `T17_7` ｜ 溯源：合并文档#17.7、合并文档#17.7.1、合并文档#17.7.2、合并文档#17.7.3、合并文档#17.7.4、合并文档#17.7.6、合并文档#17.7.5*

## 17.8 外部方案对照：Lumine 2 与本项目取舍

> Lumine 2 事实基线（5Hz/30Hz、24s+15 思考、p99 187ms）、逐项对照表、3 条明确不采纳（VLA 主控/降封号/为泛化牺牲确定性）、2 条已采纳（决策快照/延迟预算）、VLM 仅做脱困兜底。

#### Lumine 2 事实基线

Qwen3.5-9B 端到端 VLA，纯像素→键鼠；看屏幕 5Hz、出动作 30Hz（200ms 步）；24 秒近期帧 + 最多 15 条过往思考；单卡 RTX 5090 与游戏共享显存，平均 136ms/动作、p99 187ms、99.6% 落在 200ms 内；2077 主线 23.7h（24 次死亡）。

> 为什么：对照必须建立在具体数字上，否则容易变成「大模型很强所以我们也该上」的空谈。

#### 记忆机制对照：SASH vs 单槽覆盖

Lumine 2 近期帧锯齿状清空（想一次清一次）对应本项目单槽覆盖 latest_frame；它的 15 条过往思考在本项目没有对应物。

> 为什么：前一半我们已经做对了（旧帧立即丢），后一半是真缺口，因此只补决策快照环、不补图像记忆。

#### 思考频率对照：12 秒 vs 事件触发

Lumine 2 实战约每 12 秒想一次，且 ablation 显示思考不是越频繁越好、后期更倾向用速度换安全；本项目规划只在事件触发（平台无怪 0.3~0.5s / 落地校验不符 / 目标空 / 脱困）。

> 为什么：可作为第三方证据，堵住「改回逐帧 A*」的冲动；逐帧重规划既慢又造成左右横跳。

#### 不采纳一：端到端 VLA 做主控

5Hz 感知对抓绳是致命的——跨线检测依赖帧级精度（点窗口会被一帧跨过），200ms 一帧直接失效；本项目需要 60FPS 抓帧 + 亚像素黄点 + 公式化刹车。

> 为什么：把最擅长的确定性环节换成概率模型，等于主动放弃现有 96% 抓绳成功率的上限。

#### 不采纳二/三：降封号与为泛化牺牲确定性

它同样纯像素+键鼠、不读内存不注入，风险画像与本项目一致；23.7h/24 次死亡说明能通关≠能无人值守。它跨 134 款游戏必须依赖大模型记忆，本项目只打一款，拓扑+公式+FailCode 上限更高。

> 为什么：别指望换模型降低检测风险；也别为了「通用」把单游戏该有的确定性让出去。

#### 唯一合理组合：VLM 做脱困兜底

仅当 NAV_STUCK 连续 3 次、UNSTUCK→STOPPED 熔断之前，把最近 3~5 帧 + 决策快照摘要交给 VLM 问粗方向；超时 >3s 或无有效输出直接走原熔断；输出必须落成 (方向, 目标节点候选) 可被现有建图校验的形式。

> 为什么：用大模型做 30 秒级决策、用确定性 FSM 做 30 小时级执行，是两条路线唯一不互相拖累的组合。

#### 已采纳两条：决策快照环与延迟预算口径

只采纳两处能落进现有结构的东西：①15 条 episodic 记忆 → 17.7 的 `DecisionBlackboard` 决策快照环 + `decision_trace.jsonl` 落盘；②延迟预算与达标率口径 → 17.7.4 / 17.5.3 新增 2 个验收指标，按动作类别分别出 p99。

> 为什么：跨游戏图像记忆与端到端感知一概不进主链——只补真正缺失的一半（过往决策），不补已经做对的一半（旧帧立即丢）。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| Lumine 2 感知频率 | 5 | Hz | 5 ~ 5 | 看屏幕 5Hz，出动作 30Hz |
| Lumine 2 动作步预算 | 200 | ms | 200 ~ 200 | 30Hz 动作输出 |
| Lumine 2 近期帧窗口 | 24 | s | 24 ~ 24 | 锯齿状定期清空 |
| Lumine 2 过往思考条数 | 15 | 条 | 15 ~ 15 | 滑动窗口保留，本项目对应决策快照环 |
| Lumine 2 思考间隔（实战） | 12 | s | — | 自适应思考，非固定周期 |
| Lumine 2 单卡动作 p99 | 187 | ms | 187 ~ 187 | 99.6% 动作落在 200ms 内 |
| Lumine 2 模型显存峰值 | 14.1 | GB | 14.1 ~ 14.1 | RTX 5090 24GB 与游戏共享 |
| VLM 脱困兜底超时 | 3 | s | ~ 3 | 超时直接走原熔断，不阻塞主链 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 照搬端到端 VLA 导致抓绳全崩 | 5Hz 感知下跨线检测被一帧跨过，点窗口从不触发 | 保留 60FPS 抓帧 + 跨线检测 + 公式化刹车；VLA 只用于脱困建议 |
| 以为换更强的模型就能降低封号风险 | 两者都是纯像素 + 键鼠，行为特征一致 | 风险来自行为本身而非模型；靠拟人节奏、单局时长、异常熔断控制 |
| 为了「通用」把确定性方案换掉 | 跨多游戏才需要大模型记忆，单游戏拓扑 + 公式上限更高 | 只打一款游戏就坚持确定性主控；泛化需求出现时再分层 |
| VLM 兜底调用阻塞了主链 | 同步等待模型返回，超时未处理 | 只在熔断前调用、超时 3s 直接走原流程、输出必须落成可校验的 (方向, 节点候选) |

*主题 `T17_8` ｜ 溯源：合并文档#17.8、合并文档#17.8.1、合并文档#17.8.2、合并文档#17.8.3、合并文档#17.8.5、合并文档#17.8.4*

## 17.9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController）

> MaplePilot 系列源码中已实现的拟人化基础模块，参数已逐行核实。

#### H 层回答与 MaplePilot 真实源码对账结论

逐字段核对 Q-H01~H03 回答与 E:\AI\AI2\MaplePilot(Open-v2) 源码：BehaviorProfile 的 12 个基础字段（name/path_points/curvature/key_hold_base/key_hold_sigma/key_interval_base/key_interval_sigma/reaction_median/reaction_sigma/micro_pause_*）与源码默认值完全一致；[humanize.profile] 配置段与其中 10 个数值字段一一对应（default.toml:97-110）。H01 在其上新增 player_style/key_overlap_ms/opposite_gap_ms/reaction_jitter_ms/rest_on_mob_clear_prob五个字段，均正确标注为工程推荐值，属无损向后兼容扩展。RandomSource / IdleController / SceneTuner 的接口描述与源码吻合。

> 为什么：专家回答对已存在模块高度可信，仅误把另一工程当成了本仓库现状；入库时来源须标 REF_MAPLEPILOT*。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| path_points | 24 | 点数 | 1 ~ 120 | 来源 REF_MAPLEPILOT；鼠标贝塞尔采样点数 |
| curvature | 0.28 | 比例 | 0 ~ 1 | 来源 REF_MAPLEPILOT；贝塞尔法线偏移率（即 mouse_path_curvature） |
| key_hold_base | 0.060 | s | 0.02 ~ 0.5 | 来源 REF_MAPLEPILOT；按键时长基值（对数正态中位）。区间 [0.020,0.500] 为 Q-H01 工程推荐校验，真实源码不校验该字段 |
| key_hold_sigma | 0.35 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| key_interval_base | 0.120 | s | 0.03 ~ 1 | 来源 REF_MAPLEPILOT；按键间隔基值 |
| key_interval_sigma | 0.30 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| reaction_median | 0.220 | s | 0.08 ~ 1 | 来源 REF_MAPLEPILOT；人类视觉反应中位量级 ~220ms |
| reaction_sigma | 0.35 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| micro_pause_probability | 0.15 | 概率 | 0 ~ 1 | 来源 REF_MAPLEPILOT |
| micro_pause_min | 0.020 | s | 0 ~ | 来源 REF_MAPLEPILOT；上限=micro_pause_max |
| micro_pause_max | 0.090 | s | ~ 2 | 来源 REF_MAPLEPILOT |
| key_overlap_ms | 40.0 | ms | 20 ~ 80 | 区间来自 REF_MAPLEPILOT core/config.py HARD_OVERLAP_MS_RANGE；默认值工程推荐（源码尚无该字段） |
| opposite_gap_ms | 40.0 | ms | 20 ~ 70 | 区间来自 REF_MAPLEPILOT core/config.py HARD_OPPOSITE_GAP_MS_RANGE；默认值工程推荐 |
| reaction_jitter_ms | 12.0 | ms | 0 ~ 60 | 工程推荐值（H01 新增，源码尚无）；帧级附加抖动 |
| rest_on_mob_clear_prob | 0.08 | 概率 | 0 ~ 0.5 | 工程推荐值（H01 新增，源码尚无）；清怪后喘息概率 |
| DEFAULT_IDLE_RANGE | (1.0, 3.0) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；发呆时长区间 |
| STARTLE_RANGE | (0.2, 0.35) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；警觉打断延迟区间 |
| MIN_COMBAT_FREE_SECONDS | 1.5 | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；脱战判定最短持续 |
| COMBAT_CLEAR_COOLDOWN_RANGE | (45.0, 60.0) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；清怪冷却区间 |
| humanize.enabled | true | bool | — | 来源 REF_MAPLEPILOT_OPEN_V2；拟人化总开关 |
| humanize.seed | 0 | int | — | 来源 REF_MAPLEPILOT_OPEN_V2；注释掉=真随机，固定整数=可复现 |

#### 代码：BehaviorProfile 真实字段（MaplePilot 源码）

```python
@dataclass(frozen=True, slots=True)
class BehaviorProfile:
    name: str = 'default'
    path_points: int = 24
    curvature: float = 0.28
    key_hold_base: float = 0.060
    key_hold_sigma: float = 0.35
    key_interval_base: float = 0.120
    key_interval_sigma: float = 0.30
    reaction_median: float = 0.220
    reaction_sigma: float = 0.35
    micro_pause_probability: float = 0.15
    micro_pause_min: float = 0.020
    micro_pause_max: float = 0.090
```
*用途：MaplePilot 源码中 BehaviorProfile 的 12 个真实字段与默认值，供 MAC 迁移/对照。*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 把外部工程的模块当成 MAC 本仓库现状 | MaplePilot 的 behavior/loop/core/decision 模块位于 E:\\AI\\AI2，不在 D:\\ai\\MAC 内；引用其参数时若不标来源，会误把外部工程默认值当本仓库现状，导致来源不实、向后兼容约束误判。 | 入库参数一律带 doc_ref 并在 context 标明来源 REF_MAPLEPILOT/REF_MAPLEPILOT_OPEN_V2；落地到 MAC 前先在本仓库确认对应文件不存在，需新建或迁移。 |

*主题 `T17_9` ｜ 溯源：REF_MAPLEPILOT:behavior/input_humanizer.py、REF_MAPLEPILOT:behavior/input_humanizer.py#L24-L39;Q-H01、REF_MAPLEPILOT:behavior/input_humanizer.py#L29、REF_MAPLEPILOT:behavior/input_humanizer.py#L30、REF_MAPLEPILOT:behavior/input_humanizer.py#L31、REF_MAPLEPILOT:behavior/input_humanizer.py#L32、REF_MAPLEPILOT:behavior/input_humanizer.py#L33、REF_MAPLEPILOT:behavior/input_humanizer.py#L34、REF_MAPLEPILOT:behavior/input_humanizer.py#L35、REF_MAPLEPILOT:behavior/input_humanizer.py#L36、REF_MAPLEPILOT:behavior/input_humanizer.py#L37、REF_MAPLEPILOT:behavior/input_humanizer.py#L38、REF_MAPLEPILOT:behavior/input_humanizer.py#L39、REF_MAPLEPILOT:core/config.py;Q-H01、Q-H01、REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L25、REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L28、REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L31、REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L36、REF_MAPLEPILOT_OPEN_V2:config/default.toml#L94、REF_MAPLEPILOT_OPEN_V2:config/default.toml#L95、REF_MAPLEPILOT:behavior/input_humanizer.py#L24-L39*

## 17.10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成）

#### FatigueStateMachine 与 SessionMemory 源码中不存在，为设计稿

在 E:\AI\AI2\MaplePilot 与 MaplePilot-Open-v2 全量搜索 fatigue/session/memory/scene 命名的 .py，确认 FatigueStateMachine、SessionMemory、safe_spot 均无实现（仅 decision/scene_tuner.py 存在）。因此 Q-H04（疲劳状态机）、Q-H05（情景记忆）回答是纯设计稿，落地需新建模块；Q-H07（SceneTuner 集成）的底层已存在，只需写注入层。

> 为什么：凡涉及 FatigueStateMachine/SessionMemory 的参数与行为统一标注为设计稿，不得当作既有默认值引用。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| DEFAULT_TIERS | (0.85,0.95,1.0,1.05,1.15) | 系数 | — | 来源 REF_MAPLEPILOT_OPEN_V2；SceneTuner 离散档位（B=人工基准） |
| FAIL_THRESHOLD | 3 | 次 | — | 来源 REF_MAPLEPILOT_OPEN_V2；连败熔断阈值 |
| COOLDOWN_SECONDS | 300.0 | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；熔断后冷却时长 |
| SCORE_ALPHA | 0.3 | 无 | — | 来源 REF_MAPLEPILOT_OPEN_V2；score EMA 系数（score=0.7*old+0.3*reward） |
| EXPLORE_PROBABILITY | 0.1 | 概率 | 0 ~ 1 | 来源 REF_MAPLEPILOT_OPEN_V2；试探相邻档位概率 |

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| FatigueStateMachine/SessionMemory 尚无源码实现 | H04/H05 设计的疲劳状态机与情景记忆在 MaplePilot 源码中不存在，是待建模块；若在架构/配置中引用其参数或行为却假设运行时已存在，会导致配置解析找不到类/方法而崩溃，或验收时缺失能力。 | 涉及这两个模块的条目统一标为设计稿；落地前先建模块骨架，再引用其参数。 |

*主题 `T17_10` ｜ 溯源：Q-H04;REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py、Q-H04;Q-H05;REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py、REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L42、REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L45、REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L46、REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L49、REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L52*

## 17.11 跨项目对照与外部资源索引（MaplePilot/ChronoHelper/wiki）

> 外部工程对照、地图数据参考、竞品与算法索引登记。

#### ChronoHelper 地图 JSON 可作为 map_graph 拓扑数据源参考

E:\AI\AI2\ChronoHelper_v1.0.4\maps\ 与 maps1\ 下有数百个地图 JSON，已包含平台/梯子/传送边建模：字段含平台坐标、绳索连接（action="jumpup"、connection.rope_top 指向目标平台坐标）等。坐标单位与 MAC 世界坐标 wpx 的换算关系需进一步确认；若一致可作为 map_graph.json 批量生成参考，或至少作为拓扑校对基准。其 config_default.yaml 的 pathfinding 开关、VM 检测、休息策略也可作配置参考。

> 为什么：批量地图拓扑数据现成可用，能大幅减少 map_graph 人工标注量；但坐标单位需先对齐。

#### AI3 wiki 收录 63 仓库 / 43 技术库 / 15 篇论文，可按需深挖

E:\AI\AI3\wiki 是冒险岛自动化生态的外部资源索引：00-总览与对比.md 按主题分类（完整产品/工程框架/感知子模块/输入层/反检测/手游模拟器/辅助工具/历史样本/通用技术库/游戏AI-RL/资源工具），并给出针对 MAC（YOLO+A*+状态机）的选型建议——maplebot-sychen + auto-maple 作可维护底座、MapleStory-YOLOv8-Training 作感知参考。算法与技术专题.md 对比路线录制/平台绳索图/网格四叉树A*/航点电路，推荐平台图+A* 做多地图跑图。本轮仅登记索引为来源，不逐条入库。

> 为什么：避免重复造轮子：选型、算法对比有现成调研，后续按主题分批深挖即可。

#### MaplePilot/AI3 交叉对比：定位领先但缺三补丁，工程完整性落后

AI3 交接文档 03-AI3交叉对比验证.md 结论：MaplePilot 自身定位精度优于 AI3 中约 90% 项目，但缺少防抢锁、卡尔曼平滑、全图配准三个补丁；算法与测试领先，但工程完整性落后于 AI3 部分项目，适合从 AI3 补工程短板。01-项目现状全景.md 的 MVP 能力矩阵：窗口发现/截图/自身定位/点对点寻路已完成；攻击、死亡检测、血蓝监控、回城、审计日志、2 小时稳定运行尚缺失。

> 为什么：此为 MAC 推进时的 P0 缺口参考与外部补强项清单。

*主题 `T17_11` ｜ 溯源：REF_HANDOFF:03-AI3交叉对比验证.md、REF_CHRONOHELPER:maps/泥泞外围-梯子-传送.json;REF_CHRONOHELPER:config/config_default.yaml、REF_WIKI_INDEX:00-总览与对比.md;REF_WIKI_INDEX:算法与技术专题.md、REF_HANDOFF:03-AI3交叉对比验证.md;REF_HANDOFF:01-项目现状全景.md*

## 17.12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01）

> 小地图内框检测→黄点提取→卷轴逆解→世界坐标的四段推导，含失败兜底与 offset=0 陷阱。

#### 四个坐标空间必须严格隔离，禁止跨系算术

外部工程把定位链拆成四个互不相同的坐标空间：①主游戏视口坐标 Viewport PX（客户区左上角为原点，用于点击、人物特征、攻击盒）；②小地图视口坐标 Minimap Inner PX（小地图暗色内容区左上角为原点，只到 visible_w × visible_h，是黄点像素与归一化比例的基准）；③小地图完整 Canvas 坐标 Canvas PX（地图数据解码出的整张小地图，模板匹配的基底）；④物理世界坐标 World Coordinate（官方 Foothold 坐标系，单位像素、Y 轴向下，是平台/绳梯/寻路/跨图的统一基准）。文档明确要求「严禁将不同坐标系数值直接算术运算」。

> 为什么：小地图显示不全时，inner 视口只是 canvas 的一个滚动窗口；把 inner 内的黄点像素直接当世界坐标，会在地图两端产生数十到数百像素的系统偏差，且越大越偏。

#### 定位六步流水线（内框→黄点→卷轴→缩放→滤波→吸附）

①小地图内画布提取得 inner_box=(bx,by,visible_w,visible_h)；②黄色连通域提取得局部亚像素坐标(local_x,local_y) 并归一化为 (norm_x,norm_y)；③卷轴逆解，模板匹配求 offset_x/offset_y，canvas_x=offset_x+local_x；④线性缩放与中心偏移得 world_x=round(canvas_x×(miniMap.width/canvas_w)−miniMap.centerX)；⑤输入感知水平卡尔曼滤波（只滤 X，Y 保留 raw）；⑥拓扑吸附：站平台取 platform.surface_y_at(x)−45，在梯绳上取 snapped_x=ladder.x 并把 y 夹到 [ladder.y1,ladder.y2]。

> 为什么：把「滤波」放在「吸附」之前、只滤 X 不滤 Y，是因为小地图在 X 方向量化跳格明显而 Y 由平台吸附决定；顺序颠倒会让吸附点被滤波器拖回上一格。

#### 小地图内框检测：几何约束 + 深色比例双过滤

先在原始截图左上角截 ROI（宽 40%、高 35%），灰度化后 Canny(30,100) 边缘检测，findContours 找闭合矩形候选，再用几何与色彩双约束过滤：位置 3≤x≤18、60≤y≤120（跳过标题文字栏）；尺寸 bw≥100、bh≥80、宽高比 bw/bh 在 0.4~3.0；深色背景验证 dark_ratio=Σ(B<85∧G<85∧R<85)/total>0.40 且 mean_bgr<110。最后按「面积优先 + 暗色比例辅助」排序，取最优矩形再剥离 1~3px 边框。

> 为什么：只用面积排序会在右侧有大片亮色平台时误截左侧子区域；加上深色比例与均值亮度双约束才能稳定锁定纯深色内框。

#### 角色黄点六项加权评分（区分黄点与黄色文字/平台线）

黄点是 4×4~7×7 的亮黄块，流程为 HSV 过滤→连通域初筛→多维评分→模板保底。评分 S=1.35·CoreRatio+1.00·(1−σ_BGR/28)+0.55·AreaFit+0.35·SquareFit+0.45·DensityFit+0.55·Symmetry。其中 CoreRatio 是高饱和核心（S≥235）像素占比，Symmetry 是上下/左右镜像一致度——黄点天然对称，而黄色平台线翻转重合度极低，这是区分两者的关键项。

> 为什么：地图上存在大量黄色文字、黄色平台线、装饰描边；单靠颜色阈值必然多检，对称性 + 核心占比是外部工程实测中区分度最高的两个特征。

#### 卷轴逆解主方案：完整 Canvas 模板匹配求视口偏移

把地图数据里的完整小地图（base64 解码后灰度图 full_gray，canvas_w×canvas_h）当大图，把当前截图的 inner_box 当小图，用 cv2.matchTemplate(TM_CCOEFF) + minMaxLoc 求 max_loc，max_loc 即当前可视窗口左上角在全图中的像素偏移 offset_x/offset_y；再按 canvas_x=offset_x+norm_x×visible_w、world_x=round(canvas_x×miniMap.width/canvas_w−miniMap.centerX) 换算。

> 为什么：这是整个定位链数学上最严谨的一环：只要地图数据里有完整小地图，就不需要任何人工标定即可还原卷轴位置。

#### 匹配失败兜底：用黄点相对位置做分段线性插值

画面剧烈闪烁/黑屏/匹配分低时，退化为主视口等比保底：黄点落在视口左侧 45% 以内→认为卷轴贴最左，offset_x=0；落在右侧 55% 以外→贴最右，offset_x=canvas_w−visible_w；中间 10% 区间做线性过渡。

> 为什么：硬失败时宁可给一个几何上单调连续的近似，也不要抛出异常让整条挂机链断掉；中间 10% 做插值可避免左右两侧跳变。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| minimap_roi_w_ratio | 0.40 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；原始截图左上角截取 ROI 的宽度占比 |
| minimap_roi_h_ratio | 0.35 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；ROI 高度占比 |
| minimap_search_x | 3~18 | px | 3 ~ 18 | 来源 REF_QQ_ALGO；候选内框左上角 x 允许范围 |
| minimap_search_y | 60~120 | px | 60 ~ 120 | 来源 REF_QQ_ALGO；候选内框左上角 y 允许范围，下界用于跳过标题文字栏 |
| minimap_min_size | 100×80 | px | — | 来源 REF_QQ_ALGO；内框最小宽 bw>=100、最小高 bh>=80 |
| minimap_aspect_ratio | 0.4~3.0 | 比值 | 0.4 ~ 3 | 来源 REF_QQ_ALGO；内框宽高比允许区间 |
| minimap_dark_ratio_min | 0.40 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；B/G/R 三通道均 <85 的像素占比须大于该值 |
| minimap_mean_bgr_max | 110 | 灰度 | — | 来源 REF_QQ_ALGO；内框区域 BGR 均值上限 |
| minimap_canny_thresholds | 30,100 | 阈值 | — | 来源 REF_QQ_ALGO；Canny 低/高阈值 |
| minimap_border_scan_max | 12 | px | 2 ~ 12 | 来源 REF_QQ_ALGO；剥边框时沿四边向内扫描的上限像素 |
| yellow_hsv_lower | [22,80,185] | HSV | — | 来源 REF_QQ_ALGO；lower_yellow，含抗锯齿低饱和边缘 |
| yellow_hsv_upper | [32,255,255] | HSV | — | 来源 REF_QQ_ALGO；upper_yellow |
| yellow_dot_area | 5~60 | px² | 5 ~ 60 | 来源 REF_QQ_ALGO；连通域面积允许范围 |
| yellow_dot_density_min | 0.28 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；像素填充密度下限 |
| yellow_core_saturation_min | 235 | S | 0 ~ 255 | 来源 REF_QQ_ALGO；CoreRatio 的高饱和核心判定阈值 |
| yellow_track_score_min | 0.92 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；掩膜模板追踪得分下限，20px 邻域内搜索 |
| red_player_dot_mask | R>180 ∧ G<75 ∧ B<75 | 阈值 | — | 来源 REF_QQ_ALGO；其他玩家红点判据，连通域 2~60px |
| portal_blue_mask | B>180 ∧ G>130 ∧ R<100 | 阈值 | — | 来源 REF_QQ_ALGO；传送门蓝圈判据，连通域 4~120px |
| scroll_fallback_left | 0.45 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；黄点位于视口左侧该比例内则判定卷轴贴最左 |
| scroll_fallback_right | 0.55 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；黄点超过该比例则判定卷轴贴最右，中间 10% 线性过渡 |

#### 公式：卷轴逆解：Canvas 绝对坐标

```text
canvas_x = offset_x + norm_x × visible_w ; canvas_y = offset_y + norm_y × visible_h
```
变量：offset_* 为完整 canvas 上的视口左上角；norm_* 为 inner 视口内归一化坐标；visible_* 为 inner 尺寸

用途：小地图只显示一部分时的坐标中继；offset 由完整 canvas 与当前视口模板匹配得出

#### 公式：Canvas 坐标转物理世界坐标

```text
world_x = round(canvas_x × miniMap.width / canvas_w - miniMap.centerX) ; world_y 同理
```
变量：miniMap.width/height 为地图逻辑尺寸；canvas_w/h 为解码出的完整小地图像素尺寸；centerX/Y 为地图中心偏移

用途：定位链最后一跳；MAC 侧同一式见 kb_data_eng CH02 世界坐标映射

#### 公式：小地图深色背景验证

```text
dark_ratio = Σ(B<85 ∧ G<85 ∧ R<85) / total_pixels > 0.40 ; mean_bgr < 110
```
变量：B/G/R 为通道值；total_pixels 为候选矩形面积

用途：内框候选过滤，避免误截右侧亮色平台区域

#### 公式：角色黄点六项加权评分

```text
S = 1.35·CoreRatio + 1.00·(1 - σ_BGR/28) + 0.55·AreaFit + 0.35·SquareFit + 0.45·DensityFit + 0.55·Symmetry
```
变量：CoreRatio 高饱和核心占比；σ_BGR 通道标准差；AreaFit/SquareFit/DensityFit 尺寸形状密度拟合；Symmetry 镜像一致度

用途：区分角色黄点与黄色文字/平台线，核心项是 CoreRatio 与 Symmetry

#### 代码：黄点 HSV 过滤与掩膜追踪

```python
lower_yellow = np.array([22, 80, 185], dtype=np.uint8)
upper_yellow = np.array([32, 255, 255], dtype=np.uint8)
mask = cv2.inRange(hsv, lower_yellow, upper_yellow)

# 后续帧在上一帧坐标半径 20px 局部窗口内执行掩膜模板匹配
match = cv2.matchTemplate(search_crop, self._yellow_dot_template,
                          cv2.TM_CCORR_NORMED, mask=self._yellow_dot_template_mask)
_, score, _, loc = cv2.minMaxLoc(match)
# 得分 >= 0.92 即可在连通域发生形变时持续锁定目标
```
*用途：HSV 阈值覆盖抗锯齿产生的中低饱和边缘像素；首次高分确认后缓存模板，后续帧做 20px 邻域掩膜匹配*

#### 代码：卷轴匹配的 offset=0 反例

```python
# 正确：用独立布尔位记录是否匹配成功
matched_x, matched_y = True, True
if not matched_x:
    offset_x = fallback_offset_x()

# 错误：offset_x 为 0 时会被当成「未匹配」
# if offset_x: ...
```
*用途：offset 为 0 是完全合法的匹配结果，必须用独立布尔位判断是否匹配成功*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 卷轴正好在最左/最顶端时定位漂移到地图另一头 | 把 offset_x 直接写进 if offset_x: 判断，offset=0 被当成「未匹配」而走兜底分支；而 offset=0 是最常见的合法匹配结果之一 | 用独立布尔 matched_x/matched_y 记录匹配是否成功，绝不用 offset 数值的真假来代表匹配状态 |
| 角色站在黄色平台线上时黄点检测丢失或跳变 | 黄点与同色黄色平台线连成一个超长连通域（如 24×6），面积/长宽比全部超出候选范围 | 对粘连块在内部用 5×5~6×6 标准滑动窗口切割候选块，分别参与六项评分；并用上一帧模板做掩膜追踪保底 |

*主题 `T17_12` ｜ 溯源：REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L168、REF_QQ_ALGO:00_系统架构与数据流总览.md#L62-L71、REF_QQ_ALGO:00_系统架构与数据流总览.md#L73-L98、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L63-L87、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L141-L147、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L172-L199、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L204-L215、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L71、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L82、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L83、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L85、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L86、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L72、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L98、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L129、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L130、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L137、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L145、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L152-L156、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L159-L161、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L162-L164、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L208、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L210-L214、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L193-L195、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L197-L199、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L84-L87、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L143、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L127-L156、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L201-L202、REF_QQ_ALGO:01_小地图定位与世界坐标解算.md#L139*

## 17.13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪）

> 人物朝向、攻击新鲜度门控、BotState 七状态战斗机、卡死三级逃逸、怪堆定位、测谎仪透明目标追踪。

#### 攻击新鲜度门控：视觉连贯性与攻击判定必须解耦

两条时间轴分开：人眼视觉允许光流/速度外推在受击闪白 0.2s 内继续画预测框（否则框会闪）；但战斗决策只认「真实模板命中」。硬门控 is_fresh_attack_observation 三条：①obs_age>0.50s（MAX_AGE）直接 False；②光流在 0.30s 内刷新且未超龄→True；③否则要求连续漏检次数 ≤20 且未超龄。只有该函数为 True 的目标才允许画红框并触发普攻/技能。

> 为什么：怪物死亡后有约 0.5s 消散动画，外推框仍然有效；若决策复用视觉框，挂机脚本会持续对着空气挥刀。

#### BotState 七状态战斗机 + 巡逻八阶段子状态（文档标题易误读为八状态）

BotState 枚举实测 7 个成员：IDLE「空闲」/ PATROLLING「巡逻中」/ APPROACHING「靠近怪物」/ ATTACKING「攻击歼灭」/LOOTING「拾取物品」/ UNSTUCK「卡死脱困」/ ATTACK_ONLY_WAIT「仅攻击待命」（原地炮台模式，不巡逻只打贴脸怪）。Note：文档章节标题称「核心状态机架构与状态定义」，正文枚举只有这 7 个，引用时勿写成 8 个。PlatformPatrolFSM 负责平台间动作边推进，共 8 个阶段：OBSERVE→PLAN→EXECUTE→VERIFY→RECOVER→ARRIVED→POSITIONING→DWELLING。每个动作边都必须走「观察-执行-验证」闭环，验证要同时看目标平台 ID/站立带、角色 Y 与目标表面高度、以及动作类型对应的绳梯/下跳证据。

> 为什么：巡逻不是「一次算路一次执行」；不验证落地就推进下一段，会让一次误跳演变成连锁迷路。

#### 卡死三级逃逸与按边失败计数

卡死判据三条任一即触发：①位移停滞 |ΔX|<12 且 |ΔY|<12 持续超 3.5s；②同一动作边连续失败 ≥2 次；③爬梯状态 2.0s 内 Y 无上升。三级逃逸：一级反向走 0.4s + 随机跳跃；二级对失败边施加 +50s 惩罚代价后 A* 重寻路；三级连续 Down+Alt 强制下跳到最底平台。失败计数按「动作边」保存，跑跳抓绳再细分到「源平台-目标平台-绳梯 ID」。

> 为什么：按平台记失败会把整层拉黑，按边记才能只绕开坏的那一段；惩罚用秒级代价让 A* 自然避开而不是硬禁。

#### 怪堆定位四算法：重力射线 / 双清可达 / 平台评分 / 滑窗聚类

①重力射线法：取 YOLO 框底上移 5px 作「脚踝探测点」（避开阴影与受击抖动），屏幕坐标转世界坐标后向下投射，取第一个命中平台，返回 {平台ID:[(世界X,平台表面Y)]}；②双清可达 compute_clear_reach：站上层能打到下层的条件为下层在下方、垂直距 ≤reach_down(130px)、水平有交集；③平台评分 score=(本层怪数+双清借来怪数)×150−路径代价，其中同平台代价=距离×0.3、跨平台有 planner 用 A* 长度、无 planner 默认 500；④滑窗聚类：以每只怪为候选中心统计 ±rx 内怪数，取覆盖最多窗口的几何重心作为落脚点。

> 为什么：怪物框底边在跳跃/受击时不可靠，用脚踝点 + 重力射线比「按 Y 就近匹配平台」稳得多；「双清可达」让站在上层平台时下层怪也计入收益，直接提高单位时间击杀数。

#### 测谎仪目标本质是折射扰动层，表观一致性假设整体失效

测谎仪的真目标不是带贴图的实体，而是动态折射扰动层：目标区域像素等于其正下方石块背景被位移场扭曲后的结果，即 I_target(x,y,t)=I_background(x+Δx, y+Δy)。因此透明后白色轮廓完全失效，模板匹配/SIFT/ORB/倒角匹配都无法直接作用。唯一可用的物理特征是「移动时打破背景纹理平移」产生的帧间差分 ΔI=|I_t−I_(t−Δt)|。

> 为什么：所有基于「同一物体外观稳定或缓慢渐变」的追踪前提在这里都不成立；先检静态形状再算运动向量属因果倒置。

#### 测谎仪三大方案对比：实时差分 / 离线标定 / 三步向量

方案一 realtime_tracker（网页实时监控）：动量差分+空间高斯先验+鼠标掩膜，≥50~80FPS，抗透明最强，但状态机与特殊分支最多；方案二 evaluate_tracker（离线基准评测）：差分+历史环形缓存，≈30FPS，用于产出真值做误差评测；方案三 shape_vector_tracker（独立三步向量）：多角度旋转模板倒角匹配+局域互相关，12~16FPS，架构最清晰但对透明 shader 鲁棒性极差。文档结论：运动差分+时空连续性是唯一物理突破口。

> 为什么：选型时容易被「架构清晰」的方案三吸引，但它与物理事实不符——透明目标在单帧里根本没有稳定轮廓。

#### 攻击判定盒几何与两类扩展盒（回身盒 / 拉扯盒）

以角色身体中心 (P_x,P_y) 建盒：reach_x=武器/技能横向距离（近战约 240px、魔法约 400px）、reach_y_up≈140px、reach_y_down≈140px、behind_x=身后盲区（刀光残留）约 40px。朝右时 Box_x=P_x−behind_x、Box_w=reach_x+behind_x；朝左时 Box_x=P_x−reach_x、Box_w=reach_x+behind_x；两种朝向 Box_y=P_y−reach_y_up、Box_h=reach_y_up+reach_y_down。扩展盒两种：rear_attack_box 判断「身后有怪是否只需转身」；skirmish_box 处理远程职业贴脸（d<60px）时的后退再射击。

> 为什么：朝左朝右的盒子锚点不同（朝右从身后盲区起算、朝左从正前方起算）是常见写反点；漏掉 behind_x 会导致刀光已扫到的怪被判定为不可打。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| ATTACK_OBSERVATION_MAX_AGE_SEC | 0.50 | s | — | 来源 REF_QQ_ALGO；真实模板命中最大容忍时限，超时即判无效目标 |
| ATTACK_OBSERVATION_MAX_MISSES | 20 | 次 | — | 来源 REF_QQ_ALGO；允许的最大连续漏检次数 |
| flow_refresh_window | 0.30 | s | — | 来源 REF_QQ_ALGO；光流刷新在此窗口内视为仍在跟踪 |
| tracker_buffer_ms | 120 | ms | 0 ~ 400 | 来源 REF_QQ_ALGO；目标失活缓冲，GUI 允许 0~400ms、代码默认 120ms |
| tracker_dead_misses | 3 | 次 | — | 来源 REF_QQ_ALGO；连续 3 次大图完整扫描未见即回收目标 |
| stuck_delta_threshold | 12 | px | — | 来源 REF_QQ_ALGO；\|ΔX\|<12 且 \|ΔY\|<12 视为位移停滞 |
| stuck_duration | 3.5 | s | — | 来源 REF_QQ_ALGO；位移停滞持续超过该值判卡死 |
| edge_fail_threshold | 2 | 次 | — | 来源 REF_QQ_ALGO；同一动作边连续失败达到该次数判卡死并触发重寻路 |
| edge_runtime_penalty | 50.0 | 代价 | — | 来源 REF_QQ_ALGO；失败边施加的运行时惩罚代价（秒级量纲） |
| ladder_stall_timeout | 2.0 或 1.20 | s | — | 来源 REF_QQ_ALGO；**文档内部不一致**：§6.1 写 2.0s，§6.3 结尾写约 1.20s，落地前须二选一 |
| patrol_dwell_seconds | 3~8 | s | 3 ~ 8 | 来源 REF_QQ_ALGO；巡逻驻留时长，用于等刷怪 |
| patrol_verify_delay | 0.2~0.4 | s | 0.2 ~ 0.4 | 来源 REF_QQ_ALGO；动作执行后等待落地验证的时长 |
| mob_heap_rx | 180 | px | — | 来源 REF_QQ_ALGO；治愈术水平半宽，滑窗聚类与双清水平判据共用 |
| mob_heap_reach_down | 130 | px | — | 来源 REF_QQ_ALGO；双清可达的垂直深度 |
| mob_heap_x_padding | 25 | px | — | 来源 REF_QQ_ALGO；怪物归平台时水平边缘容差 |
| mob_heap_max_drop_height | 100 | px | — | 来源 REF_QQ_ALGO；向下最大探测距离（合法落脚 -15~100px） |
| mob_heap_weight_count | 150 | 分/只 | — | 来源 REF_QQ_ALGO；平台评分中每只怪的权重分 |
| ankle_probe_offset | 5 | px | — | 来源 REF_QQ_ALGO；YOLO 框底上移量，作脚踝探测点以避开阴影误差 |
| attack_reach_x_melee | 240 | px | — | 来源 REF_QQ_ALGO；普通近战横向打击距离（魔法类约 400px） |
| attack_reach_y_up | 140 | px | — | 来源 REF_QQ_ALGO；技能上方判定跨度 |
| attack_reach_y_down | 140 | px | — | 来源 REF_QQ_ALGO；技能下方判定跨度 |
| attack_behind_x | 40 | px | — | 来源 REF_QQ_ALGO；身后盲区判定距离（刀光残留） |
| skirmish_min_distance | 60 | px | — | 来源 REF_QQ_ALGO；远程职业贴脸阈值，小于该值触发后退再射击 |

#### 公式：怪堆平台评分

```text
score = (本层怪数 + 双清借来的下层怪数) × 150 - 路径代价
```
变量：路径代价：同平台=距离×0.3；跨平台有 planner=A* 路径长度；无 planner=500

用途：选下一个要打的平台；死胡同平台（如 #202）永不作为目标

#### 公式：攻击判定盒（朝右）

```text
Box_x = P_x - behind_x ; Box_y = P_y - reach_y_up ; Box_w = reach_x + behind_x ; Box_h = reach_y_up + reach_y_down
```
变量：P 为角色身体中心；reach_x≈240/400px、reach_y_up/down≈140px、behind_x≈40px；朝左时 Box_x = P_x - reach_x

用途：判断怪物是否在命中范围内；朝左朝右的锚点不同是常见写反点

#### 代码：is_fresh_attack_observation（攻击新鲜度硬门控）

```python
ATTACK_OBSERVATION_MAX_AGE_SEC = 0.50   # 真实命中最大容忍时限
ATTACK_OBSERVATION_MAX_MISSES = 20      # 最大容忍连续漏检次数

def is_fresh_attack_observation(target, now=None):
    current = time.perf_counter() if now is None else float(now)
    obs_age = current - target.last_update_ts
    if obs_age > ATTACK_OBSERVATION_MAX_AGE_SEC:
        return False
    track_age = current - getattr(target, "last_track_ts", 0.0)
    if track_age <= 0.30 and obs_age <= ATTACK_OBSERVATION_MAX_AGE_SEC:
        return True
    misses = getattr(target, "consecutive_full_scan_misses", 0)
    return misses <= ATTACK_OBSERVATION_MAX_MISSES and obs_age <= ATTACK_OBSERVATION_MAX_AGE_SEC
```
*用途：把「视觉可继续画预测框」与「战斗可认定目标有效」解耦，避免对尸体空挥*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 挂机对着怪物尸体持续空挥，或对已消失目标反复施法 | 视觉层为防闪烁允许光流/速度外推在受击闪白期间继续画框，决策层直接复用了这个外推框；怪物死亡后有约 0.5s 消散动画，框仍然存在 | 决策侧只认 is_fresh_attack_observation 为 True 的目标（硬超时 0.5s + 漏检 ≤20）；外推框仅用于渲染 |
| 爬梯卡死的判定阈值在同一份文档里有两个口径 | §6.1 卡死判据写「爬梯状态 2.0s 内 Y 无上升」，§6.3 结尾又写「超过约 1.20s 没有 Y 方向进度」 | 落地前必须二选一并同步修改另一处；建议按「先宽后严」取 2.0s 作初版，再按实测收敛时间调整 |
| 巡逻路径算出后仍反复执行同一条失败边，角色在两点间来回抽搐 | 只按平台记录失败，没有按动作边记录；失败信息无法让 A* 避开具体那一条坏边 | 失败计数按 edge.key 保存（跑跳抓绳再细分到源平台-目标平台-绳梯ID），并对失败边施加运行时惩罚代价（+50） |
| 用名字牌模板在主视口识别角色，换分辨率后完全失效 | 名字牌模板的像素尺寸与游戏运行分辨率强绑定，用 800×600 下截取的模板去匹配 1080p 客户端必然失败 | 模板按目标分辨率重新截取；或先把画面统一 resize 到基准分辨率再匹配 |
| 测谎仪追踪器把石盘上的岩石雕刻当成移动目标 | 企图在单帧上先检出「真假全部实体」再算运动向量，属因果倒置：静态浮雕的轮廓显著性甚至高于透明真目标 | 放弃单帧形状检测，改用帧间差分（运动打破背景纹理平移）作为唯一物理判据，并配合空间高斯先验与鼠标绿准心掩膜 |
| 测谎仪识别输出紧贴鼠标绿准心的坐标，导致准心高频自激抖动 | 绿色准心（#00FF00）移动产生的帧间差分强度是透明目标的 10~20 倍；FXAA/MSAA 抗锯齿让准心边缘有 1~3px 半透明渐变带，硬阈值掩膜无法完全遮盖 | 对绿色像素做 HSV 提取 + 膨胀（Dilate）掩膜后再差分，并把准心邻域整体排除出候选区 |

*主题 `T17_13` ｜ 溯源：REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L48、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L201-L231、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L48-L70、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L353-L400、REF_QQ_ALGO:怪堆定位算法说明.md#L16-L121、REF_QQ_ALGO:liedetect_1013_2/测谎仪算法总结与核心技术难点分析.md#L69-L88、REF_QQ_ALGO:liedetect_1013_2/测谎仪算法总结与核心技术难点分析.md#L138-L158、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L196-L237、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L211、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L212、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L223-L224、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L196、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L197、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L357、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L358、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L389、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L359、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L70、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L66、REF_QQ_ALGO:怪堆定位算法说明.md#L144、REF_QQ_ALGO:怪堆定位算法说明.md#L145、REF_QQ_ALGO:怪堆定位算法说明.md#L146、REF_QQ_ALGO:怪堆定位算法说明.md#L147、REF_QQ_ALGO:怪堆定位算法说明.md#L148、REF_QQ_ALGO:怪堆定位算法说明.md#L24、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L218、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L219、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L220、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L221、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L237、REF_QQ_ALGO:怪堆定位算法说明.md#L75-L96、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L215-L233、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L210-L230、REF_QQ_ALGO:03_多尺度怪物识别与时序追踪.md#L205-L231、REF_QQ_ALGO:05_战斗状态机与多层巡逻决策.md#L376-L400、REF_QQ_ALGO:02_主视口人物识别与朝向判定.md#L243-L244、REF_QQ_ALGO:liedetect_1013_2/测谎仪算法总结与核心技术难点分析.md#L117-L125、REF_QQ_ALGO:liedetect_1013_2/测谎仪算法总结与核心技术难点分析.md#L92-L101*

## 17.14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper）

> 下跳/跳跃边生成的物理判据、梯绳两阶段视觉伺服对齐、ChronoHelper 地图 JSON 结构与量纲问题。

#### 下跳边 DOWN_JUMP 生成：重叠区间收缩 10px + 近层优先 + 遮挡过滤

先算两平台共同水平区间 X_overlap，再两端各收缩 10px 得触发安全区 X_trigger；有效性条件为目标在下方且 35px≤ΔY≤320px、共同区间宽度≥50px（触发区不足则不生成边）。边属性 action="DOWN_JUMP"、trigger_x_range=(安全区)、cost=0.18+ΔY/1000，属确定性高的近层动作，通常优先于绕边或长距离下落。同一源平台的深层下跳还要做垂直通道遮挡过滤：若更深的下跳在计划 X 上会被更近的平台拦截则删除该边。

> 为什么：不收缩 10px 会在平台边缘生成「跳下去踩空」的边；不做遮挡过滤会产生穿越中间平台的假边，寻路算出后必然执行失败。

#### 跳跃边用抛体解算落点（g=2000, vy0=−555, vx=125）

跳跃边不靠人工标注，而是用运动包络反解：g=2000px/s²、起跳垂直速度 vy0=−555px/s、水平速度基准 vx=125px/s、空中水平推进按最多 0.5s 计。最大上升高度 vy0²/(2g)≈77px。落点算法：dy=target_y−source_y，disc=vy0²+2·g·dy，disc<0 表示达不到该高度返回 None；否则 air_time=(−vy0+√disc)/g 取下降支交点，travel=vx·min(0.5, air_time)，落点=launch_x±travel。候选边还需满足落点在目标 Foothold 安全区间、且中间平台不截获轨迹，最后用 confidence（起跳区宽度、落点余量、间隙、反向 force）排序。

> 为什么：把跳跃边当固定距离常量，会在不同高度差平台上全部失效；用抛体公式可从平台几何自动生成整图跳跃边。

#### 梯绳两阶段对齐：小地图粗定位 ±25px → 主视口视觉伺服 ±2px

把 climb_ladder 升级为两阶段闭环：阶段一小地图粗定位，walk_to_x(ladder_x, tolerance=25) 走到宏观邻域；阶段二主视口伺服精对齐，在人物脚底向上 [feet_y−120, feet_y−50] 截 100×70 ROI（头顶安全区，避开头发/披风/武器遮挡），用带 Alpha 掩模的 TM_CCOEFF_NORMED 匹配求梯子中轴视口坐标，ΔX=ladder_vp_x−feet_x，|ΔX|≤2px 判达标，否则按 |ΔX| 自适应脉冲（>8px 按 35ms、2~8px 按 20ms，每次后等 30ms），最多循环 1.0s。

> 为什么：只靠小地图坐标对齐会被 1px≈16wpx 的量化台阶卡死，永远差一到两格；主视口像素级伺服才能收敛到 0~1px。

#### ChronoHelper 地图 JSON 有 32 个文件、两种方言，坐标为单位未标定的栅格

maps\ 下 32 个 JSON，全库共 3608 个点。存在两种字段方言：方言 A 用 position:[x,y] + action + connection（如 王冠之地-完整.json），方言 B 用 type/x/y + action + connection（如 射手训练场1.json）。path_type 取值统计：platform 43、rope 26、jump_climb_section 5、jump/climb_jump_left/climb_jump_right/drop 各 1；action 取值统计：move 2589、climb 621、jumpUp 329、combine 44、jump_climb 13、drop 4、jump 2、climb_jump_left/right 各 3。坐标实测 x∈[6,284]、y∈[10,136]，且相邻平台点步长恒为 1，属粗粒度栅格单位，与 MAC 的 wpx（小地图 1px≈16wpx、地图宽度数千）相差一到两个数量级。

> 为什么：结构上可直接映射成 map_graph 的平台/绳索/跳转边；但坐标必须先标定换算系数才能入图，否则整图尺度差百倍。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| down_jump_dy | 35~320 | px | 35 ~ 320 | 来源 REF_QQ_ALGO；下跳边有效的高度差区间 |
| down_jump_overlap_min | 50 | px | — | 来源 REF_QQ_ALGO；两平台共同水平区间最小宽度 |
| down_jump_trigger_inset | 10 | px | — | 来源 REF_QQ_ALGO；重叠区间两端各收缩量，得触发安全区 |
| down_jump_cost_base | 0.18 | 代价 | — | 来源 REF_QQ_ALGO；下跳边基础代价，完整式 cost=0.18+ΔY/1000 |
| jump_gravity | 2000 | px/s² | — | 来源 REF_QQ_ALGO；跳跃抛体解算使用的重力加速度 |
| jump_vy0 | -555 | px/s | — | 来源 REF_QQ_ALGO；起跳垂直速度，最大上升高度约 77px |
| jump_vx | 125 | px/s | — | 来源 REF_QQ_ALGO；水平速度基准；与 MAC 的 v_max=125wpx/s 同值，是量纲一致的线索但尚未实测确认 |
| jump_air_time_cap | 0.5 | s | — | 来源 REF_QQ_ALGO；空中水平推进时间上限 |
| jump_max_rise | 77 | px | — | 来源 REF_QQ_ALGO；vy0²/(2g) 推导的最大上升高度 |
| ladder_coarse_tolerance | 25 | px | — | 来源 REF_QQ_ALGO；阶段一小地图粗定位容差 |
| ladder_align_tolerance | 2 | px | — | 来源 REF_QQ_ALGO；阶段二主视口伺服达标阈值 |
| ladder_roi | [feet_x-50, feet_y-120, 100, 70] | px | — | 来源 REF_QQ_ALGO；头顶安全搜索区，避开头发/披风/武器遮挡 |
| ladder_match_threshold | 0.70 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；带 Alpha 掩模匹配的接受门限 |
| ladder_match_degrade | 0.65 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；低于该分直接跳过微调、沿用既有小地图对准 |
| pulse_press_ms_far | 35 | ms | — | 来源 REF_QQ_ALGO；\|ΔX\|>8px 时的脉冲点按时长 |
| pulse_press_ms_near | 20 | ms | — | 来源 REF_QQ_ALGO；2px<\|ΔX\|<=8px 时的极小脉冲时长 |
| pulse_wait_ms | 30 | ms | — | 来源 REF_QQ_ALGO；每次点按后等待读下一帧的间隔 |
| ladder_align_timeout | 1.0 | s | — | 来源 REF_QQ_ALGO；微调循环硬上限，超时直接尝试按 Up 抓附以免原地抽搐 |
| pathfinding.teleport | true | bool | — | 来源 REF_CHRONOHELPER；寻路启用传送 |
| pathfinding.teleport_cast_mode | no_monster | 枚举 | — | 来源 REF_CHRONOHELPER；传送施放模式，无怪时才传 |
| pathfinding.jump_attack | false | bool | — | 来源 REF_CHRONOHELPER；是否跳攻；jump_attack_prob=20 |
| pathfinding.enable_rest | false | bool | — | 来源 REF_CHRONOHELPER；挂机休息策略开关；工作 40~60min、休息 1~2min |
| pathfinding.switch_channel_on_people | 3 | 人 | — | 来源 REF_CHRONOHELPER；同图人数达到该值切频道 |

#### 公式：下跳边代价

```text
cost = 0.18 + ΔY / 1000.0
```
变量：ΔY 为上下平台高度差（35~320px）

用途：近层下跳确定性高、代价低，A* 会优先选它而不是绕边

#### 公式：跳跃落点抛体解算

```text
disc = vy0² + 2·g·ΔY ; air_time = (-vy0 + √disc)/g ; travel = vx·min(0.5, air_time) ; land = launch_x ± travel
```
变量：g=2000px/s²、vy0=−555px/s、vx=125px/s、ΔY=target_y−source_y；disc<0 表示达不到该高度

用途：从平台几何自动生成跳跃边，替代人工标注固定跳距

#### 代码：jump_landing_x（跳跃落点解算）

```python
def jump_landing_x(launch_x, source_y, target_y, direction):
    g, vy0, vx = 2000.0, -555.0, 125.0
    dy = target_y - source_y
    disc = vy0 * vy0 + 2 * g * dy
    if disc < 0:
        return None                       # 达不到目标高度
    air_time = (-vy0 + sqrt(disc)) / g    # 下降支交点
    travel = vx * min(0.5, air_time)
    return launch_x + (travel if direction == "right" else -travel)
```
*用途：外部工程按抛体公式从源/目标平台高度差反解水平落点，用于自动生成 JUMP_LEFT/JUMP_RIGHT 边*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 把 ChronoHelper 的地图坐标直接当 MAC 的 wpx 用 | ChronoHelper 的 path 点坐标是粗粒度栅格：全库 3608 个点 x∈[6,284]、y∈[10,136]、相邻点步长恒为 1；而 MAC 小地图 1px≈16wpx、地图宽度量级为数千 wpx，两者相差一到两个数量级 | 只能借鉴其平台/绳索/跳转的拓扑结构与枚举，坐标必须先标定换算系数（或直接用 WZ Foothold 重建）再入 map_graph |
| 跳跃边按固定跳距常量生成，换高度差平台后全部不可达 | 把跳跃当成固定水平位移，忽略了起跳垂直速度与重力决定的运动包络；不同 ΔY 下可达的落点范围完全不同 | 用抛体公式反解落点（g=2000、vy0=−555、vx=125、空中推进 ≤0.5s），并按落点是否在目标 Foothold 安全区间、中间平台是否截获轨迹做有效性校验 |
| 下跳边让角色在平台边缘踩空后掉到不该去的层 | 直接用两平台重叠区间作触发区，没有两端内缩；在重叠边界执行下跳会落空或落到相邻平台 | 重叠区间两端各内缩 10px 作触发安全区，并要求共同区间宽度 ≥50px、ΔY 在 35~320px |

*主题 `T17_14` ｜ 溯源：REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L162、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L162-L199、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L201-L229、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L125-L189、REF_CHRONOHELPER:maps/射手训练场1.json#L1-L11、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L167、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L168、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L163-L165、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L173、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L202、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L202-L203、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L203、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L137、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L147、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L164-L168、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L176、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L194、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L186、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L187、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L188、REF_QQ_ALGO:08_梯绳图元提取与主视口视觉对齐设计.md#L195、REF_CHRONOHELPER:config/config_default.yaml#L96、REF_CHRONOHELPER:config/config_default.yaml#L97、REF_CHRONOHELPER:config/config_default.yaml#L88-L89、REF_CHRONOHELPER:config/config_default.yaml#L86-L94、REF_CHRONOHELPER:config/config_default.yaml#L95、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L213-L221、REF_QQ_ALGO:04_拓扑地图建模与路径规划.md#L162-L173*

## 17.15 外部生态索引·63 仓库 / 43 技术库 / 15 论文（wiki）

> 竞品分层、通用依赖选型、RL 论文路线与「感知-决策-发键」七环节替换视角。

#### wiki 63 仓库按 10 类分层，可作选型与对照清单

总览页把 63 个仓库按用途分 10 类：完整可运行产品（MapleStoryAutoLevelUp / -CN / -CN-KMBox、auto-maple、maplestory-auto-ds、maplestory-opencv-automation）、工程化框架（maplebot-sychen、maplebot-limkoaniun）、感知与子模块（YOLOv8-Training、maplestory-yolo-auto、MS-ML-Bot、rune-breaker、RuneSolver-CS、MapleRuneSolver、MapleCV、artale-agent、MapleStoryDetectionSampleGenerator）、输入层专项（KMBox、maple_script-abc2108、msbot-cpp、Maplestory-Dojo-Bot、FoxFramework）、反检测/答题（anti-detection-test、MapleStoryPlugIn）、手游/模拟器、辅助工具、历史样本（2014–2022）、通用技术库、游戏 AI/RL（maplegym、maplestory-vision-rl、yunseolhwa 等）。仓库元数据（Star/语言/许可证/最近推送）来自 GitHub API，采集于 2026-11-25。

> 为什么：要判断「某个能力是否已有成熟开源实现」时先查这张分类表，比逐个搜仓库快得多；「历史样本」类虽有 2014–2022 的旧方案，但技术演进路径可用来避坑。

#### 43 个通用技术库按环节可查（采集/检测/跟踪/决策/输入/OCR/RL）

技术库索引覆盖 43 个已下载底层依赖，按环节归类并标注许可证与关键接口，例如：采集 DXcam(MIT, dxcam.create/start/grab)、D3DShot、windows-capture(WGC 可抓遮挡)、python-mss；检测 ultralytics(AGPL-3.0)、supervision(MIT, sv.Detections/InferenceSlicer)、yolov5；跟踪 ByteTrack(MIT)、boxmot(AGPL-3.0)、norfair；决策 py_trees(行为树)、transitions(声明式 FSM)；状态估计 filterpy(KalmanFilter)；输入 Interception(LGPL 非商用)、pydirectinput、pyautogui、pynput；寻路 python-pathfinding(A*Finder)；OCR PaddleOCR-json / RapidOCR / EasyOCR；RL stable-baselines3、gymnasium、cleanrl、tianshou、d3rlpy、dreamerv3。

> 为什么：许可证直接影响能否商用：ultralytics 与 boxmot 是 AGPL-3.0、Interception 是非商用 LGPL，闭源分发前必须先看这一列，避免选完才发现不能打包。

#### 15 篇 RL 论文的分阶段阅读路线

按能力递进分组而非按年份：入门 DQN(2013)→A3C→PPO 建立值函数法与策略梯度的分野；进阶 Rainbow→SAC→TD3 看现代值函数与 Actor-Critic 的改进点；分布式 IMPALA 理解多环境采样架构；探索 Curiosity→HER 解决稀疏奖励；前沿 MuZero→DreamerV3→Decision Transformer 对应模型学习/世界模型/序列建模三条路线；对照 DDPG、TRPO、Evolution Strategies 作连续控制与无梯度备选。每篇都标注了与 bot 的关联，如 PPO 对应 MapleAITrainer 的 PPO+CnnPolicy、SAC 的样本效率优势适合「真实客户端不能快进」的场景。

> 为什么：冒岛这类长任务样本效率是瓶颈，文档直接给出优先级：Dueling+Multi-step+Prioritized 是低成本三件套。

#### 目标检测三板斧与多目标跟踪器的选择依据

检测三条路线：模板匹配（cv2.matchTemplate TM_CCOEFF_NORMED + 阈值 + NMS，零训练、CPU 可跑，但对光照/缩放/新皮肤/半透明特效敏感，素材要手工截）；颜色/形态学/轮廓（HSV→inRange→开闭→connectedComponentsWithStats，极快但对配色稳定性依赖强）；深度学习（YOLO 输出框+类别+置信度，抗外观变化但要数据标注与推理优化）。推荐：单地图外观稳定用模板+颜色兜底；多地图多皮肤长期维护用 YOLO+ONNX Runtime；符文/小游戏固定图形用形态学+几何判定。跟踪器对比：SORT（最快、遮挡易 ID switch）、DeepSORT（多一次 ReID 前向）、ByteTrack（用低分框捞回遮挡目标，不用 ReID 也能降漏检）、BoT-SORT（加相机运动补偿）、OC-SORT（动量一致性）。bot 场景最关心 IDF1 与 IDs，而不是 MOTA。

> 为什么：没有跟踪器时「逐帧独立选目标」会打一枪换一个地方；选跟踪器看的是 ID 保持而不是检测精度。

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 训练了地形/绳索检测模型却完全不参与决策 | 多模型方案常见「训了不用」：maplestory-yolo-auto 训练了地形/绳索/可跳/可下的双模型，但地形模型实际未接入决策 | 先定义清楚哪个模型喂给哪一层（感知→决策→动作），再决定是否训练；否则只是增加维护成本与推理开销 |

*主题 `T17_15` ｜ 溯源：REF_WIKI_INDEX:00-总览与对比.md#L11、REF_WIKI_INDEX:00-总览与对比.md#L9-L23、REF_WIKI_INDEX:技术库索引.md#L5-L56、REF_WIKI_INDEX:论文索引.md#L9-L18、REF_WIKI_INDEX:算法与技术专题.md#L95-L137、REF_WIKI_INDEX:算法与技术专题.md#L114*

## 17.16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量

> Q-H04/H05/H07/H10/H11 与续问2~5 全部闭合后的唯一口径：四态阈值、10 条真实失败码、canonical 键格式、force_base 接口，以及源码已有的按键安全三层上限。

#### 按键时长有三层职责，互不替代

①**配置层**：`[input.hold_seconds] min=0.04 / max=0.20`（config/default.toml:49-52）。`InputConfig.hold_min` 只在 `__post_init__` 校验 `0 < hold_min < hold_max`，**运行时无任何使用点**；`hold_max` 只在装配看门狗时参与 `max(hold_max, motion.max_sustain_seconds)`（loop/wiring.py:187-194）。②**采样层**：`InputHumanizer` 用 `key_hold_base * exp(sigma * N(0,1))` 纯净产出，不做任何区间钳制。③**执行/看门狗层**：单次孤立脉冲硬上限 `MAX_KEY_HOLD_SECONDS = 0.2`（loop/runner.py:92、loop/route_runner.py:56）；看门狗另有 `HARD_MAX_HOLD_SECONDS = 5.0`（safety/watchdog.py:58）与 `DEFAULT_TIMEOUT_FACTOR = 2.0`（L64），默认超时 = 2.0 × 0.2 = 0.4s。

> 为什么：H10 要对 rng_sample 做全量 ln 单样本 KS，前提正是「采样层没被钳制」；若误以为 0.04 是下限护栏，就会去剔除左尾样本，反而把分布截断 12.5%。

#### 看门狗硬上限 2026-11-29 由 2.0s 放宽到 5.0s 的原因

方案 B 改为「持续按住直到预测停车点」后，一次直线行走可能按住 2~4 秒（实测走 300 world px 需 2.56s），旧的 `HARD_MAX_HOLD_SECONDS = 2.0` 会在正常行走中途强制断键，把顺滑移动打断成「走一下停一下」。放宽到 5.0 的依据：满速 128.75 world px/s × 5s = 643 world px，超过任何单次直线行走需求，同时远小于暴走事故的时间尺度；且该值只允许配置调小，不能调大。

> 为什么：安全上限不是越小越安全——上限低于正常动作时长会成为功能故障源，比「放宽」更危险。

#### 疲劳四态阈值定稿：75/85 与 35/45 两组滞回带

四次收敛后的唯一口径：`FRESH_EXIT_STEADY = 75.0`（FRESH→STEADY，无滞回上限）、`FRESH_ENTER_FRESH = 85.0`（STEADY/RESTING→FRESH，构成 [75,85] 滞回带 10 点）、`FATIGUED_ENTER_ENERGY = 35.0`（STEADY→FATIGUED）、`FATIGUED_EXIT_STEADY = 45.0`（回程，[35,45] 滞回）。取 75 而非 70/60 的理由：RESTING 睡满重置区间 [85,100] 均值 92.5，以 75 退出使 FRESH 消耗 17.5 点（约 22.6%）、STEADY 40 点（约 51.6%）、FATIGUED 20 点（约 25.8%），与 H10 的 15~30% / 40~60% / 15~30% 目标区间吻合。

> 为什么：阈值不是拍脑袋定的，是从 H10 的四态时长占比反推出来的；改阈值必须重算占比，否则 H10 必挂。

#### RESTING 必须保留两条独立入口，35 不得放开给常规衰减

`REST_ENTER_ENERGY = 15.0` 是常规衰减主入口（仅 FATIGUED 态 + 安全门控通过）；`REST_ENTER_AFTER_CAPTCHA = 35.0` 只在测谎接管结束、扣 18 点后的**那一帧**生效；若该瞬间门控未通过则只切回 FATIGUED，不挂起 35 入口，后续常规 tick 仍只认 15.0。稳态核算：单轮净消耗 92.5−15=77.5 点，RESTING 均值 75s、活跃周期约 1500s，占比 75/(1500+75)≈4.76%，落 H10 的 3~10% 目标区间。

> 为什么：若把 35 当成常规入口，正常衰减也会频繁触发长休，RESTING 占比必然冲破 10% 上限。

#### FailureReflector 必须用 A03 的真实 FailCode，不能自造码名

Q-H11 初版自造了 10 个码名（ROPE_GRAB_FAIL / ATTACK_WHIFF / PLATFORM_STUCK / OVERSHOOT …），与 A03 的 10 条真实码（ROPE_APPROACH_TIMEOUT / ROPE_GRAB_MISSED / NAV_STUCK_NO_PROGRESS / TELEPORT_COLLISION / WHIFF_EMPTY_SWING / CAST_LOCK_OVERLAP / FRAME_STALE / OVERRIDE_TIMEOUT / INPUT_CHANNEL_FROZEN / DIED_RECOVER_FAILED）**零条同名**。定稿改为全量对齐 A03，原语义映射进已有码：过冲/欠冲/跳台失败→NAV_STUCK_NO_PROGRESS（附 detail.sub_reason），TARGET_LOST→WHIFF_EMPTY_SWING 或直接走 MOT 结算。聚合阈值：ROPE_APPROACH_TIMEOUT 3、ROPE_GRAB_MISSED 3、NAV_STUCK_NO_PROGRESS 3（爬绳边 2）、TELEPORT_COLLISION 2、WHIFF_EMPTY_SWING 4、CAST_LOCK_OVERLAP 3、FRAME_STALE 3、OVERRIDE_TIMEOUT 2、INPUT_CHANNEL_FROZEN 1、DIED_RECOVER_FAILED 1（后三条零容忍）。通道/帧类故障一律 `clean=False`，不进 SceneTuner 评分。

> 为什么：自造码名会让 FailureReflector 的聚合键永远匹配不到日志里的 FailCode，整套自调整静默失效。

#### SessionMemory 键直接用 canonical edge_id，用独立字段区分边与节点

定稿：`failures` 字典键与 JSON 落盘键**直接用 canonical `target_id`**（边如 `CLIMB_ON:plat_12->rope_3@420`，节点如 `plat_12`），彻底废弃 `edge:` / `node:` 前缀拼接；边与节点由 `FailureRecord.target_kind: Literal["edge","node"]` 区分。零碰撞保证：canonical edge_id 必含 `:`、`->`、`@`，而 A07 node_id 禁止含 `->` 与 `@`，词法天然互斥。节点键与 A07 的 node_id / snap_node 返回值 / edge_id 里的 src_id、dst_id 100% 同源。加载时须校验外层 key == record.target_id，且 `EdgeType(edge_type).name` 与 target_id 前缀一致，否则丢弃脏记录。

> 为什么：A* 拓扑图、PathLatch、edge_blacklist、SessionMemory、FailureReflector 与 JSONL 日志只认单一格式，任何一处另起格式，同一条边就查不到，软惩罚直接失效。

#### 三种回血事件：只有 RESTING 走随机，另两条必须确定性

①`RESTING` 睡满重置：`rng.uniform(85.0, 100.0)`，走 `stream="fatigue"`、`tag="humanize.rest_recover"`、`dist="uniform"`，**必须写 rng_sample** 五元组，否则 Run1/Run2 的 energy 重置点会分叉。②短发呆回血 `IDLE_RECOVER_PER_SEC = 0.15`：`delta = min(100−energy, elapsed_idle_s × 0.15)`，纯确定性，只有「是否发呆 / 发呆多久」由 idle 子流采样。③断线重连回血 `offline_s × 0.1`：`energy = min(100, energy + offline_s × 0.1)`，纯线性确定性，重连后 energy ≥ 85 直接切回 FRESH。

> 为什么：把后两条也造成随机采样，会让消耗随机流序号，导致 H10 的逐条对齐在无关事件处错位。

#### 疲劳调节量：作用面 7 项、乘系数形式与唯一钳制顺序

**作用面**（严格遵循 Q-H04：疲劳只调控 P5/IDLE，P0~P4 免疫）：受影响——按键按住时长（变长）、两次按键间隔（变长）、平台停留时长（变长）、发呆触发概率（升高）、微停顿时长（变长）；不受影响——攻击连按间隔、攻击后摇等待（P4 战斗热路径，恒乘 1.0）。

**数学形式**（按参数类别固定，不混用同一参数的口径）：时长类 `t_fatigued = t_raw × k_dur(state)`；概率类 `p_eff = min(1.0, p_base × k_prob(state))`；免疫类 `t_combat = t_base × 1.0`。`k_dur` = 1.00/1.08/1.18，`k_prob` = 1.00/1.30/1.80（FRESH/STEADY/FATIGUED 三档阶梯，不做逐帧连续插值）。

**钳制顺序（唯一）**：`采样（无钳制） → 乘疲劳系数 → 执行前单次 clamp[MIN_KEY_HOLD_SECONDS, MAX_KEY_HOLD_SECONDS]`。不能先钳后乘：0.19s×1.18=0.224s 会突破 0.20 硬上限；若再补二次钳制，左尾由 0.02 抬到 0.0236s，`[0.02, 0.0236)` 成分布空洞，而 rng_sample 在乘系数与钳制前已原样落盘，全量 ln KS 不受截断影响。

**单调性断言**（可直接写单测）：同一随机样本下，档位由 FRESH 递增到 FATIGUED，`t_fatigued` 与 `p_eff` 均单调不减。

> 为什么：拟人化的目的是让节奏随疲劳「变慢」而不是「变乱」；把系数做成阶梯而非连续函数，是为了让同一 seed、同一档位下的复现结果逐条相等（H10 前提）。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| HARD_MAX_HOLD_SECONDS | 5.0 | s | — | 来源源码；看门狗强制断键硬上限，配置只能调小。2026-11-29 由 2.0 放宽到 5.0（方案 B 持续按住可能达 2~4s） |
| DEFAULT_TIMEOUT_FACTOR | 2.0 | 倍 | — | 来源源码；看门狗默认超时倍数，阈值 = 2.0 × 单次最大按住时长 |
| DEFAULT_MAX_HOLD_SECONDS | 0.2 | s | — | 来源源码；看门狗默认单次按住参考值，与 loop/runner.py 的 MAX_KEY_HOLD_SECONDS 一致，非采样钳制 |
| MAX_KEY_HOLD_SECONDS | 0.2 | s | — | 来源源码；单次孤立脉冲按键的真实硬上限，下发前夹紧 humanizer 输出 |
| DEFAULT_KEY_HOLD_SECONDS（runner） | 0.1 | s | — | 来源源码；主入口 runner 的默认按住时长。注意 route_runner 中同名常量为 0.06，两者不是同一常量 |
| DEFAULT_KEY_HOLD_SECONDS（route_runner） | 0.06 | s | — | 来源源码；旧版开环对照模块 route_runner 的同名常量，值与 runner 不同，引用时须区分文件 |
| atk_front_px | 155.0 | px | — | 来源源码；CombatConfig 攻击前向距离 |
| primary_front_px | 115.0 | px | — | 来源源码；主目标前向距离，源码只校验 0 < primary_front_px < atk_front_px，无上下界收紧 |
| recovery_seconds | 0.22 | s | 0.2 ~ 0.25 | 来源源码；攻击后摇，硬校验 0.2 <= recovery_seconds <= 0.25，仅剩 +0.03s 余量 |
| FRESH_EXIT_STEADY | 75.0 | energy | — | 设计稿（FatigueStateMachine 源码不存在）；FRESH→STEADY 下降阈值，无滞回，取值由 H10 四态占比反推 |
| FRESH_ENTER_FRESH | 85.0 | energy | — | 设计稿；STEADY/RESTING→FRESH 重入阈值，与 75.0 构成 10 点滞回带，并与 RESTING 重置下界对齐 |
| FATIGUED_ENTER_ENERGY | 35.0 | energy | — | 设计稿；STEADY→FATIGUED 下降阈值 |
| FATIGUED_EXIT_STEADY | 45.0 | energy | — | 设计稿；FATIGUED→STEADY 滞回恢复阈值，与 35.0 构成 10 点滞回带 |
| REST_ENTER_ENERGY | 15.0 | energy | — | 设计稿；RESTING 常规衰减主入口，仅 FATIGUED 态且安全门控通过时生效 |
| REST_ENTER_AFTER_CAPTCHA | 35.0 | energy | — | 设计稿；RESTING 测谎恢复瞬时入口，仅在测谎接管结束那一帧生效，不得放开给常规 tick |
| RESTING 重置区间 | [85.0, 100.0] | energy | 85 ~ 100 | 设计稿；睡满后 energy = rng.uniform(85.0, 100.0)，均值 92.5，是四态占比核算的基准 |
| IDLE_RECOVER_PER_SEC | 0.15 | energy/s | — | 设计稿；短发呆回血速率，纯确定性积分 delta = min(100−energy, elapsed_idle_s × 0.15)，不产生 rng_sample |
| offline_recover_per_sec | 0.1 | energy/s | — | 设计稿；断线重连回血速率，energy = min(100, energy + offline_s × 0.1)，纯线性确定性 |
| MIN_KEY_HOLD_SECONDS | 0.02 | s | — | **新增设计（源码无）**；执行前下限脉冲保底，放 RouteRunner/Runner 与 MAX_KEY_HOLD_SECONDS 成对，禁止放进采样层 |
| DEFAULT_CAST_GUARD_MARGIN_S | 0.0 | s | 0 ~ 0.08 | **新增设计（源码无）**；CombatConfig 新增字段，CAST_LOCK_OVERLAP 时按 +0.02s 步进叠加在 recovery_seconds 之后 |
| CAST_GUARD_MARGIN_MAX_S | 0.08 | s | — | **新增设计（源码无）**；cast_guard_margin_s 的安全上界，防过度拖慢攻击节奏 |
| DEFAULT_ROPE_GRAB_HOLD_S | 0.10 | s | 0.06 ~ 0.2 | **新增设计（源码无）**；抓绳基准按住时长，由 SceneTuner("rope") 档位系数驱动；原拟名 rope_hold_duration_s 已废 |
| ROPE_GRAB_HOLD_MIN_S | 0.06 | s | — | **新增设计（源码无）**；rope_grab_hold_s 下界，防过短被客户端吞键 |
| k_dur（FRESH/STEADY/FATIGUED） | 1.00 / 1.08 / 1.18 | 倍 | 1 ~ 1.18 | 疲劳时长系数（单调不减）；**先乘后钳**，乘在采样值上、不改进分布形状参数；P4 战斗参数恒乘 1.0 |
| k_prob（FRESH/STEADY/FATIGUED） | 1.00 / 1.30 / 1.80 | 倍 | 1 ~ 1.8 | 疲劳概率系数；作用于发呆/微停顿触发概率，结果截断到 [0,1] |
| 钳制顺序 | 采样(无钳制) → 乘系数 → clamp[0.02,0.20] | 顺序 | — | 全局只钳一次；先钳后乘会让 0.19s×1.18=0.224s 突破 0.20 硬上限，二次钳制又会把左尾从 0.02 抬到 0.0236 制造分布空洞 |
| 灰度 Stage1 窗口（Dry-Run） | ≥30 min 且 ≥1800 帧 / ≥100 次决策回放 | 时长 | — | 只校验分布与通道，实操指标 N/A；升阶冷却 30 min |
| 灰度 Stage2 窗口（Walk-Only） | ≥60 min 且 ≥50 次 walk_to_x 往返 | 时长 | — | 抓绳成功率、空挥率在本阶段 N/A；升阶冷却 30 min |
| 灰度 Stage3/4/5 窗口 | ≥2 h（≥40 次爬绳） / ≥4 h（≥300 次攻击循环） / ≥8 h | 时长 | — | Stage4 需覆盖 ≥2 个疲劳周期；Stage5 或两个 ≥4 h 连续班次；冷却 1 h / 2 h / 终态 |
| 升阶日历上限 | 1 | 次/自然日 | 1 ~ 1 | 每次升阶只引入单一变量，便于归因；自动回滚后必须人工解除回滚锁才可继续 |
| 单图卡死率阈值（Stage2/3/4/5） | ≤1.0 / ≤0.5 / ≤0.5 / ≤0.2 | 次·h⁻¹ | — | 回滚线：Stage2 ≥3、Stage3 ≥2 次·h⁻¹ |
| 抓绳成功率阈值（Stage3/4/5） | ≥90% / ≥92% / ≥95% | % | 90 ~ 100 | Stage3 含重试需 ≥98%；回滚线 Stage3 <80%、Stage4 <85% |
| 连按空挥率阈值（Stage4/5） | ≤12% / ≤10% | % | 0 ~ 12 | Stage1~3 不可用（无战斗）；回滚线 >20% |
| 测谎响应 p95 阈值（Stage3/4/5） | ≤1500 / ≤1500 / ≤1200 | ms | — | Stage5 若与 Q-D01 冲突以 Q-D01 为准；回滚线 Stage3 >2500 ms |
| 测谎触发率相对基线 | ≤+20%（Stage3）/ ≤1.0x（Stage5） | 倍 | — | Stage3 回滚线 ≥2.0x、Stage5 ≥1.5x；用于识别拟人化把节奏拖慢到触发抽检 |
| KS 检验判定 | p≥0.05 通过 / p<0.01 回滚 | p | 0.01 ~ 1 | 前提是采样层为对数正态（本仓库 RandomSource.lognormal 已支持）；uniform 采样下该检验不成立 |
| DEFAULT_KEY_HOLD_MS | 60 | ms | — | **本仓库源码现有（2026-12-09 起）**；`press_key` 未传时长时的默认值，取代原 `randint(45,75)`；执行层不采样，采样由调用方决定 |
| MIN_KEY_HOLD_MS | 20 | ms | — | **本仓库源码现有**；单次按键下限，拦「后端吞掉 <20ms 脉冲导致的丢键」，与 18.3.4 的 MIN_KEY_HOLD_SECONDS=0.02s 同义（这里是毫秒实现） |
| MAX_KEY_HOLD_MS | 200 | ms | — | **本仓库源码现有**；单次按键上限，拦误传长值把按键变成持续按住；对应外部工程 MAX_KEY_HOLD_SECONDS=0.2s |
| humanize_idle_enabled | true | 开关 | — | **本仓库源码现有（2026-12-09 接线）**；发呆总开关，默认开；关闭后 `_idle_controller` 为 None，`_maybe_idle` 直接返回 |
| humanize_idle_retry_sec | 60 | s | 60 ~ 60 | **本仓库源码现有**；正常巡逻间隙的发呆尝试间隔，即最坏情况每 60s 才可能发呆一次（每次 1~3s） |
| 发呆中断判定 | stop_event / 100ms 分片 / 来怪即醒 | 策略 | — | **本仓库源码现有**；`_idle_wait` 每 100ms 检查 `stop_event` 与 `_fresh_monster_tracks()`，来怪返回 `mob_in_view` 走普通打断（不僵直），急停返回 `emergency_stop` |
| humanize_idle_dwell_retry_sec | 180 | s | 180 ~ 180 | **本仓库源码现有（2026-12-09 接线）**；P5 空闲期（平台停留结束且无战斗续留）发呆的最小间隔；与 `_maybe_idle` 的 60s 节流共用同一个 IdleController，冷却不叠加 |
| rng_sample_enabled | false | 开关 | — | **本仓库源码现有（2026-12-09）**；是否把五元组落 JSONL；默认关，验收时打开（`logs/rng_sample.jsonl`） |
| rng_sample_path | logs/rng_sample.jsonl | 路径 | — | **本仓库源码现有**；`JsonlSampleSink` 输出文件，目录不存在会自动创建 |
| rng_sample_max_rows | 200000 | 行 | 200000 ~ 200000 | **本仓库源码现有**；达上限后写一条 `{"event":"truncated"}` 并停写，防止无人值守跑满磁盘；每 200 行 flush 一次 |
| humanize_fatigue_enabled | true | 开关 | — | **本仓库源码现有（2026-12-09）**；是否启用疲劳四态；关闭后 `k_dur`/`k_prob` 恒为 1.0，发呆退回固定 60s/180s 节流 |

#### 代码：拟人化 tick：10Hz 节流 + 真实 dt 补算 + 不可变快照

```python
import time
from dataclasses import dataclass

TICK_INTERVAL_S = 0.1      # 10Hz 节流
MAX_DT_CLAMP_S = 10.0      # 防系统休眠跳变


@dataclass(frozen=True)
class FatigueSnapshot:
    energy: float
    state: str
    k_dur: float
    k_prob: float


class FatigueTicker:
    """只由决策线程写；其他线程只读 latest 快照。"""

    def __init__(self, fsm):
        self._fsm = fsm
        self._last_ts = time.monotonic()
        self.latest = FatigueSnapshot(fsm.energy, fsm.state, 1.0, 1.0)

    def tick(self, now):
        dt = now - self._last_ts
        if dt < TICK_INTERVAL_S:
            return
        # 阻塞动作期间线程停摆，返回后按真实 dt 一次性补算
        self._fsm.consume(min(dt, MAX_DT_CLAMP_S))
        # 切态只在安全边界提交，不在抓绳/位移半途生效
        self._fsm.commit_if_safe()
        self._last_ts = now
        self.latest = FatigueSnapshot(
            self._fsm.energy, self._fsm.state,
            self._fsm.k_dur(), self._fsm.k_prob(),
        )
```
*用途：挂在决策线程内，按 monotonic 真实时间差节流到 10Hz，阻塞返回后一次性补算精力，切态只在安全边界生效*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 审查结论写成「源码中不存在某模块」，实际是本地镜像漏了整个目录 | 只凭 Glob/Grep 在镜像目录里零命中就判定不存在，没有顺着调用方的 import/引用点去反查；`safety/` 目录整体漏镜像时，`safety/watchdog.py` 及其 `HARD_MAX_HOLD_SECONDS` 会表现成「凭空消失」 | 判定「不存在」前必须先 Grep 该符号在调用方的引用；若引用存在而定义缺失，结论应写「镜像缺失，待补」而不是「源码不存在」。`safety/` 两工程共 8 文件已补镜像 |
| 自调整模块的聚合键永远匹配不到日志，整套反思机制静默失效 | FailureReflector 自造了一套失败码名（ROPE_GRAB_FAIL / ATTACK_WHIFF / PLATFORM_STUCK …），与 A03 的 10 条真实 FailCode 零条同名，日志里根本不会出现这些码 | 聚合键第一列强制取 A03 的真实 FailCode；新增语义通过 detail.sub_reason 或 edge_type 路由，不新造一级码 |
| 把按键时长的 [0.04,0.20] 当成采样钳制，做 ln KS 时剔掉左尾，分布被截断 | 误以为配置层的 hold_min/hold_max 会在运行时抬升/封顶采样值。实际 hold_min 无任何使用点、hold_max 只用于算看门狗阈值；以 key_hold_base=0.060、sigma=0.35 计算，左尾 <0.04s 约占 12.5%（z≈−1.16），剔掉就等于人为截断对数正态 | 采样层保持纯净，H10 对 rng_sample 做全量 ln 单样本 KS（p≥0.05）；需要下限护栏时新增执行层 MIN_KEY_HOLD_SECONDS，不放采样层 |
| 调用 force_fallback_base() 后参数仍在学习档，所谓「立即回基准」实际无效 | 只改了 ThreadSafeTunerHub 的快照，没改 SceneTuner._current；下一次 select() 仍按 _exploit() 选出旧高分档并重新覆盖 _current | 双端协同：SceneTuner 新增 force_base(*,now) 内部 _current=_base 并 _save_state；Hub 在 force 期间旁路 select() 直接返回基准档；两者共用 _fallback_to_base 私有方法 |
| 疲劳调节上线后个别按键超过 0.20s 硬上限，或 ln KS 左尾被裁 | 把钳制放在乘系数之前（先钳后乘），再为兜底补一次钳制：0.19s×1.18=0.224s 突破上限，二次钳制又把左尾由 0.02 抬到 0.02×1.18=0.0236s，[0.02,0.0236) 变成分布空洞 | 顺序固定为「采样（无钳制）→ 乘疲劳系数 → 执行前单次 clamp[0.02,0.20]」；采样层只负责产出纯净样本与 rng_sample，护栏只在执行层钳一次 |
| 把 MAX/DEFAULT/MIN 三个按键时长常量一并当「本仓库源码现有」引用 | 三者归属不同：MAX_KEY_HOLD_SECONDS=0.2 与 DEFAULT_KEY_HOLD_SECONDS（0.1/0.06）在外部工程 E:\\AI\\AI2\\MaplePilot\\loop\\runner.py#L92、route_runner.py#L56-L58；MIN_KEY_HOLD_SECONDS=0.02 两边源码都没有，是新增设计 | 参数表 context 逐条标注来源（外部工程 / 新增设计），不写行号则不写「源码现有」；引用前先在本仓库 src 下 Grep 同名常量，零命中即不得标源码现有 |
| 照抄外部工程的落点（loop/runner.py、IdleController）去改本仓库，结果找不到文件 | 顾问给的是 MaplePilot 的装配位置：输入采样在 behavior/input_humanizer.py、发呆调度在 loop/idle.py#L60（MaplePilot-Open-v2；闭源版已无 behavior/idle.py）、按键上限在 loop/runner.py；本仓库是 src/behavior/{random_source,input_humanizer,idle}.py，既没有 loop/ 包，也没有 runner/IdleController 调度器 | 按落点映射表改写宿主：乘系数→motion_controller/platform_patrol_fsm，钳制→core/input_driver.press_key，发呆调度→combat_fsm 的 _rest_phase；映射表见第七轮报告第三节 N21 |
| 用 IdleController 接管 RESTING 长休，决策线程被同步阻塞成「输入饥饿」 | `IdleController.idle()` 走同步 `wait_interruptible()`；在 25Hz 主决策线程里阻塞 30~120s，未注册进中断源的状态变化（刷怪、Boss 图切换、精力刷新、路径重算）全部无法轮询，P4 只能被动挨打 | 长休不交给 IdleController：由 P5 派发门挂起巡逻，`IdleController` 只服务 3 态短发呆（收到 RESTING 必须返回 `should_idle=False`，续问3-3 已定） |
| 在 FSM 的 tick() 入口加 fatigue_hold 直接 return，导致按键卡死与互等死锁 | 入口 return 会跳过松键、后摇结束与状态退出路径；若发生在 PHASE_RECOVERY 或持键移动中，移动键长按不释放；同时形成「上层等 FSM 结束、FSM 入口直接 return」的互相等待 | 挂起点放在**派发层**而不是 FSM 入口：不发起新动作，但允许已发起的原子动作自然收尾，落地后调 `InputDriver.release_all_keys()` 清残留键 |

*主题 `T17_16` ｜ 溯源：第六轮回答审查与续问.md、REF_MAPLEPILOT_OPEN_V2:safety/watchdog.py#L58-L67;REF_MAPLEPILOT:core/config.py#L268-L285;续问5-1、REF_MAPLEPILOT_OPEN_V2:safety/watchdog.py#L46-L58、Q-H04;续问3-3;续问4-1、续问4-2、Q-H11;续问4-3、Q-H05;Q-H06;续问3-1;续问4-4、Q-H04;Q-H08;Q-H10;续问4-6、续问6-1、REF_MAPLEPILOT_OPEN_V2:safety/watchdog.py#L58、REF_MAPLEPILOT_OPEN_V2:safety/watchdog.py#L64、REF_MAPLEPILOT_OPEN_V2:safety/watchdog.py#L67、REF_MAPLEPILOT_OPEN_V2:loop/runner.py#L92、REF_MAPLEPILOT_OPEN_V2:loop/runner.py#L106、REF_MAPLEPILOT_OPEN_V2:loop/route_runner.py#L58、REF_MAPLEPILOT_OPEN_V2:decision/combat.py#L38、REF_MAPLEPILOT_OPEN_V2:decision/combat.py#L40、REF_MAPLEPILOT_OPEN_V2:decision/combat.py#L45、续问4-1、续问4-1;续问4-6、续问4-6、续问5-1、续问5-2、续问6-3、续问6-1;续问6-3、CODE_MAIN:src/core/input_driver.py、CODE_MAIN:src/engine/combat_fsm.py、CODE_MAIN:src/gui/app.py、CODE_MAIN:src/behavior/random_source.py、续问6-2、第五轮回答审查与续问.md#N15;第六轮回答审查与续问.md#N19、续问4-3、续问4-7;续问5-1、Q-H07;续问4-5、第七轮回答审查与续问.md#N20、第七轮回答审查与续问.md#N21、第八轮回答审查与续问.md#N23;续问3-3、第八轮回答审查与续问.md#N23*

## 17.17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系

> 对 PyInstaller exe 做 CArchive→PYZ 解包与反汇编，实证其黄点检测算法、小地图内框矩形检测、坐标体系（无世界坐标换算、无滚动补偿）与地图加载机制；解释 maps1\ 不被识别的根因。

#### 黄点检测：distanceTransform 限半径 + 逐圈膨胀双闸门（ChronoHelper 实证）

反汇编 `小地图截图.py` 得到完整黄点流程：对 core（#ffff88 旧版 + #fdfd7d/#fefe7d 亮黄中心）做连通域，每块用 distanceTransform(~core) 取 dist≤8 的近邻作扩张边界，再逐圈 3×3 膨胀（最多 10 圈），每圈只保留落在 bright 掩膜内的像素；两道闸门：单圈新增 ≤14、总面积 ≤110，任一越限即停。终检面积 ≥6、外接宽/高 ≤18；中心取 (reg & core) 的包围盒中心，core 为空才退到 bright。多 core 块时取 core 像素最多者，按窗口标题涂红/蓝。私服 #ffdd44/#ffee22 另走矩形宽高 3~8、面积 20~42 的分支。

> 为什么：用距离变换限制扩张半径 + 单圈新增量硬上限，是防止黄点沿地图黄色平台线/文字无限蔓延的关键；中心优先落 core 而非整块质心，避免 bright 拖尾把坐标拉偏。该算法可直接移植到 MAC 的小地图黄点识别。

#### 黄点颜色阈值：brown 排除层 + core 双层 + bright 扩张层（BGR）

定义 yg = min(R,G) − B（int16）。brown 层（地图棕黄，排除）：R∈[90,175]、G∈[90,175]、B∈[18,60]、yg∈[45,130]。core_legacy（#ffff88，BGR=(136,255,255)）：B==136 且 G==255 且 R==255。core_bright_center：R≥242 且 G≥242 且 B∈[112,150] 且 yg≥98 且非 brown。bright（可向外扩张）：R≥232 且 G≥225 且 yg≥72 且 B≤145 且非 brown。最终 core = core_legacy | core_bright_center。

> 为什么：先剥 brown 再判 core/bright，是区分「角色黄点」与「地图上大量棕黄装饰」的核心；单靠 HSV 黄色阈值必然把平台线/文字一并吸入。

#### 小地图内框矩形：ROI 内颜色连通域 + 三级降级 + 边框剥离 + 锁定缓存

ROI 默认左上角 (0,0,484,368)。按窗口标题取内框深色下限 lo_bgr：MapleStory Worlds/楓星/创艺079 → (150,150,150)，ChronoStory/童话小镇 → (238,238,238)。inRange(lo,255) 取前景，4 连通找候选，过滤「不贴 ROI 边 + 面积在 [max(600,roi_px*0.012), min(200000,roi_px*0.55)]」。三级降级：①标题 lo_bgr；②若 lo_bgr[0]≥200，每通道放宽到 max(180, lo_bgr[c]−25)；③lo=(100,100,100)、面积下限减半、上限放到 min(250000, roi_px*0.65)。选优取面积 ≥0.5*max_area 中面积最小者，再用框条色（#9a9a9a/#ababab/#eeee，容差 14）剥离四边灰框，要求 w/h ≥32。支持 set_minimap_rect_locked 锁定后沿用缓存矩形，重扫间隔 0.5s。

> 为什么：纯颜色+面积定位，假设小地图全图可见、不随角色滚动；锁定缓存是为了避免逐帧识别误差导致小地图窗口跳动。MAC 若需支持滚动小地图，不能照搬此定位，需叠加卷轴逆解（见 T17_12）。

#### 坐标体系结论：全程小地图内框像素，无世界坐标换算、无滚动补偿

反汇编确认 ChronoHelper 只有一个坐标空间——小地图裁剪后的内框像素。录制时 on_yellow_points_changed 把最新黄点写入_latest_yellow_point，按 Tab/空格直接把该像素存进 RecordingPoint.position；寻路时 player_position 也直接取黄点像素，与路径点用 _TARGET_ARRIVAL_DISTANCE=1.0、平台垂直容差 20、点 Y 容差 1 比较。全模块无 scroll/offset/canvas/origin 残码，寻路模块无地图尺寸变量。因此 maps\（自录，小地图像素 x∈[0,154]、y∈[7,76]）可用，maps1\（WZ 世界坐标 x∈[-10021,9630]）不可用。

> 为什么：无换算层是 maps1\ 不兼容的根因之一，也是 ChronoHelper 最核心的设计局限；MAC 若要消费 WZ 坐标必须先建立换算层。

#### 地图加载：不扫目录，靠 last_loaded_path 单文件路径 + 录制对话框保存

config_default.yaml 写死 last_loaded_path: maps\王冠之地-完整.json、pathfinding.last_loaded_path: D:/Youxi/.../maps/泥泞外围-梯子-传送.json。加载走 filedialog.askopenfilename（仅 *.json），保存走 asksaveasfilename(defaultextension='.json')，并把选中的绝对路径写回user_config['pathfinding']['last_loaded_path']。全模块无 listdir/scandir/glob 扫描地图目录的代码（listdir 仅用于怪物模板缩略图、UI 资源）。

> 为什么：maps1\ 不被识别是两层叠加：①配置从未指向它（用户需手动在对话框选 maps1\ 下文件）；②即便指向，世界坐标也与寻路的像素坐标不兼容。

#### 死常量 MINIMAP_TO_BIGMAP_PIXEL_SCALE=15 已定义但全模块无引用

constants 模块定义了 ScreenshotDetectionConstants.MINIMAP_TO_BIGMAP_PIXEL_SCALE=15，字面语义是「小地图像素→大地图像素」的换算系数。对全部 1008 个 PYZ 模块做字节扫描，该常量名仅出现在 constants 自身定义处，无任何其他模块引用——属未落地的死常量。

> 为什么：说明项目曾计划做小地图↔大地图换算但未实现；切勿把 15 当成实测换算系数写入 MAC 参数表（会与 QQ 的 canvas→world 线性缩放混淆）。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| yellow_max_dist | 8 | px | — | distanceTransform 限制黄点扩张半径的最大距离 |
| yellow_max_rings | 10 | 圈 | — | 逐圈膨胀的最大圈数 |
| yellow_ring_add_cap | 14 | px/圈 | — | 单圈膨胀新增像素上限（防沿同色蔓延） |
| yellow_max_area | 110 | px² | — | 黄点区域最大面积 |
| yellow_min_area | 6 | px² | — | 黄点区域最小面积 |
| yellow_max_wh | 18 | px | — | 黄点外接矩形宽/高上限 |
| yellow_core_legacy_bgr | (136,255,255) | BGR | — | #ffff88 旧版黄点核心色（B==136∧G==255∧R==255） |
| yellow_core_bright_threshold | R≥242,G≥242,B∈[112,150],yg≥98 | BGR | — | 亮黄中心判定（#fdfd7d/#fefe7d），需先排除 brown 层 |
| yellow_bright_threshold | R≥232,G≥225,yg≥72,B≤145 | BGR | — | 可向外扩张的亮黄掩膜，需先排除 brown 层 |
| yellow_brown_mask_range | R∈[90,175],G∈[90,175],B∈[18,60],yg∈[45,130] | BGR | — | 地图棕黄装饰排除层（yg=min(R,G)-B） |
| minimap_content_rect_lo_bgr_maple_worlds | (150,150,150) | BGR | — | 内框深色下限（MapleStory Worlds/楓星/创艺079） |
| minimap_content_rect_lo_bgr_chrono | (238,238,238) | BGR | — | 内框深色下限（ChronoStory/童话小镇） |
| minimap_content_area_lo_factor | 0.012 | 比例 | 0 ~ 1 | 内框面积下限占 ROI 比例，且不低于 600px² |
| minimap_content_area_hi_factor | 0.55 | 比例 | 0 ~ 1 | 内框面积上限占 ROI 比例，且不高于 200000px² |
| minimap_content_border_strip_tol | 14 | BGR | — | 灰框剥离时框条色（#9a9a9a/#ababab/#eeee）的容差 |
| minimap_content_min_wh | 32 | px | — | 内框最小宽/高 |
| minimap_rect_rescan_seconds | 0.5 | s | — | 内框矩形重扫间隔；锁定后不再每帧重算 |
| minimap_loop_max_fps | 60 | fps | — | 小地图检测主循环目标帧率；队列容量 1（满丢旧帧） |
| minimap_lost_exit_seconds | 10 | s | — | 小地图连续丢失超过该秒数触发回城退出（可开关） |
| target_arrival_distance | 1.0 | px | — | 到达路径点的判定距离（欧氏）；单位为小地图内框像素 |
| platform_vertical_tolerance | 20 | px | — | 平台垂直匹配容差（小地图像素） |
| platform_point_y_tolerance | 1 | px | — | 点 Y 坐标匹配容差（小地图像素） |
| minimap_to_bigmap_pixel_scale | 15 | 死常量 | — | 已定义但全模块无引用（未落地），不可当作实测换算系数 |

#### 代码：黄点三层掩膜构建（brown 排除 + core 双层 + bright）

```python
import numpy as np

def build_yellow_masks(bgr):
    b = bgr[:, :, 0].astype(np.int16)
    g = bgr[:, :, 1].astype(np.int16)
    r = bgr[:, :, 2].astype(np.int16)
    yg = np.minimum(r, g) - b            # 黄度：min(R,G)-B

    # 地图棕黄装饰排除层（BGR 范围 + 黄度范围）
    brown = ((r >= 90) & (r <= 175) & (g >= 90) & (g <= 175)
             & (b >= 18) & (b <= 60) & (yg >= 45) & (yg <= 130))
    not_brown = ~brown

    # 核心：旧版 #ffff88 + 亮黄中心 #fdfd7d/#fefe7d
    core_legacy = (b == 136) & (g == 255) & (r == 255)
    core_bright = ((r >= 242) & (g >= 242) & (b >= 112) & (b <= 150)
                   & (yg >= 98) & not_brown)
    core = core_legacy | core_bright

    # 可向外扩张的亮黄
    bright = ((r >= 232) & (g >= 225) & (yg >= 72) & (b <= 145) & not_brown)
    return core, bright, brown
```
*用途：从 ChronoHelper `小地图截图.py` 反汇编还原的黄点颜色掩膜构建；先剥地图棕黄，再判核心与可扩张亮黄。*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| ChronoHelper 不识别 maps1\\ 的地图数据 | 两层叠加：①程序不扫描地图目录，只读取 config 里 pathfinding.last_loaded_path 指向的单个 JSON，默认写死 maps\\ 下的文件，maps1\\ 从未被指向；②即使手动选 maps1\\ 下文件，其坐标是 WZ 世界坐标（x∈[-10021,9630]），而 ChronoHelper 寻路全程用小地图内框像素（x∈[0,154]）直接比较，量纲差百倍且无换算层，路径点永远无法匹配。 | 只改配置指向 maps1\\ 不够；必须先建立 WZ 世界坐标→小地图像素的换算层（或用 WZ Foothold 重建拓扑），再接入寻路。若只想让 maps1\\ 数据可用，优先方向是在加载时做坐标投影，而非改寻路容差。 |
| 照搬 ChronoHelper 的小地图内框定位到「会滚动的小地图」上 | ChronoHelper 的 get_little_map_content_rect 只在屏幕左上角 ROI 内按颜色+面积找内框矩形，假设小地图始终全图可见、不随角色滚动；无 scroll/offset/canvas 概念。当地图宽度超过小地图窗口、小地图随角色移动而滚动时，黄点像素不再等于地图绝对位置，录制的路径点与实时坐标会系统性错位，越靠近地图两端偏差越大。 | MAC 要支持滚动小地图，必须在 ChronoHelper 的黄点检测之上叠加卷轴逆解（见 T17_12：完整 canvas 模板匹配求 offset，再 canvas→world 线性缩放），不能直接复用其「黄点像素即位置」的假设。 |
| 把死常量 MINIMAP_TO_BIGMAP_PIXEL_SCALE=15 当成实测换算系数 | constants 里定义了 ScreenshotDetectionConstants.MINIMAP_TO_BIGMAP_PIXEL_SCALE=15，看似小地图像素→世界像素的比例，但全模块字节扫描确认无任何代码引用它——是未落地的残留定义，不代表 1px=15wpx 经过实测。 | 换算系数必须按 MAC 实际客户端实测标定（同一张图在小地图上的像素跨度 ÷ 其世界坐标跨度），不能照抄该常量；否则会把错误比例写进坐标换算，导致整张地图偏移。 |

*主题 `T17_17` ｜ 溯源：REF_CHRONOHELPER:拆包_定位逻辑探测报告.md、REF_CHRONOHELPER:config/config_default.yaml#L66-L97*

## 17.18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集

> 冒险岛怀旧服 AI Companion Agent：四层架构 + 严格状态机的只读认知循环（Observe→Decision→Plan→Confirm→Sandbox→Reflect），含 knowledge_dataset 实体/关系 schema、感知融合加权、HP/MP 条感知、知识质量门与 Safety vNext 10 级受控执行 gate。整体保持 MOCK_ONLY/FOUNDATION_ONLY，未启用真实输入，对 MAC bot 的架构分层、数据 schema 与安全门控有直接参考价值。

#### 项目定位与边界：只读优先，禁止真实键鼠

定位为冒险岛怀旧服桌面 AI 辅助，核心思想是 Agent 负责理解和规划、本地模块负责稳定执行。明确不构建通用 Computer-use 平台；知识库外部化（不解析 WZ 专有资源，用 JSON/CSV 外部知识包并绑定游戏版本）。当前整体保持 READ_ONLY_FIRST / DATA_DRIVEN / MOCK_EXECUTOR_ONLY，默认不包含任何真实键鼠自动化行为，禁止自动移动/攻击/任务/购买、内存读取、注入、Hook。

> 为什么：为 MAC 划定能力边界：先做理解与规划参考，真实输入需经受控执行 gate 批准；不解析 WZ、走外部知识包的路线可复用。

#### 四层总体架构 + 横切基础设施

自顶向下：交付层（WebUI FastAPI+Jinja2+WebSocket、Runtime Manager）→ 核心层（Agent Controller、L1 Reflex、L2 Planner、Memory）→ 适配层（Vision/Input Provider、Game Window 只读）→ 数据层（Knowledge Base、SQLite、Sessions、Logs）；横切 Config / Logging / Event Bus。依赖规则：核心层只依赖抽象接口，不 import 具体实现；适配层实现接口并注册，禁止反向依赖。

> 为什么：MAC 可借鉴分层与依赖倒置，核心决策逻辑与真实窗口/输入/视觉解耦，便于 Mock 跑通。

#### Runtime 状态机与严格迁移表

Runtime 状态：OFFLINE→STARTING→READY→RUNNING⇄PAUSED→STOPPING→OFFLINE，另含 ERROR 兜底；非法跳转直接拒绝（IllegalTransitionError），状态保持不变。Runtime 作为 Event Bus 消费者订阅 START/PAUSE/STOP 与 GAME_WINDOW_LOST（窗口丢失自动暂停），忽略自身发布事件避免自循环。RUNNING 需同时满足：目标窗口存在 + 用户确认 + 状态门控。

> 为什么：MAC 可复用严格状态机防误触发；窗口丢失自动暂停是安全兜底。

#### Agent Loop 状态机与单轮编排（agent/loop.py）

只读 Agent Loop 状态：IDLE→OBSERVING→CONTEXT_READY→PLANNING→VALIDATING→WAITING→REFLECTING→IDLE，ERROR 可回到任一阶段。run_once 流程：OBSERVING 发 OBSERVE_STARTED → 用 ContextBuilder 构建 context → 可选 Goal 选择/激活 → 可选 Quest 规划（resolve→plan→validate）→ serialize_for_planner → PLANNING（_plan_with_retry，默认 retry_max=1）→ VALIDATING → 若配置 executor 则逐 step 做 SafetyGate 校验 + Mock 执行 → WAITING→REFLECTING→写 sessions/<trace_id>/agent_loop.json 等 replay。异常转 ERROR 并发 LOOP_ERROR，不静默。

> 为什么：MAC 可参考其循环阶段切分 + 每阶段事件 + trace 落盘的编排方式，以及 planner 重试上限。

#### AgentLoopOrchestrator 9 阶段认知循环（全只读 Mock）

串联：1 Observation(collect_and_save) → 2 Vision Evaluation（risk_level=HIGH 直接 BLOCKED 退出）→ 3 Knowledge+Decision（build_world_state/build_knowledge_state + DecisionEngine，无 selected_option 则 BLOCKED）→ 4 Action Plan（status BLOCKED 则退出）→ 5 Human Confirmation（create_request，BLOCKED 则退出）→ 6 等待人工批准（auto_approve 时 approve 生成 permission_token，无 token 则 BLOCKED）→ 7 Sandbox Mock 执行（非 COMPLETED 则 BLOCKED）→ 8 Reflection → 9 Evaluation Benchmark。每阶段写 AgentLoopStage trace，最后 AgentLoopValidator.validate。

> 为什么：MAC 可借鉴“每阶段可短路 BLOCKED + 全程 trace + 最终校验”的防御式编排，以及人工确认门与 sandbox 的隔离。

#### 感知融合：多源只读参考加权融合（确定性，无 LLM）

PerceptionFusionEngine 消费 perception/knowledge/world_context/quest_reasoning/memory/semantic_memory/human_alignment 七类只读参考，输出 PerceptionFusionReference：fused_confidence 加权和 + consistency_score（ConsistencyScorer）+ conflicts（ConflictDetector）+ missing_signals + focus_reference + reasoning。不生成 planner/command/action/input 或执行权限，仅作参考。

> 为什么：MAC 做视觉/知识/记忆多源融合时可复用此“加权 + 一致性 + 冲突 + 缺失信号”结构，且保持只读不越权。

#### knowledge_dataset：脱敏版本化知识快照规模与来源

中国怀旧服社区整理快照（来源 mxdc.dvg.cn，COMMUNITY_DATABASE，非官方腾讯/Nexon），profile=maple-cms-classic-community，server=cn-nostalgic-community，snapshot 2026-08-14。规模：50 地图、100 NPC、50 任务、200 道具；关系 132 条（CONTAINS 12、GIVES 20、REQUIRES 100）。monsters/equipment/story_lore 当前为 0（空数组）。快照只存 ID/中文名/最小语义引用/canonical index/provenance，不存截图、图标 URL、客户端文件、原始会话。

> 为什么：MAC 可直接把该数据集作为地图/NPC/任务/道具知识来源；注意其为有限切片，非全量。

#### canonical_entities.json：规范实体索引 schema

数组，每条含 canonical_id（如 map_101020001，前缀类型+原始ID）、entity_type（MAP/NPC/QUEST/ITEM 等）、display_name、aliases（数组）、game_profile、server_profile、data_version。用于跨来源实体归一与覆盖率统计。

> 为什么：MAC 建立自身实体规范层时可参考 canonical_id 命名与字段。

#### map 实体字段 schema

字段：map_id(int)、name、aliases、region、parent_region、connections、confidence、version、provenance{game_profile,source_type,source_id,data_version,server_profile}。本快照 connections 普遍为空，地图连接改由 world 层 strict adapter 构建（unknown 不静默 PORTAL）。样例 map_id 101020001「北部森林通道」region=金银岛 confidence=0.95。

> 为什么：MAC 地图知识可复用该 schema；注意连接不在 map 实体里而在关系/拓扑层。

#### npc 实体字段 schema

字段：npc_id(int)、name、aliases、map_id(int|null)、description、confidence、version、provenance。map_id 可为 null（样例 npc 1002103「阿尔院长」map_id=null），表示快照中位置未验证，不能臆造。

> 为什么：MAC NPC 定位时需容忍 map_id 为 null，不能假设都有位置。

#### quest 实体字段 schema

字段：quest_id(int)、name、aliases、description（完整中文任务描述）、npc_ids[]、map_ids[]、item_ids[]、monster_ids[]、confidence、version、provenance。样例 quest 2017「艾温的玻璃鞋」item_ids=[4001000,4003002,4003003]。任务引用可能指向切片外实体，由校验报告 missing_reference_count 记录。

> 为什么：MAC 任务规划可直接用 description + npc_ids/item_ids 建立需求关联。

#### item 实体字段 schema

字段：item_id(int)、name、aliases、confidence、version、provenance。本快照 item 仅存 ID 与名称，无 type/slot/价格等属性（property 不在脱敏快照内）。样例 2000000 红色药水、2000003 蓝色药水。

> 为什么：MAC 道具匹配可用 item_id/name；如需属性需另接数据源，不能假设字段齐全。

#### relation 实体字段 schema 与关系类型

字段：source(类型字符串)、source_id(int)、target、target_id、relation_type、confidence、provenance。真实快照含三类边：CONTAINS(map→npc)、GIVES(npc→quest)、REQUIRES(quest→item)。DROPS(monster→item)、REWARDS(quest→item)、SPAWNS(map→monster) 仅在代码枚举/测试 fixture 中存在，真实快照无可验证字段故未臆造。边要求双方 canonical ID + confidence + 完整 provenance，校验器拒绝重复边、悬空端点、非法类型/端点、缺失来源、非法置信度。

> 为什么：MAC 构建任务/地图/NPC/道具关系图可直接用此 schema 与三类真实边；掉落/奖励需自有数据源补全。

#### KnowledgeGraph：节点别名索引 + 关系邻接查询

构造时把每类节点同时按 str(id)、name、每个 alias 写入字典；关系按 (source_type, str(source_id)) 建邻接索引。查询：find_map/find_npc/...(ref) 支持 id 或名；npcs_in_map(map_id) 遍历 CONTAINS 边；monsters_in_map 遍历 SPAWNS；relation_references_for 同时取出向与入向邻居并解析节点名；query_related 按 npcs/items/maps/quests 分组去重。全部只读，不提出动作。

> 为什么：MAC 知识图谱可用此 id+name+alias 多重索引 + (type,id) 邻接表的模式，查询简单且去重。

#### HP/MP 条 BarFillModel：AUTO/CONTINUOUS/SEGMENTED 三策略

输入颜色掩码（与具体颜色解耦），输出 ratio 与 confidence 分离。CONTINUOUS：列密度 fill-front，dense 列数/ROI 宽度；SEGMENTED：run-length 段检测，点亮像素/(段宽×总段数)，支持 partial segment（末段宽<0.9×中位段宽记 partial_fraction）；AUTO 按 gap 规律性（pstdev/mean ≤ tolerance）自动选择，禁止按机器名硬编码。confidence = 0.35*coverage + 0.35*stability + 0.30*separation，与 ratio 精确度分离。定义 BarFailure 分类（SEGMENTS_NOT_FOUND/SEGMENT_COUNT_UNSTABLE/ACTIVE_STATE_AMBIGUOUS/PARTIAL_SEGMENT_AMBIGUOUS/ROI_MISMATCH/COLOR_MODEL_MISMATCH/INSUFFICIENT_GROUND_TRUTH/UNKNOWN）。

> 为什么：MAC 读 HP/MP 条可复用此几何模型，尤其 AUTO 选段与 failure taxonomy，避免后验补偿。

#### HpMpGeometryExtractor：HSV 颜色掩码 + 几何提取

主路径不依赖数字 OCR。HSV 掩码：hp 红/橙/黄（H 0-25 与 170-180，S≥80 V≥80），mp 蓝（H 90-135），该 Unity 客户端绿色条 H 70-130。cv2 不可用时 PIL 降级。ratio=0 且 confidence<0.3 视为未找到返回 (None,0)。另有 HpMpNumericExtractor：该客户端 HP/MP 实际显示为底部 cur/max 数字（如 472/472），多尺度(3,5,7)×psm(7,13) OCR 白名单(0-9/)，按 max 分组取支持最多组、组内取最大 cur，ratio=cur/max，confidence=组大小/候选数（非后验补偿）。

> 为什么：MAC 实测发现条是数字而非几何条时，应切到数字 OCR 路径；颜色阈值可作初筛。

#### 知识获取管线：Adapter→Generic Pipeline→Canonical→World→Benchmark→Readiness

KnowledgeImportOrchestrator.acquire：adapter.load → content_hash → to_generic_packet（规范化为 maps/npcs/.../relations，不新增第三套 importer）→ run_import（Generic Import Pipeline）→ 逐实体 CanonicalMapper.resolve 产生 MergeRecord（MERGED/UNRESOLVED）→ WorldKnowledgeImporter.import_from_dataset → MapRelationBuilder.build_strict 构建连接（unknown 不静默 PORTAL，悬空端点记入 warnings）→ WorldTopologyValidator → KnowledgeQualityBenchmark.evaluate → build_knowledge_readiness（按集中阈值自动判定，禁止手工 READY）。版本化输出 manifest.json/sources.json/canonical_map.json/dataset_metadata.json/validation_report.json，绝不写原始 packet。

> 为什么：MAC 接入外部知识源时可复用此管线与“strict 连接不静默臆造”的原则。

#### 知识质量 Benchmark 指标体系

统计：canonical_coverage（mapped/total）、provenance_coverage、profile_binding、version_binding、unresolved_rate、dangling_rate、duplicate_rate、conflict_rate、map_topology_valid_rate、portal_target_valid_rate(1-dangling)、source_validation_rate、entity_coverage（需 denominators，否则 None）、alias_coverage、missing_reference_rate。validation_score = 可用指标（均扣减缺失/不良率）的算术平均；任一维度缺失记 reasons，不得虚报。另提供 evaluate_semantic_graph 用于 Phase13-J canonical 图评估。

> 为什么：MAC 评估知识质量可参考这些指标维度，特别是“缺失分母→coverage=None 不臆造”。

#### Safety vNext 受控执行 10 级 gate 顺序（全 BLOCK 即拒绝）

强类型 GateInputReference → 按固定顺序评估 10 个 gate：1 ACTION → 2 SAFETY（须 ALLOW）→ 3 CONFIRMATION（须 APPROVED）→ 4 PERMISSION → 5 WINDOW_BINDING → 6 SESSION → 7 POLICY → 8 RATE_BUDGET → 9 KILL_SWITCH → 10 EXPECTED_OUTCOME。任一 gate BLOCK → verdict=BLOCKED_REFERENCE、runtime_eligible=False；有 WARN 无 BLOCK → WARNING_REFERENCE；全 PASS 才 contract_eligible。execution_mode=MOCK_ONLY 时强制 BLOCKED（追加 runtime mode MOCK_ONLY），即当前不授权真实执行。

> 为什么：MAC 若将来启用真实输入，应采用此多 gate 串联 + 任一失败即阻断 + MOCK_ONLY 默认锁死的模式。

#### 上下文推理置信度取输入最小值，不制造更高确定性

ContextReasoner._confidence(state_confidence, values) = round(min([state_confidence, *values]), 4)，即上下文置信度 = min(状态置信度, 实体置信度, 关系置信度)。低置信度关系、冲突、未知、丢失(LOST)、过期(EXPIRED)实体保留为 uncertainty 或历史参考，不被强制提升为当前事实。该层只读，不生成 planner/command/action。

> 为什么：MAC 多源证据融合时应取最小置信度，避免把不确定信息包装成事实。

#### Vision 数据模型：ScreenFrame→Observation→VisionState 分层

数据流：截图→ScreenFrame（frame_id/captured_at/window/image_size/dpi_scale/image_path）→ Observation（每条 element/type/raw_value/normalized_value/confidence/source）→ VisionState（只携带聚合摘要 hp/mp/map_name/summary/observation_refs/overall_confidence，原始明细不泄漏到上层）。原始明细按 frame_id 查内存缓存或 Session Replay(vision.json)。低于阈值标记 low_confidence 不静默丢弃；模型字段只增不删。

> 为什么：MAC 视觉层可复用“原始 Observation 与聚合 VisionState 分离 + 置信度阈值不丢弃”的设计。

#### Vision Pipeline 不直读 JSON：统一经 KnowledgeProvider

KnowledgeProvider 接口：load_map_dictionary()、resolve_alias(name)（地图名/别名归一化，供 OCR 纠错）、get_map(ref)、get_npc(ref)、get_monster(ref)。实现 JsonKnowledgeProvider（读 knowledge/versions/<game_profile>/，经 schema+Pydantic 校验后缓存）与 MockKnowledgeProvider。档案缺失时 provider 报告“未配置”，Vision 只读模式不阻塞。

> 为什么：MAC 视觉识别到的地图名/NPC 应经 KnowledgeProvider 归一与查询，不要在视觉代码里直读 JSON。

#### Event Bus：强类型事件 + 优先级 + trace 集成

进程内异步优先级队列。Event 字段 event_id/event_type/timestamp/priority/trace_id/source/payload，payload 必须是 Pydantic 模型，禁止裸 dict。EventType 覆盖 Runtime/Vision/Agent/Error；Priority CRITICAL/HIGH/NORMAL/LOW，同级 FIFO。Event 创建自动取当前 trace_id，发布/分发恢复 trace 上下文。

> 为什么：MAC 模块间解耦可参考强类型事件 + trace 贯通，便于跨日志关联一次行为链。

#### 执行三重门控与 Emergency Stop 热键

执行需同时满足：目标窗口存在 + 用户确认 + RUNNING 状态。Emergency Stop 全局热键默认 Ctrl+Alt+Pause（可配置）。窗口丢失/最小化 → 自动暂停并记录日志。Phase 0 窗口检测只读（存在/Title/Process/Rect），禁止内存读取/注入/Hook/句柄写入。

> 为什么：MAC 自动化必须保留急停热键与窗口绑定门控，这是安全底线。

#### 坐标体系：窗口逻辑坐标 + dpi_scale，禁止绝对坐标

所有坐标以窗口逻辑坐标系保存，dpi_scale = 截图尺寸 ÷ 窗口 Rect 尺寸；截图前必须经 GameWindowDetector 确认窗口存在并取得 Rect，窗口丢失立即停止采样。WebUI 仅绑定 127.0.0.1。

> 为什么：MAC 跨分辨率/多显示器时应统一用窗口相对坐标 + dpi_scale 换算，不写死绝对像素。

#### WGC 后台捕获：最小化窗口不支持

WindowsGraphicsCapture(WGC) 在 FOREGROUND / BACKGROUND_VISIBLE / BACKGROUND_OCCLUDED 下可用，但 MINIMIZED 不支持（ImageGrab 与 WGC 均失败，0 帧）。HOME 与 OFFICE 实测一致。

> 为什么：MAC 若用 WGC 后台截图，遇到最小化窗口会取不到帧，需前台或可见后台，或提示用户。

#### 旧 median-row 绿条读 HP/MP 误差极大，应走数字 OCR

该 Unity 客户端 HP/MP 显示实为底部中央 cur/max 数字（如 472/472），而非可几何量化的条。旧 median-row 绿条路径误差 0.87/0.93（读 0.128/0.074 vs 真值 1.0）；数字 OCR 路径 HP MAE=0.023、MP MAE=0.022、检出率 100%。

> 为什么：MAC 针对同款/类似客户端不要用绿条几何，应识别 cur/max 数字。

#### 知识就绪 READY 不可手工虚报

KnowledgeReadiness 由 benchmark 自动生成：denominator 缺失或任一阈值未达标均不得 READY（降为 FOUNDATION_ONLY 或 NOT_READY）。coverage_denominator_required=True，无 production denominator 时 coverage=None，validation_score 不计入或记 reasons。当前 Knowledge 实际为 FOUNDATION_ONLY、Overall NOT_READY。

> 为什么：MAC 评估知识/视觉就绪时应自动计算而非手工标 PASSED，避免虚报可用。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| BarFill-low_density_ratio | 0.2 | — | — | 列 profile 判定“任意激活”的阈值 = height×0.20。 |
| BarFill-dense_density_ratio | 0.35 | — | — | 列 profile 判定“dense 列”的阈值 = height×0.35，用于 CONTINUOUS ratio 的 dense_count。 |
| BarFill-max_gap_ratio | 0.08 | — | — | 判断分段时单 gap 上限 = width×0.08，超过则不算规则分段。 |
| BarFill-gap_regularity_tolerance | 0.6 | — | — | AUTO 判断分段的 gap 变异系数上限（pstdev/mean ≤ 0.60）。 |
| HPMP-ratio零且低置信判定未找到 | 0.3 | — | — | 当 ratio==0.0 且 confidence<0.3 时视为 bar 未找到，返回 (None, 0.0)，避免把空 ROI 报成 0%。 |
| Readiness-minimum_canonical_id_coverage | 0.9 | — | — | READY 要求的 canonical 映射覆盖率下限。 |
| Readiness-minimum_provenance_coverage | 0.9 | — | — | READY 要求的 provenance 完整率下限。 |
| Readiness-maximum_dangling_rate | 0.02 | — | — | READY 允许的悬空端点关系比例上限。 |
| Readiness-maximum_unresolved_rate | 0.02 | — | — | READY 允许的未解析 canonical 实体比例上限。 |
| Readiness-minimum_validation_score | 0.9 | — | — | READY 要求的综合 validation_score 下限。 |
| L1-Reflex目标延迟 | 100 | ms | — | L1 Reflex 本地实时反射层目标响应延迟 < 100ms，不调用 AI。 |
| Vision采样帧率 | 1 | FPS | 1 ~ 5 | Vision 采样节流默认 1–5 FPS（由 VISION_CAPTURE_FPS 配置），过载丢帧不排队。 |

#### 公式：感知融合置信度

```text
fused = clamp(0.30*p + 0.20*k + 0.20*c + 0.20*q + 0.10*m, 0, 1)
```
变量：p=perception置信度, k=knowledge置信度, c=consistency_score, q=quest置信度, m=max(memory置信度, semantic置信度)；任一缺失按0。

用途：多源只读感知融合的统一置信度输出。

#### 公式：上下文推理置信度取最小

```text
ctx_conf = min(state_conf, entity_conf, relation_conf)
```
变量：state_conf=语义状态置信度, entity_conf=实体置信度, relation_conf=关系置信度；不制造高于输入的确定性。

用途：生成 ContextUnderstanding 时合并多源置信度。

#### 公式：BarFill几何置信度

```text
confidence = 0.35*coverage + 0.35*stability + 0.30*separation
```
变量：coverage=段覆盖占宽比, stability=1-gap变异系数(pstdev/mean), separation=dense_count/span。与 ratio 精确度分离。

用途：评估 HP/MP 条检测可信度，不代表填充率精度。

#### 公式：BarFill连续条填充率

```text
ratio = clamp(dense_count / roi_width, 0, 1)
```
变量：dense_count=列密度≥height×0.35 的列数；roi_width=ROI 宽度。假设 ROI 覆盖整条。

用途：CONTINUOUS 策略下的 HP/MP 条填充率。

#### 公式：数字OCR填充率与置信度

```text
ratio = cur_guess / best_max; confidence = |group_best_max| / |candidates|
```
变量：candidates 为多尺度×多 PSM 读出的 (cur,max)；按 max 分组，best_max=支持最多(同票取较大)的 max，cur_guess=组内最大 cur（OCR 截断使 cur 偏小，最大最接近真值，非后验补偿）。

用途：该 Unity 客户端 HP/MP 显示为 cur/max 数字时的真实主路径。

#### 公式：知识质量综合分

```text
validation_score = mean(可用指标值)
```
变量：可用指标：canonical_coverage, provenance_coverage, profile_binding, version_binding, map_topology_valid_rate, portal_target_valid_rate(1-dangling), source_validation_rate, entity_coverage, alias_coverage, 1-missing_reference_rate；缺失值不计入分母。

用途：KnowledgeQualityBenchmark 综合质量分，驱动 Readiness 判定。

#### 代码：Agent Loop 状态迁移表

```python
_TRANSITION_TABLE = {
    AgentLoopState.OBSERVING: frozenset({AgentLoopState.IDLE}),
    AgentLoopState.CONTEXT_READY: frozenset({AgentLoopState.OBSERVING}),
    AgentLoopState.PLANNING: frozenset({AgentLoopState.CONTEXT_READY}),
    AgentLoopState.VALIDATING: frozenset({AgentLoopState.PLANNING}),
    AgentLoopState.WAITING: frozenset({AgentLoopState.VALIDATING}),
    AgentLoopState.REFLECTING: frozenset({AgentLoopState.WAITING}),
    AgentLoopState.IDLE: frozenset({AgentLoopState.REFLECTING, AgentLoopState.ERROR}),
}
```
*用途：严格状态机：_TRANSITION_TABLE[target] 存放允许进入该状态的前置状态集合，非法跳转抛 IllegalTransitionError。*

#### 代码：感知融合加权计算

```python
fused = round(min(1.0, max(0.0,
    0.30 * perception_conf + 0.20 * knowledge_conf
    + 0.20 * consistency + 0.20 * quest_conf
    + 0.10 * memory_conf)), 4)
```
*用途：fused_confidence 加权和并 clamp 到 [0,1]，缺失源按 0 计入。*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 用 WGC 截最小化窗口时取不到任何帧 | WGC/ImageGrab 对 MINIMIZED 窗口均失败（0 帧），只有 FOREGROUND/BACKGROUND_VISIBLE/BACKGROUND_OCCLUDED 可用。 | 检测到窗口最小化时不要继续截图循环，提示用户恢复窗口或走前台捕获。 |
| 用绿条几何读 HP/MP 得到 0.128/0.074 等错误值 | 该 Unity 客户端 HP/MP 实际显示为底部 cur/max 数字而非条；median-row 绿条路径误差 0.87/0.93。 | 识别到数字形态时切换 HpMpNumericExtractor 多尺度多数投票路径，不要用后验补偿修正几何值。 |
| 把 ratio 与 confidence 混为一谈或做后验补偿 | BarFillModel 与 HpMp 抽取器明确要求 ratio（填充率精度）与 confidence（检测可信度）分离，禁止 post-hoc 补偿、禁止按机器名硬编码选策略。 | MAC 实现 HP/MP 感知时保持两者分离，AUTO 依据 gap 规律性选 SEGMENTED/CONTINUOUS。 |
| 知识/视觉就绪被手工标为 PASSED/READY | Readiness 必须由 benchmark 自动生成，denominator 缺失或阈值不达标时只能 FOUNDATION_ONLY/NOT_READY，手工 READY 是违规。 | MAC 建立就绪门时用阈值自动判定并输出 reasons，不虚报。 |

*主题 `T17_18` ｜ 溯源：REF_MAPLE_COMPANION:README.md#L1-L5、REF_MAPLE_COMPANION:README.md#L89-L89、REF_MAPLE_COMPANION:README.md#L459-L465、REF_MAPLE_COMPANION:docs/01-system-design.md#L65-L71、REF_MAPLE_COMPANION:src/maple_agent/agent/loop.py#L40-L89、REF_MAPLE_COMPANION:src/maple_agent/agent_loop/orchestrator.py#L50-L52、REF_MAPLE_COMPANION:src/maple_agent/perception_fusion/fusion.py#L25-L48、REF_MAPLE_COMPANION:knowledge_dataset/manifest.json#L12-L40、REF_MAPLE_COMPANION:knowledge_dataset/canonical_entities.json#L1-L10、REF_MAPLE_COMPANION:knowledge_dataset/entities/maps.json#L1-L18、REF_MAPLE_COMPANION:knowledge_dataset/entities/npcs.json#L1-L17、REF_MAPLE_COMPANION:knowledge_dataset/entities/quests.json#L1-L22、REF_MAPLE_COMPANION:knowledge_dataset/entities/items.json#L1-L15、REF_MAPLE_COMPANION:knowledge_dataset/entities/relations.json#L183-L196、REF_MAPLE_COMPANION:src/maple_agent/knowledge_graph/graph.py#L21-L84、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/bar_model.py#L74-L98、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/hpmp.py#L42-L62、REF_MAPLE_COMPANION:src/maple_agent/knowledge_quality/consolidator.py#L180-L260、REF_MAPLE_COMPANION:src/maple_agent/knowledge_quality/benchmark.py#L182-L200、REF_MAPLE_COMPANION:src/maple_agent/safety_vnext/validator.py#L60-L180、REF_MAPLE_COMPANION:src/maple_agent/context_reasoning/reasoner.py#L434-L437、REF_MAPLE_COMPANION:docs/08-phase1-design.md#L88-L134、REF_MAPLE_COMPANION:docs/08-phase1-design.md#L171-L189、REF_MAPLE_COMPANION:docs/01-system-design.md#L175-L182、REF_MAPLE_COMPANION:docs/01-system-design.md#L239-L241、REF_MAPLE_COMPANION:docs/08-phase1-design.md#L46-L50、REF_MAPLE_COMPANION:README.md#L330-L331、REF_MAPLE_COMPANION:README.md#L369-L382、REF_MAPLE_COMPANION:src/maple_agent/knowledge_quality/readiness.py#L26-L30、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/bar_model.py#L82-L87、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/hpmp.py#L235-L237、REF_MAPLE_COMPANION:src/maple_agent/knowledge_quality/models.py#L150-L163、REF_MAPLE_COMPANION:docs/01-system-design.md#L79-L83、REF_MAPLE_COMPANION:docs/01-system-design.md#L239-L239、REF_MAPLE_COMPANION:src/maple_agent/perception_fusion/fusion.py#L102-L115、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/bar_model.py#L217-L242、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/bar_model.py#L160-L181、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/hpmp.py#L381-L392、REF_MAPLE_COMPANION:src/maple_agent/agent/loop.py#L57-L77、REF_MAPLE_COMPANION:src/maple_agent/hybrid_vision/bar_model.py#L1-L9、REF_MAPLE_COMPANION:src/maple_agent/knowledge_quality/readiness.py#L1-L2*

## 17.19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation）

> 三个冒险岛自动化工程的源码与文档：MapleStoryAutoLevelUp（CV+FSM 引擎、路线录制器、配置 schema）、autodoor（脚本 DSL + 录制）、maplestory-worlds-automation（YOLO 检测 + 监控）。提炼对 MAC 可复用的数据结构、算法与常量阈值。

#### routeRecorder 录制产物：PNG 图像而非结构化文件

路线录制器不产出 JSON/waypoint 列表，而是把结果写成 PNG：map.png（按 F4 保存，全局拼接地图）、route{idx}.png（按 F3 触发 goal 动作时保存，是叠加了颜色编码动作的路线图）；F2 另存原始截图。输出目录 minimaps/<new_map>/ 在录制开始时创建，若已存在会询问是否覆盖。

> 为什么：MAC 若要对接/对比其录制数据，需按图像+颜色表解析，而非按结构化轨迹解析。

#### 路线录制的数据编码：颜色即动作

每个按键组合被映射成动作三元组 '<左右> <上下> <动作>'（如 left none jump / none down teleport / none none goal），再经 route.color_code 查表得到 RGB 颜色画到全局地图。普通行走用 1px 线段连接上一帧与当前帧玩家全局坐标；jump/teleport/goal 画半径 2 的实心圆（blob），受 blob_cooldown 节流（默认 0.7s）。

> 为什么：颜色→动作的查表是路线系统的核心 schema，与 ChronoHelper 等 waypoint 录制方式不同，是可借鉴的图像化指令编码。

#### 全局地图拼接：模板匹配定位 + 自动扩容画布

录制时把当前小地图用 find_pattern_sqdiff（TM_SQDIFF_NORMED）定位到全局地图 img_map 上；探索到边界外时 ensure_img_map_capacity 向四周扩展 np.zeros 画布，每边至少补 map_padding（默认 30px）黑边，并把已记录的全局坐标同步平移，避免历史轨迹错位。

> 为什么：可复用于任何“边探索边拼接大地图”的场景：增量画布 + 坐标重映射。

#### 录制颜色清洗：去除玩家黄点/红点污染

为避免把玩家自身黄点和其他玩家红点缝进地图：首帧用 HSV 范围把黄点 (55,40,80)-(60,100,100) 和红点 (0,80,80)-(5,100,100) 替换为黑；后续帧先把玩家点半径 5 区域置黑，再对红点用范围 (0,78,78)-(5,100,100) 做连通域清洗（面积>10 才替换）。同时把纯黑 (0,0,0) 改成 (1,1,1) 以免与未探索背景混淆。

> 为什么：拼接地图类工具的通用预处理：先抹掉会移动的动态标记再缝合。

#### 路线跟随：最近颜色搜索（Manhattan 距离）

引擎每帧以玩家全局坐标为中心、route.search_range（默认 10px）为半径的方框内扫描 img_route 像素，找与 color_code 精确匹配且 Manhattan 距离 |dx|+|dy| 最近的像素。color_code 与 color_code_up_down 分开搜索：爬梯时若主色缺水平/垂直指令，用另一张色表互补，防止卡在梯子末端。

> 为什么：图像化路线的执行方式：像素查表 → 三元组指令，简洁且易人工编辑路线图。

#### 引擎 run_once 单帧处理流水线

run_once 顺序：图像预处理（取帧→灰度）→ 取小地图 → 给健康监控线程喂帧 → 玩家定位（nametag 或 party_red_bar）→ 小地图玩家点 → 全局地图定位 → 换频道判定 → 攻击看门狗 → FSM 状态行为 fsm.do_state_stuff。主循环 loop 按 system.fps_limit_main（默认 10）限帧。

> 为什么：清晰的感知-决策-执行流水线，可作为 MAC bot 主循环骨架参考。

#### 有限状态机：6 状态 + 转换节流

FSM 状态：hunting / finding_rune / near_rune / solving_rune / aux / patrol。每帧 do_state_stuff 先 state.on_frame() 再 state.check_transitions()，返回目标态则 transit_to；转换节流：距上次转换 <1s 忽略，防止抖动。初始态由 bot.mode 决定（normal→hunting，aux→aux，patrol→patrol）。

> 为什么：轻量通用的 FSM 实现（on_enter/on_exit/on_frame/check_transitions + 合法转换集合），可直接移植。

#### 玩家定位：party_red_bar 几何过滤（默认路径）

nametag 已废弃，默认用 party_red_bar：在画面相机区做 HSV 红色掩码（lower_red [0,60,60]–upper_red [0,100,100]），对轮廓按几何过滤——高 5-7、宽 1-50、面积≥10、填充率(contourArea/(w*h))≥0.7——取最大框，加 offset [20,66] 得玩家中心。

> 为什么：本工程特有的红条几何约束参数，与已入库的其他 bot 黄点/坐标结论取值不同，是新增细节。

#### 爬梯判定启发式

is_on_ladder：若上一帧不在梯上，且本帧水平位移 dx<3 而垂直位移 dy≠0，则判定上梯；若已在梯上且 dx>3 则判定离梯。该状态用于 update_cmd_by_route 决定是否用 color_code_up_down 互补指令。

> 为什么：无梯子模板时的纯运动学判定，简单有效。

#### 卡死看门狗与攻击看门狗

is_player_stuck：玩家全局位移 dx+dy > watchdog.range（默认 10px）则重置计时，否则超过 watchdog.timeout（默认 10s）判定卡死并触发随机动作。另有攻击看门狗：距上次攻击超过 last_attack_timeout（默认 1200s）则换频道（change_channel）或回城（go_home）。

> 为什么：双层看门狗（移动卡死 + 攻击超时）是 bot 鲁棒性的常见模式。

#### find_pattern_sqdiff：带缓存的掩码模板匹配

通用模板匹配：cv2.TM_SQDIFF_NORMED + mask（忽略模板中纯绿 (0,255,0) 背景）。若传入 last_result 且 global_threshold>0，先在其周围 local_search_radius（默认 50px）ROI 内匹配，min_val < global_threshold（默认 0.4）即命中并标记 cached=True；否则全图回退。结果用 np.nan_to_num 把 nan/inf 置 1.0。SQDIFF 分数越低越相似。

> 为什么：“局部缓存优先 + 全局回退”是加速逐帧模板匹配的标准技巧，可复用到 MAC 的定位模块。

#### 小地图定位 get_minimap_loc_size：纯白边框特征

在帧中找纯白 (255,255,255) 连通域，过滤宽高均 ≥100，且上下左右四边各 1px 全为纯白（小地图白边框）；再对内部非白像素求 boundingRect 得 x,y,w,h。引擎取到后把四边各内缩 1px 防边框像素泄漏。

> 为什么：利用 UI 边框几何特征定位控件，比模板匹配更轻量。

#### 小地图玩家点/红点检测阈值

get_player_location_on_minimap 对小地图做精确颜色 inRange（默认 player_color [136,255,255] BGR 黄点），匹配像素 ≥4 才有效，取坐标均值为中心。get_all_other_player_locations_on_minimap 对红点用递进容差 [10,20,30,40] 逐档尝试，匹配 ≥3 像素返回坐标列表。

> 为什么：本工程的黄点 BGR 值与最少像素数阈值，是相对已入库结论的新增/不同细节。

#### UI 坐标归一化到标准窗口

load_config 时把符文警告框、登录按钮、箭头框等所有 UI 坐标，用 normalize_pixel_coordinate 从实际 game_window.size 缩放至标准 (693,1282)：scale_x=1282/w_win，scale_y=693/h_win，结果四舍五入；已是标准尺寸则不缩放。

> 为什么：解决不同分辨率下配置坐标复用问题，MAC 多分辨率适配可借鉴。

#### autodoor 脚本 DSL 指令集

脚本按行解析为 command dict：KeyDown/KeyUp "key", count；Left/Right/Middle Down/Up count；MoveTo x, y；Delay ms；StopScript；StartScript。执行时 keydown/keyup 按 count 循环；delay 按 0.1s 分段睡眠以响应暂停/停止；finally 块确保所有已按键被抬起，避免卡键。

> 为什么：一套可复用的动作原语 DSL：按键/鼠标/移动/延迟/控制流，MAC 若做脚本回放可参考其指令粒度与 finally 清理模式。

#### autodoor 模块优先级与录制回放

模块优先级 Number=6 > Timed=5 > Image=4 > OCR=3 > Color=2 > Script=1（脚本最低，可被高优先级模块抢占输入）。延迟优化：按键/点击前的 Delay 自动减 100ms（人类感知阈值）。pynput 录制有 0.5s 缓冲期，事件带距上一事件的 ms 延迟，回放时生成 Delay + 指令行。

> 为什么：优先级抢占 + 拟人化延迟压缩 + 录制事件流，是通用自动化输入层的成熟模式。

#### worlds-automation 检测数据结构与优先级排序

Detection dataclass 含 bbox/confidence/class_id/class_name/center/distance_from_center。结果按 (类别在 priority_targets 中的位次, 距画面中心距离) 升序排序；每周期最多执行 3 个动作（actions_this_cycle>=3 跳出），动作间 sleep action_delay。

> 为什么：YOLO 检测结果的统一数据结构 + 优先级/距离排序 + 每周期动作上限，是目标驱动 bot 的通用调度模式。

#### worlds-automation 寻怪搜索模式

无怪超过 search_delay（默认 2s）开始寻怪：horizontal 模式按方向按住移动键 0.3s，每 3 次反向；vertical 交替 jump/down；random 三选一。max_search_time（默认 10s）超时停止，可选 return_to_center 向反方向移动回原位。

> 为什么：无模板路线时的探索式寻怪策略，可作为 MAC 兜底行为参考。

#### AI完善 版：WingMS 私服适配 + 诊断增强

AI完善 相对 未修改：新增 system.server 分支，WingMS 时工作分辨率切到 WINDOW_WORKING_SIZE_WINGMS (720,1280)；get_img_frame 允许 5px 尺寸误差并用 16:9 宽高比兜底；WingMS 下跳过自动建队/换频道/自动登录（UI 不同）；新增 DebugHelper，在取帧失败、小地图失败（>5s）、玩家定位失败时存调试截图并导出状态。

> 为什么：展示了同一引擎向新私服适配时的改动点：分辨率常量、尺寸校验、UI 流程短路、失败诊断。

#### 分析对比：融合架构提案（未落地代码）

分析对比/fusion_architecture.md 提出融合两工程：以 MapleStoryAutoLevelUp 的 FSM/UI/符文/频道/路径导航为骨架，引入 maplestory-worlds-automation 的 YOLO 检测、智能寻怪、性能监控；在 FSM 中新增 searching 状态，用 YOLO 替换模板匹配做怪物检测并保留传统方法作回退。【设计稿】镜像中未见对应实现代码，仅为架构提案。

> 为什么：提示 MAC 可考虑“CV 稳定检测 + 学习型检测回退/融合”的路线，但需自行实现。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| directional_attack.range_x | 350 | px | 0 ~ | 方向攻击水平射程（玩家中心向左/右） |
| directional_attack.range_y | 70 | px | 0 ~ | 方向攻击垂直范围 |
| directional_attack.cooldown | 0.9 | s | 0 ~ | 方向攻击冷却 |
| aoe_skill.range | 400x170 | px | 0 ~ | AoE 技能水平×垂直范围（以玩家为中心） |
| health_monitor.add_hp_percent | 50 | % | 0 ~ 100 | HP 低于该比例喝药（注释标 [0.0~1.0] 但实际值为 50，按百分比处理） |
| health_monitor.add_hp_cooldown | 0.5 | s | 0 ~ | HP 喝药间隔，防连点 |
| monster_detect.max_mob_area_trigger | 1500 | px² | 0 ~ | 怪物与攻击范围重叠面积阈值，达到才视为目标 |
| monster_detect.search_box_margin | 50 | px | 0 ~ | 攻击范围外加的搜索边距 |
| monster_detect.contour_blur | 5 | px | 0 ~ | contour_only 模式的高斯模糊核大小 |
| route.search_range | 10 | px | 0 ~ | 路线跟随：玩家周围搜索最近颜色像素的半径 |
| route_recoder.blob_cooldown | 0.7 | s | 0 ~ | 录制 jump/teleport 等 blob 标记的冷却 |
| route_recoder.map_padding | 30 | px | 0 ~ | 拼接地图四周的黑边扩展量 |
| watchdog.last_attack_timeout | 1200 | s | 0 ~ | 超过该时长未攻击则换频道或回城 |
| rune_solver.arrow_box | 80 / 170 | px | 0 ~ | 符文小游戏箭头框尺寸 / 箭头间距；首箭头匹配分数低于 arrow_box_diff_thres(0.2) 判定游戏开始 |
| minimap.player_color | 136,255,255 | BGR | — | 小地图玩家黄点颜色（BGR）；其他玩家红点为 0,0,255 |
| system.fps_limits | 10 / 30 / 15 / 10 | fps | 0 ~ | 主循环 / 键盘控制 / 窗口捕获 / 路线录制 各线程帧率上限 |
| party_red_bar.geometry | h5-7 w1-50 area≥10 fill≥0.7 | — | — | 红条轮廓几何过滤条件：高 5-7px、宽 1-50px、面积≥10、填充率≥0.7 |
| worlds.confidence_iou | 0.6 / 0.45 | — | 0 ~ 1 | YOLO 置信度阈值 / IoU 阈值 |
| worlds.timing | 0.3 / 0.1 / 2 | s / s / h | 0 ~ | 动作间延迟 action_delay / 扫描间隔 scan_interval / 最大运行时长 max_runtime_hours |
| monitor_plus.alert_thresholds | cpu>90 mem>85 maple_mem>2000 maple_cpu>50 | % / % / MB / % | 0 ~ | 系统/MapleStory 进程告警阈值；历史快照 deque 上限 1000，告警只留最近 100 条 |

#### 公式：UI 坐标归一化

```text
norm_x = round(x * 1282 / w_win);  norm_y = round(y * 693 / h_win)
```
变量：x,y=原始坐标; w_win,h_win=实际游戏窗口尺寸; 1282,693=标准窗口(宽,高)

用途：把不同分辨率下配置的 UI 坐标统一缩放到标准窗口，供后续 cv2 操作使用

#### 公式：路线颜色最近邻距离

```text
dist = |x - x0| + |y - y0|
```
变量：x,y=候选颜色像素; x0,y0=玩家全局坐标

用途：在 search_range 方框内选 Manhattan 距离最小的匹配颜色像素作为当前动作

#### 代码：routeRecorder 按键→动作三元组映射

```python
key_press = self.kb.key_pressing
if "space" in key_press:
    if "left" in key_press:
        action = "left none jump"
    elif "right" in key_press:
        action = "right none jump"
    elif "down" in key_press:
        action = "none down jump"
    else:
        action = "none none jump"
elif "e" in key_press:  # Teleport
    ...
# color -> action 反向查表
dict_action_to_color = {v: k for k, v in self.color_code.items()}
color_rgb = dict_action_to_color.get(action, None)
```
*用途：把同时按下的方向键/技能键组合成 '<左右> <上下> <动作>' 三元组，再查 color_code 得到绘制颜色。*

#### 代码：autodoor 脚本行解析正则

```python
key_pattern = re.compile(r'^(KeyDown|KeyUp)\s+["\'](.*?)["\']\s*\,\s*(\d+)$', re.IGNORECASE)
mouse_pattern = re.compile(r'^(Left|Right|Middle)(Down|Up)\s+(\d+)$', re.IGNORECASE)
move_pattern = re.compile(r"^MoveTo\s+(\d+)\s*\,\s*(\d+)$", re.IGNORECASE)
delay_pattern = re.compile(r"^Delay\s+(\d+)$", re.IGNORECASE)
# 返回 {"type": "keydown", "key": key, "count": count} 等
```
*用途：parse_line 用正则把文本行解析成 command dict，支持 KeyDown/KeyUp、鼠标、MoveTo、Delay、控制流。*

#### 代码：find_pattern_sqdiff 局部缓存优先匹配

```python
if last_result is not None and global_threshold > 0.0:
    lx, ly = last_result
    x0 = max(0, lx - local_search_radius)
    y0 = max(0, ly - local_search_radius)
    x1 = min(img.shape[1], lx + local_search_radius + w)
    y1 = min(img.shape[0], ly + local_search_radius + h)
    img_roi = img[y0:y1, x0:x1]
    if img_roi.shape[0] >= h and img_roi.shape[1] >= w:
        res = cv2.matchTemplate(img_roi, img_pattern, cv2.TM_SQDIFF_NORMED, mask=mask)
        min_val, _, min_loc, _ = cv2.minMaxLoc(res)
        if min_val < global_threshold:
            return (x0 + min_loc[0], y0 + min_loc[1]), min_val, True
# Global fallback ...
```
*用途：先在上一帧位置周围 50px ROI 内匹配，分数<阈值直接返回；否则全图回退。*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| config_default.yaml 内嵌明文 Gmail 应用密码 | 默认配置 email.sender_password 字段直接写明了发件邮箱的应用专用密码（lvxfdh...），随源码分发；配置文件误把凭证当默认值提交，任何拿到源码的人都能看到。 | 把凭证移出默认配置，改用环境变量或单独的未入库配置文件；并轮换已泄露的密码。 |
| 未修改版窗口尺寸严格校验导致取帧失败 | 未修改版 get_img_frame 要求窗口尺寸严格等于 game_window.size（693x1282），不等就返回 None 不取帧；不同窗口管理器下标题栏/边框差异会导致永远取不到帧。对窗口尺寸做了全等比较，无容差也无宽高比兜底。 | AI完善 版已修复：允许 5px 尺寸误差，超差时再用 16:9 宽高比（ratio_tolerance 0.08）兜底。 |
| nametag 定位已废弃，WingMS 无红条需手动切回 | 默认配置 nametag.enable=False，推荐用 party_red_bar；但 WingMS 私服没有组队红条 UI，若不切回 nametag 会一直定位不到玩家。定位路径二选一，而私服 UI 差异使默认路径失效。 | WingMS 配置（config_wingms.yaml）显式 nametag.enable=True 并关闭自动建队/换频道/登录。 |

*主题 `T17_19` ｜ 溯源：REF_AIBOTS:未修改/autodoor-2.3.2/README.md#L1-L36、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/tools/routeRecorder.py#L226-L236、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/tools/routeRecorder.py#L406-L483、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/tools/routeRecorder.py#L249-L282、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/tools/routeRecorder.py#L328-L398、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L568-L667、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L1543-L1724、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/FiniteStateMachine.py#L7-L54、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L478-L530、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L1630-L1638、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L964-L997、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/utils/common.py#L293-L353、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/utils/common.py#L395-L456、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/utils/common.py#L458-L510、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/utils/common.py#L811-L826、REF_AIBOTS:未修改/autodoor-2.3.2/modules/script.py#L294-L446、REF_AIBOTS:未修改/autodoor-2.3.2/modules/script.py#L27-L137、REF_AIBOTS:未修改/maplestory-worlds-automation/auto.py#L37-L45、REF_AIBOTS:未修改/maplestory-worlds-automation/auto.py#L323-L468、REF_AIBOTS:AI完善/MapleStoryAutoLevelUp-1.0.4/src/utils/global_var.py#L1-L10、REF_AIBOTS:分析对比/fusion_architecture.md#L1-L120、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L45、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L46、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L47、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L54-L55、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L64、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L66、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L141、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L137、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L138、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L173、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L297、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L299、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L206、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L262-L265、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L277-L278、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L321-L324、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L508、REF_AIBOTS:未修改/maplestory-worlds-automation/auto.py#L72-L73、REF_AIBOTS:未修改/maplestory-worlds-automation/auto.py#L84-L92、REF_AIBOTS:未修改/maplestory-worlds-automation/monitoring/monitor_plus.py#L77-L119、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L601、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/tools/routeRecorder.py#L406-L457、REF_AIBOTS:未修改/autodoor-2.3.2/modules/script.py#L294-L352、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/src/utils/common.py#L319-L353、REF_AIBOTS:未修改/MapleStoryAutoLevelUp-1.0.4/config/config_default.yaml#L309-L316、REF_AIBOTS:AI完善/MapleStoryAutoLevelUp-1.0.4/src/engine/MapleStoryAutoLevelUp.py#L970-L982、REF_AIBOTS:AI完善/MapleStoryAutoLevelUp-1.0.4/config/config_wingms.yaml#L16-L24*

## 17.20 滚动定位与坐标链·MaplePilot 源码实证

> 深挖 MaplePilot 与 MaplePilot-Open-v2 源码中「小地图滚动偏移求解、坐标变换链、地图画布拼接/数据来源、多源定位融合、物理运动模型」的实现细节。区别于 T17_12（QQ 卷轴逆解文档）与 T17_17（ChronoHelper 拆包），本主题只收录 MaplePilot 两个仓库里不同的、额外的工程实现与常量。

#### 滚动定位在 MaplePilot 被拆成两层：ScrollOffsetResolver 求窗口在画布的偏移 + 几何/模板两套方案

spatial/scroll_resolver.py 把「小地图显示不全时 offset 怎么求」明确分成两套：(1) 模板匹配（把当前窗口灰度图在完整画布上 matchTemplate，取 max_loc），精度高但必须有完整画布 PNG；(2) 几何兜底，按黄点在窗口中的相对位置推算卷轴。实测目标地图（120000100/200/300、101020000、101000100）的 maps_json 全部没有 canvas 字段，所以当前只能走几何兜底，模板匹配方法保留为 NotImplementedError。

> 为什么：回答了「scroll offset 怎么求」——不是单一算法，而是模板匹配为主、几何兜底为辅的两级方案。

#### 几何兜底的中央死区线性插值：黄点在窗口两侧判贴边，中间比例内线性过渡

resolve_by_geometry 对每个滚动轴调用 _axis_offset：low_edge = visible*(0.5 - dead_zone_ratio)，high_edge = visible*(0.5 + dead_zone_ratio)；local >= high_edge -> offset = max_offset；local <= low_edge -> 0；中间 progress = (local-low_edge)/(high_edge-low_edge)，offset = max_offset*progress。几何兜底 confidence 固定给 0.3（本质是猜测）。

> 为什么：与 T17_12 QQ 文档的 0.45/0.55 贴边阈值不同，MaplePilot 用对称死区 ratio=0.10，这是其自有实现。

#### 判定「窗口小于画布需要卷轴」的像素容差 SCROLL_TOLERANCE_PX=5

CanvasGeometry.scrolls_horizontally = canvas_w > visible_w + 5；scrolls_vertically 同理。差值 ≤5 像素不算卷轴（offset 直接置 0），避免浮点/边框误差误触发滚动换算。

> 为什么：防止边缘误差把非滚轴地图误判为滚轴。

#### 滚轴地图的世界坐标换算链（引自 QQ 文档，scroll_resolver 采纳）

大地图远超小地图窗口时，错误公式 world_x = origin_x + pixel_x*scale_x 会把「窗口内位置」当「画布内位置」，误差可达数千 world px。正确链：canvas_x = offset_x + local_x；world_x = canvas_x * scale_x - center_x。关键就是 offset_x/offset_y。

> 为什么：这是滚轴场景下坐标链的核心公式，offset 由 ScrollOffsetResolver 求解。

#### Coordinate 从第一天起强制携带 system 标识（map|viewport），禁止无标识/隐式换算/跨系统比较

coordinate.py 的 Coordinate 是 frozen dataclass，x/y 必须真整数（排除 bool），system 必须在 {map, viewport}，缺/错直接抛 CoordinateError。__eq__ 与 distance_to 遇跨系统直接抛错——map(10,20) 与 viewport(10,20) 是不同坐标。map↔viewport 必须显式经 MapViewport，Coordinate 自身绝不偷偷加 offset。

> 为什么：硬约束 3 的落地：杜绝「看起来都是整数就当成同一坐标」的量纲混淆。

#### MapViewport：offset 与 scale 是两件不同的事，不得混为一谈

offset = 画面滚动导致的平移（非滚轴地图恒 0，MVP 边界）；scale = 1 个地图单位等于几个视口像素。换算：viewport_x = (map_x - offset_x)*scale_x；map_x = offset_x + viewport_x // scale_x。scale 默认 1（IDENTITY_SCALE，不猜真实比例）。require_static() 在 offset 非零时抛错而非静默继续。

> 为什么：明确区分「平移」与「缩放」，为将来滚轴支持预留 offset 字段而不动调用方。

#### 定位分层流水线：三层解耦，编排在 loop（唯一可同时依赖 perception 与 spatial 的层）

第一层 perception 锁定小地图 UI 白框 BBox（失败 MinimapFrameNotFound）；第二层 perception 找角色标记质心 (px,py)（失败 SelfMarkerNotFound）；第三层 spatial 把像素换算成世界坐标（失败 NotCalibratedError）。架构硬约束禁止 perception import spatial、也禁止 spatial import perception，所以三层的编排器 LayeredSelfLocator 放在 loop。locate_marker 只跑到第二层（不换算），locate 才跑第三层。

> 为什么：单点失败不再拖垮整条链路；未标定时仍能稳定输出 BBox 与 (px,py)。

#### CoordinateStage 第三层只做纯数学换算，用鸭子类型接 px/py，不 import perception

第三层不做任何像素处理（可脱离 OpenCV 单测），入参只要求对象有 px/py 两个浮点属性（duck typing），避免 spatial 反向 import perception 造成循环依赖。换算走注入的 MinimapToWorldMapper：未标定注入 UncalibratedMinimapMapper 一律抛 NotCalibratedError（绝不猜坐标），标定后走 AffineMinimapMapper。

> 为什么：perception 只给像素，spatial 独占坐标系知识——像素永远不以「看起来像坐标」的身份流出。

#### 世界坐标 y 向下为正，与小地图像素 y 同向，故 flip_y 恒为 False（三重实测证据）

实测修正（2026-11）：世界坐标 y 向下为正。三种独立实测一致支持 flip_y=False：地形轮廓 chamfer 距离 0.280px（vs True 的 3.953px）；平台栅格命中率 95.3%（vs 49.0%）；全图渲染互相关得分 0.4538（True 未进前列）。早期文档「世界 y 向上为正」是错的，已更正。beidou_map 用竖条地图验证：flip_y=False 时 2220/2220 端点落在 canvas 内容区内（100%），flip_y=True 时 274 个越界（87.6%）。

> 为什么：坐标方向是整条换算链的地基；竖条地图能区分方向而横条不能，故必须用竖条判定。

#### 世界坐标取整方式与往返误差上限：floor(value+0.5)，往返误差 ≤ 0.5/scale 小地图像素

world 坐标必须是整数（Coordinate 约束），正向换算按四舍五入取整 int(math.floor(value + 0.5))，误差 ≤ 0.5 world；反向换算严格取正向之逆。因此像素→世界→像素的往返误差上限为 0.5/scale 个小地图像素（scale≈15.9 时约 0.031px）。

> 为什么：解释了为什么「只看取整后的世界坐标会误判卡住」——亚像素位移在取整后消失（见 loop README 卡住判定）。

#### 王冠之地实测标定值（solve_calibration 反解）：content 124x85，origin/scale 与残差

measured_calibration_table() 注册一条双维度记录：map_id='神秘岛 - 王冠之地'，content_size=(124,85)，MEASURED_CROWN_ORIGIN=(-969.761, -971.551)，MEASURED_CROWN_SCALE=(15.8482, 15.8825)，flip_y=False，联合拟合最大残差 MEASURED_CROWN_RESIDUAL_PX=0.2703px（4.2844 world / 15.848）。证据来自 R0/R1/R3 三绳顶 + P2 平台面，frames=4。

> 为什么：MAC 可直接复用的标定真值；注意小地图内容区实测只有 124x85，不是文档早先写的 200x200/518x518。

#### 双维度标定：按 (map_id, content_W, content_H) 三键索引，同地图不同 UI 缩放用不同记录

小地图尺寸是地图属性且同一地图可随 UI 缩放变化（实测同一地图同时出现 124x85 与 240x164）。用 canonical scale 换算 240x164 会得到越界坐标（world y=545，地图上界 240）。因此 CalibrationTable 按 (map_id, content_W, content_H) 三键索引；缺记录抛 NotCalibratedError（消息列出该地图已标定尺寸），传入尺寸与绑定尺寸不一致也抛错，绝不复用别的尺寸的标定。

> 为什么：解决 UI 缩放导致同一地图多套比例尺的问题。

#### 估计标定 estimate_calibration：从地图 bounds + 小地图像素边长推算 stretch / contain 两种模式

设可用边长 u = minimap_side_px - 2*inset_px，地图跨度 sx/sy。stretch（默认，x/y 各自独立缩放）：scale_x=sx/u, origin_x=min_x - inset*scale_x。contain（等比缩放，短边留黑边，scale_x==scale_y）：scale=max(sx,sy)/u, pad_x=inset+(u-sx/scale)/2, origin_x=min_x-pad_x*scale。坐标约定：小地图 (0,0) 对应地图 (min_x,min_y)。结果恒 flip_y=False。

> 为什么：数学估算，仅作初始估计；真实闭环必须用 solve_calibration 实测反解校验。

#### solve_calibration 用实测参考点反解仿射标定：x/y 各自最小二乘，对角两点即可解出

模型 world_x = origin_x + px*scale_x，world_y = origin_y + py*scale_y（flip_y 恒 False）。每给一个参考点 (px,py,wx,wy) 得两条独立方程，x 与 y 各需至少 2 个像素值不同的参考点；给更多点做最小二乘（scale = cov/var，origin = mean_wd - mean_px*scale），返回最大残差判断质量。残差明显 >1 说明点标错或小地图有非线性畸变。

> 为什么：唯一严谨的标定微调方式；MAC 有已知平台参考点时可直接套用。

#### bounds 越界校验容差 BOUNDS_TOLERANCE_WORLD=5.0，吸收小地图四边留白误差

换算结果越出地图 bounds 时抛 CoordinateOutOfBounds，但带 ±5.0 world 容差。理由：小地图四边有实测留白（左 2.2 / 右 3.6 / 上 7.5 / 下 8.0 像素），最边缘点因留白/浮点误差可能被算到 bounds 外一点点。5.0 world ≈ 0.31 像素（scale≈15.9）只吸收边缘误差，不放过真正越界（如 y=545 仍被拒绝）。

> 为什么：避免边缘点被误拒，同时守住「不输出越界坐标」的红线。

#### 传送门图标质心存在约 0.76px 独立偏移（约 12 world），是 UI 渲染特性非标定误差

小地图上传送门图标的质心与地图 JSON 坐标 (-863,-29) 对应的像素位置有约 0.76px 独立偏移（x 方向约 12 world）。该偏移经干净重测 (6.793,59.345)→(7.5,59.5) 证实存在，是游戏 UI 渲染特性。若导航目标为传送门，需在目标坐标上加此偏移；走平台/绳子则不需要。

> 为什么：传送门导航的专属修正项，不影响普通平台/绳梯定位。

#### PathLatch 路径锁存：把「每帧重算最近路点」改成「单调推进不回头」

RouteStrategy.next_waypoint 每帧重算最近点，角色走在两路点中间时最近点会来回跳变导致「左右打转」。PathLatch 解法：(1) 规划一次就锁存不每帧重算；(2) 维护 current_step 索引只增不减，绝不回头；(3) 放宽到达判定——越过了也算到达；(4) 只在三种情况重规划：no_plan / off_platform / step_timeout。

> 为什么：消除导航抖动的核心不变量；与 AI3 4.2 节「每帧只校验下一个路点是否仍可达」印证。

#### PathLatch 越过判定：用「下一个路点」方向判断角色是否已跨过当前路点

_has_overshot 取下一路点 ahead 与当前 waypoint 的方向分量 direction = ahead.x - waypoint.x；moved = (current.x - waypoint.x)*direction，moved > overshoot_margin 即判越过。垂直移动（爬绳/跳层）时用 y 判断。避免「一步跨过路点后掉头回去补点」——这是打转的来源之一。

> 为什么：「越过即到达」比「精确落点」更鲁棒，应对移动惯性与帧率有限。

#### PathLatch 掉平台判定阈值：横向偏离 > max(arrival_radius*8, 80) 且纵向也偏离

_is_off_platform：horizontal = abs(current.x-target.x)，vertical = abs(current.y-target.y)，limit = max(arrival_radius*8, 80.0)；仅当 horizontal>limit 且 vertical>limit 才判 off_platform 触发重规划。只用横向会误判「同层走远了」，只用纵向会误判「爬绳中」。

> 为什么：重规划条件严格，避免「离路点远了」就频繁重算导致抖动。

#### map_stitch 拼接建图已废弃：北斗解包拿到权威 foothold 数据后不再需要视觉拼接

map_stitch.py 顶部 deprecated 标记（2026-11-29）：它是「没有地图数据时靠视觉拼接建图」的兜底。北斗客户端 BeiDou-ClientV17 的 Data/ 是未加密标准 WZ img，已全量导出到 knowledge/maps/beidou_raw/，拿到 5364 张地图的权威 foothold 数据（33 万段平台、1 万条绳梯、1.9 万传送门），替代方案为 spatial/beidou_map.py。map_stitch 暂时保留仅因 scripts/tests 仍引用。

> 为什么：回答「完整小地图 canvas 数据从哪来」：优先 WZ 解包的 foothold/miniMap 元数据，视觉拼接是历史兜底。

#### 相位相关估位移的符号约定：cur 对齐 prev 画布位置时偏移是 -dx，且已用 NCC 交叉验证

cv2.phaseCorrelate(prev, cur) 满足 prev[x] == cur[x+dx]（内容右移 dx>0）。要把 cur 放到画布上与 prev 对齐，偏移必须是 -dx 而非 +dx。符号已用真实客户端帧归一化互相关验证：放 -dx 时 NCC 0.85~0.90，放 +dx 时仅 0.43~0.46。用相位相关而非特征点匹配：冒险岛大量重复纹理，ORB/SIFT 会匹配到大量错误对应点，相位相关基于整幅频谱对重复纹理稳健且给亚像素平移。

> 为什么：相位相关符号是拼接最容易出错的地方，MaplePilot 用实测 NCC 固化了正确符号。

#### map_stitch 两类掩码用途严格分开：UI_MASKS 估位移时屏蔽，SCREEN_FIXED_MASKS 只合成时跳过

UI_MASKS（小地图/任务告示/计时/快捷栏）帧间完全不动，不屏蔽会把全局位移往 0 拉，故只在估计位移时屏蔽。SCREEN_FIXED_MASKS（角色/鼠标指针）绝不参与位移估计——实测三种屏蔽方案都会在两帧同一屏幕位置造出「静止结构」把相关性峰值拉到 dx=0（合成帧 dx 从 -100 变成 0），只在合成时跳过后续帧对应像素消「幽灵」。角色实测不在屏幕正中心：残差最大块 bbox=(706,417) 86x206（屏幕中心 (640,360) 反证时间标准差 52.94 是纯地形）。

> 为什么：掩码用错会让位移估计恒为 0；这是拼接建图的核心坑。

#### map_stitch 相位相关响应下限 MIN_PHASE_RESPONSE=0.15，低于即拒绝拼接

estimate_shift 用 cv2.phaseCorrelate 配 Hanning 窗，返回 (dx,dy,response)。每步 accepted = response >= 0.15；被拒绝的步不推进画布偏移但记录保留供诊断。真实客户端同场景相邻帧实测响应通常 >0.5，0.15 是保守下限。未覆盖像素涂中性灰 (40,40,40) 避免误读成黑色地形。

> 为什么：低响应帧被跳过而不是硬拼，保证拼图质量。

#### 多模态融合公式：小地图绝对坐标 + 主视口相对位移，默认透传不注入即零风险

multimodal.py 只定义接口不实现主视口检测。融合公式（总监给，补了缩放项）：world_x = minimap_world_x + (char_screen_x - screen_center_x) * px_to_world_scale。px_to_world_scale 是 1 屏幕像素等于多少 world 像素（窗口 1:1 时 1.0）。小地图低频/绝对/抗漂移，主视口高频/相对/会漂移，融合补高频。不注入 ViewportSource 时 fuse() 原样返回小地图坐标（零风险）。

> 为什么：为 MAC 补高频定位预留了清晰接口与公式，但当前无主视口实现。

#### Open-v2 滚动感知定位：背景位移 vs 黄点位移解算真实位移，real_dx = dot_dx - bg_dx

scroll_locator.py 是极薄包装：locator 给本帧小地图内容区 ROI + 黄点坐标，ScrollCompensator（在 perception）负责「背景位移 vs 黄点位移」解算，输出 bg_dx / dot_dx / real_dx。本模块只做编排 + 计时信号。单帧 accepted=False 时 real_dx 已由 compensator 归零，下游跳过该帧累加、保持上一帧有效坐标；stuck 只作视觉静止透传，不当撞墙。

> 为什么：区分「背景滚动」与「角色真实移动」——卷轴地图定位的关键，否则黄点在窗口内不动会被误判静止。

#### DotTracker L1 最近邻黄点追踪 + 背景随动装饰物剔除

083003 修复：locator 多候选时用 L1 门控选点替代单点。_l1_pick：prev_dot 为空取评分最高，否则取 TRACK_GATE_RADIUS_PX(30) 门控内最近。_classify_decoys：每个候选找上帧最近邻算 cand_dx，若 abs(prev_bg_dx)>=1.0 且连续 TRACK_DECOR_STREAK_FRAMES(2) 帧满足 abs(cand_dx - prev_bg_dx)<=1.5，判为随背景滚动的装饰物并排除。连续失联 TRACK_MISS_REANCHOR_FRAMES(3) 帧后按评分最高重锚。当前锁定点若本帧被判装饰立即清 prev_dot 重锚（不等 3 帧）。

> 为什么：解决黄点候选被地图装饰物（随背景一起滚动的点）误锁定的问题。

#### Open-v2 安全停顿：连续低置信 score<0.7 累计 1.75s 才 safe_pause，单帧不触发

三条硬边界：(1) stuck 只作视觉静止透传，绝不当撞墙；(2) 连续低置信（score < DEFAULT_LOW_SCORE=0.7）累计达到 DEFAULT_PAUSE_AFTER_S=1.75s（任务书要求 [1.5,2.0]）才置 safe_pause，单帧 accepted=False 绝不触发停顿；(3) safe_pause=True 时下游必须不按键。进入停顿瞬间调用 compensator.reset() 刷新基线，防恢复后匹配不上。

> 为什么：避免单帧噪声误停，也避免长时间失联后用过期基线匹配。

#### PositionTracker 物理积分 + 稀疏量化校正：每帧积分推进，观测偏差 >2 步才硬拉回

针对小地图量化噪声（步长 15.85 world/px，满速每帧位移仅 2.06 world，87% 帧观测不变，差分测速 stdev/真实=25.8%）。物理积分法位置误差仅 0.29 小地图像素且每帧连续输出。核心：每帧 vx += direction*push_accel*dt（有输入）或 vx 向 0 衰减 drag（无输入），clamp 到 v_max，x += vx*dt。稀疏校正：仅当 |x - measured| > max(1, step*reanchor_steps) 才重锚（reanchor_steps=2.0），绝不每帧重锚定。用上一帧 direction 推进这一帧（解循环依赖）。

> 为什么：解决量化观测下速度/位置估计噪声大的问题，是 MAC 闭环刹车精度的关键。

#### PositionTracker 阻挡/静止判定：持续按键但观测长期不变且预测越过量化步长 -> 撞墙

observe() 内：若 direction!=0 且未阻挡，观测不变持续 still_seconds*2（默认 0.3s）且偏差 >= max(1, measurement_step_px)，判 blocked=True，vx 清零，x 拉回观测。静止判定：direction==0 且观测不变 >= still_seconds(0.15s) 则 vx 清零，但不拉回位置（避免惯性漂移被误当成真实移动）。卡顿保护 dt 钳到 max_dt_seconds(0.25)。

> 为什么：区分「真撞墙」与「正常起步/松开」，时间型判据比帧计数稳健。

#### 预测停车点公式（物理模型与 EMA 测速共用）：stop = x + v*input_delay + sign(v)*v²/(2*drag)

PositionTracker.predicted_stop 与 VelocityEstimator 公式一致：input_delay 默认 0.025s（按键到游戏响应延迟），sign(v) 决定滑行方向，drag 为减速度。该式对速度平方敏感，所以速度估计噪声（差分法 25.8%）会被放大——这是引入物理积分 PositionTracker 的动机。brake_seconds = |v|/drag + input_delay。

> 为什么：闭环「持续按住直到预测停车点越过目标再松手」方案的核心公式。

#### PassiveSpeedEstimator 被动测速 EMA：只有干净样本才更新，脏数据宁可丢弃

采样规则：同向键连续滑动 >=0.5s 或累计位移 >=50px 才结算；v_sample=|dx|/dt；v_ema=0.8*old+0.2*new 再钳 [v_min,v_max]；结算时 |dx|<2px 判撞墙丢弃（绝不把 0 喂进 EMA）；异常值过滤：新样本落在旧均值 [0.5x,2.0x] 外丢弃。干净窗口 CleanWindowGate 四条件同时满足才采纳：小地图 Y 未变（eps 0.5px）、X 单调、未按跳、血条无下降（hp 未知也算不干净）。

> 为什么：红线：只用小地图世界坐标算位移，严禁用主画面角色位置（摄像机跟随导致屏幕位移≈0 会误判没动）。

#### MotionEngine 动态刹车距离：v*latency + v²/(2*decel) 再乘刹车系数

brake_distance = velocity*latency + velocity²/(2*decel)，然后乘 brake_coefficient（分场景档位学习器给出，默认 1.0）。decel 优先用实测值，缺失退化为「按当前速度 1 秒内停住」的保守估计（confidence 标 low）。should_release(distance_to_target)：距离 <= 刹车距离即松手。latency 默认 0.02s。

> 为什么：闭环刹车的核心算式；减速度不写死游戏常量，全部来自被动实测。

#### miniMap 画布尺寸推算：scale = 2**magnification，canvas_w = width / 2**mag

MapMiniMapMeta.scale 是「world px / 小地图像素 = 2**magnification」，这是 miniMap.width / canvas_w 的数学推论：canvas_w = width / 2**mag，故 width/canvas_w = 2**mag。多数地图没有 canvas 字段，画布尺寸只能如此推算。DEFAULT_MAGNIFICATION=4（实测多数地图）。beidou 解包的 miniMap 字段直接含 width/height/centerX/centerY/mag，若有 canvas_width 则用实测值。

> 为什么：从 WZ 元数据推算完整画布尺寸，是模板匹配方案（scroll_resolver.resolve_by_template）所需的数据来源。

#### 北斗 foothold 三层嵌套结构 {layerId:{groupId:{segId:{x1,y1,x2,y2,prev,next}}}}

beidou_map.py 把北斗三层嵌套展开成 maps_json 扁平条目。WingsMS 的 .wz 私有加密读不出，但北斗客户端 Data/ 是未加密标准 WZ img，已全量导出。坐标系与 maps_json 完全一致无需 Y 轴翻转。字段映射：portal.pn→portalName、pt→type、tm→toMap、ladderRope.l→isLadder、miniMap.mag→magnification。

> 为什么：MAC 若要接入权威地图数据，可复用 beidou 提取管线与 flatten_footholds 转换器。

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| SCROLL_TOLERANCE_PX | 5 | px | — | scroll_resolver 判定「窗口小于画布需要卷轴」的容差；canvas 与 visible 差值 ≤5 不算卷轴 |
| DEFAULT_DEAD_ZONE_RATIO | 0.10 | 比例 | 0 ~ 0.5 | 几何兜底的中央死区比例；黄点落在窗口中间 ±10% 内做线性插值，两侧判贴边 |
| geometry_confidence | 0.3 | — | 0 ~ 1 | 几何兜底 ScrollOffset 的固定置信度（本质是猜测，给低值） |
| BOUNDS_TOLERANCE_WORLD | 5.0 | world | — | 换算结果越出地图 bounds 的容差；吸收小地图四边留白（左2.2/右3.6/上7.5/下8.0 px）造成的边缘误差 |
| DEFAULT_MINIMAP_SIDE_PX | 200.0 | px | — | estimate_calibration 默认的小地图物理边长假设值；真实值应由 perception 实测 |
| measured_crown_scale_x | 15.8482 | world/px | — | 王冠之地 124x85 内容区实测 scale_x（1 小地图像素 = 15.8482 world 单位） |
| measured_crown_scale_y | 15.8825 | world/px | — | 王冠之地 124x85 内容区实测 scale_y |
| measured_crown_residual_px | 0.2703 | px | — | 王冠之地标定联合拟合最大残差（= 4.2844 world / 15.848） |
| portal_icon_offset_px | 0.76 | px | — | 传送门图标质心相对地图坐标的独立偏移（x 方向约 12 world），UI 渲染特性非标定误差 |
| DEFAULT_ARRIVAL_RADIUS | 12.0 | 地图单位 | — | PathLatch 到达判定阈值（距离 ≤12 算到达）；平地放宽经验值 |
| DEFAULT_STEP_TIMEOUT | 5.0 | s | — | PathLatch 单步超时；超过未到达当前路点即触发重规划 |
| DEFAULT_OVERSHOOT_MARGIN | 6.0 | 地图单位 | — | PathLatch 越过判定容差；路点在身后超过此距离就算越过 |
| MIN_PHASE_RESPONSE | 0.15 | — | 0 ~ 1 | map_stitch 相位相关响应下限；低于此值认为两帧无可靠重叠拒绝拼接（真实相邻帧通常 >0.5） |
| DEFAULT_LOW_SCORE | 0.7 | — | 0 ~ 1 | Open-v2 滚动定位「低置信」匹配得分阈值；低于视为本帧不可信 |
| DEFAULT_PAUSE_AFTER_S | 1.75 | s | 1.5 ~ 2 | Open-v2 连续低置信多久进入安全停顿（任务书要求落在 [1.5,2.0]） |
| TRACK_GATE_RADIUS_PX | 30.0 | px | — | L1 门控半径：与上一帧锁定点距离在其内才算同一个点 |
| TRACK_MISS_REANCHOR_FRAMES | 3 | 帧 | — | 连续失联多少帧后清空 prev_dot、按评分最高重锚 |
| TRACK_DECOR_DX_TOL | 1.5 | px | — | 候选位移 cand_dx 与 prev_bg_dx 的容差，落在其内视为随背景滚动的装饰物 |
| TRACK_DECOR_STREAK_FRAMES | 2 | 帧 | — | 连续多少帧随动才把候选判为背景装饰物 |
| push_accel | 1500.0 | world/s^2 | — | PositionTracker 推力加速度（有方向键输入时） |
| drag_accel | 900.0 | world/s^2 | — | PositionTracker 地面阻力加速度（无输入时减速） |
| max_speed | 125.0 | world/s | — | PositionTracker 满速基准（100% 移速）；v_max = max_speed * speed_percent / 100 |
| measurement_step_px | 15.85 | world/px | — | 实测量化步长（来自 MEASURED_CROWN_SCALE）；小地图 1 像素 ≈ 15.85 world 单位 |
| reanchor_steps | 2.0 | 倍 | — | 稀疏校正阈值倍数；观测偏差超过 step*2 才硬拉回（取 2 而非 1 避免正常行走累计误差触发） |
| max_dt_seconds | 0.25 | s | — | 单帧 dt 上限；防止卡顿后 dt 过大把速度积分带飞 |
| still_seconds | 0.15 | s | — | 静止判定：松开方向键且观测持续不变超过该秒数 -> 速度清零 |
| predicted_stop_input_delay | 0.025 | s | — | 预测停车公式的输入延迟（按下到游戏响应）；PositionTracker.predicted_stop 默认值 |
| EMA_ALPHA | 0.2 | — | 0 ~ 1 | PassiveSpeedEstimator EMA 平滑系数：v_ema = 0.8*old + 0.2*new |
| MIN_HOLD_SECONDS | 0.5 | s | — | 被动测速结算门槛：同向键连续滑动 ≥0.5s 才结算一次 |
| SETTLE_DISTANCE_PX | 50.0 | world | — | 提前结算所需累计位移；旧值 3.0 全是量化噪声（不到一个量化格），2026-12-01 改为 50 |
| WALL_DISTANCE_PX | 2.0 | world | — | 撞墙判据：结算位移小于该值即丢弃样本，绝不把 0 喂进 EMA |
| Y_STABLE_EPS_PX | 0.5 | px | — | 干净窗口判定：小地图 Y 轴允许的抖动（超过说明在跳跃/走台阶/被击退） |
| DEFAULT_MAGNIFICATION | 4 | 级 | — | miniMap.magnification 缺失时的兜底值（实测多数地图为 4）；scale = 2**mag |
| multimodal_min_confidence | 0.5 | — | 0 ~ 1 | MultimodalFusion 接受主视口采样的最低置信度；低于则透传小地图坐标 |

#### 公式：小地图像素→世界坐标（flip_y=False，y 同向）

```text
world_x = origin_x + px * scale_x ; world_y = origin_y + py * scale_y
```
变量：px,py=小地图内容区相对像素; origin=小地图(0,0)对应世界坐标; scale=1px等于多少world

用途：AffineMinimapMapper.to_world 核心换算；y 与小地图同向均向下为正

#### 公式：小地图像素→世界坐标（flip_y=True，y 反向）

```text
world_x = origin_x + px * scale_x ; world_y = origin_y - py * scale_y
```
变量：px,py,origin,scale 同上; flip_y=True 仅当 world y 向上为正时使用

用途：实测 MapleStory 恒为 flip_y=False，此式仅为接口完备保留

#### 公式：世界坐标→小地图像素（反向，严格取正向之逆）

```text
pixel_x = (world_x - origin_x) / scale_x ; pixel_y = (world_y - origin_y) / scale_y (flip_y=False)
```
变量：world_x/y=整数地图坐标; 其余同上

用途：to_minimap 只接受 map 坐标；往返误差上限 0.5/scale px

#### 公式：滚轴地图坐标链（canvas 中间量）

```text
canvas_x = offset_x + local_x ; world_x = canvas_x * scale_x - center_x
```
变量：local_x=黄点在窗口内位置; offset_x=窗口在完整画布的偏移; scale_x/center_x=miniMap 元数据

用途：大地图远超窗口时的正确换算链，offset 由 ScrollOffsetResolver 求解

#### 公式：几何兜底单轴偏移（中央死区线性插值）

```text
low=visible*(0.5-r); high=visible*(0.5+r); local>=high->max_offset; local<=low->0; 否则 offset=max_offset*(local-low)/(high-low)
```
变量：visible=窗口边长; r=dead_zone_ratio(默认0.10); max_offset=canvas-visible

用途：无完整画布时按黄点位置猜卷轴，置信度 0.3

#### 公式：MapViewport viewport↔map 换算

```text
viewport_x = (map_x - offset_x) * scale_x ; map_x = offset_x + viewport_x // scale_x
```
变量：offset=视口左上角在地图系的位置; scale=1地图单位等于几个视口像素

用途：map 与 viewport 之间唯一换算入口；offset/scale 不得混淆

#### 公式：miniMap 画布尺寸与比例尺（从 WZ 元数据）

```text
scale = 2 ** magnification ; canvas_w = width / scale ; canvas_h = height / scale
```
变量：magnification=miniMap.mag(默认4); width/height=miniMap 字段; canvas=完整画布像素

用途：多数地图无 canvas 字段，只能如此推算；是模板匹配方案的数据基础

#### 公式：estimate_calibration stretch 模式推算标定

```text
u = side - 2*inset ; scale_x = sx/u ; scale_y = sy/u ; origin_x = min_x - inset*scale_x ; origin_y = min_y - inset*scale_y
```
变量：side=小地图物理边长; inset=内边距; sx/sy=地图跨度; min_x/min_y=地图下界

用途：小地图(0,0)对应地图(min_x,min_y)、(u,u)对应(max_x,max_y) 代入解出

#### 公式：estimate_calibration contain 模式推算标定（等比留黑边）

```text
scale = max(sx,sy)/u ; pad_x = inset + (u - sx/scale)/2 ; origin_x = min_x - pad_x*scale ; scale_x=scale_y=scale
```
变量：u=可用边长; sx/sy=地图跨度; inset=内边距

用途：保持地图长宽比，短边方向留黑边

#### 公式：solve_calibration 最小二乘反解仿射

```text
scale = cov/var ; origin = mean_world - mean_pixel * scale ; residual = max|origin + pixel*scale - world|
```
变量：cov=Σ(pixel-mean_px)(world-mean_wd); var=Σ(pixel-mean_px)^2; x/y 各自独立拟合

用途：至少 2 个像素值不同的参考点；残差>1 说明标错或有非线性畸变

#### 公式：多模态融合（小地图绝对 + 主视口相对）

```text
world_x = minimap_world_x + (char_screen_x - screen_center_x) * px_to_world_scale
```
变量：minimap_world_x=小地图换算坐标; char_screen_x=角色屏幕X; screen_center_x=静止居中时屏幕X; px_to_world_scale=1屏幕像素=多少world

用途：主视口补高频，小地图保绝对基准；无主视口数据时透传

#### 公式：物理积分推进一帧（PositionTracker._advance）

```text
有输入: vx += direction * push_accel * dt ; 无输入: vx 向 0 衰减 drag*dt ; vx=clamp(vx,-v_max,v_max) ; x += vx * dt
```
变量：direction=-1/0/+1; push_accel=1500; drag=900; v_max=max_speed*speed_percent/100; dt=min(dt,0.25)

用途：用上一帧 direction 推进当前帧；每帧都推进不依赖观测是否变化

#### 公式：稀疏量化校正阈值（仅大跳变才重锚）

```text
limit = max(1.0, measurement_step_px * reanchor_steps) ; 若 |x - measured| > limit 则 x=measured, vx=0
```
变量：measurement_step_px=15.85; reanchor_steps=2.0; measured=当前量化观测

用途：绝不每帧重锚定；达到 2 步必然是切图/传送/被击退等真实跳变

#### 公式：预测停车点（松手后惯性滑行终点）

```text
stop = x + v * input_delay + sign(v) * v^2 / (2 * drag)
```
变量：x=当前位置; v=当前速度; input_delay=0.025s; drag=减速度; sign(v)=滑行方向

用途：闭环持续按键直到预测停车点越过目标再松手；对 v 平方敏感故速度噪声危害大

#### 公式：动态刹车距离（MotionEngine）

```text
brake_distance = (v * latency + v^2 / (2 * decel)) * brake_coefficient
```
变量：v=当前EMA速度; latency=0.02s输入延迟; decel=减速度(缺则按v/1s保守估计); brake_coefficient=分场景档位(默认1.0)

用途：distance_to_target <= brake_distance 即松手；减速度不写死游戏常量

#### 公式：被动测速 EMA 与异常值过滤

```text
v_sample = |dx| / dt ; v_ema = 0.8*v_ema + 0.2*v_sample (钳到[v_min,v_max]) ; 若 v_sample 落在 v_ema*[0.5, 2.0] 外则丢弃
```
变量：dx=结算窗口位移; dt=窗口时长; v_min/v_max=[1,2000]

用途：只有干净样本(Y稳/X单调/未跳/未掉血)且 |dx|>=2 才更新 EMA

#### 代码：几何兜底单轴偏移推算

```python
def _axis_offset(self, *, local: float, visible: int, max_offset: float) -> float:
    if max_offset <= 0.0:
        return 0.0
    ratio = self._dead_zone_ratio          # 默认 0.10
    low_edge = visible * (0.5 - ratio)
    high_edge = visible * (0.5 + ratio)
    if local >= high_edge:
        return max_offset
    if local <= low_edge:
        return 0.0
    span = high_edge - low_edge
    if span <= 0.0:
        return 0.0
    progress = (local - low_edge) / span
    return max_offset * progress
```
*用途：scroll_resolver 按黄点在窗口位置推算单轴卷轴偏移，含中央死区线性插值*

#### 代码：仿射换算 to_world（含取整与 bounds 校验）

```python
calibration = self._calibration
world_x = calibration.origin_x + pixel_x * calibration.scale_x
delta_y = pixel_y * calibration.scale_y
if calibration.flip_y:
    delta_y = -delta_y
world_y = calibration.origin_y + delta_y
point = Coordinate.map_point(
    _round_to_int(world_x, name="world_x"),   # int(math.floor(v + 0.5))
    _round_to_int(world_y, name="world_y"),
)
self._ensure_in_bounds(point)   # 越界（含 ±5 world 容差）抛 CoordinateOutOfBounds
return point
```
*用途：AffineMinimapMapper 把小地图内容区像素换算为整数世界坐标*

#### 代码：L1 最近邻选点（全量扫描取全局最小）

```python
def _nearest_index(point, points, *, radius):
    best_i = None
    best_d = radius
    px, py = point
    for i, (qx, qy) in enumerate(points):
        d = math.hypot(qx - px, qy - py)
        if d <= radius and (best_i is None or d < best_d - 1e-9):
            best_i = i
            best_d = d
    return best_i
```
*用途：DotTracker 门控内取离上帧锁定点最近的候选，禁止首次命中提前返回*

#### 代码：物理积分 + 稀疏校正 observe 骨架

```python
# 1) 先按物理模型推进到当前时刻
self._advance(stamp)
# 2) 首次观测直接锚定
# 3) 观测是否变化 -> 静止/阻挡判定
# 4) 稀疏校正：只有偏差超过阈值才硬拉回
step = float(self._config.measurement_step_px)       # 15.85
limit = max(1.0, step * float(self._config.reanchor_steps))  # ~31.7
if abs(float(self._x) - measured) > limit:
    self._x = measured      # 真实跳变：重锚并清速度
    self._vx = 0.0
```
*用途：PositionTracker 每帧先物理积分，再只在大偏差时重锚*

#### 代码：相位相关估位移（含 Hanning 窗，不屏蔽角色区）

```python
def estimate_shift(prev_gray, cur_gray):
    hann = cv2.createHanningWindow(
        (prev_gray.shape[1], prev_gray.shape[0]), cv2.CV_32F)
    (dx, dy), response = cv2.phaseCorrelate(prev_gray, cur_gray, hann)
    return float(dx), float(dy), float(response)
# 注意：把 cur 对齐到 prev 画布时偏移用 -dx（NCC 实测验证）
```
*用途：map_stitch 用 cv2.phaseCorrelate 估 cur 相对 prev 的平移*

#### 踩坑与处置

| 症状 | 原因 | 处置 |
| :--- | :--- | :--- |
| 把 SCREEN_FIXED_MASKS（角色/鼠标）用于相位相关位移估计，导致 dx 恒为 0 | 角色和鼠标钉在屏幕上，相机滚动时每帧在同一屏幕位置出现，会造出「静止结构」把相关性峰值拉到 dx=0。map_stitch 实测三种屏蔽方案（涂黑/二值权重/平滑权重）都会在合成帧上把 dx 从 -100 变成 0。 | UI_MASKS 只在估位移时屏蔽；SCREEN_FIXED_MASKS 只在合成时跳过后续帧像素，绝不参与位移估计。 |
| 用主画面角色屏幕位置算位移，会被误判成「没动」然后冲过头 | 摄像机水平跟随角色，角色在屏幕上几乎不动，屏幕位移≈0。motion_engine 红线：所有 x 参数语义必须是小地图上的位置。 | 位移/速度一律从小地图世界坐标算，不用主画面角色位置。 |
| 每帧重锚定观测值（把量化观测直接当连续坐标），速度估计噪声 25.8% | 小地图量化步长 15.85 world/px，满速每帧位移仅 2.06 world，87% 帧观测不变，差分求速度 stdev/真实=25.8%，且预测刹车对 v² 敏感会放大噪声。 | 用物理积分 PositionTracker 每帧推进 x，仅当偏差 >2 个量化步长才重锚；不每帧重锚定。 |
| 只看取整后的世界坐标判卡住，会把正常微操误判成卡死 | 世界坐标是整数，1 小地图像素≈16 world，角色 0.4px 亚像素位移（≈6 world）取整后消失。loop README 实战现象：按 left 角色确实移动，但世界坐标一直卡在 (690,-675) 不变，误判卡住触发跳跃。 | 卡住判定用亚像素小地图位移（stuck_minimap_shift≤0.35px）+ 时间型三条件，不用整数世界坐标。 |
| 横条地图验证 flip_y 方向无效，两种 flip 都在界内 | 横条地图两种 flip_y 都能把端点放进 canvas 内容区，无法区分方向。 | 必须用竖条地图（如魔法密林 101020000）判定：flip_y=False 时 2220/2220 端点在界内，flip_y=True 时 274 个越界。 |
| 同一地图不同 UI 缩放共用一套标定，会算出越界坐标 | 实测同一地图同时出现 124x85 与 240x164 内容区，用 124 的 canonical scale 换算 240x164 得到 world y=545（地图上界 240）。 | 按 (map_id, content_W, content_H) 三键索引标定表，尺寸不符直接抛 NotCalibratedError，绝不复用别的尺寸。 |
| 单帧 accepted=False 或 stuck=True 就触发脱困/停顿，导致误动作 | 单帧噪声会让 bg 匹配低分或视觉静止，若立刻判撞墙或安全停顿会频繁误触。 | stuck 只透传不当撞墙；连续低置信 ≥1.75s 才 safe_pause；撞墙由下游结合「持续按键意图 + 连续多帧停滞」拍板。 |

*主题 `T17_20` ｜ 溯源：REF_MAPLEPILOT:spatial/README.md#L1-L5、REF_MAPLEPILOT:spatial/scroll_resolver.py#L19-L37、REF_MAPLEPILOT:spatial/scroll_resolver.py#L128-L183、REF_MAPLEPILOT:spatial/scroll_resolver.py#L48-L103、REF_MAPLEPILOT:spatial/scroll_resolver.py#L8-L17、REF_MAPLEPILOT:spatial/coordinate.py#L1-L21、REF_MAPLEPILOT:spatial/map_view.py#L1-L16、REF_MAPLEPILOT_OPEN_V2:loop/layered_locator.py#L1-L19、REF_MAPLEPILOT:spatial/coordinate_stage.py#L1-L33、REF_MAPLEPILOT:spatial/README.md#L214-L225、REF_MAPLEPILOT:spatial/minimap_map.py#L102-L106、REF_MAPLEPILOT:spatial/minimap_map.py#L735-L785、REF_MAPLEPILOT:spatial/minimap_map.py#L555-L620、REF_MAPLEPILOT:spatial/minimap_map.py#L622-L719、REF_MAPLEPILOT:spatial/minimap_map.py#L824-L869、REF_MAPLEPILOT:spatial/minimap_map.py#L359-L378、REF_MAPLEPILOT:spatial/minimap_map.py#L773-L776、REF_MAPLEPILOT:spatial/path_latch.py#L1-L43、REF_MAPLEPILOT:spatial/path_latch.py#L292-L331、REF_MAPLEPILOT:spatial/path_latch.py#L359-L368、REF_MAPLEPILOT:spatial/map_stitch.py#L1-L13、REF_MAPLEPILOT:spatial/map_stitch.py#L24-L34、REF_MAPLEPILOT:spatial/map_stitch.py#L36-L96、REF_MAPLEPILOT:spatial/map_stitch.py#L98-L100、REF_MAPLEPILOT:spatial/multimodal.py#L1-L37、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L1-L17、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L50-L63、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L9-L27、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L18-L49、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L270-L318、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L322-L353、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L1-L24、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L233-L292、REF_MAPLEPILOT:spatial/map_data.py#L192-L219、REF_MAPLEPILOT:spatial/beidou_map.py#L1-L45、REF_MAPLEPILOT:spatial/scroll_resolver.py#L48-L49、REF_MAPLEPILOT:spatial/scroll_resolver.py#L51-L52、REF_MAPLEPILOT:spatial/scroll_resolver.py#L160-L166、REF_MAPLEPILOT:spatial/minimap_map.py#L452-L454、REF_MAPLEPILOT:spatial/minimap_map.py#L441-L442、REF_MAPLEPILOT:spatial/minimap_map.py#L740-L740、REF_MAPLEPILOT:spatial/minimap_map.py#L741-L742、REF_MAPLEPILOT:spatial/path_latch.py#L54-L58、REF_MAPLEPILOT:spatial/path_latch.py#L60-L61、REF_MAPLEPILOT:spatial/path_latch.py#L63-L66、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L45-L46、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L47-L48、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L51-L52、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L53-L54、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L57-L58、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L59-L60、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L79-L80、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L81-L82、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L83-L84、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L55-L56、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L58-L63、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L65-L66、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L68-L69、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L327-L328、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L34-L35、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L37-L38、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L39-L44、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L46-L47、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L53-L54、REF_MAPLEPILOT:spatial/map_data.py#L43-L44、REF_MAPLEPILOT:spatial/multimodal.py#L145-L148、REF_MAPLEPILOT:spatial/minimap_map.py#L22-L31、REF_MAPLEPILOT:spatial/minimap_map.py#L26-L28、REF_MAPLEPILOT:spatial/minimap_map.py#L404-L419、REF_MAPLEPILOT:spatial/scroll_resolver.py#L168-L183、REF_MAPLEPILOT:spatial/map_view.py#L43-L46、REF_MAPLEPILOT:spatial/map_data.py#L202-L219、REF_MAPLEPILOT:spatial/minimap_map.py#L643-L656、REF_MAPLEPILOT:spatial/minimap_map.py#L658-L668、REF_MAPLEPILOT:spatial/minimap_map.py#L792-L821、REF_MAPLEPILOT:spatial/multimodal.py#L17-L19、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L210-L241、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L284-L295、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L322-L340、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L278-L292、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L156-L230、REF_MAPLEPILOT:spatial/minimap_map.py#L380-L402、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L129-L148、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L243-L295、REF_MAPLEPILOT:spatial/map_stitch.py#L179-L192、REF_MAPLEPILOT:spatial/map_stitch.py#L36-L42、REF_MAPLEPILOT_OPEN_V2:loop/motion_engine.py#L3-L8、REF_MAPLEPILOT_OPEN_V2:loop/position_tracker.py#L18-L29、REF_MAPLEPILOT_OPEN_V2:loop/README.md#L86-L116、REF_MAPLEPILOT:spatial/beidou_map.py#L25-L30、REF_MAPLEPILOT:spatial/README.md#L155-L179、REF_MAPLEPILOT_OPEN_V2:loop/scroll_locator.py#L9-L17*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| behavior.input_humanizer.BehaviorProfile | L3 行为拟人层 | BehaviorProfile | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\input_humanizer.py` | 拟人化行为档案 dataclass：鼠标贝塞尔曲率、按键时长/间隔、反应延迟、微停顿参数。12 基础字段 + H01 扩展 5 字段。 |
| behavior.input_humanizer.InputHumanizer | L3 行为拟人层 | InputHumanizer | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\input_humanizer.py` | 拟人化输入执行器：move_path/reaction_time/key_hold_duration/key_interval/micro_pause/keystroke_plan。 |
| behavior.random_source.RandomSource | L3 行为拟人层 | RandomSource | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\random_source.py` | 可复现随机源：uniform/normal/lognormal/randint/chance/choice/reseed；enabled=False 时退化为确定值（取区间中点），保证回归可复现。 |
| core.timing.wait_interruptible | L3 行为拟人层 | wait_interruptible | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\core\\timing.py` | 可中断等待原语：必须传入 sources（F12/失焦/低血等），禁止退化为普通 sleep；支持 tick/clock/sleeper 注入。 |
| loop.idle.IdleController | L3 行为拟人层 | IdleController | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\loop\\idle.py` | 微停顿控制器：can_idle 判断地面/无怪/脱战/Boss 图，idle 可被 startle/interrupt 打断。H02 在其上扩展 tick/TopState/energy。 |
| decision.scene_tuner.SceneTuner | L4 决策学习层 | SceneTuner | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\decision\\scene_tuner.py` | 分场景离散档位学习器：5 档 [0.85B..1.15B]，score EMA（alpha 0.3），连败 3 次冷却 300s 回退 1.0B，1.0B 保底免疫。 |

---

# 第 18 章 拟人化行为体系（设计稿主体 + 源码基础层）

> 本章是拟人化的**唯一权威章节**：16.11 保留为「群问答经验参考」（不改写、不降级），17.2.4 保留为「采样与拟合方法」，本章负责把两者收口成可实现、可验收的模块契约，并在三处补齐经验层缺失的内容——阈值定稿、失败归因、随机可复现。
>
> **来源标记（全章强制）**：
> **跨工程边界（本章最容易犯的错）**：拟人化基础层（`behavior/`、`loop/idle.py`、`decision/scene_tuner.py`、`safety/watchdog.py`）全部位于**外部参考工程** `E:\AI\AI2\MaplePilot` 与 `MaplePilot-Open-v2`，镜像在 `knowledge_base\external_sources\AI2\`。它们**不是** `D:\ai\MAC` 的运行时模块，引用一律标 `REF_MAPLEPILOT*`；写成「本仓库已有」即属事实错误。

*主题 `CH18` ｜ 溯源：合并文档#第18章、合并文档#18.1*

## 18.1 章节定位与来源规则

#### 18.1.1 与既有小节的分工

三者是递进关系：16.11 给方向，17.2.4 给数据来源，本章给可落地的接口与阈值。**数值冲突时以本章为准**，因为本章每个数值都带定稿出处，而 16.11 的区间是实机起点。

#### 18.1.2 三类来源的写作约束

三条硬约束，本章每条结论都受它检查：

1. **先标来源再写结论**：本节首句必须点明属于哪一类，禁止「源码大概是这样」的模糊表述。
2. **同一符号只能有一个口径**：例如 `DEFAULT_KEY_HOLD_SECONDS` 在 `loop/runner.py#L106` 是 `0.1`、在 `loop/route_runner.py#L58` 是 `0.06`，引用必须带文件名，不能只写常量名。
3. **设计稿不得伪装成实现**：凡 `FatigueStateMachine`、`SessionMemory`、`force_base`、`MIN_KEY_HOLD_SECONDS` 这类源码不存在的符号，标题里就要写出「源码不存在」。本轮已复核：上述四个符号在 `external_sources\AI2` 全库 grep **零命中**。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 16.11 | 拟人化分几层、各层管什么、经验值大概多少 | 层次：概念 + 经验 |
| 17.2.4 | 真人数据怎么采、怎么拟合、疲劳怎么漂移 | 层次：方法 |
| **18（本章）** | 模块怎么切、常量定多少、失败怎么归因、随机怎么复现 | 层次：契约 + 验收 |

*主题 `T18_1` ｜ 溯源：合并文档#18.1*

## 18.2 基础层：已存在的拟人化模块【源码现有，外部工程】

#### 18.2.1 `BehaviorProfile`：12 个基础字段

冻结 dataclass（`@dataclass(frozen=True, slots=True)`），字段与默认值逐行核实如下（`REF_MAPLEPILOT:behavior/input_humanizer.py#L24-L39`）：

关键事实：**源码对 `key_hold_base` 不做任何区间校验**（只校验 `path_points`、`micro_pause_probability`、`micro_pause_min<=max` 三项）。这正是 H01 补 `key_hold_base ∈ [0.020, 0.500]` 校验的由来——不是源码已有护栏，是新增护栏。

#### 18.2.2 `InputHumanizer`：六个执行原语

`InputHumanizer` 是把档案参数落成「鼠标轨迹 + 按键节奏」的唯一出口（`REF_MAPLEPILOT:behavior/input_humanizer.py#L66-L179`）。五个标量方法返回 `round(value, 4)`，`move_path` 的坐标保留 3 位：

两个容易误读的点：①**`round` 不是钳制**，它只保留 4 位小数，不改变分布形状；②关闭随机时 `lognormal → exp(0) = 1`，故三处时长**恰好等于基准值**（`0.060 / 0.120 / 0.220`），这是「可复现退化」的判据，不是「下限」。

#### 18.2.3 `RandomSource`：可复现随机与退化模式

包装独立的 `random.Random(seed)` 实例，不使用全局随机状态；模块文档写明**除本文件外全项目禁止 `import random`**（`REF_MAPLEPILOT:behavior/random_source.py#L1-L8`）。`enabled=False` 时的退化语义如下（`#L20-L89`）：

注意 `chance` 在关闭随机时恒为 `False`，因此 `micro_pause()` 与 `SceneTuner` 的 10% 试探在回归模式下都会自动关闭——这让「关随机跑通」成为一条有效的降噪验收手段。

**本仓库落地状态**：已按本节规范新增 `src/behavior/random_source.py`（移植 + 扩展 `stream` / `tag` / `sink` 与五元组记录），并新增 `src/behavior/__init__.py` 导出。

**违例收敛状态**：`src/engine/combat_fsm.py` 原有 11 处直接 `random.*`，已全部改为注入 `self._rng`，AST 复核 0 残留、13 个调用表达式全部带 `tag` 与 `stream`。**其余 10 处也已收尾（0 残留）**：`core/input_driver.py`（该处最终定为**执行层常量 60ms + 单次钳制**，不再采样，tag `key.press_ms` 随之废弃）、`engine/motion_controller.py`（`teleport.press_ms` / `teleport.cd_ms`）、`engine/platform_patrol_fsm.py`（`patrol.arrival_jitter` / `patrol.dwell_sec`）、`engine/world_patrol.py`（`world.rest.interval`）、`engine/ladder_grab_test_runner.py`（`disturb.dir_x` / `disturb.amp_x` / `disturb.dir_y` / `disturb.amp_y`）。`app.py` 统一构造单个 `RandomSource` 并下发给输入驱动、运动控制、战斗状态机（再转交平台巡逻）、世界巡逻与跳抓测试，同一 `humanize_seed` 即全链路可复现；`humanize_enabled=false` 时整链退化为确定值。唯一仍 `import random` 的是 `src/engine/random_path_test_runner.py`——它用局部 `random.Random(seed)` 打乱节点顺序做路径覆盖搜索，属算法随机而非行为随机，保持原样。

#### 18.2.4 `IdleController`：微停顿与可打断

四个常量：`DEFAULT_IDLE_RANGE=(1.0, 3.0)`、`STARTLE_RANGE=(0.2, 0.35)`、`MIN_COMBAT_FREE_SECONDS=1.5`、`COMBAT_CLEAR_COOLDOWN_RANGE=(45.0, 60.0)`（`REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L25-L36`）。

`can_idle()` 按顺序做六道拒绝（`#L81-L108`），任一命中即不可发呆：`post_interrupt_cooldown`（打断后清怪冷却未过）→ `not_on_ground` → `mob_in_view` → `boss_map` → `refresh_peak`（刷新高峰）→ `combat_recent`（脱战不足 1.5s）。

`idle()` 的三条硬约束（`#L110-L146`）：①`sources` 为空直接抛错，**不允许静默退化成阻塞 `sleep`**；②发呆时长走 `RandomSource.uniform(1.0, 3.0)`；③被 `DAMAGED` 打断时允许一次 `STARTLE_RANGE` 受惊僵直，但 `_URGENT_REASONS`（急停 / 失焦 / 低血 / 取消）**禁止僵直**，必须立即交还控制权（`#L162-L179`）。

#### 18.2.5 `[humanize]` 配置段与档案映射

`humanize.enabled = true`、`humanize.seed = 0`（`REF_MAPLEPILOT_OPEN_V2:config/default.toml#L94-L95`），`[humanize.profile]` 的 10 个键与 18.2.1 的 10 个数值字段一一对应（`#L97-L110`）。

配置里有一条**强不变量**（注释原文：`这里的键必须能被 BehaviorProfile(**profile) 无损构造（有测试守卫）`）：新增任何 profile 字段，必须同时改 toml 与 dataclass，否则启动即被测试拦下。本章 18.4/18.5 新增的疲劳参数**不放进** `[humanize.profile]`，而是另立 `[humanize.fatigue]` 段，避免破坏该不变量。

另注：`seed = 0` 是「固定种子可复现」，生产环境要真随机必须把 `seed` 整行注释掉——`0` 不等于「随机」。

#### 18.2.6 落到本仓库的迁移缺口

本仓库 `D:\ai\MAC` **没有** `behavior/` 包。迁移需处理四件事：

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `name` | `"default"` | 含义：档案名；`__post_init__` 校验：无 |
| `path_points` | `24` | 含义：贝塞尔采样段数（实际出点 `n+1` 个）；`__post_init__` 校验：`>= 1` |
| `curvature` | `0.28` | 含义：法线偏移率上限；`__post_init__` 校验：无 |
| `key_hold_base` | `0.060` s | 含义：按键时长中位数；`__post_init__` 校验：**无** |
| `key_hold_sigma` | `0.35` | 含义：按键时长对数正态 σ；`__post_init__` 校验：无 |
| `key_interval_base` | `0.120` s | 含义：按键间隔中位数；`__post_init__` 校验：无 |
| `key_interval_sigma` | `0.30` | 含义：按键间隔对数正态 σ；`__post_init__` 校验：无 |
| `reaction_median` | `0.220` s | 含义：视觉反应时间中位数；`__post_init__` 校验：无 |
| `reaction_sigma` | `0.35` | 含义：反应时间对数正态 σ；`__post_init__` 校验：无 |
| `micro_pause_probability` | `0.15` | 含义：微停顿触发概率；`__post_init__` 校验：`∈ [0,1]` |
| `micro_pause_min` | `0.020` s | 含义：微停顿下界；`__post_init__` 校验：`min <= max` |
| `micro_pause_max` | `0.090` s | 含义：微停顿上界；`__post_init__` 校验：同上 |
| `move_path(start, end)` | 三次贝塞尔；控制点沿法线偏移 `uniform(0.05, curvature) × 距离` | 备注：出 `path_points+1 = 25` 点，坐标 `round(…,3)`；`enabled=False` 退化为等距直线 |
| `reaction_time()` | `reaction_median × lognormal(0, reaction_sigma)` = `0.220 × LN(0,0.35)` | 备注：首键前的延迟 |
| `key_hold_duration(key)` | `key_hold_base × lognormal(0, key_hold_sigma)` = `0.060 × LN(0,0.35)` | 备注：空键名直接抛错 |
| `key_interval()` | `key_interval_base × lognormal(0, key_interval_sigma)` = `0.120 × LN(0,0.30)` | 备注：键间间隔 |
| `micro_pause()` | `chance(0.15)` 命中后 `uniform(0.02, 0.09)`，否则 `0.0` | 备注：关随机恒为 `0.0` |
| `keystroke_plan(keys)` | 首键用 `reaction_time()`，其余用 `key_interval()`；每键独立 `micro_pause()` | 备注：产出 `list[Keystroke]`，可经 `plan_to_bytes` 逐字节比对 |
| `uniform(low, high)` | `U(low, high)` | `enabled=False`：`(low+high)/2`，且 `low > high` 抛错 |
| `normal(mu, sigma)` | `gauss(mu, sigma)` | `enabled=False`：`mu` |
| `lognormal(mu, sigma)` | `lognormvariate(mu, sigma)` | `enabled=False`：`exp(mu)` |
| `randint(low, high)` | `randint` | `enabled=False`：`(low+high)//2` |
| `chance(p)` | `random() < p` | `enabled=False`：**恒 `False`** |
| `choice(items)` | `choice` | `enabled=False`：中间元素 |
| `reseed(seed)` | 重建实例，序列从头 | `enabled=False`：同左 |
| 1 | 包路径与依赖 | 处理方式：新建 `behavior/` 包，仅依赖标准库，不得反向依赖 `vision/` 或 `engine/` |
| 2 | `RandomSource` 只有 `seed`，没有流/标签/分布信息 | **已解决（2026-12-09）**：`RandomSource` 已具备 stream/tag/dist/params/sample 五元组 + 流内 `seq`；新增 `JsonlSampleSink` 负责落盘（五元组 + `seq` + `ts` + `run`），`rng_sample_enabled=true` 时启用 |
| 3 | 长停顿原语 | 处理方式：`wait_interruptible(python)`（`core/timing.py#L35-L135`）是唯一允许的等待方式，替换本仓库所有长 `sleep` |
| 4 | 来源定性 | 处理方式：以上三模块属 MaplePilot，迁移是「移植 + 改名」，不能写成本仓库既有能力 |

*主题 `T18_2` ｜ 溯源：合并文档#18.2*

## 18.3 输入安全三层【源码现有 + 一处新增下限】

#### 18.3.1 配置层只做装配参考，不做运行时钳制

`[input.hold_seconds] min = 0.04 / max = 0.20`（`REF_MAPLEPILOT_OPEN_V2:config/default.toml#L49-L52`）。`InputConfig.__post_init__` 只校验 `0 < hold_min < hold_max`（`core/config.py#L268-L285`），**运行时没有任何使用点**——把 `min` 从 0.04 改成 0.01 不会改变任何一次按键。

`hold_max` 的唯一真实用途是参与看门狗阈值装配（`loop/wiring.py#L187-L193`）：

也就是说，`0.20` 在装配时会被 `max(0.20, 2.0) = 2.0` 直接吃掉。三个数字的角色必须分清：

#### 18.3.2 采样层严禁钳制（H10 成立的前提）

`InputHumanizer.key_hold_duration()` 输出 `0.060 × lognormal(0, 0.35)`，全程无区间钳制。若误以为 `0.04` 是「下限护栏」而去剔除左尾，按对数正态直接算损失：

- `P(hold < 0.04) = Φ(ln(0.04/0.06) / 0.35) = Φ(-1.159) ≈ 12.3%`
- `P(hold > 0.20) = 1 - Φ(ln(0.20/0.06) / 0.35) = 1 - Φ(3.44) ≈ 0.03%`

即截断会砍掉 **12.3% 的左尾样本**，而右尾几乎无损。H10 要对 `rng_sample` 做全量 ln 单样本 KS，样本一旦被截断 12.3%，KS 必然判负，且失败原因会被误读成「采样实现有 bug」，而真因是「验收脚本自己截断了数据」。**采样层不得有钳制**是 H10 的第一前提。

**本仓库落地（2026-12-09）**：`src/behavior/input_humanizer.py` 已实现同名采样层——`BehaviorProfile` 十个字段 + 四个采样点（按键时长/间隔/反应/微停顿），全部走 `RandomSource.lognormal` 并带 `tag`/`stream`（`humanize.key_hold` 等，流为 `timing`/`idle`），五元组由随机源统一落盘；`combat_fsm._sample_rest_interval` 的休息间隔同步由 `uniform` 切为 `lognormal`（中位取几何中心、`sigma=(ln high−ln low)/6`，`[low, high]` 覆盖约 99.7%），tag/stream 保持 `rest.interval`/`idle` 不变。**仍未接线的部分**：~~执行层 `[0.02, 0.20]` 单次钳制尚未落到 `core/input_driver.press_key`~~——**2026-12-09 已接线**：`press_key` 入口统一走 `clamp_duration_ms`，常量 `DEFAULT_KEY_HOLD_MS=60`、`MIN_KEY_HOLD_MS=20`、`MAX_KEY_HOLD_MS=200`，默认时长不再随机（原 `randint(45,75)` 已删除），`InputDriver` 也不再接收 `random_source`（core 层回到零 behavior 依赖）。实测 24 处调用的取值落在 28~180ms，加钳制零行为变更。

**发呆已接线（同日）**：`combat_fsm.__init__` 按 `humanize_idle_enabled`（默认 true）构造 `IdleController`，并在 `_service_rest_task` 的 idle 分支调用 `_maybe_idle`；判据输入为 `get_current_platform()`（落地且非攀爬）、`_fresh_monster_tracks()`（视野有怪）、`_idle_last_monster_at`（脱战时长达标），尝试间隔由 `humanize_idle_retry_sec`（默认 60s）节流；等待走 `_idle_wait`（100ms 分片，急停与来怪都可即时打断）。

**P5 空闲期已接线（同日）**：`platform_patrol_fsm` 新增 `idle_callback`，在 `dwell_complete` 事件之后、离开平台之前调用一次；由 `combat_fsm._try_dwell_idle` 承接，与 `_maybe_idle` **共用同一个 `IdleController`**（冷却共享，避免两处叠加发呆），节流取 `humanize_idle_dwell_retry_sec`（默认 180s），回调异常写 `idle_callback_failed` 事件而不打断巡逻。

**五元组落盘已扩展（同日）**：新增 `JsonlSampleSink`（`src/behavior/random_source.py`），把五元组 `(stream, tag, dist, params, sample)` + 流内 `seq` + `ts` + `run` 逐行写 JSONL；默认关闭，`rng_sample_enabled=true` 时由 `app.py` 装配，路径 `rng_sample_path`（默认 `logs/rng_sample.jsonl`），上限 `rng_sample_max_rows`（默认 200000，达上限写一条 `{"event":"truncated"}` 后停止，避免无人值守写满磁盘），每 200 行 flush。`enabled=False` 时完全不写样本，退化路径不污染验收数据。

**H01/H10 可执行验收已落地（同日）**：`tools/verify_h.py` 两条命令——`python tools/verify_h.py h01 --path logs/rng_sample.jsonl`（五元组字段对账、流内 seq 连续、sample 类型/越界/truncated 位置）与 `python tools/verify_h.py h10 --path ... --tag humanize.key_hold`（对 ln 样本做单样本 KS）。**H10 的检验基准取记录自带的 `params`，不是外部传设计值**：`rng_sample` 记录的是随机源原始输出（`e^N`），不含 humanizer 的 `base` 乘数，拿 `base` 去比中位数会得到 1565% 的假偏差（本次实测踩到）；记录缺 mu/sigma 时退化为形状检验；同一 tag 出现多套参数直接判回滚。

**疲劳四态已接线（同日）**：`combat_fsm._service_rest_task` 在正常巡逻阶段每帧调 `_tick_fatigue`（**只在 `_rest_phase=="idle"` 推进**，休息/返回期不扣精力，避免"休息还在变累"）；进入 RESTING 的**安全门控复用 `IdleController.can_idle()` 的六道判据**（18.4.3），门控失败一律不挂起；`k_dur` 经 `dwell_scale_getter` 乘到平台停留时长（`platform_patrol_fsm` 内限幅 `[0.5,2.0]`，不改停留区间以免打乱契约签名）；`k_prob` 用**节流间隔折算**（`retry / max(k_prob,0.5)`）而不是随机门——这样同种子可复现、验收可断言，代价是"更疲劳→尝试更频繁"而非严格按概率抽样。

**RESTING 派发门已实现（第八轮 N23）**：`combat_fsm` 在 `_service_rest_task` 之后、索敌派发之前插 `_fatigue_dispatch_hold()`——落地且视野无怪时返回 True 跳过本帧派发并清一次残留按键；**滞空或攀爬时返回 False 继续派发**，让原子动作自然收尾（复用 L1200~L1328 的安全收束段）；等待落地超 `fatigue_rest_settle_timeout_s`（2.5s）则放弃本次长休。因为门位于战斗派发之前，**P4 不被饿死的唯一保证是「视野有怪即唤醒」**（`interrupt_rest` 折算回血 + 45~60s 反抖冷却）。**已知缺口**：本仓库无 Boss 图判定信号（`src` 全量 grep `boss_map` 零命中），故「Boss 图期间门控恒 False」尚未实现，待补数据源。

#### 18.3.3 执行与看门狗层：三层上限，互不替代

**派生阈值（可直接用于验收）**：`from_max_hold(2.0)` → `min(2.0 × 2.0, 5.0) = 4.0s`。即默认配置下看门狗在按住 **4.0 秒**后强制断键，而不是 `2.0 × 0.2 = 0.4s`（后者只在没接入持续按住模式的旧装配下成立）。

两处夹紧策略分工（`safety/watchdog.py#L91-L110`）：`from_max_hold` 在**构造期**静默夹到 `min(..., 5.0)`；`__post_init__` 对**手写的绝对阈值**越界直接抛错。前者防默认值溢出，后者防有人硬写一个 30s 把看门狗废掉。

#### 18.3.4 新增下限护栏 `MIN_KEY_HOLD_SECONDS = 0.02`【新增设计】

源码无此常量（续问5-1）。定位与三条约束：

1. 只放执行层（`RouteRunner` / `Runner` 下发前），与 `MAX_KEY_HOLD_SECONDS` 成对，形成 `[0.02, 0.20]` 的实际下发窗口；
2. **禁止放进采样层**，否则等价于 18.3.2 描述的截断；
3. 它拦的不是「人类按得快」，而是「后端把 <20ms 的脉冲吞掉/合并导致的丢键」——属执行可靠性兜底，不是拟人化参数。

#### 18.3.5 新增 `cast_guard_margin_s` 与 `rope_grab_hold_s`【新增设计】

源码均不存在（续问5-2，全库 grep 零命中）：

命名注意：早期问答里的 `rope_hold_duration_s` 已废弃，统一叫 `rope_grab_hold_s`；两者指同一字段，文档与代码都不得再用旧名。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `hold_seconds.min` | `0.04` | 位置：`config/default.toml#L51`；真实角色：仅文档性区间下界，**无运行时代码读取** |
| `hold_seconds.max` | `0.20` | 位置：`config/default.toml#L52`；真实角色：仅参与 `max(...)` 装配，被 2.0 覆盖 |
| `DEFAULT_MAX_SUSTAIN_SECONDS` | `2.0` | 位置：`loop/runner.py#L104`；真实角色：「持续按住」单次调用上限，实际生效的那个 |
| `MAX_KEY_HOLD_SECONDS` | `0.2` s | 位置：`loop/runner.py#L92`、`loop/route_runner.py#L56`；管什么：**孤立脉冲**的硬上限（两个文件同值） |
| `DEFAULT_MAX_SUSTAIN_SECONDS` | `2.0` s | 位置：`loop/runner.py#L104`；管什么：**持续按住**单次 `_drive_until_brake` 上限 |
| `DEFAULT_KEY_HOLD_SECONDS` | `0.1` s / `0.06` s | 位置：`runner.py#L106` / `route_runner.py#L58`；管什么：未注入 humanizer 时的默认值（**两文件不同值**） |
| `HARD_MAX_HOLD_SECONDS` | `5.0` s | 位置：`safety/watchdog.py#L58`；管什么：看门狗最高边界，配置只能调小 |
| `DEFAULT_TIMEOUT_FACTOR` | `2.0` | 位置：`safety/watchdog.py#L64`；管什么：超时阈值倍数 |
| `DEFAULT_MAX_HOLD_SECONDS` | `0.2` s | 位置：`safety/watchdog.py#L67`；管什么：仅作 `timeout_seconds` 默认值的乘数基底 |
| `cast_guard_margin_s` | `0.0` | 归属：`CombatConfig`；约束：边界 `[0.0, 0.08]`，每次调优 `+0.02` |
| `CAST_GUARD_MARGIN_MAX_S` | `0.08` | 归属：模块级常量；约束：上限保护 |
| `rope_grab_hold_s` | `0.10` | 归属：绳索执行器；约束：夹紧 `[0.06, 0.20]` |
| `ROPE_GRAB_HOLD_MIN_S` | `0.06` | 归属：模块级常量；约束：下限保护 |

#### 代码：输入安全三层【源码现有 + 一处新增下限】

```python
max_hold = max(float(config.input.hold_max), float(config.motion.max_sustain_seconds))
return KeyWatchdog(key_state, config=WatchdogConfig.from_max_hold(max_hold))
```
*主题 `T18_3` ｜ 溯源：合并文档#18.3*

## 18.4 疲劳四态状态机【新增设计，2026-12-09 已落地】

> 事件共五类：`energy_tick`（每 tick 能量变化）、`captcha_end`（测谎接管结束）、`res…

#### RESTING 的「停手」由派发层执行，疲劳机只发布只读快照

**唯一认可方案**：上层仲裁读 `FatigueSnapshot` 后关掉**P5 巡逻/找怪派发门**，不是关全局输入总闸——P0 急停、P1 保命、P2 脱困、P3 测谎、P4 战斗随时可抢占。

**不新增第 5 个枚举态**，走「动作边界延迟生效」：跳跃滞空（`not on_ground`）、攀爬中（`on_rope`）、平台边缘惯性滑行时，只允许当前原子动作自然收尾（落地、出绳、刹车停稳）；确认 `on_ground=True` 且非攀爬、视野无怪、非 Boss 图后，调 `release_all_keys()` 清残留键再挂起派发。

**超时兜底**：动作边界等待超过 2.5s 仍未落地/脱困，放弃本次长休交脱困逻辑，不死等。

**抢占顺序**：`P0 急停 > P1 保命 > P2 脱困 > P3 测谎 > P4 战斗/Boss图 > P5 休息/巡逻`。来怪或受击立即唤醒并起算 45~60s 清怪冷却；Boss 图期间门控恒 `False`，禁止再次发起长休。

**两条否决项**：① 用 `IdleController` 接管长休 → 25Hz 决策线程被同步阻塞 30~120s，输入饥饿；② 在 FSM `tick()` 入口加 `fatigue_hold` 直接 return → 跳过松键与状态退出，按键卡死且与上层互等。

**中断折算回血**（续问7-1 新增，Q-H08 未覆盖）：RESTING 被抢占时按已休息时长折算部分回血，而非直接作废——具体折算比例待实现时确定，不得记作 Q-H08 结论。

> 为什么：疲劳机若自己改 `BotState` 就违反 18.8 红线；若在 FSM 入口硬掐则卡死按键；若在 IdleController 里同步长等则冻住整条决策线程。三条路都被堵死后，只剩「派发层关闸、动作自然收尾」这一条既守红线又不死锁的路径。

**本仓库落地（2026-12-09）**：`_fatigue_dispatch_hold()` 插在 `combat_fsm` 的 `_service_rest_task` 之后、索敌派对之前；因门在战斗派发之前，**P4 不被饿死的唯一保证是「视野有怪即唤醒」**；Boss 图判定缺失（`src` 零命中 `boss_map`），该项降级为不检查，属已知缺口。

> 本节为设计稿；2026-12-09 已按本节落地到 `src/behavior/fatigue.py`（此前 `FatigueStateMachine` / `FatigueState` 在外部工程与本仓库均零命中）。、`FatigueState` 在 `external_sources\AI2` 与本仓库均无实现（全库 grep 零命中）。**注意**：本仓库已有另一套名为 `RESTING` 的机制（椅子休息），二者不是同一件事，见 18.4.6。

#### 18.4.1 状态与事件全集

事件共五类：`energy_tick`（每 tick 能量变化）、`captcha_end`（测谎接管结束）、`rest_complete`（睡满）、`idle_recover`（短发呆回血）、`offline_recover`（断线重连回血）。事件与状态**多对一**：前三个改状态，后两个只改 `energy` 不改状态（是否跨阈值由下一个 `energy_tick` 判定）。

#### 18.4.2 两组滞回带：`[75, 85]` 与 `[35, 45]`

转移表（完整，无遗漏分支）：

滞回带的作用是防空抖：没有 `[75,85]`，`energy` 在 75 附近抖动会让 `FRESH/STEADY` 每 tick 翻转一次，节奏系数随之跳变。**10 点宽度的下限是「大于单 tick 最大能量变化量」**——按 18.4.4 的速率约 0.05 点/s、tick 0.1s 计算，单 tick 变化仅 0.005 点，10 点余量约 2000 倍安全。

#### 18.4.3 RESTING 双入口：`15.0` 常规 / `35.0` 测谎后单帧

第二条的语义必须精确：35 是「一次性瞬态阈值」，只在测谎结束的那一帧参与判定；该帧没通过门控就作废，**不得**在后续常规 tick 里继续生效。把 35 放开成常规入口的后果很直接——常规衰减平均每轮会在 35 附近多挂起一次，RESTING 占比从 4.76% 直接冲破 10% 上限。

**安全门控**的定义直接复用源码现有判据，不另造一套：`IdleController.can_idle()` 的六道拒绝（地面 / 无怪 / 非 Boss 图 / 非刷新高峰 / 脱战 ≥ 1.5s / 无打断冷却，`REF_MAPLEPILOT_OPEN_V2:loop/idle.py#L81-L108`）。复用而非新建，是为了保证「能发呆的地方才能躺平」，两处判据不会分叉。

#### 18.4.4 四态时长占比核算（对 H10 负责）

核算链（每一步都可复算）：

1. 睡满重置 `energy = uniform(85.0, 100.0)` → 均值 `92.5`；
2. 单轮净消耗 `92.5 − 15.0 = 77.5` 点（从睡满到再次触发常规入口）；
3. 活跃周期约 `1500s`（25 分钟）→ 平均消耗速率 `77.5 / 1500 ≈ 0.0517 点/s`；
4. RESTING 均值取 `75s` → 占比 `75 / (1500 + 75) = 4.762%`，落 H10 的 `3%~10%` 区间内。

分态占比（按 77.5 点净耗切分）：

与 H10 目标区间（15~30% / 40~60% / 15~30%）逐项对齐。反解可容忍区间：若要把 RESTING 占比维持在 3%~10%，在活跃周期 1500s 固定的前提下，RESTING 均值必须落在 **46.4s ~ 166.7s**（`0.03/0.97×1500` 与 `0.10/0.90×1500`）。75s 落在中段，两侧余量分别为 28.6s 与 91.7s —— 下限余量偏薄，这是选 75 而非 90 的原因。

**任何一处阈值改动都必须重跑本节四步核算**，否则 H10 的三项占比必有至少一项越界。

#### 18.4.5 与顶层状态的耦合边界

疲劳态**只输出两个系数**：`tempo_scale`（节奏倍率）与 `pause_probability`（停顿概率）。它不新增、不修改任何顶层状态成员。现有枚举事实如下（本仓库源码，非外部工程）：

两处易错点，必须写在文档里：

1. `BotState` 只有 **7 个**成员。任何「8 态」的说法都是把 `PlatformTransitionState` 或 `PatrolPhase` 的主链阶段数混了进来。
2. `PatrolPhase` 的「8 阶段」指的是**主链**，不是全部成员；`REST_*` 四个成员已经存在，与疲劳态无关（见 18.4.6）。

#### 18.4.6 与现有「椅子休息」任务的分工（源码现有 vs 新增设计）

本仓库**已有**一套完整的休息任务，与疲劳态 RESTING 同名不同义，必须显式区分。

**现有链路【源码现有】**（`src/engine/combat_fsm.py#L353-L480`）：

三条必须处理的冲突：

1. **命名撞车**：`PatrolPhase.RESTING`（椅子休息，30~60s）与 `FatigueState.RESTING`（精力恢复，均值 75s）同名。代码里必须用 `FatigueState.RESTING` / `PatrolPhase.RESTING` 全限定名，日志 tag 也要分开（如 `rest.chair` 与 `humanize.rest_recover`），否则回放时无法判断是哪种休息。
2. **随机源红线（本文件已收敛）**：`combat_fsm.py` 原 11 处 `random.*` 已全部改注入 `self._rng`，休息间隔（`_sample_rest_interval`，tag `rest.interval`）与休息时长（tag `rest.duration`）现在都会落 `rng_sample`，同 seed 可逐条对齐。`motion_controller`、`platform_patrol_fsm`、`input_driver`、`world_patrol`、`ladder_grab_test_runner` 的 10 处也已全部改为注入，且由 `app.py` 共享同一个 `RandomSource` 实例，走位、选点、停留与按键抖动同 seed 全链路可复现。
3. **时间尺度不同，不要合并**：椅子休息 30~60s 是「高频、低成本、只求换个动作」的小憩；疲劳 RESTING 是「精力归零后的深度恢复」。二者可以串联——设计建议：疲劳触发 RESTING 时优先复用现有 `REST_TRAVEL` 走到休息点，但恢复时长取 `fatigue` 流的 `uniform(85,100)` 重置值语义（即恢复多久由能量模型决定，而不是 30~60s 的固定区间），结束后仍走 `REST_RETURN` 返回。【新增设计，需实现时确认】

#### 参数与取值

| 名称 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| fatigue_rest_settle_timeout_s | 2.5 | s | 2 ~ 3 | **本仓库源码现有（2026-12-09）**；RESTING 挂起前的动作边界等待上限，超时即放弃本次长休交脱困逻辑，防止卡地形死等 |
| fatigue_rest_clear_keys | true | 开关 | — | **本仓库源码现有（2026-12-09）**；挂起派发前调 `InputDriver.release_all_keys()` 清残留按键；当前为固定行为，尚未做成可配置开关 |
| `FRESH` | 精力充沛，节奏最快 | — | — | 进入条件：起始态；或 `energy >= 85.0` |
| `STEADY` | 平稳，基准节奏 | — | — | 进入条件：从 `FRESH` 跌破 `75.0` |
| `FATIGUED` | 疲劳，节奏放慢 | — | — | 进入条件：`energy < 35.0` |
| `RESTING` | 挂起恢复，节奏暂停 | — | — | 进入条件：见 18.4.3 双入口 |
| `FRESH_EXIT_STEADY` | `75.0` | — | — | 转移：`FRESH → STEADY`；说明：下降沿，**无滞回上限**（跌破即走） |
| `FRESH_ENTER_FRESH` | `85.0` | — | — | 转移：`STEADY/RESTING → FRESH`；说明：上升沿，与 75.0 构成 10 点滞回带 |
| `FATIGUED_ENTER_ENERGY` | `35.0` | — | — | 转移：`STEADY → FATIGUED`；说明：下降沿 |
| `FATIGUED_EXIT_STEADY` | `45.0` | — | — | 转移：`FATIGUED → STEADY`；说明：上升沿，与 35.0 构成 10 点滞回带 |
| `FRESH` | `energy < 75.0` | — | — | 目标态：`STEADY` |
| `STEADY` | `energy >= 85.0` | — | — | 目标态：`FRESH` |
| `STEADY` | `energy < 35.0` | — | — | 目标态：`FATIGUED` |
| `FATIGUED` | `energy >= 45.0` | — | — | 目标态：`STEADY` |
| `FATIGUED` | `energy < 15.0` 且安全门控通过 | — | — | 目标态：`RESTING` |
| `FATIGUED` | 测谎结束扣点当帧且 `energy < 35.0` 且门控通过 | — | — | 目标态：`RESTING` |
| `RESTING` | 睡满，`energy = uniform(85.0, 100.0)` | — | — | 目标态：`FRESH` |
| 其余 | — | — | — | 目标态：保持 |
| `REST_ENTER_ENERGY` | `15.0` | — | — | 触发表情：常规衰减到 15 以下；约束：仅 `FATIGUED` 态 + 安全门控通过 |
| `REST_ENTER_AFTER_CAPTCHA` | `35.0` | — | — | 触发表情：测谎接管结束、扣 18 点后的**那一帧**；约束：门控不通过则只回 `FATIGUED`，**不挂起** 35 入口 |
| `FRESH`（92.5 → 75.0） | 17.5 | — | — | 占比：22.6% |
| `STEADY`（75.0 → 35.0） | 40.0 | — | — | 占比：51.6% |
| `FATIGUED`（35.0 → 15.0） | 20.0 | — | — | 占比：25.8% |
| `BotState` | **7** | — | — | 成员：`IDLE / PATROLLING / APPROACHING / ATTACKING / LOOTING / UNSTUCK / ATTACK_ONLY_WAIT`；位置：`src/engine/combat_fsm.py#L33-L40` |
| `PatrolPhase` | **15** | — | — | 成员：主链 8 阶段 `OBSERVE→PLAN→EXECUTE→VERIFY→RECOVER→ARRIVED→POSITIONING→DWELLING`，另有 `IDLE / OBSERVATION_GRACE / REST_TRAVEL / REST_SETTLING / RESTING / REST_RETURN /…；位置：`src/engine/platform_patrol_fsm.py#L23-L38` |
| 触发 | 正常巡逻累计 `rest_interval_sec`（默认 30~40s）到期 | — | — | 出处：`gui/app.py#L3652-L3653` |
| `REST_TRAVEL` | 走到休息平台 `center_x`，容差 `max(3, min(20, length×0.20))` | — | — | 出处：`combat_fsm.py#L404-L426` |
| `REST_SETTLING` | 站定等 **5.0s** 后按椅子键 | — | — | 出处：`#L427-L437` |
| 按椅子键 | `chair_key`（默认 `end`），`duration_ms = 70` | — | — | 出处：`#L455-L457` |
| `RESTING` | 休息 `random.uniform(30.0, 60.0)` 秒 | — | — | 出处：`#L452-L454` |
| `REST_RETURN` | 结束回原平台，重置间隔计时 | — | — | 出处：`#L486-L499` |

*主题 `T18_4` ｜ 溯源：合并文档#18.4、第八轮回答审查与续问.md#N23、CODE_MAIN:src/engine/combat_fsm.py*

## 18.5 回血三事件与随机可复现性

#### 18.5.1 RESTING 睡满重置【新增设计】

三条回血路径里，**只有这一条是随机的**：

必须落一条完整 `rng_sample`：

为什么必须写：重置点决定整条 `energy` 轨迹的相位。Run1/Run2 若在这里取到不同样本，之后每一次跨阈值时刻都会错位，H10 的逐条对齐从第一个 RESTING 结束就开始断。`seq` 字段是流内序号，用来在两次运行之间定位「第几个 fatigue 样本」，比按时间戳匹配可靠。

#### 18.5.2 短发呆回血【新增设计】

纯确定性积分：同样的发呆时长必然得到同样的回血量，**不产生 `rng_sample`**。随机性只存在于「是否发呆、发呆多久」，而那部分归 `IdleController` 的 `idle` 流（`uniform(1.0, 3.0)`），**不要在这里再抽一次**——同一次行为抽两次随机，是流水账里最容易出现的重复计数。

#### 18.5.3 断线重连回血【新增设计】

纯线性确定性，同样不产生 `rng_sample`。`offline_s` 取自重连时刻与服务端时间的差，不用本地计时器（本地计时在断网期间可能被系统休眠拉偏）。重连后若 `energy >= 85.0`，下一 tick 直接进 `FRESH`。

#### 18.5.4 随机流分域：五元组与禁令

所有随机抽取统一记五元组 `(stream, tag, dist, params, sample)`，`seq` 可选但建议保留。分域方案【新增设计】：

四条禁令：

1. **不得跨流共用 seed**：`fatigue` 与 `timing` 必须各自独立实例，否则改动一个流的抽取次数会连带改变另一个流的样本。
2. **确定性事件禁止补记样本**：18.5.2 / 18.5.3 若也写 `rng_sample`，会让 seq 序列凭空多出条目，逐条对齐直接作废。
3. **同一 tick 内不得用两个流的样本决定同一动作**：否则无法归因是哪次抽样导致的差异。
4. **`enabled=False` 时必须整链降级**：`chance` 恒 `False` → 试探关闭、微停顿关闭、`uniform` 取中点 → 重置恒为 92.5。此时结果完全确定，可直接做门禁。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `fatigue` | 疲劳能量 | 典型 `tag`：`humanize.rest_recover`；分布：`uniform(85,100)` |
| `timing` | 按键节奏 | 典型 `tag`：`humanize.key_hold` / `key_interval` / `reaction` / `micro_pause`；分布：`lognormal` / `uniform` |
| `idle` | 发呆与受惊 | 典型 `tag`：`humanize.idle_duration` / `startle` / `clear_cooldown`；分布：`uniform` |
| `tune` | 档位试探 | 典型 `tag`：`tuner.explore`；分布：`chance(0.1)` |

#### 代码：回血三事件与随机可复现性 · 片段1

```python
energy = rng.uniform(85.0, 100.0)   # stream="fatigue", tag="humanize.rest_recover", dist="uniform"
```
#### 代码：回血三事件与随机可复现性 · 片段2

```json
{"stream": "fatigue", "tag": "humanize.rest_recover", "dist": "uniform",
 "params": {"low": 85.0, "high": 100.0}, "sample": 93.4172, "seq": 17}
```
#### 代码：回血三事件与随机可复现性 · 片段3

```python
delta = min(100.0 - energy, elapsed_idle_s * 0.15)   # IDLE_RECOVER_PER_SEC = 0.15
energy += delta
```
#### 代码：回血三事件与随机可复现性 · 片段4

```python
energy = min(100.0, energy + offline_s * 0.1)   # offline_recover_per_sec = 0.1
```
*主题 `T18_5` ｜ 溯源：合并文档#18.5*

## 18.6 失败反射与会话记忆【新增设计，2026-12-09 已落地】

> `SessionMemory`、`FailureRecord`、`FailureReflector` 源码均不存在；2026-12-09 已落地到 `src/engine/session_memory.py`。本节定义的是与 A03 失败码体系、A07 节点命名体系对接的数据契约。

#### 18.6.1 `FailureRecord` 与 `SessionMemory` 字段表

`SessionMemory` 结构：`version:int`、`saved_at_wall:float`、`failures: dict[target_id, FailureRecord]`。落盘 JSON，字段名与上表逐字一致。

#### 18.6.2 canonical 键：直接用 `target_id`，废弃前缀

`failures` 字典键与 JSON 落盘键**直接使用 canonical `target_id`**：

- 边：`CLIMB_ON:plat_12->rope_3@420`（`<边类型>:<src>-><dst>@<参数>`）
- 节点：`plat_12`（A07 的 `node_id`）

**作废方案**：`edge:<id>` / `node:<id>` 前缀拼接。作废理由是零收益且破坏同源性——前缀不能提供任何信息，反而让同一对象在两处写法不同。

零碰撞由词法保证：canonical edge_id **必含** `:`、`->`、`@`，而 A07 的 `node_id` **禁止含** `->` 与 `@`。两类键在词法上互斥，不需要额外判重。节点键与 A07 的 `node_id`、`snap_node` 返回值、edge_id 里的 `src_id`/`dst_id` 100% 同源。

#### 18.6.3 10 条 A03 真实 `FailCode` 与聚合阈值

禁止自造码名（Q-H11 初版自造的 10 个码名与 A03 零条同名，会导致聚合键永远匹配不到日志，整套自调整静默失效）。定稿如下：

语义映射规则：原设计里的「过冲 / 欠冲 / 跳台失败」统一并入 `NAV_STUCK_NO_PROGRESS`，用 `detail.sub_reason` 区分；`TARGET_LOST` 并入 `WHIFF_EMPTY_SWING` 或直接交 MOT 结算，不新增码。

**本仓库落地说明（2026-12-09，2026-12-10 收口）**：`src/engine/session_memory.py` 的 `FAIL_CODE_THRESHOLDS` 已固化上表，非白名单码直接 `ValueError`；「爬绳边阈值 2」**已实现**——判定只看 `target_id` 的 canonical 类型前缀（`ROPE_EDGE_TYPES = {CLIMB_ON, CLIMB_OFF, ROPE_TO_PLATFORM, ROPE_TRANSFER}`），`FailureRecord.threshold()` 对 `NAV_STUCK_NO_PROGRESS` 在爬绳边上返回 2、其余返回 3。**不使用 A04 的整数编号**：经全量检索，本仓库 `src` 与外部工程 `E:\AI\AI2`（含 `MaplePilot` 全部 `.tmp` 副本共 13 份 `scene_tuner.py`）均无 `EdgeType` 枚举；Open-v2 的边类型是 `spatial/graph.py` 的自由字符串（仅 `EDGE_WALK="walk"` / `EDGE_JUMP="jump"` 两个常量，无爬绳），而本仓库判爬绳边本就用 `edge.is_rope` / `"CLIMB" in action`。故 `edge_type` 字段改存 canonical 前缀名，与 `edge_id` 同源。

#### 18.6.4 `clean=False`：通道/帧类不进评分

`FRAME_STALE` / `OVERRIDE_TIMEOUT` / `INPUT_CHANNEL_FROZEN` 属于**环境或通道**故障，不是策略错误。这类记录必须 `clean=False`，且**不计入 `SceneTuner` 评分**。

依据在源码里：`SceneTuner.update()` 收到 `clean=False` 直接 `return`，连 EMA 都不更新（`REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py#L155-L161`）。若把采集卡掉帧当成「这个档位不行」，调优器会把环境抖动学成参数偏好，越调越差。

#### 18.6.5 加载校验与脏记录丢弃

加载时做四道校验，任一不过即丢弃该条并记 `WARNING`（不整体失败）：

第③道最容易被省掉，但它是防止「自造码名」再次混入库的唯一闸门：一旦脏码写进 JSON，聚合键就会永久失配。第④道替代了原设计的 `EdgeType(edge_type).name` 比对——本仓库没有该枚举，改为「`edge_type` 必须等于 `target_id` 的冒号前缀」，等价且不需要整数编号。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `target_id` | `str` | 说明：canonical 目标标识，与拓扑图、`PathLatch`、日志**同源** |
| `target_kind` | `Literal["edge","node"]` | 说明：区分边/节点，替代已废弃的前缀方案 |
| `fail_code` | `FailCode` | 说明：必须是 A03 的 10 条真实码之一 |
| `edge_type` | `str` | 说明：存 canonical 前缀名（`CLIMB_ON` / `ROPE_TRANSFER` 等），与 `edge_id` 同源；**不存 A04 整数值**（该枚举本仓库与外部工程均不存在） |
| `count` | `int` | 说明：时间窗内累计次数 |
| `first_at` / `last_at` | `float` | 说明：首次/最近一次时刻（单调钟） |
| `clean` | `bool` | 说明：是否行为性失败（见 18.6.4） |
| `detail` | `dict` | 说明：子原因等自由字段，例如 `{"sub_reason": "overshoot"}` |
| `ROPE_APPROACH_TIMEOUT` | 3 | 备注：靠近绳索超时 |
| `ROPE_GRAB_MISSED` | 3 | 备注：抓绳落空 |
| `NAV_STUCK_NO_PROGRESS` | 3 | 备注：**爬绳边为 2**（容错更低）；已实现——按 `target_id` 的 canonical 前缀 ∈ `ROPE_EDGE_TYPES` 判定 |
| `TELEPORT_COLLISION` | 2 | 备注：传送落点碰撞 |
| `WHIFF_EMPTY_SWING` | 4 | 备注：空挥，容忍度最高 |
| `CAST_LOCK_OVERLAP` | 3 | 备注：施法锁重叠 |
| `FRAME_STALE` | 3 | 备注：帧过期（环境类） |
| `OVERRIDE_TIMEOUT` | 2 | 备注：接管超时（环境类） |
| `INPUT_CHANNEL_FROZEN` | 1 | 备注：输入通道冻结，零容忍 |
| `DIED_RECOVER_FAILED` | 1 | 备注：死亡恢复失败，零容忍 |

#### 代码：失败反射与会话记忆【新增设计，2026-12-09 已落地】

```python
for key, rec in raw.get("failures", {}).items():
    if key != rec["target_id"]:                 # ① 外层键必须等于内层 target_id
        drop(key, "key_mismatch"); continue
    if rec["target_kind"] == "edge":
        if rec["edge_type"] != key.split(":")[0]:   # ② edge_type 必须等于 canonical 前缀（无整数枚举）
            drop(key, "edge_type_mismatch"); continue
    if rec["fail_code"] not in FAIL_CODES:      # ③ 码名必须在 A03 白名单内
        drop(key, "unknown_fail_code"); continue
```
*主题 `T18_6` ｜ 溯源：合并文档#18.6*

## 18.7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】

#### 18.7.1 现有能力

`SceneTuner` 是「一个场景一个实例」的离散档位学习器（`REF_MAPLEPILOT_OPEN_V2:decision/scene_tuner.py`），关键常量与行为：

四条行为约束：

1. **选档 90/10**：`chance(0.1)` 命中走 `_explore`（试探相邻档），否则 `_exploit`（未冷却档里 score 最高，同分取 `1.0B`）（`#L145-L153`）。
2. **只学干净样本**：`update(reward, clean=False)` 直接 `return`；否则 `score = 0.7·old + 0.3·reward`（`#L155-L161`）。
3. **1.0B 免疫**：基准档永不进冷却池、不累计连败（`#L163-L170`）。
4. **熔断即落盘**：连败达 3 次 → 冷却 300s、连败清零、`_current = _base`，并立即 `_save_state`（`#L172-L186`）。落盘是为「重启进程绕过 5 分钟冷却」这一漏洞兜底（`#L99` 注释）。

#### 18.7.2 `force_base(*, now)` 强制回基准【新增设计，2026-12-10 已以最小等价实现落地】

**本仓库落地（最小等价）**：`src/behavior/fatigue.py` 新增 `force_base(*, now=None) -> float` 与 `release_base()`，置 `_base_forced` 标志后 `k_dur` / `k_prob` 恒返回 `1.0`，不改精力、不改四态、不写 `BotState`（守 18.8 红线）。**为什么不照搬**：`SceneTuner` 是外部工程的档位学习器，本仓库 `src` 零命中，且其 `select/update` 需要「档位乘子注入点」，本仓库没有该注入层；把 `_current=_base` 搬过来无处可挂。经检索 `E:\AI\AI2` 全部 13 份 `scene_tuner.py`（Open-v2 285 行 + `MaplePilot\.tmp` 与 `.v4_tmp` 的 12 份副本）**均无 `force_base` / `_fallback_to_base`**，即外部工程也没有可抄的实现。本仓库无调优器可回退，故 `force_base` 的对外承诺只剩「两个倍率立即回 1.0」，等价实现即本层；本机不落盘，故无「立即落盘」动作。

签名与语义（外部工程 `SceneTuner` 版，保留备查）：

三个调用点：测谎接管开始（避免在异常参数下继续学）、换图/跨图传送完成后（场景已变，旧档位无意义）、死亡重连成功后（恢复现场必须用最保守参数）。

之所以要单独接口而不是让调用方直接写 `_current = 1.0`：直接赋值不会落盘，重启后又会读回旧档位；也不会清 `fail_streak`，遗留连败会让下一次正常失败立刻触发熔断。

#### 18.7.3 唯一回退路径 `_fallback_to_base`

源码当前**没有**这个方法（grep 零命中）：熔断逻辑里是内联写 `self._current = self._base`（`#L177`）。新增 `force_base` 时若再写一遍同样的三行，就会产生两套回退逻辑，之后任何一侧改了（例如熔断要清 `fail_streak` 而 force 不清）都会静默分叉。

因此抽出唯一私有方法：

`record_failure` 的熔断分支与 `force_base` 必须共用它——这是「手动回基准」与「自动回基准」行为一致的唯一保证。

#### 18.7.4 force 期间旁路 `select()`

> **本仓库不适用**：没有 `ThreadSafeTunerHub`，也没有 `select()` 调用点，最小等价实现不存在「force 被下一次选档覆盖」的问题。以下约束仅在移植 `SceneTuner` 后才需要遵守。

`select()` 每次调用都会改写 `self._current`（`#L152`）。若 Hub 在 force 之后同一结算周期内又调用 `select()`，人工置位的基准档会被立刻覆盖，`force_base` 等于没做。

约束两条：①force 生效窗口内，Hub 必须跳过 `select()`，直接返回 `base_factor`；②窗口至少覆盖「触发帧 + 下一个动作下发帧」，由调用方显式给出 `force_window_s` 并记录到决策快照，便于回放时确认是否真的旁路了。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| `DEFAULT_TIERS` | `(0.85, 0.95, 1.0, 1.05, 1.15)` | 位置：`#L42` |
| `BASE_FACTOR` | `1.0`（人工基准） | 位置：`#L39` |
| `FAIL_THRESHOLD` | `3` | 位置：`#L45` |
| `COOLDOWN_SECONDS` | `300.0` | 位置：`#L46` |
| `SCORE_ALPHA` | `0.3` | 位置：`#L49` |
| `EXPLORE_PROBABILITY` | `0.1` | 位置：`#L52` |
| `STATE_VERSION` | `1` | 位置：`#L36` |

#### 代码：与 `SceneTuner` 的集成【底层源码现有，注入层新增】 · 片段1

```python
def force_base(self, *, now: float) -> float:
    """强制回到人工基准档：不参与 EMA、不计连败，立即落盘。"""
    self._fallback_to_base(now=now)   # _current = _base + _save_state
    return self._current
```
#### 代码：与 `SceneTuner` 的集成【底层源码现有，注入层新增】 · 片段2

```python
def _fallback_to_base(self, *, now: float) -> None:
    self._current = self._base
    self._save_state(now=now)
```
*主题 `T18_7` ｜ 溯源：合并文档#18.7*

## 18.8 红线与验收

#### 18.8.1 三条红线

1. **拟人化只改节奏，不改决策正确性**：疲劳、发呆、微停顿都只能影响「多快、停多久」，不得改变「去哪、打谁、走哪条边」。任何 `FatigueState` 直接写 `BotState` 的实现都视为架构违规。
2. **所有随机必须走 `RandomSource` 并留样本**：唯一例外是 18.5.2 / 18.5.3 两条确定性回血（它们根本不抽样）。`combat_fsm.py` 的 11 处已收敛（见 18.2.3）；剩余 5 文件 10 处待收敛，`motion_controller` / `platform_patrol_fsm` 属主链优先。
3. **设计稿不得标成仓库现状**：`FatigueStateMachine`、`SessionMemory`、`force_base`、`MIN_KEY_HOLD_SECONDS`、`cast_guard_margin_s`、`rope_grab_hold_s` 六项在**外部工程源码**中均不存在，文档任何位置都不得写成「外部源码已有」。其中前三项已于 2026-12-09~10 在**本仓库**落地（`src/behavior/fatigue.py`、`src/engine/session_memory.py`），引用时须区分「外部源码无 / 本仓库已实现」。

#### 18.8.2 验收指标挂载点

本节只定挂载关系；具体阈值与压测场景仍以 17.5.3 的验收表为准，不在此重复。

#### 18.8.3 落地缺口清单

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| H01 | `BehaviorProfile` 字段与源码对账（12 字段 + 新增 5 字段标注） | 挂载位置：18.2.1 / 18.2.5 |
| H04 / H08 | 四态阈值与双入口语义 | 挂载位置：18.4.2 / 18.4.3 |
| H10 | 四态占比 + `rng_sample` 全量 ln 单样本 KS | 挂载位置：18.4.4 / 18.5.1 |
| H11 | 10 条 `FailCode` 聚合与 `clean` 过滤 | 挂载位置：18.6.3 / 18.6.4 |
| 1 | 本仓库无 `behavior/` 包 | 现状：拟人化原语全部在外部工程；优先级：P0（其余各项都依赖它） |
| 2 | `RandomSource` 无流/标签/分布于五元组 | **已解决（2026-12-09）**：五元组 + `seq` 已落地，`JsonlSampleSink` 按 `rng_sample_path` 逐行写 JSONL（含 `ts`/`run`，达 `rng_sample_max_rows` 后写 `truncated` 并停写），H10 可直接对文件按 tag 过滤后做 ln(t) KS |
| 3 | 无 `FatigueStateMachine` | 现状：纯设计；优先级：P1 |
| 4 | 无 `SessionMemory` / `FailureReflector` | 现状：纯设计；优先级：P1 |
| 5 | `SceneTuner` 仅存于外部工程，且无 `force_base` | **已收口（2026-12-10）**：经检索外部 13 份 `scene_tuner.py` 均无 `force_base`/`_fallback_to_base`，本仓库不移植该档位学习器；`force_base` 的对外语义（系数回 1.0）改由 `src/behavior/fatigue.py` 的 `force_base`/`release_base` 最小等价承担 |
| 6 | `random.*` 直接调用 | 现状：`combat_fsm` 11 处 + 其余 5 文件 8 处（`motion_controller` 2、`platform_patrol_fsm` 2、`input_driver` 1、`world_patrol` 1、`ladder_grab_test_runner` 2 行 4 调用）已全部收敛；其中 `input_driver` 的 1 处最终改为执行层常量 + 钳制（不采样），其余 7 处注入 `self._rng`；`app.py` 构造单个 `RandomSource` 下发给运动、战斗（含平台巡逻）、世界巡逻与跳抓测试；AST 复核 0 残留；优先级：P0 已关闭（H10 可进入验收） |

*主题 `T18_8` ｜ 溯源：合并文档#18.8*

## 18.9 落地顺序

本章不改写 16.11 与 17.2.4（已确认保持原样）：16.11 继续承担「经验区间」角色，17.2.4 继续承担「采样拟合方法」角色，读者从任一节进入都能通过本节的交叉引用找到定稿口径。

#### 参数与取值

| 名称 | 值 | 说明 |
| :--- | :--- | :--- |
| 1 | ~~`combat_fsm.py` 的 11 处直接 `random.*` 改为注入 `RandomSource`~~ **已完成**：新建 `src/behavior/random_source.py`（stream/tag/sink + 五元组），`combat_fsm` 11 处全部收敛 | 依赖：无；验收：已验：同 seed 两轮输出一致、流间隔离、`enabled=False` 六种退化语义、`reseed` 重置；AST 复核 0 残留 |
| 2 | 新建 `behavior/` 包（`input_humanizer` / `random_source` / `idle` 三件）并扩展五元组 | **已完成（2026-12-09）**：`random_source`（lognormal + rng_sample）、`input_humanizer`（四采样点）、`idle`（六道拒绝 + 可中断发呆 + 45~60s 清怪冷却 + 受惊僵直 0.2~0.35s）三件均已落地并由 `behavior/__init__.py` 导出；五元组 JSONL 落盘已实现（`JsonlSampleSink`，默认关闭）；`tools/verify_h.py` 提供 H01/H10 两条可执行命令；发呆已接线到两处：`combat_fsm._service_rest_task` 的 idle 分支（60s 节流）与 `platform_patrol_fsm` 的 `dwell_complete` 钩子（180s 节流），共用同一 `IdleController` 与随机源，来怪/急停即时打断；验收 H01 字段对账 + `enabled=False` 全链降级 |
| 1.5 | （已完成）5 文件 8 处 `random.*` 收敛 + 单一 `RandomSource` 由 `app.py` 下发 | 依赖：步 1；验收：同 seed 两实例序列一致、流间隔离、`enabled=False` 退化取中点、组件构造与下传检查共 6 项冒烟通过；AST 复核 0 残留 |
| 3 | ~~`FatigueStateMachine` + 三事件回血~~ **本体与接线已完成（2026-12-09）**：`src/behavior/fatigue.py`（四态 + 两组滞回 + 双入口 + 睡满重置 + idle/offline 确定性回血 + 10Hz 节流），并接入 `combat_fsm`（tick 推进、can_idle 门控、k_dur 缩放停留、k_prob 折算节流） | 依赖：步 2；验收：本体 12 项 + 接线 8 项自检通过；占比按 18.4.4 复算 RESTING≈4.76%；实机 H10 需跑满 72h 后再判 |
| 4 | ~~`SessionMemory` / `FailureReflector` + `force_base`~~ **已完成（2026-12-10）**：`src/engine/session_memory.py` 落地前两者（字段契约 + canonical 键 + 10 码阈值 + clean 过滤 + 落盘四道校验）；`force_base` 以**最小等价**落在 `src/behavior/fatigue.py`（`force_base` / `release_base` 把 `k_dur`/`k_prob` 钉回 1.0）——本仓库无 `SceneTuner` 档位学习器，外部工程 13 份 `scene_tuner.py` 也都没有该方法，故不移植 | 依赖：步 3；验收：已验 33 项（自造码被拒、键互斥、阈值触发、爬绳边 2 / 普通边 3、环境类不评分、脏记录四类全丢、往返一致、force_base 系数归 1 且不改四态/精力） |

*主题 `T18_9` ｜ 溯源：合并文档#18.9*

### 本章代码模块索引

| 模块 | 层 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- |
| 可中断发呆控制 | L3 | IdleController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\idle.py` | 六道可发呆判据 + 可中断发呆 + 清怪冷却 |
| 疲劳四态状态机 | L3 | FatigueStateMachine | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\fatigue.py` | FRESH/STEADY/FATIGUED/RESTING 与 k_dur/k_prob 输出 |
| 输入拟人化采样 | L3 | InputHumanizer | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\input_humanizer.py` | 按键时长/间隔/反应/微停顿的对数正态采样 |
| 会话记忆与失败反射 | L4 | SessionMemory | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\session_memory.py` | canonical 键聚合、10 码阈值、clean 过滤、落盘三道校验 |

---

# 附录 A 术语表

| 术语 | 释义 |
| :--- | :--- |
| ATK 框 | 外层索敌/转身判定框，参考前方 155px、身后 30px。 |
| ActionCoordinator | 战斗与巡逻仲裁器别名；STOP→TURN→CAST→CAST_LOCK 原子序列不可抢占。 |
| ActionStatus | 动作原语统一返回状态：RUNNING / SUCCEEDED / FAILED / INTERRUPTED。五个原语 tick 接口的核心返回类型。 |
| BehaviorProfile | 【拟人化】拟人化行为档案：定义鼠标轨迹曲率、按键节奏、反应延迟、微停顿等参数的数据类。别名 behavior profile / 拟人化档案。MaplePilot 已有 12 基础字段，H01 扩展为含 player_style 三档预设的完整档案。 |
| Blob | 路线图上标记 jump / teleport / goal 等离散动作的实心圆点（半径 2px），区别于表示连续行走的 1px 线段；受 blob_cooldown 节流避免重复绘制。 |
| COOLDOWN_SETTLE | 冷启动恢复前 0.8~1.5s 冷静窗；等游戏 UI 动画消退并确认不连续触发。 |
| CanvasGeometry | 画布与可视窗口的几何关系描述：canvas_w/h（完整画布像素）、visible_w/h（当前窗口像素），据此判断是否需要横/纵卷轴及最大偏移。 |
| Coordinate(system) | 带坐标系标识的二维整数坐标，system ∈ {map, viewport}；构造即校验，跨系统比较/运算直接抛错，必须显式经 MapViewport 换算。 |
| DecisionSnapshot | 决策快照：只记意图变化（goal_kind/goal_ref/trigger/edge_id），不记像素；环形留 15 条，跨会话可落盘。 |
| DotTracker | L1 最近邻黄点追踪器 + 背景随动装饰物剔除：门控内取离上帧最近候选，连续随背景滚动的候选判为装饰物排除。 |
| FOUNDATION_ONLY | 知识/视觉就绪状态：基础设施已实现但真实数据/校准未达标，不得宣称 READY。 |
| FROZEN_SAFE | 双机断线时的静音冻结态；重连后第一条强制指令必须是 release_all。 |
| FakeWorld + MockInput | 离线自检用的轻量沙盒；按固定步长推进 (wx,wy,vx,vy,grounded) 并模拟 obs_lag 延迟。 |
| Foothold | 冒险岛地图的平台段数据（WZ 解包），每条含 x1/y1/x2/y2/prev/next，prev/next 指针串联连续地形；北斗解包为三层嵌套 {layerId:{groupId:{segId:...}}}。 |
| HID Usage ID | 固件查表用的 USB HID 键盘用法码；上层永远只传逻辑键名。 |
| HID 绝对坐标 | 把屏幕映射为 0~65535 或 0~32767 的绝对鼠标报文，绕过系统指针加速。 |
| Hop | 一次完整动作节点（走到X/跳上B台/爬上某绳），执行后校验落点。 |
| IdleController | 【拟人化】微停顿控制器：判定何时插入发呆停顿，停顿可被战斗/急停中断。别名 发呆控制器 / idle。 |
| KeyStateGuard | 串口/HID 差分去重守卫；只在按键状态跳变时发包，防串口积压。 |
| LKVM v1 | UnifiedMonitor 双机共享内存帧协议。 |
| MOCK_ONLY | Safety vNext 执行模式之一：运行时仅 Mock，不产生任何真实键鼠/输入注入；此时受控执行 gate 强制 BLOCKED。 |
| MapViewport | map 坐标与 viewport 坐标的唯一换算入口，含 offset（平移）与 scale（缩放）两个独立量；非滚轴地图 offset 恒 (0,0)，MVP 要求 require_static。 |
| MinimapCalibration | 小地图→world 的仿射标定参数：origin_x/y、scale_x/y（1px=多少world，必须>0）、flip_y（恒 False）、可选 map_id/content_size/evidence/bounds，双维度记录按 (map_id,W,H) 索引。 |
| Muted Lock | InputBackend 的静音锁死态；测谎接管时挂机主循环发键请求全部被拦截。 |
| NDJSON over TCP | 双机协议格式；每条指令一行紧凑 JSON 以 \\n 结尾，TCP_NODELAY=True。 |
| NMS | 非极大值抑制；候选框越多耗时越高，可用端到端模型或提高 conf 缓解。 |
| OVERRIDE_TIMEOUT | 测谎硬超时兜底（45~60s）；永久静音锁 + 多级告警。 |
| Party 红条 | 组队后角色头顶显示的红色血条，本工程用其 HSV 颜色 + 几何约束定位玩家中心（offset [20,66]），是默认且推荐的玩家定位方式。 |
| PathLatch | 路径锁存器：把 PathPlan 规划一次后锁存，维护只增不减的 current_step 索引，越过即到达，仅在 no_plan/off_platform/step_timeout 三种情况重规划，绝不回头。 |
| PositionTracker | 物理积分位置跟踪器：每帧 vx+=a*dt、x+=vx*dt 推进，观测仅用于稀疏校正（偏差>2 量化步才重锚），解决小地图量化噪声下的速度/位置估计。 |
| READ_ONLY_FIRST | 项目原则：先做只读理解与规划参考，真实输入需经安全契约批准后才允许受控原型。 |
| RandomSource | 【拟人化】可复现随机源：拟人化所有随机采样的统一入口；固定 seed 时决策序列可逐字节复现，enabled=False 时退化为确定值用于回归测试。别名 确定性随机 / RNG。 |
| SASH | Lumine 2 的 Sliding-And-Sawtooth Hybrid 上下文管理：近期帧锯齿清空、episodic 滑动窗口保留。 |
| STuck_COUNT | 死循环兜底计数器；同平台来回≥3次/同绳失败≥2次/连续超时 → 切 UNSTUCK。 |
| SceneTuner | 【决策学习】分场景离散档位学习器：为刹车/绳索/跨平台/索敌等场景维护可枚举可回滚的参数档位，连败熔断回退基准档，避免连续微调学飘。别名 档位学习器 / 场景调优。 |
| ScrollAwareLocator | Open-v2 滚动感知定位器：极薄包装 locator + ScrollCompensator，输出 real_dx（黄点位移-背景位移）与 safe_pause 信号，本身不做决策。 |
| ScrollOffset | 当前小地图可视窗口在完整画布中的左上角偏移 (offset_x, offset_y)；滚轴地图坐标链的关键中间量，由 ScrollOffsetResolver 求解（模板匹配或几何兜底）。 |
| Session Replay | 按 trace_id 落盘的会话回放数据（sessions/<trace_id>/ 下 agent_loop.json/vision.json/events.json 等），用于复盘与审计。 |
| TensorRT / DirectML | N 卡 FP16 推理后端 / A 卡与核显的通用 GPU 后端。 |
| VLM 脱困兜底 | 仅在连续 3 次 NAV_STUCK 熔断前调用视觉语言模型给粗方向，回到本项目 A* 执行；不进正常主链。 |
| VRLeft/VRRight/VRTop/VRBottom | 相机可视区边界；到图边时镜头锁死，反推相机必须 clamp。 |
| WINDOW_WORKING_SIZE | 游戏帧统一缩放后的目标分辨率，作为 cv2.resize 的 dsize（OpenCV 约定 dsize=(width,height)）。默认 WINDOW_WORKING_SIZE_DEFAULT=(1296,700) 对应 Artale 693x1282 窗口；WingMS 变体为 (720,1280)。 |
| action_latency | 输出侧延迟：决策就绪→首个按键送达的间隔；与 obs_lag（输入侧）相加才是总闭环延迟。 |
| canonical_id | 规范实体标识，格式为 类型前缀+原始ID（如 map_101020001），用于跨来源归一与覆盖率统计。 |
| canvas | 完整小地图底图（Base64 PNG 解码后的真实分辨率）。 |
| episodic memory | 跨分钟的长期记忆（Lumine 2 为最多 15 条过往思考）；本项目对应物是决策快照环。 |
| exit_y | 绳上横跳/跳台的离绳高度，由抛物线可达区间反算。 |
| foothold | 地图平台/斜坡线段，字段 x1,y1,x2,y2,prev,next；Y 向下为正。 |
| inner_box | 当前截图中小地图暗色画布区域 (bx,by,bw,bh)。 |
| ladderRope | 梯子/绳子，字段 x,y1,y2,ladder；抓取判定横向仅 ±6~8px。 |
| max_drop_dy | 允许生成下跳边的最大落差，超高图建议 250~350px。 |
| miniMap | 小地图元数据：width/height/centerX/centerY/mag；mag=4 即 16 倍。 |
| mob_dead | 怪物死亡动画类别；用于立即停手，或退化为纯背景负样本。 |
| obs_lag | 画面采集+识别+传输到指令的总延迟，约 0.115s，用于 eff_x 预测。 |
| primary 框 | 内层停步出手框，比 ATK 内缩 25~40px。 |
| provenance | 来源元信息：source_id/source_type/game_profile/server_profile/data_version，每条实体与关系都必须携带。 |
| scroll offset | 超大地图时小地图视口相对完整 Canvas 的偏移 (offset_x,offset_y)。 |
| subpixel_pos | 黄点连通域质心保留小数的坐标，可把抖动压到 0.2~0.3px。 |
| takeoff_x / land_x | 有向边的精确起跳点与落地后脚底 x，替代平台中心点。 |
| wait_interruptible | 【行为原语】可中断等待原语：拟人化长休息/停顿的底层机制，必须接入中断源（F12/失焦/低血），不允许退化为 sleep，保证急停响应不被吞。别名 可中断等待。 |
| 决策快照环 | DecisionBlackboard 的底层结构；deque(maxlen=15)，dump() 浅拷贝约 10μs，与画面环形缓冲同思路。 |
| 双清可达 | 站在上层平台时，若下层平台在垂直 reach_down（130px）内且水平有交集，则下层怪也计入本次收益，从而一次性清掉上下两层。 |
| 四坐标空间 | 外部工程把定位链拆成的四个互不相同的坐标系：主视口 PX、小地图 inner PX、小地图完整 Canvas PX、物理世界坐标。四者严禁直接做算术运算，必须逐级换算。 |
| 小地图卷轴逆解 | 小地图只显示整张地图的一个滚动窗口时，用「完整 canvas 图 + 当前视口」做模板匹配求出视口左上角偏移 offset，再由 offset 反推当前视口在地图中的绝对位置，最终换算成物理世界坐标。 |
| 巡逻动作边 | 平台巡逻图里连接两个平台的一条可执行转移（DOWN_JUMP / JUMP_LEFT / JUMP_RIGHT / CLIMB_UP / CLIMB_DOWN 等），带 trigger_x_range、cost 与运行期失败计数；巡逻以「一条边一次观察-执行-验证」推进，而不是一次算完整路径。 |
| 带 Alpha 掩模匹配 | cv2.matchTemplate 传入 mask 参数，只对模板中 Alpha>0 的实体像素计算相关性，背景权重为 0；用于梯绳这类窄立柱+横档结构在明亮天空/草地背景下的匹配，避免背景污染。 |
| 平台粘性锁 | 平走且未跳跃时锁死平台归属，防止小地图 Y 抖动导致切层。 |
| 延迟预算达标率 | 预算内动作数 / 总动作数；合格 ≥99.5%、优秀 ≥99.9%，必须与 p99 和超预算绝对次数同时上报。 |
| 快照式消费 | 控制线程只读不可变视觉快照，避免跨线程读写同一对象。 |
| 技术库索引 | wiki 对 43 个跨项目底层依赖的分类清单（采集/检测/跟踪/决策/状态估计/经典CV/输入/硬件/寻路/OCR/RL），每条标注本地目录、许可证、关键接口与在 bot 中的角色，用于自建或改造 bot 时选型。 |
| 攻击新鲜度 | 只有 obs_age<=0.5s 且连续漏检<=20 的观测才允许触发攻击。 |
| 测谎仪透明折射层 | 测谎仪真目标是动态折射扰动层而非实体贴图：其内部像素等于下方石块背景被位移场扭曲的结果，因此单帧无稳定轮廓，只能靠帧间差分（运动打破背景纹理平移）识别。 |
| 灾难性遗忘 | 只用新图微调旧模型导致旧图能力丢失；需混入旧样本或分组建模。 |
| 符文 Rune | 游戏中周期性出现的紫色解谜物件；出现时先触发 finding_rune→near_rune，靠近后进入 solving_rune 自动解 4 方向箭头小游戏。 |
| 脚踝探测点 | 怪物归平台时不用 YOLO 框底，而是把框底上移 5px 作为探测点（避开阴影误差与受击抖动），再从该点向下投射重力射线找第一个命中平台。 |
| 颜色编码路线 | 把动作指令（左右/上下/动作三元组）编码为特定 RGB 像素、绘制在地图 PNG 上形成的路线图；引擎运行时搜索玩家周围最近的颜色像素并查表还原指令。 |

# 附录 B 代码模块索引

| 章节 | 层 | 模块 | 符号 | 路径 | 职责 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | L1 | 性能计时 | PerformanceTimingLog | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\performance_timing.py` | 链路耗时打点 |
| 1 | L1 | 手动录制 | ManualInputRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\manual_input_recorder.py` | 人工操作采样，用于拟人参数标定 |
| 1 | L1 | 抓屏 | ScreenCapture | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\capture.py` | DXGI/BitBlt 抓帧 |
| 1 | L1 | 窗口管理 | WindowManager | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\window.py` | HWND/客户区/DPI 与截图区域 |
| 1 | L1 | 输入驱动 | InputDriver | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\core\\input_driver.py` | 按键/鼠标注入、扫描码、按下保持与释放 |
| 1 | L5 | GUI 控制台 | MapleBotGUI | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\app.py` | Tk 暗黑控制台/HUD |
| 1 | 工具 | 日志快照 | save_log_snapshot | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\log_snapshot.py` | 运行日志快照 |
| 2 | L2 | 地图名解析 | MapResolver | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\map_resolver.py` | OCR/指纹识别当前地图 |
| 2 | L2 | 小地图画布 | match_opaque_viewport | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\src\\vision\\minimap_canvas.py` | 完整 Canvas 管理与匹配 |
| 2 | L2 | 小地图追踪 | MinimapTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\tracker.py` | inner_box、黄点、红点、蓝圈、卷轴逆解 |
| 2 | L3 | 世界坐标滤波 | WorldCoordinateKalman | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\world_filter.py` | 输入感知水平卡尔曼/量化区间校准 |
| 2 | L3 | 水平运动模型 | HorizontalMotionModel | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\horizontal_motion_model.py` | 移速/加速度估计 |
| 2 | 实验 | XFeat 后端 | XFeatIndex | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\xfeat_backend.py` | 特征点定位 |
| 2 | 实验 | 异步定位实验 | AsyncLocalizer | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\async_localizer.py` | 无黄点定位实验 |
| 2 | 实验 | 网页定位服务 | Flask Server | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\server.py` | 浏览器标定/定位 |
| 2 | 实验 | 覆盖率试验 | CoverageNavigator | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\coverage_trial.py` | 定位覆盖率评估 |
| 2 | 工具 | 诊断录制 | DiagnosticRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\no_minimap_lab\\diagnostic_recorder.py` | 失败片段记录 |
| 3 | L2 | 主视口识别 | MainViewDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\main_view_detector.py` | 人物/名字牌/朝向/攻击盒 |
| 4 | L2 | CUDA 模板峰值 | CudaTemplatePeaks | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\cuda_template_peaks.py` | GPU 模板匹配峰值 |
| 4 | L2 | 怪物多尺度后端 | MultiScaleMonsterBackend | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\multi_scale_monster_backend.py` | 金字塔粗检+精检+NMS |
| 4 | L2 | 黄点/HP 检测 | CudaHpBarDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\cuda_hp_bar_detector.py` | GPU 血条检测 |
| 4 | L3 | 怪物跟踪 | MonsterMultiTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\multi_scale_monster_tracker.py` | MOT、阻尼外推、新鲜度 |
| 4 | 实验 | 边缘检测对照 | EdgeDetect | `边缘检测` | CPU/GPU 双门槛检测 |
| 4 | 工具 | 模板编辑器 | MobTemplateEditor | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\gui\\mob_template_editor.py` | 怪物模板标注/裁切 |
| 5 | L3 | 平台拓扑 | PlatformGraph | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\platform_graph.py` | foothold 拓扑、A*、边权 |
| 5 | 工具 | 几何加载 | GeometryLoader | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\geometry_loader.py` | 几何数据加载 |
| 6 | L2 | 死亡对话框 | DeathDialogDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\death_dialog_detector.py` | 死亡弹窗识别 |
| 6 | L2 | 状态栏 | StatusBarReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\status_bar_reader.py` | HP/MP/状态 |
| 6 | L2 | 药水库存 | PotionStockReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\potion_stock_reader.py` | 药水数量读取 |
| 6 | L4 | 世界巡逻 | WorldPatrolController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\world_patrol.py` | 跨图/跨区巡逻 |
| 6 | L4 | 平台巡逻 | PlatformPatrolFSM | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\platform_patrol_fsm.py` | 平台间边调度与验证 |
| 6 | L4 | 战斗状态机 | CombatFSM | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\combat_fsm.py` | 索敌/靠近/攻击/拾取 |
| 6 | L4 | 攻击停顿保护 | AttackStallGuard | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\attack_stall_guard.py` | 攻击卡死检测 |
| 6 | L4 | 攻击技能 | choose_skill_for_target | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\attack_skills.py` | 技能配置/攻击序列 |
| 6 | L4 | 死亡恢复 | DeathRecoveryController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\death_recovery.py` | 死亡对话框/复位 |
| 6 | L4 | 航点管理 | WaypointManager | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\waypoint_manager.py` | 交互式航点录制 |
| 6 | L5 | 断线重连 | ReconnectController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\reconnect_fsm.py` | 断线识别/登录/状态恢复 |
| 6 | L5 | 运动控制 | MotionController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\motion_controller.py` | 闭环行走、防跌落、跑跳、攀爬 |
| 7 | L2 | 梯绳检测 | LadderDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\ladder_detector.py` | 梯绳图元提取 |
| 7 | L2 | 爬绳对齐 | LadderAligner | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\ladder_aligner.py` | 主视口视觉伺服对齐 |
| 7 | 工具 | 抓绳测试 | LadderGrabTestRunner | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\ladder_grab_test_runner.py` | 单绳抓取成功率靶场 |
| 8 | L2 | WZ 地图读取 | WzMapReader | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\wz_map_reader.py` | foothold/ladderRope/portal 读取 |
| 8 | L2 | WZ 技能读取 | load_skill_hitbox | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\vision\\wz_skill_reader.py` | 技能数据读取 |
| 8 | 工具 | WZ 解析库 | wzpy | `无黄点的定位算法_no_minimap_with_101000000_assets\\wz_python_tool\\wzpy` | WZ 文件/图片/属性解析 |
| 8 | 工具 | 自动建图 | AutoMapReader | `player_localization_standalone_withguide\\player_localization_standalone_withguide\\player_localization_lab\\auto_map.py` | 自动地图标定 |
| 10 | L2 | 测谎守卫追踪 | CausalShapeTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\guarded_tracker.py` | 带门控的追踪 |
| 10 | L2 | 测谎结果框 | ResultDialogDetector | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\result_dialog.py` | 结算识别 |
| 10 | L2 | 测谎追踪 | CausalShapeTracker | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\realtime_tracker.py` | 实时形状追踪（再导出 scale_tracker） |
| 10 | L4 | 测谎桥接 | MiniGameBridge | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\bridge.py` | 与主循环互斥/接管 |
| 10 | L4 | 测谎状态机 | LieDetectorStateMachine | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\state_machine.py` | 小游戏进入/进行/结算 |
| 10 | 工具 | 测谎会话录制 | MiniGameSessionRecorder | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\minigame\\session_recorder.py` | 录像/回放 |
| 11 | 外部 | 监控端 | UnifiedMonitor | `UnifiedMonitor_v1.2.4_win64` | LKVM 共享内存监控（仅二进制） |
| 17 | L3 行为拟人层 | behavior.input_humanizer.BehaviorProfile | BehaviorProfile | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\input_humanizer.py` | 拟人化行为档案 dataclass：鼠标贝塞尔曲率、按键时长/间隔、反应延迟、微停顿参数。12 基础字段 + H01 扩展 5 字段。 |
| 17 | L3 行为拟人层 | behavior.input_humanizer.InputHumanizer | InputHumanizer | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\input_humanizer.py` | 拟人化输入执行器：move_path/reaction_time/key_hold_duration/key_interval/micro_pause/keystroke_plan。 |
| 17 | L3 行为拟人层 | behavior.random_source.RandomSource | RandomSource | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot\\behavior\\random_source.py` | 可复现随机源：uniform/normal/lognormal/randint/chance/choice/reseed；enabled=False 时退化为确定值（取区间中点），保证回归可复现。 |
| 17 | L3 行为拟人层 | core.timing.wait_interruptible | wait_interruptible | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\core\\timing.py` | 可中断等待原语：必须传入 sources（F12/失焦/低血等），禁止退化为普通 sleep；支持 tick/clock/sleeper 注入。 |
| 17 | L3 行为拟人层 | loop.idle.IdleController | IdleController | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\loop\\idle.py` | 微停顿控制器：can_idle 判断地面/无怪/脱战/Boss 图，idle 可被 startle/interrupt 打断。H02 在其上扩展 tick/TopState/energy。 |
| 17 | L4 决策学习层 | decision.scene_tuner.SceneTuner | SceneTuner | `D:\\ai\\MAC\\knowledge_base\\external_sources\\AI2\\MaplePilot-Open-v2\\decision\\scene_tuner.py` | 分场景离散档位学习器：5 档 [0.85B..1.15B]，score EMA（alpha 0.3），连败 3 次冷却 300s 回退 1.0B，1.0B 保底免疫。 |
| 18 | L3 | 可中断发呆控制 | IdleController | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\idle.py` | 六道可发呆判据 + 可中断发呆 + 清怪冷却 |
| 18 | L3 | 疲劳四态状态机 | FatigueStateMachine | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\fatigue.py` | FRESH/STEADY/FATIGUED/RESTING 与 k_dur/k_prob 输出 |
| 18 | L3 | 输入拟人化采样 | InputHumanizer | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\behavior\\input_humanizer.py` | 按键时长/间隔/反应/微停顿的对数正态采样 |
| 18 | L4 | 会话记忆与失败反射 | SessionMemory | `无黄点的定位算法_no_minimap_with_101000000_assets\\src\\engine\\session_memory.py` | canonical 键聚合、10 码阈值、clean 过滤、落盘三道校验 |

# 附录 C 训练项与地图边

## C.1 训练项

| 阶段 | 项目 | 建议 | 备注 |
| :--- | :--- | :--- | :--- |
| 数据 | 类别集合（最小） | player_left/player_right/player_hang/mob | 位置完全靠小地图时可先只做后两类，但带朝向更好用 |
| 数据 | 类别集合（完全体） | +mob_dead/valuable_drop/meso | 再混入宠物/NPC/路人负样本 |
| 数据 | 负样本比例 | 15%~20% 空图 | 覆盖森林/雪原/洞穴/水下/城镇 |
| 数据 | 增强 | 遮挡草叶/半透明块/技能光效/伤害数字/CoarseDropout | 模拟实机遮挡 |
| 数据 | 跨图混训 | 不同空背景 × 随机贴怪 | 提升泛化 |
| 数据 | 死亡帧 | mob_dead，或纯背景负样本 | 禁止标成 mob |
| 数据 | 单图图量 | 1000~2500 | 8:2 或 9:1 切分 |
| 数据 | 多图图量 | 3000~6000 | 每图均衡 |
| 数据 | 稀有类实例 | >=120~300 框 | 卷轴/爬绳姿态 |
| 训练 | fliplr | 0 | 含左右朝向必须关闭 |
| 训练 | epochs（验证） | 30~50，patience=10 | 先跑通类别与尺寸 |
| 训练 | epochs（正式） | 100~150，patience=20~30 | 吃满收敛又不过拟合 |
| 训练 | 微调 | 20~40 轮，lr0≈0.001 | 基于 best.pt 加新外观/新怪 |
| 训练 | 断点续训 | yolo detect train resume model=.../last.pt | 中断恢复 |
| 训练 | 硬件环境 | Python 3.10~3.12；50 系 cu128；训练器可 CPU；识别器 DirectML | 3.15 装依赖失败 |
| 训练 | 云端 | Colab/Kaggle T4，5~10 分钟一版 | 快速试参 |
| 策略 | 模型组织 | 常驻 1 张单图专训；2~6 张合训；十几张按区域分组 | map_id→模型路径热切换 |
| 策略 | 评估 | 实机视频看漏检率/闪烁率/孤立误报 | 训练曲线 99% 不代表实机可用 |
| 评估 | 合成套件指标 | miss_flicker_rate / isolated_blip_rate <= 0.02 | 自动调参闭环目标 |
| T17_5 | ROPE_APPROACH_TIMEOUT（跳不到绳） | 起跳点在安全边界外 / 被 NPC/怪撞退 / obs_lag 与刹车模型不匹配导致预判过冲 | 重标定 obs_lag、起跳前加 20~30px 内缩、加碰撞避让、用 Eff_wx 替代实时 wx |
| T17_5 | ROPE_GRAB_MISSED（跨线后没上绳） | obs_lag 偏小导致 up 按早了（还在跳）；obs_lag 偏大导致 up 按晚了（已经跳过）；绳口被平台线遮挡导致跨线检测漏触发 | 用 5 帧窗口校准 obs_lag、把跨线条件改成高度差 + 横向逼近、加绳的单独高置信检测 |
| T17_5 | WHIFF_EMPTY_SWING（空挥） | skills.json 范围标大了 / TURN 点按太短被吞键 / 怪物在 reach_y 上下层超出范围 | 二分逼近重测伤害数字边界再内缩 10~20px、TURN 点按 80~120ms 加 KeyStateGuard、加垂直过滤 |
| T17_5 | NAV_STUCK_NO_PROGRESS（卡住不动） | 撞墙 / 空气墙 / NPC 弹窗挡路 / 小地图失效导致定位漂移 / 同平台来回震荡超过 3 次 | 边级黑名单 TTL 30s 强制 A* 重算、自动关 NPC 弹窗、切视觉兜底定位、STUCK_COUNT 熔断 UNSTUCK→STOPPED |
| T17_5 | TELEPORT_COLLISION（瞬移撞墙被弹回） | 瞬移终点没落在平台内缩安全区 / 瞬移后方向键没松导致穿墙回弹 | 终点强制内缩 15~25px、瞬移后立即 release_all 冻结 0.35~0.40s 再继续 |
| T17_5 | CAST_LOCK_OVERLAP（后摇内又触发攻击） | skills.json cast_lock 设短了 / 仲裁器没有正确进入 CAST_LOCK 硬锁期 | 按键探针法重测 P90+20~30ms 余量、检查 CombatPatrolArbiter 状态机转移 |
| T17_5 | FRAME_STALE（画面冻帧） | 采集卡假死 / 游戏被最小化 / UAC 弹窗导致画面冻结 / UnifiedMonitor 共享内存断连 | 连续 3 帧时间戳无变化自动 release_all + 告警、锁窗口防最小化、UAC 钩子自动恢复 |
| T17_5 | OVERRIDE_TIMEOUT（测谎超时 45~60s 未结束） | 自动答题模型失败 / 卡验证码 / 需人工上号 / 测谎特征被特效误触发导致反复抢管 | 永久静音锁 + 多级告警（蜂鸣+远程推送全屏截图）、外部信号直通零延迟触发、2 分钟内连续 3 次熔断停机 |
| T17_5 | INPUT_CHANNEL_FROZEN（按键通道断开） | 串口线松了 / USB 省电导致 HID 盒子休眠 / 双机网络抖动丢包 / CH9329 固件看门狗超时 | 心跳 200~300ms、连续 2 次 ping 超时切 FROZEN_SAFE、关 USB 省电、重连后第一条强制 release_all |
| T17_5 | DIED_RECOVER_FAILED（死亡复活后定位失败） | 死亡回城了 / 复活点在新地图没加载 / 小地图黑了 / 地图识别失败 | 加全局传送门图自动路由回城、延迟 1~2s 重定位、切视觉兜底、死循环 3 次熔断 STOPPED + 告警 |
| T17_6 | FIFO Queue 积压导致刹车晚 40ms 冲 7wpx | YOLO 推理 15~45ms 波动 → FIFO 积压 2~3 帧旧结果 → 刹车松键指令延后发出 | 改为单槽覆盖 latest_frame 原子槽 + 不可变快照消费；主控线程立即决策，旧结果立即丢弃 |
| T17_6 | HID 固件看门狗超时 6s 未触发 | Max-Hold TTL 设成了 30s / 固件逻辑 bug / B 机崩了固件收不到任何消息 | 固件侧看门狗 last_alive_ms 600~1000ms 无消息主动发 release_all；Max-Hold TTL 硬编 6s |
| T17_6 | 测谎恢复后用旧坐标继续跑冲悬崖 | COOLDOWN_SETTLE 冷静窗 0.8~1.5s 没等够 / 没清空卡尔曼速度位置历史 / 没重新定位校验地图 / 废除旧 route_edges | 冷启动恢复彻底忘掉过去：清空所有历史状态、用最新 2~3 帧重新定位、以 IDLE_PATROL 重新 A* 寻路 |

## C.2 地图边

| 类型 | 条件 | 代价 | 备注 |
| :--- | :--- | :--- | :--- |
| WALK | 同一平台内 x1→x2 且中间无阻断 | \|dx\|/v_x × 1.0 | 最基础边，优先于任何跳跃 |
| WALK_DROP | 平台边缘向外 5px 垂直射线命中正下方平台 | \|dx\|/v_x + 0.25 | 可直接走下去的下层 |
| JUMP_UP | ΔY<0 且 -ΔY<=H_max-δ_y；水平距离<=v_x*t_land-δ_x | (t_align+t_land)×1.25 | 需记录 takeoff_x/land_x |
| JUMP_SIDE | 同层或小幅高差，抛物线落点在目标安全区间 | (t_align+t_land)×1.25 | 跨沟/跨台 |
| JUMP_DROP | 0<ΔY<=max_drop_dy 且水平投影重叠 | (t_align+t_land)×1.2~1.3 | 超高图必须限制落差 |
| PORTAL | 同图成对传送门 tm==当前地图ID | 0.2s 固定 | 大图抄近道/电梯 |
| CLIMB_ON | 绳在平台水平范围±5 内；dy 在站立/跳抓极限内 | 距离/v_climb+0.25 或 (t_align+t_land)×1.25 | 超限不建边 |
| CLIMB_OFF | 绳顶对齐上方平台，或绳底向下射线命中平台 | 0.2s + 落地时间 | 常规上下绳出口 |
| ROPE_TO_PLATFORM | 绳侧 max_rope_jump_dx 内有平台，exit_y 上下界有交集 | (t_climb_to_exit+t_fly)×1.5~1.8 | 记录 exit_y 与 dir |
| ROPE_TRANSFER | 0<\|R2.x-R1.x\|<=130~170 且 exit_y 区间成立 | (t_climb_to_exit+t_fly)×1.5~1.8 | 绳跳绳，高风险 |
| TELEPORT | 职业瞬移技能可达（可选） | 固定短耗时 + 冷却约束 | 法师等职业可大幅缩短路径 |
| BLOCKED | 实体箱子/台阶阻挡平走 | 不生成通行边 | 或生成跨越它的跳跃边 |

# 附录 D 参数总表

> 全库 688 条参数按章聚合；`说明` 取自参数卡上下文，`溯源` 指回 doc_ref，与正文章节内的参数表同源，便于按章节反查。

| 章 | 主题 | 参数 | 值 | 单位 | 范围 | 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | CH01_2 四个坐标空间（严禁混算） | **主游戏视口 (Viewport PX)** | 客户区左上角 `(0,0)`，`[0,W_win]×[0,H_win]` | — | — | 物理意义：鼠标点击、主视口人物特征、怪物框、攻击盒；典型变量：`player_pos`, `attack_box`, `det_bbox` |
| 1 | CH01_2 四个坐标空间（严禁混算） | **小地图视口 (Minimap Inner PX)** | 小地图暗色画布左上角 `(0,0)`，`[0,visible_w]×[0,visible_h]` | — | — | 物理意义：黄点像素位置与归一化基准；典型变量：`inner_box`, `subpixel_pos`, `norm_pos` |
| 1 | CH01_2 四个坐标空间（严禁混算） | **小地图完整 Canvas (Canvas PX)** | 完整小地图图片左上角 `(0,0)`，`[0,canvas_w]×[0,canvas_h]` | — | — | 物理意义：模板匹配与卷轴逆解基底；典型变量：`canvas_x`, `canvas_y`, `offset_x`, `offset_y` |
| 1 | CH01_2 四个坐标空间（严禁混算） | **物理世界 (World Coordinate)** | 官方 Foothold 坐标系，原点近似地图中心，单位 px，Y 向下为正 | — | — | 物理意义：平台、梯绳、传送门、寻路、跨图统一基准；典型变量：`raw_wx`, `world_x`, `current_player_world_pos` |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点 HSV lower | 22,80,185 | HSV | — | 代码基线 |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点 HSV upper | 32,255,255 | HSV | — | 代码基线 |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点面积 | 5~60 | px² | 5 ~ 60 | 连通域筛选 |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点填充密度 | 0.28 | 比例 | 0.28 ~ | 连通域筛选 |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点模板锁定分 | 0.92 | 相关分 | 0.92 ~ 1 | mask TM_CCORR_NORMED |
| 2 | CH02 小地图定位与世界坐标解算 | 黄点搜索半径 | 20 | px | 20 ~ 20 | 上一帧附近 |
| 2 | CH02 小地图定位与世界坐标解算 | inner_box x 范围 | 3~18 | px | 3 ~ 18 | 位置约束 |
| 2 | CH02 小地图定位与世界坐标解算 | inner_box y 范围 | 60~120 | px | 60 ~ 120 | 位置约束 |
| 2 | CH02 小地图定位与世界坐标解算 | inner_box 最小宽高 | 100×80 | px | — | 尺寸约束 |
| 2 | CH02 小地图定位与世界坐标解算 | 小地图暗色比例 | 0.40 | 比例 | 0.4 ~ | B/G/R<85 |
| 2 | CH02_2 三种关键尺寸（易混淆） | 物理世界尺寸 `miniMap.width/height` | 地图 JSON `miniMap` | — | — | 单位：世界 px；含义：大地图碰撞体边界跨度，如 `1773×2175` |
| 2 | CH02_2 三种关键尺寸（易混淆） | 完整 Canvas 尺寸 `canvas_w/canvas_h` | Base64 PNG 解码分辨率 | — | — | 单位：像素 px；含义：整图缩略图真实分辨率，如 `110×455`。**禁止**用 `width/magnification` 替代 |
| 2 | CH02_2 三种关键尺寸（易混淆） | 可视视口 `inner_box.w/h` | 当前截图识别 | — | — | 单位：屏幕 px；含义：当前屏幕实际显示的小地图内容区，如 `110×112` |
| 6 | CH06 战斗状态机与多层巡逻决策 | 双手剑攻击锁 | 450~500 | ms | 450 ~ 500 | 匹配后摇 |
| 6 | CH06 战斗状态机与多层巡逻决策 | 单手/拳套攻击锁 | 300~350 | ms | 300 ~ 350 | 匹配后摇 |
| 7 | CH07 梯绳图元提取与主视口视觉伺服对齐 | 粗导航到绳距离 | 35 | px | 35 ~ 35 | 切视觉伺服 |
| 7 | CH07 梯绳图元提取与主视口视觉伺服对齐 | 伺服收敛误差 | 1~2 | px | 1 ~ 2 | 再按 Up |
| 7 | CH07 梯绳图元提取与主视口视觉伺服对齐 | 微步点按(远) | 35 | ms | 35 ~ 35 | \|ΔX\|>8px |
| 7 | CH07 梯绳图元提取与主视口视觉伺服对齐 | 微步点按(近) | 20 | ms | 20 ~ 20 | 2~8px |
| 7 | CH07_3 图元规格 | `ladder_wood_default` | 梯子 | — | — | 区域：维多利亚岛城镇/林中之城；尺寸：16×32；特征：深棕立柱，固定横档，1px 高光 |
| 7 | CH07_3 图元规格 | `rope_hemp_default` | 绳索 | — | — | 区域：全岛通用；尺寸：8×32；特征：黄褐麻绳，编织斜纹 |
| 7 | CH07_3 图元规格 | `ladder_vine_forest` | 梯/绳 | — | — | 区域：魔法密林/天空之城/水下；尺寸：16×32；特征：绿藤+叶片 |
| 7 | CH07_3 图元规格 | `ladder_metal_pipe` | 梯子 | — | — | 区域：废弃都市/矿山/玩具城；尺寸：16×32；特征：银灰钢管，防滑纹横档 |
| 8 | CH08_1 两条链路 | **A · 物理骨架还原** | WZJS v5 二进制 → 同构 `skeleton.json`（碰撞线/梯绳/传送门/刷怪点/小地图） | — | — | 主脚本：`tools/wzjs_to_skeleton.py`、`tools/map_calibrator.py`；产物：`assets/maps/<id>/skeleton.json` |
| 8 | CH08_1 两条链路 | **B · 视觉原图拼装** | Unity SpriteSheet 切片按 WZJS 图层裁切/排序/贴合 → 1:1 原版 PNG | — | — | 主脚本：`tools/map_render_local.py`；产物：`assets/maps/<id>/render_local_clean.png` + `.json` |
| 8 | CH08_2 前置与环境 | `^(\\d+)\\.wzjson$` | `<id>.wzjson` | — | — | 内容：地图拓扑 WZJS v5 二进制（MonoBehaviour） |
| 8 | CH08_2 前置与环境 | `^(\\d+)\\.wzspritesheet$` | `<id>.wzspritesheet` | — | — | 内容：小地图切片元数据（float32 画幅） |
| 8 | CH08_2 前置与环境 | `^(\\d+)_0\\.png$` | `<id>_0.png` | — | — | 内容：小地图图集页（Texture2D 256×256） |
| 8 | CH08_2 前置与环境 | `Map.json` | 本地中文地图名表 | — | — | 内容：`mapName` / `streetName` |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 碰撞刚体 | `foothold/<layer>/<group>/<id>/{x1,x2,y1,y2,next,prev,piece}` | — | — | 装配到 `skeleton.json`：`footholds[id]`；`layerId/groupId/id` 从路径反解 |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 梯/绳 | `ladderRope/<n>/{x,y1,y2,l}` | — | — | 装配到 `skeleton.json`：`ladderRopes[] = {x,y1,y2,isLadder:l==1}` |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 传送门 | `portal/<n>/{pn,tn,pt,tm,x,y}` | — | — | 装配到 `skeleton.json`：`portals[]`，**type 0/1/2 全量保留**；`tm==999999999` 记出生/未知出口 |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 怪点/NPC | `life/<n>/{type,id,fh,x,cy,rx0,rx1,hide}` | — | — | 装配到 `skeleton.json`：`mobs[]`/`npcs[]`，内嵌对应 foothold |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 地图元信息 | `info/{bgm,returnMap,town,mobRate,VRLeft..VRBottom}` | — | — | 装配到 `skeleton.json`：`backgroundMusic/returnMap/isTown/vrBounds` |
| 8 | CH08_3 WZJS v5 → 节点树（物理真源） | 小地图几何 | `miniMap/{width,height,centerX,centerY,mag}` | — | — | 装配到 `skeleton.json`：`miniMap`；实测 `mag=4`，`width/height ≈ canvas_px × 16` |
| 8 | CH08_5 拼原版地图（链路 B） | `back` 普通 | `(0,0,0,0,idx)` | — | — | 含义：最底 |
| 8 | CH08_5 拼原版地图（链路 B） | `tile` | `(1,layer,zM,0,10000+idx)` | — | — | 含义：同层 tile 在 obj 之后 |
| 8 | CH08_5 拼原版地图（链路 B） | `obj` | `(1,layer,z,zM,idx)` | — | — | 含义：z 回退 zM |
| 8 | CH08_5 拼原版地图（链路 B） | `back front=1` | `(2,0,0,0,idx)` | — | — | 含义：前景最后画 |
| 9 | CH09_2 数据流与参数 | `rx` | 180 | — | — | 说明：治愈术水平半宽 |
| 9 | CH09_2 数据流与参数 | `reach_down` | 130 | — | — | 说明：垂直可达深度 |
| 9 | CH09_2 数据流与参数 | `x_padding` | 25 | — | — | 说明：水平边缘容差 |
| 9 | CH09_2 数据流与参数 | `max_drop_height` | 100 | — | — | 说明：向下最大探测距离 |
| 9 | CH09_2 数据流与参数 | `weight_count` | 150 | — | — | 说明：每只怪权重分 |
| 10 | CH10_2 三套方案复盘 | 实时性 | 极高 50~80FPS | — | — | 方案二 离线标定评测 `evaluate_tracker`：中 约 30FPS；方案三 独立三步向量 `shape_vector_tracker`：较低 12~16FPS |
| 10 | CH10_2 三套方案复盘 | 真目标捕获 | 动量差分 + 空间高斯先验 + 鼠标掩膜 | — | — | 方案二 离线标定评测 `evaluate_tracker`：动量差分 + 历史环形缓存；方案三 独立三步向量 `shape_vector_tracker`：模板倒角匹配 + 局域互相关 + 动量平滑 |
| 10 | CH10_2 三套方案复盘 | 假图形 | 4 角点岩石补丁（背景补偿） | — | — | 方案二 离线标定评测 `evaluate_tracker`：不显式追踪；方案三 独立三步向量 `shape_vector_tracker`：Step2 多角度旋转模板全盘检出 |
| 10 | CH10_2 三套方案复盘 | 抗鼠标自激 | 良好（双帧膨胀腐蚀掩膜） | — | — | 方案二 离线标定评测 `evaluate_tracker`：良好；方案三 独立三步向量 `shape_vector_tracker`：较差 |
| 10 | CH10_2 三套方案复盘 | 抗背景吸附 | 中等 | — | — | 方案二 离线标定评测 `evaluate_tracker`：中等（末期滞后）；方案三 独立三步向量 `shape_vector_tracker`：良好（假图形锚定，真图形难捕获） |
| 10 | CH10_2 三套方案复盘 | 透明 Shader 鲁棒 | 最强 | — | — | 方案二 离线标定评测 `evaluate_tracker`：最强；方案三 独立三步向量 `shape_vector_tracker`：极差 |
| 10 | CH10_2 三套方案复盘 | 架构复杂度 | 极高 | — | — | 方案二 离线标定评测 `evaluate_tracker`：依赖方案一核心；方案三 独立三步向量 `shape_vector_tracker`：最清晰但算法与物理不符 |
| 11 | CH11_3 Web 接口 | `GET /api/shm/list` | 无 | — | — | 用途：扫描会话内 LKVM v1 源及硬上限 |
| 11 | CH11_3 Web 接口 | `POST /api/shm` | `{"action":"discover"}` | — | — | 用途：刷新扫描 |
| 11 | CH11_3 Web 接口 | `POST /api/shm` | `{"shm_name":""}`/`"auto"`/名称 | — | — | 用途：自动绑定最佳源或定向校验 |
| 11 | CH11_3 Web 接口 | `POST /api/start` | `{"kind":"shm","shm_name":""}` | — | — | 用途：启动实时采集 |
| 11 | CH11_3 Web 接口 | `GET /api/status` | 无 | — | — | 用途：轮询 `shm_status` 健康状态/断流告警 |
| 11 | CH11_4 二进制布局 | 0..3 | `magic` | — | — | 约束：`"LKVM"` |
| 11 | CH11_4 二进制布局 | 4..7 | `version` | — | — | 约束：1 |
| 11 | CH11_4 二进制布局 | 8..11 | `slot_size` | — | — | 约束：6144..67108864 |
| 11 | CH11_4 二进制布局 | 12..15 | `active_slot` | — | — | 约束：0/1 |
| 11 | CH11_4 二进制布局 | 16..19 | `width` | — | — | 约束：64..4096（首帧前 0） |
| 11 | CH11_4 二进制布局 | 20..23 | `height` | — | — | 约束：64..2160（首帧前 0） |
| 11 | CH11_4 二进制布局 | 24..27 | `fmt_code` | — | — | 约束：0..10 |
| 11 | CH11_4 二进制布局 | 28..31 | `data_len` | — | — | 约束：`= expected_len <= min(slot_size, 35389440)` |
| 11 | CH11_4 二进制布局 | 32..39 | `seq` | — | — | 约束：单调 1,2,...（0=未出首帧） |
| 11 | CH11_4 二进制布局 | 40..47 | `timestamp_ns` | — | — | 约束：QPC 单调纳秒 |
| 11 | CH11_4 二进制布局 | 48..51 | `writer_pid` | — | — | 约束：正常关闭写 0 |
| 11 | CH11_4 二进制布局 | 52..63 | reserved | — | — | 约束：全 0 |
| 11 | CH11_4 二进制布局 | DXGI/WGC/GDI/mss | BGRA(3) | — | — | 二进制布局 |
| 11 | CH11_4 二进制布局 | USB HDMI 采集卡 | YUY2(0)/NV12(2)/BGR(1) | — | — | 二进制布局 |
| 11 | CH11_4 二进制布局 | DeckLink/SDI | UYVY(6)/BGRA(3) | — | — | 二进制布局 |
| 11 | CH11_4 二进制布局 | OpenCV VideoCapture | BGR(1) | — | — | 二进制布局 |
| 11 | CH11_4 二进制布局 | Electron/Chromium/Qt/Skia | RGBA(5)/BGRA(3) | — | — | 二进制布局 |
| 11 | CH11_4 二进制布局 | FFmpeg/OBS/WebRTC/scrcpy | NV12(2)/I420(7)/NV21(8) | — | — | 二进制布局 |
| 12 | CH12_1 三大静态基地址（RVA，无 ASLR 时基址固定） | `TSingleton<CWvsContext>` | `+0x7E7918` | — | — | 默认虚拟地址：`0x00BE7918`；用途：HP/MP/MaxHP/MaxMP、等级、职业、经验、地图 ID、角色名 |
| 12 | CH12_1 三大静态基地址（RVA，无 ASLR 时基址固定） | `TSingleton<CUserLocal>` | `+0x7EBF98` | — | — | 默认虚拟地址：`0x00BEBF98`；用途：实时世界坐标 `(x,y)`、朝向与动作态 `m_nMoveAction` |
| 12 | CH12_1 三大静态基地址（RVA，无 ASLR 时基址固定） | `TSingleton<CMobPool>` | `+0x7EBFA4` | — | — | 默认虚拟地址：`0x00BEBFA4`；用途：存活怪物链表 `ZList<ZRef<CMob>>` |
| 12 | CH12_3 `CUserLocal` 字段 | `m_nMoveAction` | `+0x570` | — | — | 类型：int32；说明：`bit0==1` 为 left，`==0` 为 right |
| 12 | CH12_3 `CUserLocal` 字段 | 脚底 `x` | `+0x116C` | — | — | 类型：int32；说明：精确 foothold 世界 X |
| 12 | CH12_3 `CUserLocal` 字段 | 脚底 `y` | `+0x1170` | — | — | 类型：int32；说明：站平台时即平台面 y |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `name` | `+0x04` | — | — | 编码：`char[13]` GBK |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `level` | `+0x33` | — | — | 编码：`ztl_u8_xor`(6B) |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `job` | `+0x39` | — | — | 编码：`ztl_i16_xor`(8B) |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `HP` | `+0x61` | — | — | 编码：`ztl_i16_xor` |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | 基础 `MaxHP` | `+0x69` | — | — | 编码：`ztl_i16_xor`（`+0x211C` 回退） |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `MP` | `+0x71` | — | — | 编码：`ztl_i16_xor` |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | 基础 `MaxMP` | `+0x79` | — | — | 编码：`ztl_i16_xor`（`+0x2128` 回退） |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `EXP` | `+0x91` | — | — | 编码：`ztl_i32_rotl5` |
| 12 | CH12_4 `CWvsContext` 与 `CharacterData` | `map_id` | `+0xD1` | — | — | 编码：`ztl_i32_rotl5` |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 输入驱动 | `InputDriver: DirectInput ScanCode / SendInput` | — | — | `焚绝_0921`（采用）：`Win32 ScanCode / PostMessage / SendInput`，自实现不依赖 pydirectinput；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 水平滤波 | `HorizontalMotionModel`（惯性积分/速度估计/量化校准） | — | — | `焚绝_0921`（采用）：`InputAwareHorizontalKalman`（输入感知/量化区间校准）为主输出；处理：采用新版；旧模型保留为并行对照 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | Y 轴 | 进入运动模型 | — | — | `焚绝_0921`（采用）：保留 `raw_wy`，交给拓扑吸附，不进主 Kalman；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 断线重连 | 未在架构图 | — | — | `焚绝_0921`（采用）：新增 `ReconnectController`（F6 视觉重连/DPAPI）；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 拓扑缓存 | 未提及 | — | — | `焚绝_0921`（采用）：版本 2 JSON，含传送点/Canvas/标定样本，签名失效重建；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 传送门 | 未细分 type | — | — | `焚绝_0921`（采用）：拓扑绘 type 1/2，跨图只 type 2，type 0 出生点不绘；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 追踪缓冲 | 固定 `120ms`（`80~220ms`） | — | — | `焚绝_0921`（采用）：`tracker_buffer_ms` 控制，GUI `0~400ms`，默认 `120ms`；处理：采用新版 |
| 14 | CH14_1 两套总架构文档差异（旧版 vs `焚绝_0921` 代码基线） | 04/05 文档 | 约 229/302 行 | — | — | `焚绝_0921`（采用）：440/469 行，新增长落差、自然下落、字典序代价、六阶段下跳、输入驱动细节、重连状态机；处理：采用新版 |
| 14 | CH14_2 散落文档与代码基线的阈值/表述差异 | 黄点 HSV | `[18,120,140]~[50,255,255]` + 兜底 `[12,60,180]` | — | — | 代码基线（第 2 章）：`[22,80,185]~[32,255,255]` + 连通域尺寸/评分；处理：以代码基线为准；简化版作附录 |
| 14 | CH14_2 散落文档与代码基线的阈值/表述差异 | 小地图区域 | 右上角 `(w-300,20,w-40,180)` | — | — | 代码基线（第 2 章）：左上角 ROI（宽 40%、高 35%）+ 自适应内框；处理：以代码基线为准 |
| 14 | CH14_2 散落文档与代码基线的阈值/表述差异 | 角色偏移 | 未明确 | — | — | 代码基线（第 2 章）：平台吸附 `-45px`；北斗内存 `feet_offset=56px`；处理：两处语义不同，按场景使用 |
| 14 | CH14_2 散落文档与代码基线的阈值/表述差异 | 输入延时 | 旧版称「每次按键固定随机 ±8ms」 | — | — | 代码基线（第 2 章）：**无**通用随机延时，时序由 MotionController/配置控制；处理：以新版为准 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 角色类 `conf` | 未单列 | — | — | 群问答给出的实机值：`0.25 ~ 0.35`（先验高，允许遮挡）；处理：作为运行时覆盖项，怪物保持 `0.35~0.5` |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 攻击框内缩 | 未明确 | — | — | 群问答给出的实机值：实测边界内缩 `10~20px`；处理：第 5、16.5 节均按此执行 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 路点容差 | `±3~5px` 级 | — | — | 群问答给出的实机值：平地 `±10~20px`，跨层入口 `±5~8px`；处理：平地放宽，入口收紧 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 爬绳对位死区 | 早期要求 `±2px` | — | — | 群问答给出的实机值：`±6~10px`，熔断后放到 `±12px`；处理：采用群问答值，避免左右乒乓 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 换层代价 | 字典序/距离为主 | — | — | 群问答给出的实机值：额外 `+0.5~1.0s` 心理惩罚；处理：作为 A* 权重可调项 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 拟人延迟 | 旧版「固定 ±8ms」 | — | — | 群问答给出的实机值：截断正态，按键重叠 `20~80ms`；处理：与 14.2 结论一致：不用固定随机 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 训练轮数 | 早期 `30~50`（快速验证） | — | — | 群问答给出的实机值：上机 `100~150`，`patience=20~30`；处理：两套口径并存：先 50 验证，再 100+ 早停 |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 死亡帧 | 只当负样本 | — | — | 群问答给出的实机值：可单列 `mob_dead` 停手；处理：二选一：标 `mob_dead` 或当负样本，禁止标成 `mob` |
| 14 | CH14_4 群问答资料（11.26 ~ 12.1）与代码基线的参数差异 | 绝对坐标范围 | `0~65535` | — | — | 群问答给出的实机值：`0~32767`（部分盒子/固件）；处理：接入前读固件说明，不能混用 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `无黄点的定位算法_no_minimap_with_101000000_assets/src/vision/*` | 第 2~4 章 | — | — | 说明：小地图定位、主视口、怪物后端、卷轴、梯绳对齐 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `.../src/engine/*` | 第 5~6 章 | — | — | 说明：platform_graph、combat_fsm、motion_controller、patrol、reconnect |
| 15 | CH15_1 目录 ↔ 子系统对应 | `.../src/gui/*` | 第 1、6 章 | — | — | 说明：Tk 控制台、HUD、模板编辑器 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `.../no_minimap_lab/*` | 第 2 章（无黄点变体） | — | — | 说明：XFeat/SIFT 定位实验、coverage trial、标定 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `.../Map/*` | 第 8 章 | — | — | 说明：101000000 地图 IMG + Obj/tile 素材 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `player_localization_standalone_withguide/*` | 第 2 章（网页实验端） | — | — | 说明：浏览器定位/标定、Flask 服务 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `UnifiedMonitor_v1.2.4_win64/*` | 第 11 章 | — | — | 说明：已编译成品 + 加密 `.mxdm` 模型 + 内置运行时 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `冒险岛资源/*` | 第 3、4、9 章 | — | — | 说明：YOLO 模型、怪物精灵、地图包、HUD/血条、怪物名表 |
| 15 | CH15_1 目录 ↔ 子系统对应 | `边缘检测/*` | 第 4 章（独立对照） | — | — | 说明：CPU/GPU 双门槛怪物检测脚本 |
| 15 | CH15_1 目录 ↔ 子系统对应 | 根目录专项 md | 第 7~13 章 | — | — | 说明：梯绳、地图萃取、怪堆、测谎、SHM、北斗、黄点 |
| 16 | T16_1 双机鼠标控制的三条路线 | HID 绝对坐标上限（CH9329 类） | 65535 | count | 0 ~ 65535 | 绝对鼠标报文归一化范围 |
| 16 | T16_1 双机鼠标控制的三条路线 | HID 绝对坐标上限（部分盒子） | 32767 | count | 0 ~ 32767 | KMBOX 等固件，接入前确认 |
| 16 | T16_1 双机鼠标控制的三条路线 | 打板归零偏移 | -5000,-5000 | px | — | 撞左上角建立原点 |
| 16 | T16_1 双机鼠标控制的三条路线 | 相对位移输出频率 | 60~125 | Hz | 60 ~ 125 | 与视觉帧率解耦 |
| 16 | T16_1 双机鼠标控制的三条路线 | 系统指针速度档位 | 6 | 档 | 6 ~ 6 | 打板归零方案固定档位 |
| 16 | T16_10 换图识别的毫秒级方案 | 指纹尺寸 | 32×12 | px | — | 标题 ROI 灰度 |
| 16 | T16_10 换图识别的毫秒级方案 | 指纹匹配阈值 | 12 | 灰度差 | ~ 12 | 平均绝对差 |
| 16 | T16_10 换图识别的毫秒级方案 | 强制识别窗口 | 0.3~1.5 | s | 0.3 ~ 1.5 | 过门/黑屏恢复 |
| 16 | T16_11 拟人化参数体系 | 单键驻留 | 50~120 | ms | 50 ~ 120 | 截断正态 |
| 16 | T16_11 拟人化参数体系 | 复合键重叠 | 20~80 | ms | 20 ~ 80 | 前键未松后键已下 |
| 16 | T16_11 拟人化参数体系 | 反向换向间隙 | 20~70 | ms | 20 ~ 70 | 左右切换 |
| 16 | T16_11 拟人化参数体系 | 技能 CD 抖动 | 50~200 | ms | 50 ~ 200 | 转好不秒按 |
| 16 | T16_11 拟人化参数体系 | 松方向到攻击 | 50~140 | ms | 50 ~ 140 | 手指切换 |
| 16 | T16_11 拟人化参数体系 | tempo_scale 范围 | 0.85~1.35 | 倍率 | 0.85 ~ 1.35 | 专注→摸鱼 |
| 16 | T16_11 拟人化参数体系 | 短停顿 | 0.8~3.5 | s | 0.8 ~ 3.5 | 安全点 |
| 16 | T16_11 拟人化参数体系 | 长间歇 | 15~60 | s | 15 ~ 60 | 每 25~50 分钟 |
| 16 | T16_11 拟人化参数体系 | 疲劳延迟上浮 | 5%~8% | 比例 | 0.05 ~ 0.08 | 连续 1~2 小时 |
| 16 | T16_12 双机整合与安全边界 | 测谎结束恢复等待 | 0.5~1.0 | s | 0.5 ~ 1 | 交还打怪 |
| 16 | T16_12 双机整合与安全边界 | 看门狗无位移 | 1.5~2.0 | s | 1.5 ~ 2 | 脱困/告警 |
| 16 | T16_15 建图几何与物理可达性公式 | v_x | 125~175 | px/s | 125 ~ 175 | 100% 移速按 125 |
| 16 | T16_15 建图几何与物理可达性公式 | v_rope_x | 105~125 | px/s | 105 ~ 125 | 绳上无助跑横跳 |
| 16 | T16_15 建图几何与物理可达性公式 | v_y0 | -555 | px/s | -555 ~ -555 | 起跳初速 |
| 16 | T16_15 建图几何与物理可达性公式 | g | 2000 | px/s² | 2000 ~ 2000 | 重力 |
| 16 | T16_15 建图几何与物理可达性公式 | v_climb | 100~120 | px/s | 100 ~ 120 | 爬绳速度 |
| 16 | T16_15 建图几何与物理可达性公式 | H_max | 77 | px | 77 ~ 95 | 100%~123% 跳跃力 |
| 16 | T16_15 建图几何与物理可达性公式 | t_peak | 0.28 | s | — | 到最高点 |
| 16 | T16_15 建图几何与物理可达性公式 | 跳跃垂直安全余量 | 8~12 | px | 8 ~ 12 | 顶点高出目标台面 |
| 16 | T16_15 建图几何与物理可达性公式 | 跳跃水平安全余量 | 10 | px | 10 ~ 10 | 最大跨距内缩 |
| 16 | T16_15 建图几何与物理可达性公式 | 站立抓绳高度 | 15~25 | px | 15 ~ 25 | dy 直接按↑ |
| 16 | T16_15 建图几何与物理可达性公式 | 手部抓绳偏移 | 25~35 | px | 25 ~ 35 | 相对脚底 |
| 16 | T16_15 建图几何与物理可达性公式 | 绳上横跳极限 | 130~170 | px | 130 ~ 170 | 需实测标定 |
| 16 | T16_15 建图几何与物理可达性公式 | 绳跳安全段内缩 | 10~15 | px | 10 ~ 15 | R.y1/y2 两端 |
| 16 | T16_15 建图几何与物理可达性公式 | max_drop_dy | 250~350 | px | 250 ~ 350 | 超高图下跳限制 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 抓帧队列长度 | 1 | 帧 | 1 ~ 1 | 只保留最新帧 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 小地图 ROI 占屏比例 | 40%×35% | 比例 | — | 左上角截取范围 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 主画面识别帧率 | 20~30 | FPS | 20 ~ 30 | 打怪链路 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 血蓝条读取频率 | 5~10 | FPS | 5 ~ 10 | 固定 ROI 比色 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 哨兵抽检周期 | 0.5~1.0 | s | 0.5 ~ 1 | Buff/弹窗/断线/测谎 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | OpenCV 单次耗时 | 0.5~5 | ms | 0.5 ~ 5 | 黄点/找色/小图标 |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | YOLO 11n 独显耗时 | 5~15 | ms | 5 ~ 15 | CUDA/TensorRT |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | YOLO 11n 核显耗时 | 15~35 | ms | 15 ~ 35 | DirectML |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 测谎追踪耗时上限 | 35 | ms | ~ 35 | ≥25~30FPS |
| 16 | T16_2 抓帧、ROI 与推理性能工程 | 端到端 conf | 0.35~0.45 | 概率 | 0.35 ~ 0.45 | 减少候选框与误报 |
| 16 | T16_20 路径收益规划与落点重寻路 | 本地重寻路耗时 | <7 | ms | ~ 7 | 落错台本地 Dijkstra |
| 16 | T16_20 路径收益规划与落点重寻路 | 落错台换目标阈值 | 2~3 | 次 | 2 ~ 3 | 同目标连续落错才重选怪 |
| 16 | T16_20 路径收益规划与落点重寻路 | HopPenalty | 0.25~0.5 | s | 0.25 ~ 0.5 | 每次换台惩罚 |
| 16 | T16_20 路径收益规划与落点重寻路 | 边权下限 | 0.05 | s | 0.05 ~ 0.05 | max 保底防非正权 |
| 16 | T16_20 路径收益规划与落点重寻路 | Top-K 候选数 | 2~4 | 条 | 2 ~ 4 | 按 PathScore 重排 |
| 16 | T16_20 路径收益规划与落点重寻路 | 接力跳范围 | 1~2 | 跳 | 1 ~ 2 | 碎台图就近吃怪 |
| 16 | T16_20 路径收益规划与落点重寻路 | 环路跳点怪数阈值 | 2 | 只 | ~ 2 | 前方平台少于此数直接跳过 |
| 16 | T16_21 动作耗时与边权精算 | max_fall_speed | 670 | px/s | 670 ~ 670 | 下落限速 |
| 16 | T16_21 动作耗时与边权精算 | 达到限速落差 | 112 | px | 112 ~ 112 | 约 0.335s |
| 16 | T16_21 动作耗时与边权精算 | tp_lock（视觉） | 0.30~0.50 | s | 0.3 ~ 0.5 | 瞬移硬直/CD |
| 16 | T16_21 动作耗时与边权精算 | settle_wait（视觉） | 0.35~0.45 | s | 0.35 ~ 0.45 | 等坐标追上；内存版砍掉 |
| 16 | T16_21 动作耗时与边权精算 | 瞬移软惩罚 | 0.2~0.5 | s | 0.2 ~ 0.5 | 防撞墙 |
| 16 | T16_21 动作耗时与边权精算 | 连瞬额外惩罚 | 0.3~0.5 | s | 0.3 ~ 0.5 | 叠加在硬直+等待上 |
| 16 | T16_21 动作耗时与边权精算 | grab_overhead 地面（视觉） | 0.2~0.3 | s | 0.2 ~ 0.3 | 内存版 0.05~0.15 |
| 16 | T16_21 动作耗时与边权精算 | grab_overhead 悬空跳抓 | 0.4~0.6 | s | 0.4 ~ 0.6 | 含滞空与 150ms 确认 |
| 16 | T16_21 动作耗时与边权精算 | exit_settle | 0.1 | s | 0.1 ~ 0.1 | 出顶站稳 |
| 16 | T16_21 动作耗时与边权精算 | 爬绳软惩罚（快绳） | 0.1~0.2 | s | 0.1 ~ 0.2 | 稳定快绳 |
| 16 | T16_21 动作耗时与边权精算 | 爬绳软惩罚（悬空短绳） | 0.5~1.0 | s | 0.5 ~ 1 | 难抓易摔 |
| 16 | T16_21 动作耗时与边权精算 | climb_speed（经典服） | 90~120 | px/s | 90 ~ 120 | 改速私服 200~400 |
| 16 | T16_21 动作耗时与边权精算 | 下跳组合键前摇 | 0.15~0.25 | s | 0.15 ~ 0.25 | 下 40~60ms + 跳 50~80ms |
| 16 | T16_21 动作耗时与边权精算 | 下跳落地稳姿 | 0.1~0.2 | s | 0.1 ~ 0.2 | 消惯性/确认落台 |
| 16 | T16_21 动作耗时与边权精算 | 下跳软惩罚（宽台） | 0.3~0.5 | s | 0.3 ~ 0.5 | 防频繁乱跳 |
| 16 | T16_21 动作耗时与边权精算 | 下跳软惩罚（窄台/深坑） | 0.5~1.0 | s | 0.5 ~ 1 | 叠加 |
| 16 | T16_21 动作耗时与边权精算 | 走落软惩罚 | 0.2~0.4 | s | 0.2 ~ 0.4 | WALK_DROP |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 吸绳按住上时长 | 250~400 | ms | 250 ~ 400 | 跨线触发后 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | obs_lag 微调步长 | 0.01~0.03 | s | 0.01 ~ 0.03 | 抓绳时机校准 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 起跳缓冲（判失败） | 250~300 | ms | 250 ~ 300 | 之后落地即 Replan |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 连败后退距离 | 20~30 | px | 20 ~ 30 | 重新助跑 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 松上到按左右过渡 | 40~110 | ms | 40 ~ 110 | 随机拟人 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 离地防抖窗口 | 150~250 | ms | 150 ~ 250 | 3~5 帧 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 斜坡垂直容差 | 20~30 | px | 20 ~ 30 | 按 y(wx) 插值 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 下跳点内缩 | 15~25 | px | 15 ~ 25 | JUMP_DROP 强制 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 窄台崖边安全边距 | 8.5~11.5 | px | 8.5 ~ 11.5 | 起跳前对位 |
| 16 | T16_22 抓绳执行器补强与断层跨越 | 瞬移防回拉缓冲 | 0.35~0.40 | s | 0.35 ~ 0.4 | 冻结反向与重规划 |
| 16 | T16_23 分轴滚动判定与两套比例 | feet_offset（经典物理） | 56 | px | 30 ~ 60 | 按 dot_y 算法实测校准 |
| 16 | T16_23 分轴滚动判定与两套比例 | 小地图边框+内缩 | 10~12 | px | 10 ~ 12 | 裁出纯地形区 tpl |
| 16 | T16_3 YOLO 数据集与训练规范 | 纯背景负样本占比 | 15%~20% | 比例 | 0.15 ~ 0.2 | 覆盖不同色调地图 |
| 16 | T16_3 YOLO 数据集与训练规范 | 空背景概率 empty_bg_prob | 0.08~0.12 | 概率 | 0.08 ~ 0.12 | 合成数据套件 |
| 16 | T16_3 YOLO 数据集与训练规范 | 单图数据量 | 1000~2500 | 张 | 1000 ~ 2500 | 1~2 种怪 + 主角 |
| 16 | T16_3 YOLO 数据集与训练规范 | 多图数据量 | 3000~6000 | 张 | 3000 ~ 6000 | 多地图 + 掉落 + 特效 |
| 16 | T16_3 YOLO 数据集与训练规范 | 稀有类最少实例 | 120~300 | 框 | 120 ~ 300 | 卷轴/爬绳姿态等 |
| 16 | T16_3 YOLO 数据集与训练规范 | 快速验证 epochs | 30~50 | 轮 | 30 ~ 50 | 先确认类别与尺寸 |
| 16 | T16_3 YOLO 数据集与训练规范 | 基线 epochs | 50~80 | 轮 | 50 ~ 80 | 套件合成数据 |
| 16 | T16_3 YOLO 数据集与训练规范 | 正式 epochs | 100~150 | 轮 | 100 ~ 150 | 上机稳定挂机 |
| 16 | T16_3 YOLO 数据集与训练规范 | 正式 patience | 20~30 | 轮 | 20 ~ 30 | 早停 |
| 16 | T16_3 YOLO 数据集与训练规范 | 微调 epochs | 20~40 | 轮 | 20 ~ 40 | 新时装/加 1~2 种怪 |
| 16 | T16_3 YOLO 数据集与训练规范 | 训练 imgsz | 480/640/800~960 | px | 480 ~ 960 | 按小目标数量选择 |
| 16 | T16_3 YOLO 数据集与训练规范 | fliplr | 0 | 开关 | 0 ~ 0 | 含左右朝向必须关闭 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | PlayerGuard 单帧最大位移 | 100 | px | ~ 100 | 超过判误检 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | PlayerGuard 丢检保持 | 0.25 | s | 0.25 ~ 0.25 | 短暂漏检沿用上帧 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | 朝向防抖帧数 | 3 | 帧 | 3 ~ 3 | 纯视觉切换确认 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | player 类 conf | 0.25~0.35 | 概率 | 0.25 ~ 0.35 | 先验高允许遮挡 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | 框残影时长 | 100~150 | ms | 100 ~ 150 | 漏检不清框 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | 密集怪 iou | 0.60~0.65 | 阈值 | 0.6 ~ 0.65 | 减少 NMS 互杀 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | 技能期位置冻结 | 200~300 | ms | 200 ~ 300 | 攻击后硬直 |
| 16 | T16_4 识别稳定化：防飞、防抖、防 HUD 自污染 | 判定真丢阈值 | 0.5 | s | 0.5 ~ 0.5 | 超过才判角色丢失 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | ATK 前向距离 | 155 | px | — | 索敌/转身 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | ATK 后向距离 | 30 | px | — | 索敌/转身 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | primary 前向距离 | 115 | px | — | 停步出手 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | primary 后向距离 | 26 | px | — | 停步出手 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 攻击框上边界 | 65 | px | — | 相对脚底 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 攻击框下边界 | 30~32 | px | — | 相对脚底 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 贴身危险区 | 25~35 | px | 25 ~ 35 | 立即刹停 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 可出手距离区间 | 25~135 | px | 25 ~ 135 | 避免贴脸与边缘空挥 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 新目标 conf | 0.45 | 概率 | 0.45 ~ 0.45 | 入场阈值 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 已锁目标 conf | 0.22 | 概率 | 0.22 ~ 0.22 | 迟滞保留 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 漏检坐标外推 | 120 | ms | 120 ~ 120 | 维持锁定 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 远程垂直限制 | 25~30 | px | 25 ~ 30 | \|Δy\| 超过易被挡 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 弹道无伤害判定 | 1.5~2.0 | s | 1.5 ~ 2 | 改跳射/换位 |
| 16 | T16_5 战斗几何：ATK / primary 双层攻击框 | 远程撤退警戒线 | 90~110 | px | 90 ~ 110 | 盲区 60px 时 |
| 16 | T16_6 战斗 / 巡逻抢占式仲裁器 | 转身等待 | 80 | ms | 60 ~ 100 | TURN 状态 |
| 16 | T16_6 战斗 / 巡逻抢占式仲裁器 | 攻击按键保持 | 50 | ms | 40 ~ 70 | ATTACK 状态 |
| 16 | T16_6 战斗 / 巡逻抢占式仲裁器 | 后摇恢复 | 220 | ms | 200 ~ 250 | RECOVERY 状态 |
| 16 | T16_6 战斗 / 巡逻抢占式仲裁器 | 仲裁索敌范围 | 140×60 | px | — | 水平×垂直 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 对位死区 | 6~10 | px | 6 ~ 10 | 绳下横向 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 远距阈值 | 70 | px | 35 ~ 70 | 跑跳/垂直跳分界 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 中距脉冲 | 60~90 | ms | 60 ~ 90 | 15~35px |
| 16 | T16_7 爬绳 / 梯子工程手册 | 近距脉冲 | 30~50 | ms | 30 ~ 50 | 8~15px |
| 16 | T16_7 爬绳 / 梯子工程手册 | 脉冲后刹停等待 | 100~160 | ms | 100 ~ 160 | 等惯性消失 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 微调熔断 | 0.6~0.8 | s | 0.6 ~ 0.8 | 或方向反转>=2 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 放宽容差 | 12 | px | 12 ~ 12 | 熔断后直接跳抓 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 起跳后按↑延迟 | 30~50 | ms | 30 ~ 50 | 垂直跳抓 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 起跳前停稳 | 120~150 | ms | 120 ~ 150 | 近距模式 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 到顶停滞确认 | 100~150 | ms | 100 ~ 150 | 连续不上升 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 到顶超时缓冲 | 1.0 | s | 1 ~ 1 | 绳长估算 + 缓冲 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 换手停顿 | 80~180 | ms | 80 ~ 180 | 到顶后按方向/攻击 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 上台视觉确认 | 120~220 | ms | 120 ~ 220 | 有怪时 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 爬绳冷却 | 0.3~0.5 | s | 0.3 ~ 0.5 | 防连环误吸 |
| 16 | T16_7 爬绳 / 梯子工程手册 | obs_lag | 0.115 | s | 0.08 ~ 0.12 | 抓绳提前量 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 抓绳锁定期 | 150 | ms | 150 ~ 150 | 按跳后不判失败 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 抓绳横向判定 | 6~8 | px | 6 ~ 8 | 有效抓取宽度 |
| 16 | T16_7 爬绳 / 梯子工程手册 | 失败边拉黑 | 15~30 | s | 15 ~ 30 | 连续 2~3 次失败 |
| 16 | T16_8 小地图精度上限与临门一脚切换 | 亚像素质心抖动 | 0.2~0.3 | px | 0.2 ~ 0.3 | 静态 |
| 16 | T16_8 小地图精度上限与临门一脚切换 | 平地赶路容差 | 25~40 | px | 25 ~ 40 | 小地图宏导航 |
| 16 | T16_8 小地图精度上限与临门一脚切换 | 临门切换距离 | 30~50 | px | 30 ~ 50 | 切主画面 1:1 |
| 16 | T16_8 小地图精度上限与临门一脚切换 | 主画面对位误差 | 3~5 | px | 3 ~ 5 | 切换后目标 |
| 16 | T16_8 小地图精度上限与临门一脚切换 | 滚动更新共识帧 | 2~3 | 帧 | 2 ~ 3 | 防滚动瞬间抖动 |
| 16 | T16_9 拓扑建模与寻路执行 | 平台 y_tol | 4~8 | px | 4 ~ 8 | 斜坡/台阶放宽 |
| 16 | T16_9 拓扑建模与寻路执行 | 平台边界内缩 | 2~3 | px | 2 ~ 3 | 刹车余量 |
| 16 | T16_9 拓扑建模与寻路执行 | 平地路点容差 | 10~20 | px | 10 ~ 20 | 路径推进 |
| 16 | T16_9 拓扑建模与寻路执行 | 跨层入口容差 | 5~8 | px | 5 ~ 8 | 绳口/跳点 |
| 16 | T16_9 拓扑建模与寻路执行 | 单步超时 | 3.5~4.0 | s | 3.5 ~ 4 | 强制松键重算 |
| 16 | T16_9 拓扑建模与寻路执行 | 无位移判定 | 1.5~2.0 | s | 1.5 ~ 2 | 触发脱困 |
| 16 | T16_9 拓扑建模与寻路执行 | 重规划冷却 | 1.5~2.0 | s | 1.5 ~ 2 | 防抖动重算 |
| 16 | T16_9 拓扑建模与寻路执行 | 震荡切换次数 | 3 | 次 | 2 ~ 3 | 1~1.5s 内左右切换 |
| 16 | T16_9 拓扑建模与寻路执行 | 卡墙判定 | 0.4~0.6 | s | 0.4 ~ 0.6 | 位移≈0 |
| 16 | T16_9 拓扑建模与寻路执行 | 失败边重试 | 2~3 | 次 | 2 ~ 3 | 拉高 cost |
| 16 | T16_9 拓扑建模与寻路执行 | 二段跳平跳 delay | 80~130 | ms | 80 ~ 130 | 跨宽沟 |
| 16 | T16_9 拓扑建模与寻路执行 | 二段跳顶点 delay | 180~250 | ms | 180 ~ 250 | 吃高度 |
| 16 | T16_9 拓扑建模与寻路执行 | 二段跳远跳 delay | 280~350 | ms | 280 ~ 350 | 往低处远台 |
| 16 | T16_9 拓扑建模与寻路执行 | 二段跳最窄平台 | 80~100 | px | 80 ~ 100 | 更窄不建边 |
| 17 | T17_1 接口与数据结构 | PlayerState/PlayerState 时间戳 | monotonic_ns | 时钟 | — | 严禁 time.time()（系统时钟可跳） |
| 17 | T17_1 接口与数据结构 | DataClass 装饰器 | frozen=True, slots=True | 开关 | — | 不可变快照 + 低开销字段 |
| 17 | T17_1 接口与数据结构 | edge_id 格式 | type:src->dst@key_x | 字符串 | — | 补丁层精准命中 |
| 17 | T17_1 接口与数据结构 | 边级黑名单 TTL | 30~60 | s | 30 ~ 60 | 同一绳连败后退化 |
| 17 | T17_1 接口与数据结构 | CAST_LOCK 接敌滞回 | 3~5 | 帧 | 3 ~ 5 | 防止刚打完反向冲进怪堆 |
| 17 | T17_1 接口与数据结构 | STUCK_COUNT 熔断阈值 | 同平台3次/同绳2次 | 计数 | 3 ~ 3 | 强制切 UNSTUCK → STOPPED |
| 17 | T17_10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成） | DEFAULT_TIERS | (0.85,0.95,1.0,1.05,1.15) | 系数 | — | 来源 REF_MAPLEPILOT_OPEN_V2；SceneTuner 离散档位（B=人工基准） |
| 17 | T17_10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成） | FAIL_THRESHOLD | 3 | 次 | — | 来源 REF_MAPLEPILOT_OPEN_V2；连败熔断阈值 |
| 17 | T17_10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成） | COOLDOWN_SECONDS | 300.0 | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；熔断后冷却时长 |
| 17 | T17_10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成） | SCORE_ALPHA | 0.3 | 无 | — | 来源 REF_MAPLEPILOT_OPEN_V2；score EMA 系数（score=0.7*old+0.3*reward） |
| 17 | T17_10 拟人化扩展层·设计稿（疲劳状态机/情景记忆/SceneTuner 集成） | EXPLORE_PROBABILITY | 0.1 | 概率 | 0 ~ 1 | 来源 REF_MAPLEPILOT_OPEN_V2；试探相邻档位概率 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_roi_w_ratio | 0.40 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；原始截图左上角截取 ROI 的宽度占比 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_roi_h_ratio | 0.35 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；ROI 高度占比 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_search_x | 3~18 | px | 3 ~ 18 | 来源 REF_QQ_ALGO；候选内框左上角 x 允许范围 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_search_y | 60~120 | px | 60 ~ 120 | 来源 REF_QQ_ALGO；候选内框左上角 y 允许范围，下界用于跳过标题文字栏 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_min_size | 100×80 | px | — | 来源 REF_QQ_ALGO；内框最小宽 bw>=100、最小高 bh>=80 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_aspect_ratio | 0.4~3.0 | 比值 | 0.4 ~ 3 | 来源 REF_QQ_ALGO；内框宽高比允许区间 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_dark_ratio_min | 0.40 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；B/G/R 三通道均 <85 的像素占比须大于该值 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_mean_bgr_max | 110 | 灰度 | — | 来源 REF_QQ_ALGO；内框区域 BGR 均值上限 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_canny_thresholds | 30,100 | 阈值 | — | 来源 REF_QQ_ALGO；Canny 低/高阈值 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | minimap_border_scan_max | 12 | px | 2 ~ 12 | 来源 REF_QQ_ALGO；剥边框时沿四边向内扫描的上限像素 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_hsv_lower | [22,80,185] | HSV | — | 来源 REF_QQ_ALGO；lower_yellow，含抗锯齿低饱和边缘 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_hsv_upper | [32,255,255] | HSV | — | 来源 REF_QQ_ALGO；upper_yellow |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_dot_area | 5~60 | px² | 5 ~ 60 | 来源 REF_QQ_ALGO；连通域面积允许范围 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_dot_density_min | 0.28 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；像素填充密度下限 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_core_saturation_min | 235 | S | 0 ~ 255 | 来源 REF_QQ_ALGO；CoreRatio 的高饱和核心判定阈值 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | yellow_track_score_min | 0.92 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；掩膜模板追踪得分下限，20px 邻域内搜索 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | red_player_dot_mask | R>180 ∧ G<75 ∧ B<75 | 阈值 | — | 来源 REF_QQ_ALGO；其他玩家红点判据，连通域 2~60px |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | portal_blue_mask | B>180 ∧ G>130 ∧ R<100 | 阈值 | — | 来源 REF_QQ_ALGO；传送门蓝圈判据，连通域 4~120px |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | scroll_fallback_left | 0.45 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；黄点位于视口左侧该比例内则判定卷轴贴最左 |
| 17 | T17_12 外部算法专题·四坐标空间与卷轴逆解定位（QQ/00+01） | scroll_fallback_right | 0.55 | 比例 | 0 ~ 1 | 来源 REF_QQ_ALGO；黄点超过该比例则判定卷轴贴最右，中间 10% 线性过渡 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | ATTACK_OBSERVATION_MAX_AGE_SEC | 0.50 | s | — | 来源 REF_QQ_ALGO；真实模板命中最大容忍时限，超时即判无效目标 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | ATTACK_OBSERVATION_MAX_MISSES | 20 | 次 | — | 来源 REF_QQ_ALGO；允许的最大连续漏检次数 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | flow_refresh_window | 0.30 | s | — | 来源 REF_QQ_ALGO；光流刷新在此窗口内视为仍在跟踪 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | tracker_buffer_ms | 120 | ms | 0 ~ 400 | 来源 REF_QQ_ALGO；目标失活缓冲，GUI 允许 0~400ms、代码默认 120ms |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | tracker_dead_misses | 3 | 次 | — | 来源 REF_QQ_ALGO；连续 3 次大图完整扫描未见即回收目标 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | stuck_delta_threshold | 12 | px | — | 来源 REF_QQ_ALGO；\|ΔX\|<12 且 \|ΔY\|<12 视为位移停滞 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | stuck_duration | 3.5 | s | — | 来源 REF_QQ_ALGO；位移停滞持续超过该值判卡死 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | edge_fail_threshold | 2 | 次 | — | 来源 REF_QQ_ALGO；同一动作边连续失败达到该次数判卡死并触发重寻路 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | edge_runtime_penalty | 50.0 | 代价 | — | 来源 REF_QQ_ALGO；失败边施加的运行时惩罚代价（秒级量纲） |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | ladder_stall_timeout | 2.0 或 1.20 | s | — | 来源 REF_QQ_ALGO；**文档内部不一致**：§6.1 写 2.0s，§6.3 结尾写约 1.20s，落地前须二选一 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | patrol_dwell_seconds | 3~8 | s | 3 ~ 8 | 来源 REF_QQ_ALGO；巡逻驻留时长，用于等刷怪 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | patrol_verify_delay | 0.2~0.4 | s | 0.2 ~ 0.4 | 来源 REF_QQ_ALGO；动作执行后等待落地验证的时长 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | mob_heap_rx | 180 | px | — | 来源 REF_QQ_ALGO；治愈术水平半宽，滑窗聚类与双清水平判据共用 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | mob_heap_reach_down | 130 | px | — | 来源 REF_QQ_ALGO；双清可达的垂直深度 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | mob_heap_x_padding | 25 | px | — | 来源 REF_QQ_ALGO；怪物归平台时水平边缘容差 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | mob_heap_max_drop_height | 100 | px | — | 来源 REF_QQ_ALGO；向下最大探测距离（合法落脚 -15~100px） |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | mob_heap_weight_count | 150 | 分/只 | — | 来源 REF_QQ_ALGO；平台评分中每只怪的权重分 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | ankle_probe_offset | 5 | px | — | 来源 REF_QQ_ALGO；YOLO 框底上移量，作脚踝探测点以避开阴影误差 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | attack_reach_x_melee | 240 | px | — | 来源 REF_QQ_ALGO；普通近战横向打击距离（魔法类约 400px） |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | attack_reach_y_up | 140 | px | — | 来源 REF_QQ_ALGO；技能上方判定跨度 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | attack_reach_y_down | 140 | px | — | 来源 REF_QQ_ALGO；技能下方判定跨度 |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | attack_behind_x | 40 | px | — | 来源 REF_QQ_ALGO；身后盲区判定距离（刀光残留） |
| 17 | T17_13 外部算法专题·感知追踪与战斗决策（QQ/02+03+05+怪堆+测谎仪） | skirmish_min_distance | 60 | px | — | 来源 REF_QQ_ALGO；远程职业贴脸阈值，小于该值触发后退再射击 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | down_jump_dy | 35~320 | px | 35 ~ 320 | 来源 REF_QQ_ALGO；下跳边有效的高度差区间 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | down_jump_overlap_min | 50 | px | — | 来源 REF_QQ_ALGO；两平台共同水平区间最小宽度 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | down_jump_trigger_inset | 10 | px | — | 来源 REF_QQ_ALGO；重叠区间两端各收缩量，得触发安全区 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | down_jump_cost_base | 0.18 | 代价 | — | 来源 REF_QQ_ALGO；下跳边基础代价，完整式 cost=0.18+ΔY/1000 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | jump_gravity | 2000 | px/s² | — | 来源 REF_QQ_ALGO；跳跃抛体解算使用的重力加速度 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | jump_vy0 | -555 | px/s | — | 来源 REF_QQ_ALGO；起跳垂直速度，最大上升高度约 77px |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | jump_vx | 125 | px/s | — | 来源 REF_QQ_ALGO；水平速度基准；与 MAC 的 v_max=125wpx/s 同值，是量纲一致的线索但尚未实测确认 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | jump_air_time_cap | 0.5 | s | — | 来源 REF_QQ_ALGO；空中水平推进时间上限 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | jump_max_rise | 77 | px | — | 来源 REF_QQ_ALGO；vy0²/(2g) 推导的最大上升高度 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_coarse_tolerance | 25 | px | — | 来源 REF_QQ_ALGO；阶段一小地图粗定位容差 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_align_tolerance | 2 | px | — | 来源 REF_QQ_ALGO；阶段二主视口伺服达标阈值 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_roi | [feet_x-50, feet_y-120, 100, 70] | px | — | 来源 REF_QQ_ALGO；头顶安全搜索区，避开头发/披风/武器遮挡 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_match_threshold | 0.70 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；带 Alpha 掩模匹配的接受门限 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_match_degrade | 0.65 | 匹配分 | 0 ~ 1 | 来源 REF_QQ_ALGO；低于该分直接跳过微调、沿用既有小地图对准 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pulse_press_ms_far | 35 | ms | — | 来源 REF_QQ_ALGO；\|ΔX\|>8px 时的脉冲点按时长 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pulse_press_ms_near | 20 | ms | — | 来源 REF_QQ_ALGO；2px<\|ΔX\|<=8px 时的极小脉冲时长 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pulse_wait_ms | 30 | ms | — | 来源 REF_QQ_ALGO；每次点按后等待读下一帧的间隔 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | ladder_align_timeout | 1.0 | s | — | 来源 REF_QQ_ALGO；微调循环硬上限，超时直接尝试按 Up 抓附以免原地抽搐 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pathfinding.teleport | true | bool | — | 来源 REF_CHRONOHELPER；寻路启用传送 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pathfinding.teleport_cast_mode | no_monster | 枚举 | — | 来源 REF_CHRONOHELPER；传送施放模式，无怪时才传 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pathfinding.jump_attack | false | bool | — | 来源 REF_CHRONOHELPER；是否跳攻；jump_attack_prob=20 |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pathfinding.enable_rest | false | bool | — | 来源 REF_CHRONOHELPER；挂机休息策略开关；工作 40~60min、休息 1~2min |
| 17 | T17_14 外部算法专题·拓扑建图、跳跃物理与梯绳对齐（QQ/04+08 + ChronoHelper） | pathfinding.switch_channel_on_people | 3 | 人 | — | 来源 REF_CHRONOHELPER；同图人数达到该值切频道 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | HARD_MAX_HOLD_SECONDS | 5.0 | s | — | 来源源码；看门狗强制断键硬上限，配置只能调小。2026-11-29 由 2.0 放宽到 5.0（方案 B 持续按住可能达 2~4s） |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_TIMEOUT_FACTOR | 2.0 | 倍 | — | 来源源码；看门狗默认超时倍数，阈值 = 2.0 × 单次最大按住时长 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_MAX_HOLD_SECONDS | 0.2 | s | — | 来源源码；看门狗默认单次按住参考值，与 loop/runner.py 的 MAX_KEY_HOLD_SECONDS 一致，非采样钳制 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | MAX_KEY_HOLD_SECONDS | 0.2 | s | — | 来源源码；单次孤立脉冲按键的真实硬上限，下发前夹紧 humanizer 输出 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_KEY_HOLD_SECONDS（runner） | 0.1 | s | — | 来源源码；主入口 runner 的默认按住时长。注意 route_runner 中同名常量为 0.06，两者不是同一常量 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_KEY_HOLD_SECONDS（route_runner） | 0.06 | s | — | 来源源码；旧版开环对照模块 route_runner 的同名常量，值与 runner 不同，引用时须区分文件 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | atk_front_px | 155.0 | px | — | 来源源码；CombatConfig 攻击前向距离 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | primary_front_px | 115.0 | px | — | 来源源码；主目标前向距离，源码只校验 0 < primary_front_px < atk_front_px，无上下界收紧 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | recovery_seconds | 0.22 | s | 0.2 ~ 0.25 | 来源源码；攻击后摇，硬校验 0.2 <= recovery_seconds <= 0.25，仅剩 +0.03s 余量 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | FRESH_EXIT_STEADY | 75.0 | energy | — | 设计稿（FatigueStateMachine 源码不存在）；FRESH→STEADY 下降阈值，无滞回，取值由 H10 四态占比反推 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | FRESH_ENTER_FRESH | 85.0 | energy | — | 设计稿；STEADY/RESTING→FRESH 重入阈值，与 75.0 构成 10 点滞回带，并与 RESTING 重置下界对齐 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | FATIGUED_ENTER_ENERGY | 35.0 | energy | — | 设计稿；STEADY→FATIGUED 下降阈值 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | FATIGUED_EXIT_STEADY | 45.0 | energy | — | 设计稿；FATIGUED→STEADY 滞回恢复阈值，与 35.0 构成 10 点滞回带 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | REST_ENTER_ENERGY | 15.0 | energy | — | 设计稿；RESTING 常规衰减主入口，仅 FATIGUED 态且安全门控通过时生效 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | REST_ENTER_AFTER_CAPTCHA | 35.0 | energy | — | 设计稿；RESTING 测谎恢复瞬时入口，仅在测谎接管结束那一帧生效，不得放开给常规 tick |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | RESTING 重置区间 | [85.0, 100.0] | energy | 85 ~ 100 | 设计稿；睡满后 energy = rng.uniform(85.0, 100.0)，均值 92.5，是四态占比核算的基准 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | IDLE_RECOVER_PER_SEC | 0.15 | energy/s | — | 设计稿；短发呆回血速率，纯确定性积分 delta = min(100−energy, elapsed_idle_s × 0.15)，不产生 rng_sample |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | offline_recover_per_sec | 0.1 | energy/s | — | 设计稿；断线重连回血速率，energy = min(100, energy + offline_s × 0.1)，纯线性确定性 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | MIN_KEY_HOLD_SECONDS | 0.02 | s | — | **新增设计（源码无）**；执行前下限脉冲保底，放 RouteRunner/Runner 与 MAX_KEY_HOLD_SECONDS 成对，禁止放进采样层 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_CAST_GUARD_MARGIN_S | 0.0 | s | 0 ~ 0.08 | **新增设计（源码无）**；CombatConfig 新增字段，CAST_LOCK_OVERLAP 时按 +0.02s 步进叠加在 recovery_seconds 之后 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | CAST_GUARD_MARGIN_MAX_S | 0.08 | s | — | **新增设计（源码无）**；cast_guard_margin_s 的安全上界，防过度拖慢攻击节奏 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_ROPE_GRAB_HOLD_S | 0.10 | s | 0.06 ~ 0.2 | **新增设计（源码无）**；抓绳基准按住时长，由 SceneTuner("rope") 档位系数驱动；原拟名 rope_hold_duration_s 已废 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | ROPE_GRAB_HOLD_MIN_S | 0.06 | s | — | **新增设计（源码无）**；rope_grab_hold_s 下界，防过短被客户端吞键 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | k_dur（FRESH/STEADY/FATIGUED） | 1.00 / 1.08 / 1.18 | 倍 | 1 ~ 1.18 | 疲劳时长系数（单调不减）；**先乘后钳**，乘在采样值上、不改进分布形状参数；P4 战斗参数恒乘 1.0 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | k_prob（FRESH/STEADY/FATIGUED） | 1.00 / 1.30 / 1.80 | 倍 | 1 ~ 1.8 | 疲劳概率系数；作用于发呆/微停顿触发概率，结果截断到 [0,1] |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 钳制顺序 | 采样(无钳制) → 乘系数 → clamp[0.02,0.20] | 顺序 | — | 全局只钳一次；先钳后乘会让 0.19s×1.18=0.224s 突破 0.20 硬上限，二次钳制又会把左尾从 0.02 抬到 0.0236 制造分布空洞 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 灰度 Stage1 窗口（Dry-Run） | ≥30 min 且 ≥1800 帧 / ≥100 次决策回放 | 时长 | — | 只校验分布与通道，实操指标 N/A；升阶冷却 30 min |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 灰度 Stage2 窗口（Walk-Only） | ≥60 min 且 ≥50 次 walk_to_x 往返 | 时长 | — | 抓绳成功率、空挥率在本阶段 N/A；升阶冷却 30 min |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 灰度 Stage3/4/5 窗口 | ≥2 h（≥40 次爬绳） / ≥4 h（≥300 次攻击循环） / ≥8 h | 时长 | — | Stage4 需覆盖 ≥2 个疲劳周期；Stage5 或两个 ≥4 h 连续班次；冷却 1 h / 2 h / 终态 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 升阶日历上限 | 1 | 次/自然日 | 1 ~ 1 | 每次升阶只引入单一变量，便于归因；自动回滚后必须人工解除回滚锁才可继续 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 单图卡死率阈值（Stage2/3/4/5） | ≤1.0 / ≤0.5 / ≤0.5 / ≤0.2 | 次·h⁻¹ | — | 回滚线：Stage2 ≥3、Stage3 ≥2 次·h⁻¹ |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 抓绳成功率阈值（Stage3/4/5） | ≥90% / ≥92% / ≥95% | % | 90 ~ 100 | Stage3 含重试需 ≥98%；回滚线 Stage3 <80%、Stage4 <85% |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 连按空挥率阈值（Stage4/5） | ≤12% / ≤10% | % | 0 ~ 12 | Stage1~3 不可用（无战斗）；回滚线 >20% |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 测谎响应 p95 阈值（Stage3/4/5） | ≤1500 / ≤1500 / ≤1200 | ms | — | Stage5 若与 Q-D01 冲突以 Q-D01 为准；回滚线 Stage3 >2500 ms |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 测谎触发率相对基线 | ≤+20%（Stage3）/ ≤1.0x（Stage5） | 倍 | — | Stage3 回滚线 ≥2.0x、Stage5 ≥1.5x；用于识别拟人化把节奏拖慢到触发抽检 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | KS 检验判定 | p≥0.05 通过 / p<0.01 回滚 | p | 0.01 ~ 1 | 前提是采样层为对数正态（本仓库 RandomSource.lognormal 已支持）；uniform 采样下该检验不成立 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | DEFAULT_KEY_HOLD_MS | 60 | ms | — | **本仓库源码现有（2026-12-09 起）**；`press_key` 未传时长时的默认值，取代原 `randint(45,75)`；执行层不采样，采样由调用方决定 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | MIN_KEY_HOLD_MS | 20 | ms | — | **本仓库源码现有**；单次按键下限，拦「后端吞掉 <20ms 脉冲导致的丢键」，与 18.3.4 的 MIN_KEY_HOLD_SECONDS=0.02s 同义（这里是毫秒实现） |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | MAX_KEY_HOLD_MS | 200 | ms | — | **本仓库源码现有**；单次按键上限，拦误传长值把按键变成持续按住；对应外部工程 MAX_KEY_HOLD_SECONDS=0.2s |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | humanize_idle_enabled | true | 开关 | — | **本仓库源码现有（2026-12-09 接线）**；发呆总开关，默认开；关闭后 `_idle_controller` 为 None，`_maybe_idle` 直接返回 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | humanize_idle_retry_sec | 60 | s | 60 ~ 60 | **本仓库源码现有**；正常巡逻间隙的发呆尝试间隔，即最坏情况每 60s 才可能发呆一次（每次 1~3s） |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | 发呆中断判定 | stop_event / 100ms 分片 / 来怪即醒 | 策略 | — | **本仓库源码现有**；`_idle_wait` 每 100ms 检查 `stop_event` 与 `_fresh_monster_tracks()`，来怪返回 `mob_in_view` 走普通打断（不僵直），急停返回 `emergency_stop` |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | humanize_idle_dwell_retry_sec | 180 | s | 180 ~ 180 | **本仓库源码现有（2026-12-09 接线）**；P5 空闲期（平台停留结束且无战斗续留）发呆的最小间隔；与 `_maybe_idle` 的 60s 节流共用同一个 IdleController，冷却不叠加 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | rng_sample_enabled | false | 开关 | — | **本仓库源码现有（2026-12-09）**；是否把五元组落 JSONL；默认关，验收时打开（`logs/rng_sample.jsonl`） |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | rng_sample_path | logs/rng_sample.jsonl | 路径 | — | **本仓库源码现有**；`JsonlSampleSink` 输出文件，目录不存在会自动创建 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | rng_sample_max_rows | 200000 | 行 | 200000 ~ 200000 | **本仓库源码现有**；达上限后写一条 `{"event":"truncated"}` 并停写，防止无人值守跑满磁盘；每 200 行 flush 一次 |
| 17 | T17_16 顾问问答定稿·拟人化阈值 / 失败码 / 键格式 / 输入安全常量 | humanize_fatigue_enabled | true | 开关 | — | **本仓库源码现有（2026-12-09）**；是否启用疲劳四态；关闭后 `k_dur`/`k_prob` 恒为 1.0，发呆退回固定 60s/180s 节流 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_max_dist | 8 | px | — | distanceTransform 限制黄点扩张半径的最大距离 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_max_rings | 10 | 圈 | — | 逐圈膨胀的最大圈数 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_ring_add_cap | 14 | px/圈 | — | 单圈膨胀新增像素上限（防沿同色蔓延） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_max_area | 110 | px² | — | 黄点区域最大面积 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_min_area | 6 | px² | — | 黄点区域最小面积 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_max_wh | 18 | px | — | 黄点外接矩形宽/高上限 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_core_legacy_bgr | (136,255,255) | BGR | — | #ffff88 旧版黄点核心色（B==136∧G==255∧R==255） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_core_bright_threshold | R≥242,G≥242,B∈[112,150],yg≥98 | BGR | — | 亮黄中心判定（#fdfd7d/#fefe7d），需先排除 brown 层 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_bright_threshold | R≥232,G≥225,yg≥72,B≤145 | BGR | — | 可向外扩张的亮黄掩膜，需先排除 brown 层 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | yellow_brown_mask_range | R∈[90,175],G∈[90,175],B∈[18,60],yg∈[45,130] | BGR | — | 地图棕黄装饰排除层（yg=min(R,G)-B） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_rect_lo_bgr_maple_worlds | (150,150,150) | BGR | — | 内框深色下限（MapleStory Worlds/楓星/创艺079） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_rect_lo_bgr_chrono | (238,238,238) | BGR | — | 内框深色下限（ChronoStory/童话小镇） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_area_lo_factor | 0.012 | 比例 | 0 ~ 1 | 内框面积下限占 ROI 比例，且不低于 600px² |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_area_hi_factor | 0.55 | 比例 | 0 ~ 1 | 内框面积上限占 ROI 比例，且不高于 200000px² |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_border_strip_tol | 14 | BGR | — | 灰框剥离时框条色（#9a9a9a/#ababab/#eeee）的容差 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_content_min_wh | 32 | px | — | 内框最小宽/高 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_rect_rescan_seconds | 0.5 | s | — | 内框矩形重扫间隔；锁定后不再每帧重算 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_loop_max_fps | 60 | fps | — | 小地图检测主循环目标帧率；队列容量 1（满丢旧帧） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_lost_exit_seconds | 10 | s | — | 小地图连续丢失超过该秒数触发回城退出（可开关） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | target_arrival_distance | 1.0 | px | — | 到达路径点的判定距离（欧氏）；单位为小地图内框像素 |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | platform_vertical_tolerance | 20 | px | — | 平台垂直匹配容差（小地图像素） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | platform_point_y_tolerance | 1 | px | — | 点 Y 坐标匹配容差（小地图像素） |
| 17 | T17_17 ChronoHelper v1.0.4 拆包实证·小地图定位与坐标体系 | minimap_to_bigmap_pixel_scale | 15 | 死常量 | — | 已定义但全模块无引用（未落地），不可当作实测换算系数 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | BarFill-low_density_ratio | 0.2 | — | — | 列 profile 判定“任意激活”的阈值 = height×0.20。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | BarFill-dense_density_ratio | 0.35 | — | — | 列 profile 判定“dense 列”的阈值 = height×0.35，用于 CONTINUOUS ratio 的 dense_count。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | BarFill-max_gap_ratio | 0.08 | — | — | 判断分段时单 gap 上限 = width×0.08，超过则不算规则分段。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | BarFill-gap_regularity_tolerance | 0.6 | — | — | AUTO 判断分段的 gap 变异系数上限（pstdev/mean ≤ 0.60）。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | HPMP-ratio零且低置信判定未找到 | 0.3 | — | — | 当 ratio==0.0 且 confidence<0.3 时视为 bar 未找到，返回 (None, 0.0)，避免把空 ROI 报成 0%。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Readiness-minimum_canonical_id_coverage | 0.9 | — | — | READY 要求的 canonical 映射覆盖率下限。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Readiness-minimum_provenance_coverage | 0.9 | — | — | READY 要求的 provenance 完整率下限。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Readiness-maximum_dangling_rate | 0.02 | — | — | READY 允许的悬空端点关系比例上限。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Readiness-maximum_unresolved_rate | 0.02 | — | — | READY 允许的未解析 canonical 实体比例上限。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Readiness-minimum_validation_score | 0.9 | — | — | READY 要求的综合 validation_score 下限。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | L1-Reflex目标延迟 | 100 | ms | — | L1 Reflex 本地实时反射层目标响应延迟 < 100ms，不调用 AI。 |
| 17 | T17_18 Maple-AI-Companion-Agent 智能体架构与知识图谱数据集 | Vision采样帧率 | 1 | FPS | 1 ~ 5 | Vision 采样节流默认 1–5 FPS（由 VISION_CAPTURE_FPS 配置），过载丢帧不排队。 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | directional_attack.range_x | 350 | px | 0 ~ | 方向攻击水平射程（玩家中心向左/右） |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | directional_attack.range_y | 70 | px | 0 ~ | 方向攻击垂直范围 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | directional_attack.cooldown | 0.9 | s | 0 ~ | 方向攻击冷却 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | aoe_skill.range | 400x170 | px | 0 ~ | AoE 技能水平×垂直范围（以玩家为中心） |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | health_monitor.add_hp_percent | 50 | % | 0 ~ 100 | HP 低于该比例喝药（注释标 [0.0~1.0] 但实际值为 50，按百分比处理） |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | health_monitor.add_hp_cooldown | 0.5 | s | 0 ~ | HP 喝药间隔，防连点 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | monster_detect.max_mob_area_trigger | 1500 | px² | 0 ~ | 怪物与攻击范围重叠面积阈值，达到才视为目标 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | monster_detect.search_box_margin | 50 | px | 0 ~ | 攻击范围外加的搜索边距 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | monster_detect.contour_blur | 5 | px | 0 ~ | contour_only 模式的高斯模糊核大小 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | route.search_range | 10 | px | 0 ~ | 路线跟随：玩家周围搜索最近颜色像素的半径 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | route_recoder.blob_cooldown | 0.7 | s | 0 ~ | 录制 jump/teleport 等 blob 标记的冷却 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | route_recoder.map_padding | 30 | px | 0 ~ | 拼接地图四周的黑边扩展量 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | watchdog.last_attack_timeout | 1200 | s | 0 ~ | 超过该时长未攻击则换频道或回城 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | rune_solver.arrow_box | 80 / 170 | px | 0 ~ | 符文小游戏箭头框尺寸 / 箭头间距；首箭头匹配分数低于 arrow_box_diff_thres(0.2) 判定游戏开始 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | minimap.player_color | 136,255,255 | BGR | — | 小地图玩家黄点颜色（BGR）；其他玩家红点为 0,0,255 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | system.fps_limits | 10 / 30 / 15 / 10 | fps | 0 ~ | 主循环 / 键盘控制 / 窗口捕获 / 路线录制 各线程帧率上限 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | party_red_bar.geometry | h5-7 w1-50 area≥10 fill≥0.7 | — | — | 红条轮廓几何过滤条件：高 5-7px、宽 1-50px、面积≥10、填充率≥0.7 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | worlds.confidence_iou | 0.6 / 0.45 | — | 0 ~ 1 | YOLO 置信度阈值 / IoU 阈值 |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | worlds.timing | 0.3 / 0.1 / 2 | s / s / h | 0 ~ | 动作间延迟 action_delay / 扫描间隔 scan_interval / 最大运行时长 max_runtime_hours |
| 17 | T17_19 AI 旧版 bot 源码集（MapleStoryAutoLevelUp / autodoor / worlds-automation） | monitor_plus.alert_thresholds | cpu>90 mem>85 maple_mem>2000 maple_cpu>50 | % / % / MB / % | 0 ~ | 系统/MapleStory 进程告警阈值；历史快照 deque 上限 1000，告警只留最近 100 条 |
| 17 | T17_2 参数标定流程 | v_max（满速） | 125×面板% | wpx/s | 125 ~ 125 | 水平满速随面板缩放 |
| 17 | T17_2 参数标定流程 | a_push（起步加速） | ~1400 | wpx/s² | 1300 ~ 1500 | 面板 100% |
| 17 | T17_2 参数标定流程 | a_drag（水平阻力） | ~800 | wpx/s² | 700 ~ 900 | 松键后减速 |
| 17 | T17_2 参数标定流程 | obs_lag 单机 | 0.05~0.06 | s | 0.05 ~ 0.06 | 本机抓帧+SendInput |
| 17 | T17_2 参数标定流程 | obs_lag 双机 | 0.115 | s | 0.1 ~ 0.13 | 采集卡 MS2130 + CH9329 |
| 17 | T17_2 参数标定流程 | climb_speed 上下各测次数 | 5 | 次 | 5 ~ 5 | 中段避首尾 0.2s 取均值 |
| 17 | T17_2 参数标定流程 | feet_offset 跨层采样 | 3~5 | 层 | 3 ~ 5 | 摊平 16wpx 量化误差 |
| 17 | T17_2 参数标定流程 | 技能范围安全内缩 | 10~20 | px | 10 ~ 20 | 实测值再内缩；延迟+怪移速+YOLO 框误差 |
| 17 | T17_2 参数标定流程 | cast_lock 余量 | P90+20~30ms | ms | — | 按键探针法实测 + 余量 |
| 17 | T17_2 参数标定流程 | 拟人录样时长 | 15~20 | 分钟 | 15 ~ 20 | 每类事件 ≥300 条 |
| 17 | T17_2 参数标定流程 | 疲劳漂移封顶 | 1.15~1.25 | 倍率 | 1.15 ~ 1.25 | 每小时变慢 3~5% 封顶 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | SCROLL_TOLERANCE_PX | 5 | px | — | scroll_resolver 判定「窗口小于画布需要卷轴」的容差；canvas 与 visible 差值 ≤5 不算卷轴 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_DEAD_ZONE_RATIO | 0.10 | 比例 | 0 ~ 0.5 | 几何兜底的中央死区比例；黄点落在窗口中间 ±10% 内做线性插值，两侧判贴边 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | geometry_confidence | 0.3 | — | 0 ~ 1 | 几何兜底 ScrollOffset 的固定置信度（本质是猜测，给低值） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | BOUNDS_TOLERANCE_WORLD | 5.0 | world | — | 换算结果越出地图 bounds 的容差；吸收小地图四边留白（左2.2/右3.6/上7.5/下8.0 px）造成的边缘误差 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_MINIMAP_SIDE_PX | 200.0 | px | — | estimate_calibration 默认的小地图物理边长假设值；真实值应由 perception 实测 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | measured_crown_scale_x | 15.8482 | world/px | — | 王冠之地 124x85 内容区实测 scale_x（1 小地图像素 = 15.8482 world 单位） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | measured_crown_scale_y | 15.8825 | world/px | — | 王冠之地 124x85 内容区实测 scale_y |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | measured_crown_residual_px | 0.2703 | px | — | 王冠之地标定联合拟合最大残差（= 4.2844 world / 15.848） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | portal_icon_offset_px | 0.76 | px | — | 传送门图标质心相对地图坐标的独立偏移（x 方向约 12 world），UI 渲染特性非标定误差 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_ARRIVAL_RADIUS | 12.0 | 地图单位 | — | PathLatch 到达判定阈值（距离 ≤12 算到达）；平地放宽经验值 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_STEP_TIMEOUT | 5.0 | s | — | PathLatch 单步超时；超过未到达当前路点即触发重规划 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_OVERSHOOT_MARGIN | 6.0 | 地图单位 | — | PathLatch 越过判定容差；路点在身后超过此距离就算越过 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | MIN_PHASE_RESPONSE | 0.15 | — | 0 ~ 1 | map_stitch 相位相关响应下限；低于此值认为两帧无可靠重叠拒绝拼接（真实相邻帧通常 >0.5） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_LOW_SCORE | 0.7 | — | 0 ~ 1 | Open-v2 滚动定位「低置信」匹配得分阈值；低于视为本帧不可信 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_PAUSE_AFTER_S | 1.75 | s | 1.5 ~ 2 | Open-v2 连续低置信多久进入安全停顿（任务书要求落在 [1.5,2.0]） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | TRACK_GATE_RADIUS_PX | 30.0 | px | — | L1 门控半径：与上一帧锁定点距离在其内才算同一个点 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | TRACK_MISS_REANCHOR_FRAMES | 3 | 帧 | — | 连续失联多少帧后清空 prev_dot、按评分最高重锚 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | TRACK_DECOR_DX_TOL | 1.5 | px | — | 候选位移 cand_dx 与 prev_bg_dx 的容差，落在其内视为随背景滚动的装饰物 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | TRACK_DECOR_STREAK_FRAMES | 2 | 帧 | — | 连续多少帧随动才把候选判为背景装饰物 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | push_accel | 1500.0 | world/s^2 | — | PositionTracker 推力加速度（有方向键输入时） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | drag_accel | 900.0 | world/s^2 | — | PositionTracker 地面阻力加速度（无输入时减速） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | max_speed | 125.0 | world/s | — | PositionTracker 满速基准（100% 移速）；v_max = max_speed * speed_percent / 100 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | measurement_step_px | 15.85 | world/px | — | 实测量化步长（来自 MEASURED_CROWN_SCALE）；小地图 1 像素 ≈ 15.85 world 单位 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | reanchor_steps | 2.0 | 倍 | — | 稀疏校正阈值倍数；观测偏差超过 step*2 才硬拉回（取 2 而非 1 避免正常行走累计误差触发） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | max_dt_seconds | 0.25 | s | — | 单帧 dt 上限；防止卡顿后 dt 过大把速度积分带飞 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | still_seconds | 0.15 | s | — | 静止判定：松开方向键且观测持续不变超过该秒数 -> 速度清零 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | predicted_stop_input_delay | 0.025 | s | — | 预测停车公式的输入延迟（按下到游戏响应）；PositionTracker.predicted_stop 默认值 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | EMA_ALPHA | 0.2 | — | 0 ~ 1 | PassiveSpeedEstimator EMA 平滑系数：v_ema = 0.8*old + 0.2*new |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | MIN_HOLD_SECONDS | 0.5 | s | — | 被动测速结算门槛：同向键连续滑动 ≥0.5s 才结算一次 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | SETTLE_DISTANCE_PX | 50.0 | world | — | 提前结算所需累计位移；旧值 3.0 全是量化噪声（不到一个量化格），2026-12-01 改为 50 |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | WALL_DISTANCE_PX | 2.0 | world | — | 撞墙判据：结算位移小于该值即丢弃样本，绝不把 0 喂进 EMA |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | Y_STABLE_EPS_PX | 0.5 | px | — | 干净窗口判定：小地图 Y 轴允许的抖动（超过说明在跳跃/走台阶/被击退） |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | DEFAULT_MAGNIFICATION | 4 | 级 | — | miniMap.magnification 缺失时的兜底值（实测多数地图为 4）；scale = 2**mag |
| 17 | T17_20 滚动定位与坐标链·MaplePilot 源码实证 | multimodal_min_confidence | 0.5 | — | 0 ~ 1 | MultimodalFusion 接受主视口采样的最低置信度；低于则透传小地图坐标 |
| 17 | T17_3 关键公式链 | 刹车冰面放大系数 k_brake | ≥2.0 | 倍 | 2 ~ | 冰面刹车距离翻倍 |
| 17 | T17_3 关键公式链 | 短点按积分系数 | 1.375 | 系数 | — | t<0.1s 时 a_push*t² 近似乘 1.375 |
| 17 | T17_3 关键公式链 | 小地图量化方差 σ_q² | ~21.33 | wpx² | — | (1px×16)²/12 |
| 17 | T17_3 关键公式链 | 卡尔曼观测噪声 R | 25~40 | wpx² | 25 ~ 40 | σ_q²+σ_det² |
| 17 | T17_3 关键公式链 | 跳格更新门控 | 8 | wpx | 8 ~ 8 | Δ/2=8，满速 5~6 帧才跳格 |
| 17 | T17_3 关键公式链 | MOT 水平门控 | max(65, 1.2×box_w)+180·dt | px | — | 随时间线性放宽 |
| 17 | T17_3 关键公式链 | MOT 垂直门控 | 40~55 | px | 40 ~ 55 | Y 轴怪物移动幅度小 |
| 17 | T17_3 关键公式链 | MOT IoU 下限 | 0.15 | 阈值 | 0.15 ~ 0.15 | 或 foot 距离 ≤35px |
| 17 | T17_3 关键公式链 | 漏检外推窗口 | 0.12 | s | ~ 0.12 | 标记 is_extrapolated，超 max_miss 6~10 帧删除 |
| 17 | T17_4 模块划分与代码骨架 | RopeGrabExecutor hold_up 时长 | 350 | ms | 300 ~ 400 | 跨线触发后按住上 |
| 17 | T17_4 模块划分与代码骨架 | RopeGrabExecutor 连败阈值 | 2 | 次 | 2 ~ 2 | 退换站桩/跑跳；再失败 REPLAN |
| 17 | T17_4 模块划分与代码骨架 | 单槽覆盖策略 | latest_frame | 原子槽 | — | 采集线程写入、视觉线程取、主控线程立即决策 |
| 17 | T17_4 模块划分与代码骨架 | FIFO Queue 为什么不行 | YOLO 15~45ms 波动 | ms | 15 ~ 45 | 积压旧帧 → 刹车晚 40ms 冲 7wpx |
| 17 | T17_4 模块划分与代码骨架 | CombatPatrolArbiter 原子序列 | STOP→TURN→CAST→CAST_LOCK | 状态 | — | CAST_LOCK 期间任何其他原语不抢占 |
| 17 | T17_5 可观测性与验收体系 | JSONL 环形黑匣子帧数 | 300 | 帧 | 300 ~ 300 | 约 6 秒，失败时指针交换浅拷贝 |
| 17 | T17_5 可观测性与验收体系 | FrameRingBuffer FPS | 6 | FPS | 6 ~ 6 | 缩到 640×360 压 JPEG |
| 17 | T17_5 可观测性与验收体系 | 验收：定位丢帧率 合格 | ≤1 | % | ~ 1 | 优秀 ≤0.2% |
| 17 | T17_5 可观测性与验收体系 | 验收：抓绳首跳成功率 合格 | ≥90 | % | 90 ~ | 优秀 ≥96% |
| 17 | T17_5 可观测性与验收体系 | 验收：空挥率 合格 | ≤5 | % | ~ 5 | 优秀 ≤2% |
| 17 | T17_5 可观测性与验收体系 | 验收：卡死自救 合格 | ≤2 | 次/小时 | ~ 2 | 优秀 ≤0.5 |
| 17 | T17_5 可观测性与验收体系 | 验收：测谎停手延迟 | ≤50 | ms | ~ 50 | 接管必须 ≤50ms 停手 |
| 17 | T17_6 部署与安全接管 | 固件看门狗超时 | 600~1000 | ms | 600 ~ 1000 | last_alive_ms 无消息主动发 release_all |
| 17 | T17_6 部署与安全接管 | Max-Hold TTL | 6 | s | 6 ~ 6 | 单键按住超时自动抬起 |
| 17 | T17_6 部署与安全接管 | COOLDOWN_SETTLE 冷静窗 | 0.8~1.5 | s | 0.8 ~ 1.5 | 测谎结束后等 UI 动画消退 |
| 17 | T17_6 部署与安全接管 | OVERRIDE_TIMEOUT 硬超时 | 45~60 | s | 45 ~ 60 | 测谎超时永久静音锁 + 多级告警 |
| 17 | T17_6 部署与安全接管 | HID 绝对坐标范围（KMBOX） | 0~32767 | count | 0 ~ 32767 | 部分盒子 0~65535 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 决策快照环容量 | 15 | 条 | 8 ~ 32 | 只记意图变化；环满覆盖最旧 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 同一意图去重窗口 | 2 | s | 1 ~ 5 | 同 goal 2s 内不重复写，避免刷爆 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 决策快照 dump 耗时 | 10 | μs | ~ 50 | 浅拷贝返回，与画面环形缓冲同思路 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 刹车/松键延迟预算 P50 | 16.7 | ms | ~ 16.7 | 约 1 帧；p99 上限 25ms |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 刹车/松键延迟 p99 上限 | 25 | ms | ~ 25 | 超了即过冲，直接判失败 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 抓绳按上延迟预算 | 20 | ms | ~ 20 | p99 上限 35ms，与跨线窗口共享预算 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 攻击序列段间延迟预算 | 10 | ms | ~ 10 | STOP→TURN→CAST 段间空窗；p99 20ms |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 测谎 release_all 延迟预算 | 5 | ms | ~ 5 | 走硬旁路不经主循环；p99 上限 50ms |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 巡逻换向延迟预算 | 20 | ms | ~ 20 | 允许比刹车多一帧；p99 40ms |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 预算内动作达标率 合格 | ≥99.5 | % | 99.5 ~ | 优秀 ≥99.9%，须与 p99 同时报 |
| 17 | T17_7 决策快照黑匣子与动作延迟预算 | 动作延迟 p99 合格 | ≤30 | ms | ~ 30 | 优秀 ≤20ms，按动作类别分别出 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 感知频率 | 5 | Hz | 5 ~ 5 | 看屏幕 5Hz，出动作 30Hz |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 动作步预算 | 200 | ms | 200 ~ 200 | 30Hz 动作输出 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 近期帧窗口 | 24 | s | 24 ~ 24 | 锯齿状定期清空 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 过往思考条数 | 15 | 条 | 15 ~ 15 | 滑动窗口保留，本项目对应决策快照环 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 思考间隔（实战） | 12 | s | — | 自适应思考，非固定周期 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 单卡动作 p99 | 187 | ms | 187 ~ 187 | 99.6% 动作落在 200ms 内 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | Lumine 2 模型显存峰值 | 14.1 | GB | 14.1 ~ 14.1 | RTX 5090 24GB 与游戏共享 |
| 17 | T17_8 外部方案对照：Lumine 2 与本项目取舍 | VLM 脱困兜底超时 | 3 | s | ~ 3 | 超时直接走原熔断，不阻塞主链 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | path_points | 24 | 点数 | 1 ~ 120 | 来源 REF_MAPLEPILOT；鼠标贝塞尔采样点数 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | curvature | 0.28 | 比例 | 0 ~ 1 | 来源 REF_MAPLEPILOT；贝塞尔法线偏移率（即 mouse_path_curvature） |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | key_hold_base | 0.060 | s | 0.02 ~ 0.5 | 来源 REF_MAPLEPILOT；按键时长基值（对数正态中位）。区间 [0.020,0.500] 为 Q-H01 工程推荐校验，真实源码不校验该字段 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | key_hold_sigma | 0.35 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | key_interval_base | 0.120 | s | 0.03 ~ 1 | 来源 REF_MAPLEPILOT；按键间隔基值 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | key_interval_sigma | 0.30 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | reaction_median | 0.220 | s | 0.08 ~ 1 | 来源 REF_MAPLEPILOT；人类视觉反应中位量级 ~220ms |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | reaction_sigma | 0.35 | 无 | 0 ~ 1 | 来源 REF_MAPLEPILOT；对数正态标准差 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | micro_pause_probability | 0.15 | 概率 | 0 ~ 1 | 来源 REF_MAPLEPILOT |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | micro_pause_min | 0.020 | s | 0 ~ | 来源 REF_MAPLEPILOT；上限=micro_pause_max |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | micro_pause_max | 0.090 | s | ~ 2 | 来源 REF_MAPLEPILOT |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | key_overlap_ms | 40.0 | ms | 20 ~ 80 | 区间来自 REF_MAPLEPILOT core/config.py HARD_OVERLAP_MS_RANGE；默认值工程推荐（源码尚无该字段） |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | opposite_gap_ms | 40.0 | ms | 20 ~ 70 | 区间来自 REF_MAPLEPILOT core/config.py HARD_OPPOSITE_GAP_MS_RANGE；默认值工程推荐 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | reaction_jitter_ms | 12.0 | ms | 0 ~ 60 | 工程推荐值（H01 新增，源码尚无）；帧级附加抖动 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | rest_on_mob_clear_prob | 0.08 | 概率 | 0 ~ 0.5 | 工程推荐值（H01 新增，源码尚无）；清怪后喘息概率 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | DEFAULT_IDLE_RANGE | (1.0, 3.0) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；发呆时长区间 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | STARTLE_RANGE | (0.2, 0.35) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；警觉打断延迟区间 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | MIN_COMBAT_FREE_SECONDS | 1.5 | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；脱战判定最短持续 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | COMBAT_CLEAR_COOLDOWN_RANGE | (45.0, 60.0) | s | — | 来源 REF_MAPLEPILOT_OPEN_V2；清怪冷却区间 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | humanize.enabled | true | bool | — | 来源 REF_MAPLEPILOT_OPEN_V2；拟人化总开关 |
| 17 | T17_9 拟人化基础层·真实源码（BehaviorProfile/RandomSource/IdleController） | humanize.seed | 0 | int | — | 来源 REF_MAPLEPILOT_OPEN_V2；注释掉=真随机，固定整数=可复现 |
| 18 | T18_1 章节定位与来源规则 | 16.11 | 拟人化分几层、各层管什么、经验值大概多少 | — | — | 层次：概念 + 经验 |
| 18 | T18_1 章节定位与来源规则 | 17.2.4 | 真人数据怎么采、怎么拟合、疲劳怎么漂移 | — | — | 层次：方法 |
| 18 | T18_1 章节定位与来源规则 | **18（本章）** | 模块怎么切、常量定多少、失败怎么归因、随机怎么复现 | — | — | 层次：契约 + 验收 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `name` | `"default"` | — | — | 含义：档案名；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `path_points` | `24` | — | — | 含义：贝塞尔采样段数（实际出点 `n+1` 个）；`__post_init__` 校验：`>= 1` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `curvature` | `0.28` | — | — | 含义：法线偏移率上限；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_hold_base` | `0.060` s | — | — | 含义：按键时长中位数；`__post_init__` 校验：**无** |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_hold_sigma` | `0.35` | — | — | 含义：按键时长对数正态 σ；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_interval_base` | `0.120` s | — | — | 含义：按键间隔中位数；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_interval_sigma` | `0.30` | — | — | 含义：按键间隔对数正态 σ；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `reaction_median` | `0.220` s | — | — | 含义：视觉反应时间中位数；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `reaction_sigma` | `0.35` | — | — | 含义：反应时间对数正态 σ；`__post_init__` 校验：无 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `micro_pause_probability` | `0.15` | — | — | 含义：微停顿触发概率；`__post_init__` 校验：`∈ [0,1]` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `micro_pause_min` | `0.020` s | — | — | 含义：微停顿下界；`__post_init__` 校验：`min <= max` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `micro_pause_max` | `0.090` s | — | — | 含义：微停顿上界；`__post_init__` 校验：同上 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `move_path(start, end)` | 三次贝塞尔；控制点沿法线偏移 `uniform(0.05, curvature) × 距离` | — | — | 备注：出 `path_points+1 = 25` 点，坐标 `round(…,3)`；`enabled=False` 退化为等距直线 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `reaction_time()` | `reaction_median × lognormal(0, reaction_sigma)` = `0.220 × LN(0,0.35)` | — | — | 备注：首键前的延迟 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_hold_duration(key)` | `key_hold_base × lognormal(0, key_hold_sigma)` = `0.060 × LN(0,0.35)` | — | — | 备注：空键名直接抛错 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `key_interval()` | `key_interval_base × lognormal(0, key_interval_sigma)` = `0.120 × LN(0,0.30)` | — | — | 备注：键间间隔 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `micro_pause()` | `chance(0.15)` 命中后 `uniform(0.02, 0.09)`，否则 `0.0` | — | — | 备注：关随机恒为 `0.0` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `keystroke_plan(keys)` | 首键用 `reaction_time()`，其余用 `key_interval()`；每键独立 `micro_pause()` | — | — | 备注：产出 `list[Keystroke]`，可经 `plan_to_bytes` 逐字节比对 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `uniform(low, high)` | `U(low, high)` | — | — | `enabled=False`：`(low+high)/2`，且 `low > high` 抛错 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `normal(mu, sigma)` | `gauss(mu, sigma)` | — | — | `enabled=False`：`mu` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `lognormal(mu, sigma)` | `lognormvariate(mu, sigma)` | — | — | `enabled=False`：`exp(mu)` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `randint(low, high)` | `randint` | — | — | `enabled=False`：`(low+high)//2` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `chance(p)` | `random() < p` | — | — | `enabled=False`：**恒 `False`** |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `choice(items)` | `choice` | — | — | `enabled=False`：中间元素 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | `reseed(seed)` | 重建实例，序列从头 | — | — | `enabled=False`：同左 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | 1 | 包路径与依赖 | — | — | 处理方式：新建 `behavior/` 包，仅依赖标准库，不得反向依赖 `vision/` 或 `engine/` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | 2 | `RandomSource` 只有 `seed`，没有流/标签/分布信息 | — | — | **已解决（2026-12-09）**：`RandomSource` 已具备 stream/tag/dist/params/sample 五元组 + 流内 `seq`；新增 `JsonlSampleSink` 负责落盘（五元组 + `seq` + `ts` + `run`），`rng_sample_enabled=true` 时启用 |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | 3 | 长停顿原语 | — | — | 处理方式：`wait_interruptible(python)`（`core/timing.py#L35-L135`）是唯一允许的等待方式，替换本仓库所有长 `sleep` |
| 18 | T18_2 基础层：已存在的拟人化模块【源码现有，外部工程】 | 4 | 来源定性 | — | — | 处理方式：以上三模块属 MaplePilot，迁移是「移植 + 改名」，不能写成本仓库既有能力 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `hold_seconds.min` | `0.04` | — | — | 位置：`config/default.toml#L51`；真实角色：仅文档性区间下界，**无运行时代码读取** |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `hold_seconds.max` | `0.20` | — | — | 位置：`config/default.toml#L52`；真实角色：仅参与 `max(...)` 装配，被 2.0 覆盖 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `DEFAULT_MAX_SUSTAIN_SECONDS` | `2.0` | — | — | 位置：`loop/runner.py#L104`；真实角色：「持续按住」单次调用上限，实际生效的那个 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `MAX_KEY_HOLD_SECONDS` | `0.2` s | — | — | 位置：`loop/runner.py#L92`、`loop/route_runner.py#L56`；管什么：**孤立脉冲**的硬上限（两个文件同值） |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `DEFAULT_MAX_SUSTAIN_SECONDS` | `2.0` s | — | — | 位置：`loop/runner.py#L104`；管什么：**持续按住**单次 `_drive_until_brake` 上限 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `DEFAULT_KEY_HOLD_SECONDS` | `0.1` s / `0.06` s | — | — | 位置：`runner.py#L106` / `route_runner.py#L58`；管什么：未注入 humanizer 时的默认值（**两文件不同值**） |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `HARD_MAX_HOLD_SECONDS` | `5.0` s | — | — | 位置：`safety/watchdog.py#L58`；管什么：看门狗最高边界，配置只能调小 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `DEFAULT_TIMEOUT_FACTOR` | `2.0` | — | — | 位置：`safety/watchdog.py#L64`；管什么：超时阈值倍数 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `DEFAULT_MAX_HOLD_SECONDS` | `0.2` s | — | — | 位置：`safety/watchdog.py#L67`；管什么：仅作 `timeout_seconds` 默认值的乘数基底 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `cast_guard_margin_s` | `0.0` | — | — | 归属：`CombatConfig`；约束：边界 `[0.0, 0.08]`，每次调优 `+0.02` |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `CAST_GUARD_MARGIN_MAX_S` | `0.08` | — | — | 归属：模块级常量；约束：上限保护 |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `rope_grab_hold_s` | `0.10` | — | — | 归属：绳索执行器；约束：夹紧 `[0.06, 0.20]` |
| 18 | T18_3 输入安全三层【源码现有 + 一处新增下限】 | `ROPE_GRAB_HOLD_MIN_S` | `0.06` | — | — | 归属：模块级常量；约束：下限保护 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | fatigue_rest_settle_timeout_s | 2.5 | s | 2 ~ 3 | **本仓库源码现有（2026-12-09）**；RESTING 挂起前的动作边界等待上限，超时即放弃本次长休交脱困逻辑，防止卡地形死等 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | fatigue_rest_clear_keys | true | 开关 | — | **本仓库源码现有（2026-12-09）**；挂起派发前调 `InputDriver.release_all_keys()` 清残留按键；当前为固定行为，尚未做成可配置开关 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FRESH` | 精力充沛，节奏最快 | — | — | 进入条件：起始态；或 `energy >= 85.0` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `STEADY` | 平稳，基准节奏 | — | — | 进入条件：从 `FRESH` 跌破 `75.0` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED` | 疲劳，节奏放慢 | — | — | 进入条件：`energy < 35.0` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `RESTING` | 挂起恢复，节奏暂停 | — | — | 进入条件：见 18.4.3 双入口 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FRESH_EXIT_STEADY` | `75.0` | — | — | 转移：`FRESH → STEADY`；说明：下降沿，**无滞回上限**（跌破即走） |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FRESH_ENTER_FRESH` | `85.0` | — | — | 转移：`STEADY/RESTING → FRESH`；说明：上升沿，与 75.0 构成 10 点滞回带 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED_ENTER_ENERGY` | `35.0` | — | — | 转移：`STEADY → FATIGUED`；说明：下降沿 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED_EXIT_STEADY` | `45.0` | — | — | 转移：`FATIGUED → STEADY`；说明：上升沿，与 35.0 构成 10 点滞回带 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FRESH` | `energy < 75.0` | — | — | 目标态：`STEADY` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `STEADY` | `energy >= 85.0` | — | — | 目标态：`FRESH` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `STEADY` | `energy < 35.0` | — | — | 目标态：`FATIGUED` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED` | `energy >= 45.0` | — | — | 目标态：`STEADY` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED` | `energy < 15.0` 且安全门控通过 | — | — | 目标态：`RESTING` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED` | 测谎结束扣点当帧且 `energy < 35.0` 且门控通过 | — | — | 目标态：`RESTING` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `RESTING` | 睡满，`energy = uniform(85.0, 100.0)` | — | — | 目标态：`FRESH` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | 其余 | — | — | — | 目标态：保持 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `REST_ENTER_ENERGY` | `15.0` | — | — | 触发表情：常规衰减到 15 以下；约束：仅 `FATIGUED` 态 + 安全门控通过 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `REST_ENTER_AFTER_CAPTCHA` | `35.0` | — | — | 触发表情：测谎接管结束、扣 18 点后的**那一帧**；约束：门控不通过则只回 `FATIGUED`，**不挂起** 35 入口 |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FRESH`（92.5 → 75.0） | 17.5 | — | — | 占比：22.6% |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `STEADY`（75.0 → 35.0） | 40.0 | — | — | 占比：51.6% |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `FATIGUED`（35.0 → 15.0） | 20.0 | — | — | 占比：25.8% |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `BotState` | **7** | — | — | 成员：`IDLE / PATROLLING / APPROACHING / ATTACKING / LOOTING / UNSTUCK / ATTACK_ONLY_WAIT`；位置：`src/engine/combat_fsm.py#L33-L40` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `PatrolPhase` | **15** | — | — | 成员：主链 8 阶段 `OBSERVE→PLAN→EXECUTE→VERIFY→RECOVER→ARRIVED→POSITIONING→DWELLING`，另有 `IDLE / OBSERVATION_GRACE / REST_TRAVEL / REST_SETTLING / RESTING / REST_RETURN /…；位置：`src/engine/platform_patrol_fsm.py#L23-L38` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | 触发 | 正常巡逻累计 `rest_interval_sec`（默认 30~40s）到期 | — | — | 出处：`gui/app.py#L3652-L3653` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `REST_TRAVEL` | 走到休息平台 `center_x`，容差 `max(3, min(20, length×0.20))` | — | — | 出处：`combat_fsm.py#L404-L426` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `REST_SETTLING` | 站定等 **5.0s** 后按椅子键 | — | — | 出处：`#L427-L437` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | 按椅子键 | `chair_key`（默认 `end`），`duration_ms = 70` | — | — | 出处：`#L455-L457` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `RESTING` | 休息 `random.uniform(30.0, 60.0)` 秒 | — | — | 出处：`#L452-L454` |
| 18 | T18_4 疲劳四态状态机【新增设计，2026-12-09 已落地】 | `REST_RETURN` | 结束回原平台，重置间隔计时 | — | — | 出处：`#L486-L499` |
| 18 | T18_5 回血三事件与随机可复现性 | `fatigue` | 疲劳能量 | — | — | 典型 `tag`：`humanize.rest_recover`；分布：`uniform(85,100)` |
| 18 | T18_5 回血三事件与随机可复现性 | `timing` | 按键节奏 | — | — | 典型 `tag`：`humanize.key_hold` / `key_interval` / `reaction` / `micro_pause`；分布：`lognormal` / `uniform` |
| 18 | T18_5 回血三事件与随机可复现性 | `idle` | 发呆与受惊 | — | — | 典型 `tag`：`humanize.idle_duration` / `startle` / `clear_cooldown`；分布：`uniform` |
| 18 | T18_5 回血三事件与随机可复现性 | `tune` | 档位试探 | — | — | 典型 `tag`：`tuner.explore`；分布：`chance(0.1)` |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `target_id` | `str` | — | — | 说明：canonical 目标标识，与拓扑图、`PathLatch`、日志**同源** |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `target_kind` | `Literal["edge","node"]` | — | — | 说明：区分边/节点，替代已废弃的前缀方案 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `fail_code` | `FailCode` | — | — | 说明：必须是 A03 的 10 条真实码之一 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `edge_type` | `str` | — | — | 说明：存 canonical 前缀名（`CLIMB_ON` / `ROPE_TRANSFER` 等），与 `edge_id` 同源；**不存 A04 整数值**（该枚举本仓库与外部工程均不存在） |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `count` | `int` | — | — | 说明：时间窗内累计次数 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `first_at` / `last_at` | `float` | — | — | 说明：首次/最近一次时刻（单调钟） |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `clean` | `bool` | — | — | 说明：是否行为性失败（见 18.6.4） |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `detail` | `dict` | — | — | 说明：子原因等自由字段，例如 `{"sub_reason": "overshoot"}` |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `ROPE_APPROACH_TIMEOUT` | 3 | — | — | 备注：靠近绳索超时 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `ROPE_GRAB_MISSED` | 3 | — | — | 备注：抓绳落空 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `NAV_STUCK_NO_PROGRESS` | 3 | — | — | 备注：**爬绳边为 2**（容错更低）；已实现——按 `target_id` 的 canonical 前缀 ∈ `ROPE_EDGE_TYPES` 判定 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `TELEPORT_COLLISION` | 2 | — | — | 备注：传送落点碰撞 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `WHIFF_EMPTY_SWING` | 4 | — | — | 备注：空挥，容忍度最高 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `CAST_LOCK_OVERLAP` | 3 | — | — | 备注：施法锁重叠 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `FRAME_STALE` | 3 | — | — | 备注：帧过期（环境类） |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `OVERRIDE_TIMEOUT` | 2 | — | — | 备注：接管超时（环境类） |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `INPUT_CHANNEL_FROZEN` | 1 | — | — | 备注：输入通道冻结，零容忍 |
| 18 | T18_6 失败反射与会话记忆【新增设计，2026-12-09 已落地】 | `DIED_RECOVER_FAILED` | 1 | — | — | 备注：死亡恢复失败，零容忍 |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `DEFAULT_TIERS` | `(0.85, 0.95, 1.0, 1.05, 1.15)` | — | — | 位置：`#L42` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `BASE_FACTOR` | `1.0`（人工基准） | — | — | 位置：`#L39` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `FAIL_THRESHOLD` | `3` | — | — | 位置：`#L45` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `COOLDOWN_SECONDS` | `300.0` | — | — | 位置：`#L46` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `SCORE_ALPHA` | `0.3` | — | — | 位置：`#L49` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `EXPLORE_PROBABILITY` | `0.1` | — | — | 位置：`#L52` |
| 18 | T18_7 与 `SceneTuner` 的集成【底层源码现有，注入层新增】 | `STATE_VERSION` | `1` | — | — | 位置：`#L36` |
| 18 | T18_8 红线与验收 | H01 | `BehaviorProfile` 字段与源码对账（12 字段 + 新增 5 字段标注） | — | — | 挂载位置：18.2.1 / 18.2.5 |
| 18 | T18_8 红线与验收 | H04 / H08 | 四态阈值与双入口语义 | — | — | 挂载位置：18.4.2 / 18.4.3 |
| 18 | T18_8 红线与验收 | H10 | 四态占比 + `rng_sample` 全量 ln 单样本 KS | — | — | 挂载位置：18.4.4 / 18.5.1 |
| 18 | T18_8 红线与验收 | H11 | 10 条 `FailCode` 聚合与 `clean` 过滤 | — | — | 挂载位置：18.6.3 / 18.6.4 |
| 18 | T18_8 红线与验收 | 1 | 本仓库无 `behavior/` 包 | — | — | 现状：拟人化原语全部在外部工程；优先级：P0（其余各项都依赖它） |
| 18 | T18_8 红线与验收 | 2 | `RandomSource` 无流/标签/分布于五元组 | — | — | **已解决（2026-12-09）**：五元组 + `seq` 已落地，`JsonlSampleSink` 按 `rng_sample_path` 逐行写 JSONL（含 `ts`/`run`，达 `rng_sample_max_rows` 后写 `truncated` 并停写），H10 可直接对文件按 tag 过滤后做 ln(t) KS |
| 18 | T18_8 红线与验收 | 3 | 无 `FatigueStateMachine` | — | — | 现状：纯设计；优先级：P1 |
| 18 | T18_8 红线与验收 | 4 | 无 `SessionMemory` / `FailureReflector` | — | — | 现状：纯设计；优先级：P1 |
| 18 | T18_8 红线与验收 | 5 | `SceneTuner` 仅存于外部工程，且无 `force_base` | — | — | **已收口（2026-12-10）**：经检索外部 13 份 `scene_tuner.py` 均无 `force_base`/`_fallback_to_base`，本仓库不移植该档位学习器；`force_base` 的对外语义（系数回 1.0）改由 `src/behavior/fatigue.py` 的 `force_base`/`release_base` 最小等价承担 |
| 18 | T18_8 红线与验收 | 6 | `random.*` 直接调用 | — | — | 现状：`combat_fsm` 11 处 + 其余 5 文件 8 处（`motion_controller` 2、`platform_patrol_fsm` 2、`input_driver` 1、`world_patrol` 1、`ladder_grab_test_runner` 2 行 4 调用）已全部收敛；其中 `input_driver` 的 1 处最终改为执行层常量 + 钳制（不采样），其余 7 处注入 `self._rng`；`app.py` 构造单个 `RandomSource` 下发给运动、战斗（含平台巡逻）、世界巡逻与跳抓测试；AST 复核 0 残留；优先级：P0 已关闭（H10 可进入验收） |
| 18 | T18_9 落地顺序 | 1 | ~~`combat_fsm.py` 的 11 处直接 `random.*` 改为注入 `RandomSource`~~ **已完成**：新建 `src/behavior/random_source.py`（stream/tag/sink + 五元组），`combat_fsm` 11 处全部收敛 | — | — | 依赖：无；验收：已验：同 seed 两轮输出一致、流间隔离、`enabled=False` 六种退化语义、`reseed` 重置；AST 复核 0 残留 |
| 18 | T18_9 落地顺序 | 2 | 新建 `behavior/` 包（`input_humanizer` / `random_source` / `idle` 三件）并扩展五元组 | — | — | **已完成（2026-12-09）**：`random_source`（lognormal + rng_sample）、`input_humanizer`（四采样点）、`idle`（六道拒绝 + 可中断发呆 + 45~60s 清怪冷却 + 受惊僵直 0.2~0.35s）三件均已落地并由 `behavior/__init__.py` 导出；五元组 JSONL 落盘已实现（`JsonlSampleSink`，默认关闭）；`tools/verify_h.py` 提供 H01/H10 两条可执行命令；发呆已接线到两处：`combat_fsm._service_rest_task` 的 idle 分支（60s 节流）与 `platform_patrol_fsm` 的 `dwell_complete` 钩子（180s 节流），共用同一 `IdleController` 与随机源，来怪/急停即时打断；验收 H01 字段对账 + `enabled=False` 全链降级 |
| 18 | T18_9 落地顺序 | 1.5 | （已完成）5 文件 8 处 `random.*` 收敛 + 单一 `RandomSource` 由 `app.py` 下发 | — | — | 依赖：步 1；验收：同 seed 两实例序列一致、流间隔离、`enabled=False` 退化取中点、组件构造与下传检查共 6 项冒烟通过；AST 复核 0 残留 |
| 18 | T18_9 落地顺序 | 3 | ~~`FatigueStateMachine` + 三事件回血~~ **本体与接线已完成（2026-12-09）**：`src/behavior/fatigue.py`（四态 + 两组滞回 + 双入口 + 睡满重置 + idle/offline 确定性回血 + 10Hz 节流），并接入 `combat_fsm`（tick 推进、can_idle 门控、k_dur 缩放停留、k_prob 折算节流） | — | — | 依赖：步 2；验收：本体 12 项 + 接线 8 项自检通过；占比按 18.4.4 复算 RESTING≈4.76%；实机 H10 需跑满 72h 后再判 |
| 18 | T18_9 落地顺序 | 4 | ~~`SessionMemory` / `FailureReflector` + `force_base`~~ **已完成（2026-12-10）**：`src/engine/session_memory.py` 落地前两者（字段契约 + canonical 键 + 10 码阈值 + clean 过滤 + 落盘四道校验）；`force_base` 以**最小等价**落在 `src/behavior/fatigue.py`（`force_base` / `release_base` 把 `k_dur`/`k_prob` 钉回 1.0）——本仓库无 `SceneTuner` 档位学习器，外部工程 13 份 `scene_tuner.py` 也都没有该方法，故不移植 | — | — | 依赖：步 3；验收：已验 33 项（自造码被拒、键互斥、阈值触发、爬绳边 2 / 普通边 3、环境类不评分、脏记录四类全丢、往返一致、force_base 系数归 1 且不改四态/精力） |

# 附录 E 失败码索引

> 共 18 个失败码，来源为 17.5 结构化日志、18.6 失败反射与各章踩坑表的码前缀；`出现章节` 由全库正文检索得到，用于从码反查章节。

| 失败码 | 含义 | 出现章节 | 主题码 |
| :--- | :--- | :--- | :--- |
| CAST_LOCK_OVERLAP | 后摇内又触发攻击 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| CLIMB_OFF | — | 第18章 | T18_6 |
| DIED_RECOVER_FAILED | 死亡复活后定位失败 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| EDGE_JUMP | — | 第18章 | T18_6 |
| EDGE_WALK | — | 第18章 | T18_6 |
| FAIL_CODE_THRESHOLDS | — | 第18章 | T18_6 |
| FRAME_STALE | 画面冻帧 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| INPUT_CHANNEL_FROZEN | 按键通道断开 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| NAV_STUCK_NO_PROGRESS | 卡住不动 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| OVERRIDE_TIMEOUT | 测谎超时 45~60s 未结束 | 第17章、第18章 | T17_16、T17_5、T17_6、T17_7、T18_6 |
| ROPE_APPROACH_TIMEOUT | 跳不到绳 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| ROPE_EDGE_TYPES | — | 第18章 | T18_6 |
| ROPE_GRAB_MISSED | 跨线后没上绳 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| ROPE_TO_PLATFORM | — | 第18章 | T18_6 |
| ROPE_TRANSFER | — | 第18章 | T18_6 |
| TARGET_LOST | — | 第17章、第18章 | T17_16、T18_6 |
| TELEPORT_COLLISION | 瞬移撞墙被弹回 | 第17章、第18章 | T17_16、T17_5、T18_6 |
| WHIFF_EMPTY_SWING | 空挥 | 第17章、第18章 | T17_16、T17_5、T18_6 |

# 附录 F 术语交叉引用

> 术语释义见附录 A；本表补「术语 → 出现章节/主题码」的反向链接，用于从词定位到实现位置（主题码可直接在正文中检索）。

| 术语 | 出现章节 | 主题码（最多 8 个） |
| :--- | :--- | :--- |
| ATK 框 | — | — |
| ActionCoordinator | — | — |
| ActionStatus | — | — |
| BehaviorProfile | 第17章、第18章 | T17_9、T18_2、T18_3、T18_8 |
| Blob | — | — |
| COOLDOWN_SETTLE | 第17章 | T17_6 |
| CanvasGeometry | 第17章 | T17_20 |
| Coordinate(system) | — | — |
| DecisionSnapshot | 第17章 | T17_7 |
| DotTracker | 第17章 | T17_20 |
| FOUNDATION_ONLY | 第17章 | T17_18 |
| FROZEN_SAFE | 第17章 | T17_5、T17_6 |
| FakeWorld + MockInput | 第17章 | T17_5 |
| Foothold | 第1章、第5章、第17章 | CH01_2、CH05、CH05_4、CH05_6、CH05_8、T17_12、T17_14、T17_17 |
| HID Usage ID | 第17章 | T17_6 |
| HID 绝对坐标 | 第16章、第17章 | T16_1、T17_6 |
| Hop | 第16章 | T16_20、T16_9 |
| IdleController | 第17章、第18章 | T17_16、T17_9、T18_2、T18_3、T18_4、T18_5、T18_9 |
| KeyStateGuard | 第17章 | T17_5、T17_6 |
| LKVM v1 | 第11章、第15章 | CH11、CH11_3、CH15_3 |
| MOCK_ONLY | 第17章 | T17_18 |
| MapViewport | 第17章 | T17_20 |
| MinimapCalibration | — | — |
| Muted Lock | 第17章 | T17_4 |
| NDJSON over TCP | — | — |
| NMS | 第4章、第16章、第17章 | CH04_4、T16_13、T16_2、T16_4、T17_15 |
| OVERRIDE_TIMEOUT | 第17章、第18章 | T17_16、T17_5、T17_6、T17_7、T18_6 |
| Party 红条 | — | — |
| PathLatch | 第17章、第18章 | T17_16、T17_20、T18_6 |
| PositionTracker | 第17章 | T17_20 |
| READ_ONLY_FIRST | 第17章 | T17_18 |
| RandomSource | 第17章、第18章 | T17_16、T17_9、T18_2、T18_3、T18_4、T18_8、T18_9 |
| SASH | 第17章 | T17_8 |
| STuck_COUNT | — | — |
| SceneTuner | 第17章、第18章 | T17_10、T17_16、T17_9、T18_2、T18_6、T18_7、T18_8、T18_9 |
| ScrollAwareLocator | — | — |
| ScrollOffset | 第17章 | T17_20 |
| Session Replay | 第17章 | T17_18 |
| TensorRT / DirectML | — | — |
| VLM 脱困兜底 | 第17章 | T17_8 |
| VRLeft/VRRight/VRTop/VRBottom | — | — |
| WINDOW_WORKING_SIZE | 第17章 | T17_19 |
| action_latency | 第17章 | T17_7 |
| canonical_id | 第17章 | T17_18 |
| canvas | 第1章、第2章、第7章、第8章、第13章、第15章、第16章、第17章 | CH01_2、CH02_2、CH07_6、CH08_1、CH08_3、CH08_4、CH08_8、CH13_3 |
| episodic memory | — | — |
| exit_y | 第16章 | T16_15 |
| foothold | 第5章、第8章、第12章、第16章、第17章 | CH05_3、CH08_1、CH08_3、CH08_4、CH08_5、CH08_7、CH08_8、CH12_3 |
| inner_box | 第1章、第2章、第13章、第17章 | CH01_2、CH02、CH02_2、CH02_3、CH02_8、CH13_3、T17_12 |
| ladderRope | 第7章、第8章、第16章、第17章 | CH07_2、CH08_3、CH08_4、T16_18、T17_20 |
| max_drop_dy | 第16章 | T16_15、T16_16 |
| miniMap | 第2章、第5章、第8章、第13章、第14章、第16章、第17章 | CH02_2、CH05_6、CH08_1、CH08_3、CH08_4、CH08_8、CH13_3、CH14_3 |
| mob_dead | 第14章、第16章 | CH14_4、T16_3 |
| obs_lag | 第16章、第17章 | T16_22、T16_7、T17_2、T17_3、T17_5、T17_7 |
| primary 框 | — | — |
| provenance | 第17章 | T17_18 |
| scroll offset | 第17章 | T17_20 |
| subpixel_pos | 第1章 | CH01_2 |
| takeoff_x / land_x | 第16章 | T16_9 |
| wait_interruptible | 第17章、第18章 | T17_16、T18_2 |
| 决策快照环 | 第17章 | T17_7、T17_8 |
| 双清可达 | 第9章、第17章 | CH09_1、T17_13 |
| 四坐标空间 | — | — |
| 小地图卷轴逆解 | — | — |
| 巡逻动作边 | — | — |
| 带 Alpha 掩模匹配 | 第17章 | T17_14 |
| 平台粘性锁 | — | — |
| 延迟预算达标率 | — | — |
| 快照式消费 | 第1章 | CH01、CH01_3 |
| 技术库索引 | 第17章 | T17_15 |
| 攻击新鲜度 | 第17章 | T17_13 |
| 测谎仪透明折射层 | — | — |
| 灾难性遗忘 | 第16章 | T16_3 |
| 符文 Rune | — | — |
| 脚踝探测点 | 第17章 | T17_13 |
| 颜色编码路线 | — | — |
