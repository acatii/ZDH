# 小地图黄点检测逻辑整理

## 一、整体流程

```
屏幕截图 → 裁剪小地图区域 → HSV颜色检测 → 连通域筛选 → 亚像素质心定位
```

**核心文件**: [src/xunlu/minimap_tracker.py](src/xunlu/minimap_tracker.py) - `MinimapTracker` 类

---

## 二、详细步骤

### 1. 截取小地图区域

```python
left, top, right, bottom = self.region   # 小地图在屏幕上的像素范围
minimap_area = frame[top:bottom, left:right]
```

- `region` 默认值: 屏幕右上角 `(screen_w-300, 20, screen_w-40, 180)`
- 可通过 config.yaml 或校准工具自定义

### 2. 转换到 HSV 颜色空间

```python
hsv = cv2.cvtColor(minimap_area, cv2.COLOR_BGR2HSV)
```

HSV 三通道含义:
- **H (Hue)**: 色调，0-180，黄色大约在 20-35
- **S (Saturation)**: 饱和度，0-255，越高颜色越鲜艳
- **V (Value)**: 明度/亮度，0-255，越高越亮

### 3. 颜色范围筛选 (inRange)

**第一轮: 严格黄色** (亮且艳)
```python
strict = cv2.inRange(hsv, 
    lower = [18, 120, 140],   # H≥18, S≥120, V≥140
    upper = [50, 255, 255])   # H≤50
```
- 过滤条件: 色调在黄色区间，饱和度高(颜色鲜艳)，亮度高(很亮)
- 作用: 过滤掉暗云、低饱和UI、非黄色物体

**形态学开运算** (去噪)
```python
strict = cv2.morphologyEx(strict, cv2.MORPH_OPEN, np.ones((3,3), np.uint8))
```
- 先腐蚀再膨胀，去掉孤立的小噪点

### 4. 连通域分析 + 筛选 (_pick 函数)

```python
n, labels, stats, cent = cv2.connectedComponentsWithStats(mask, 8)
```

每个连通域的筛选条件:

| 条件 | 值 | 原因 |
|------|-----|------|
| area < 3 | 排除 | 太小的斑点是噪点 |
| w > 14 或 h > 14 | 排除 | 角色点很小，大块黄云/黄条是干扰 |
| roundness < 0.4 | 排除 | 圆形度 = area/(w*h)，排除不规则形状 |

### 5. 打分选最优

```python
v = mean HSV V通道亮度   # 越亮分越高
s = mean HSV S通道饱和度 # 越艳分越高
roundness = area / (w * h)  # 越圆分越高

score = roundness * (v/255) * (s/255)
```

**最终选择**: score 最高的连通域作为角色黄点

### 6. 亚像素质心定位

```python
dot = (x, y, w, h, cx, cy)  # cx, cy 是连通块质心(亚像素)
dot_x = left + cx  # 转换回屏幕坐标
dot_y = top + cy
```

使用 `cv2.connectedComponentsWithStats` 返回的质心坐标 (centroid)，比外接框中心更精确。

---

## 三、兜底策略

当严格黄色找不到时，用**亮黄色兜底**:

```python
bright = cv2.inRange(hsv, 
    lower = [12, 60, 180],   # H≥12, S≥60, V≥180
    upper = [55, 255, 255])
```

- 条件放宽了饱和度(允许更暗)，但要求亮度更高(V≥180)
- 作用: 角色点偶尔闪烁到暗相时兜底
- **不使用宽松黄色兜底**: 避免黄点漂移到云/UI上去

---

## 四、完整代码流程图

```
find_yellow_dot(frame)
  │
  ├─ 裁剪小地图区域 minimap_area
  │
  ├─ 转 HSV 颜色空间
  │
  ├─ 严格黄色掩膜 (H:18-50, S≥120, V≥140)
  │   └─ 形态学开运算
  │
  ├─ _pick(strict) → 连通域筛选+打分
  │   ├─ 排除面积<3
  │   ├─ 排除宽/高>14
  │   ├─ 排除 roundness<0.4
  │   └─ 选 score 最高的
  │
  ├─ [兜底] 如果没找到:
  │   ├─ 亮黄色掩膜 (H:12-55, S≥60, V≥180)
  │   └─ _pick(bright)
  │
  └─ 返回 (screen_x, screen_y) 或 None
```

---

## 五、坐标转换链路

找到黄点屏幕坐标后，转换为游戏世界坐标:

```
屏幕像素 → 小地图画布像素 → 游戏世界坐标
```

```python
# 1. 屏幕 → 画布 (aspect-fit缩放)
canvas_x = (sx - left - offset_x) / scale
canvas_y = (sy - top - offset_y) / scale

# 2. 画布 → 世界 (线性映射)
world_x = (canvas_x + scroll_offset_x) * scale_x - center_x
world_y = (canvas_y + scroll_offset_y) * scale_y - center_y
```

其中:
- `scale = min(region_w/canvas_w, region_h/canvas_h)` (保持宽高比)
- `scale_x = width / canvas_width` (世界范围 / 画布像素)
- `scroll_offset` 通过模板匹配获取 (小地图滚动时)

---

## 六、相关文件索引

| 文件 | 作用 |
|------|------|
| [src/xunlu/minimap_tracker.py](src/xunlu/minimap_tracker.py) | 黄点检测 + 坐标转换核心 |
| [src/xunlu/models.py](src/xunlu/models.py) | MiniMap 数据结构 + 坐标转换公式 |
| [src/utils/cv_utils.py](src/utils/cv_utils.py) | find_color_center 等视觉工具 |
| [src/vision/minimap.py](src/vision/minimap.py) | 小地图区域裁剪 (旧版预留) |
| [tools/calibrate_minimap.py](tools/calibrate_minimap.py) | 小地图区域校准工具 |
