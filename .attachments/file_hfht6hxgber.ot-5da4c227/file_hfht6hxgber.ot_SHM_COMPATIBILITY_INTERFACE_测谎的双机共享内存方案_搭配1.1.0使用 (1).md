# UnifiedMonitor 共享内存兼容接入规范与开发者 / AI Agent 接口文档（LKVM v1）

> **适用版本**：UnifiedMonitor `v1.1.0+`（完全向后兼容 `v1.0.9` 与早期仅输出 `0/1/2` 的写入端）  
> **配套工具**：随附零 OpenCV 依赖的单文件 Python 写入 SDK 与合规审计 CLI —— [`shm_writer_sdk.py`](./SHM_Writer_SDK/shm_writer_sdk.py)

本文档定义任意采集程序、屏幕捕获工具、上位机或 AI 编程智能体向 **UnifiedMonitor** 实时投喂零撕裂画面的标准共享内存兼容接口。

核心能力：
- **11 种主流未压缩原始像素格式直通**：支持 `YUY2`、`BGR`、`NV12`、`BGRA`、`RGB`、`RGBA`、`UYVY`、`I420`、`NV21`、`YV12`、`YVYU`（涵盖 Windows DXGI/WGC、GDI、USB 采集卡、OBS/FFmpeg、OpenCV、Android scrcpy 等主流链路，**无需写入端先在 CPU 上手动转 BGR**）。
- **零名称硬编码自动发现**：写入端可自由命名共享内存对象，UnifiedMonitor 会主动遍历当前 Windows 桌面会话下全部 `Section`，通过两阶段只读探测自动发现并展示源列表。
- **读端硬件级安全边界**：采用“先映射 64 字节校验头 → 检查边界上限 → 按 `64 + 2 * slot_size` 映射视图”的安全读端模型，严格免疫畸形头导致的 OOM / 越界访问 / 伪造断流攻击。

---

## 0. 给开发者 / AI 智能体的 10 条接入红线

1. **命名规范（同会话、禁止 `Global\`）**：共享内存名必须匹配 `^[A-Za-z0-9_.\-]{1,128}$`（推荐 `<AppName>_<Channel>_v1`）。必须在当前交互用户会话命名空间创建（Python `SharedMemory(name=..., create=True)` 或 Win32 `CreateFileMappingW(..., name)` 默认即如此）；**严禁**添加 `Global\` 前缀，且写入端须与 UnifiedMonitor 以相同 Windows 账号和 UAC 权限运行。
2. **严守读端硬安全上限**：
   - 分辨率：`64 <= width <= 4096`、`64 <= height <= 2160`
   - 单槽容量 `slot_size`：`6,144 B`（6 KiB）~ `67,108,864 B`（64 MiB）
   - 单帧载荷 `data_len`：`<= 35,389,440 B`（即 `4096 × 2160 × 4`，足够 4K 32-bit `BGRA`/`RGBA`）
   - 总映射申请大小：`total_size = 64 + 2 * slot_size`
3. **仅允许 11 种未压缩原始像素格式（禁止压缩流）**：只能写入 `fmt_code ∈ 0..10`，且所有像素必须**自上而下（Top-Down）紧凑无行填充（Stride = Row Bytes）**；**严禁**写入 MJPG、JPEG、PNG、H.264/H.265 等压缩包（参见第 2.4 节）。
4. **DXGI 须去行对齐、GDI 须负高自上而下**：DXGI `Map()` 常见的 `RowPitch > width * bpp`（如 `1366×768 BGRA` 行跨度 `5632`）必须逐行裁掉末尾填充再写入槽位；Win32 `BITMAPINFOHEADER` 若使用正 `biHeight` 会导致画面上下颠倒，请设 `biHeight = -height` 或垂直翻转后再发布。
5. **严格先写像素、屏障后翻页**：每帧必须先将像素写入**非活动槽位 `next_slot = 1 - active_slot`**，执行写内存屏障后再原子覆盖偏移 `0..63` 的 64 字节帧头，使 `active_slot = next_slot` 且 `seq += 1`。
6. **帧头写后至少延迟 2 帧复用槽位**：双缓冲可保证 `seq1` 发布后 `seq1 + 1` 落在另一个槽位，读端通过 `H1 → 拷贝 → H2` 校验实现零撕裂与零拷贝指针暴露。
7. **统一 QPC 单调纳秒时钟填 `timestamp_ns`**：必须使用 `QueryPerformanceCounter` 换算的单调纳秒（Python 对应 `time.perf_counter_ns()`），不可使用 Unix epoch 毫秒或 `GetTickCount()`。
8. **真实 `writer_pid` 与就绪占位头**：创建共享内存后即刻写入 `magic="LKVM", version=1, slot_size=..., seq=0, width=0, height=0, writer_pid=PID`，不要长期留下全零无效头；首帧起递增 `seq = 1, 2, 3...`。
9. **优雅离线清理 `writer_pid = 0`**：正常停止推流或退出时，先把偏移 `48..51` 的 `writer_pid` 写为 `0`（保留最后一帧 `seq`），再关闭映射句柄，UnifiedMonitor 会在 ~200 ms 内立即触发断流弹窗提醒；若进程静止但未退流，建议维持 `< 1.0 s` 心跳间隔（`2.0 s` 无增量判定断流）。
10. **共享内存模式下须使用 `UGP1` 对外加密控制输出**：进入 `shm` 模式时 UnifiedMonitor 会出于安全策略自动阻止本机物理鼠标接管，请配合网页端「安全加密对外输出」从 `UGP1` 管道读取目标坐标并映射给硬件键鼠 / KVM。

---

## 1. 零硬编码自动发现与 Web 控制面契约

UnifiedMonitor 不依赖固定名字。任意合规写入端启动后，可被网页端与 API 自动扫描发现：

### 1.1 自动发现机制（Windows Session Two-Phase Probe）

1. 通过 `ProcessIdToSessionId(GetCurrentProcessId())` 获取当前会话 ID `sid`。
2. 调用 `ntdll!NtOpenDirectoryObject` / `NtQueryDirectoryObject` 只读枚举 `\Sessions\<sid>\BaseNamedObjects`（Session 0 为 `\BaseNamedObjects`）下所有内核类型为 `Section` 且名称合法的对象。
3. **两阶段安全窥探**：先仅 `MapViewOfFile(..., 64)` 映射前 64 字节，经 `VirtualQuery + ReadProcessMemory` 读头并检查 `magic == "LKVM" && version == 1`，避免盲目映射未知进程超大内核对象。
4. 进一步验证 `slot_size`、像素尺寸硬边界、PID 存活状态、写入端可执行文件名（`writer_exe`）、`seq` 活跃度与读取延迟，按 **在线活跃流 → 进程存活流 → 延迟最小** 排序。

### 1.2 Web HTTP 接口契约与响应示例

所有 `/api/*` 请求须携带网页 `<meta name="mxd-api-token">` 对应的请求头 `X-Unified-Token` 与本机 `Host`/`Origin`。

| 方法与路径 | 请求体 / 参数 | 用途 |
| :--- | :--- | :--- |
| `GET /api/shm/list` | 无 | 扫描会话内所有 `LKVM v1` 共享内存源及当前硬上限清单 |
| `POST /api/shm` | `{"action": "discover"}` | 同上（POST 方式刷新扫描） |
| `POST /api/shm` | `{"shm_name": ""}` 或指定名 | 留空/`"auto"` 自动绑定最佳活跃源并校验可读；传名称时定向校验 |
| `POST /api/start` | `{"kind": "shm", "shm_name": ""}` | 启动共享内存实时采集（留空自动选用 `recommended`） |
| `GET /api/status` | 无 | 轮询 `shm_status` 实时健康状态、断流告警 ID、PID 与延迟 |

**示例：`GET /api/shm/list` 响应**

```json
{
  "ok": true,
  "enumeration_supported": true,
  "count": 1,
  "active_count": 1,
  "recommended": "MyCapture_Feed_v1",
  "streams": [
    {
      "ok": true,
      "open": true,
      "active": true,
      "shm_name": "MyCapture_Feed_v1",
      "message": "共享内存已就绪 · 1920×1080 BGRA · 写入端 obs64.exe PID 18420 · 帧 #904",
      "error": null,
      "info": {
        "version": 1,
        "slot_size": 16777216,
        "mapping_size": 33558528,
        "width": 1920,
        "height": 1080,
        "fmt": "BGRA",
        "fmt_code": 3,
        "data_len": 8294400,
        "seq": 904,
        "age_ms": 2.41,
        "writer_pid": 18420,
        "writer_exe": "obs64.exe",
        "alive": true,
        "bounds_ok": true,
        "bounds_error": null
      }
    }
  ],
  "limits": {
    "min_width": 64,
    "max_width": 4096,
    "min_height": 64,
    "max_height": 2160,
    "min_slot_size": 6144,
    "max_slot_size": 67108864,
    "max_payload_bytes": 35389440,
    "supported_formats": [
      {"code": 0, "name": "YUY2", "layout": "422"},
      {"code": 1, "name": "BGR", "layout": "24bpp"},
      {"code": 2, "name": "NV12", "layout": "420"},
      {"code": 3, "name": "BGRA", "layout": "32bpp"},
      {"code": 4, "name": "RGB", "layout": "24bpp"},
      {"code": 5, "name": "RGBA", "layout": "32bpp"},
      {"code": 6, "name": "UYVY", "layout": "422"},
      {"code": 7, "name": "I420", "layout": "420"},
      {"code": 8, "name": "NV21", "layout": "420"},
      {"code": 9, "name": "YV12", "layout": "420"},
      {"code": 10, "name": "YVYU", "layout": "422"}
    ]
  }
}
```

**示例：`GET /api/status` 中 `shm_status` 子对象**

```json
{
  "active": true,
  "shm_name": "MyCapture_Feed_v1",
  "stalled": false,
  "alert_id": 0,
  "alert_message": null,
  "silence_sec": 0.0,
  "last_seq": 905,
  "writer_pid": 18420,
  "writer_exe": "obs64.exe",
  "resolution": "1920×1080",
  "pixel_format": "BGRA",
  "latency_ms": 2.35
}
```

---

## 2. 二进制内存布局与 11 种原始像素格式规范

### 2.1 分段布局（`total_size = 64 + 2 * slot_size`）

```text
Offset (Byte)
0                                 64                        64 + slot_size             64 + 2 * slot_size
├─────────────────────────────────┼─────────────────────────┼──────────────────────────┤
│      64-byte Frame Header       │         Slot 0          │          Slot 1          │
│     (<4sIIIIIIIQQI12x)          │  [0 .. data_len) valid  │  [0 .. data_len) valid   │
└─────────────────────────────────┴─────────────────────────┴──────────────────────────┘
```

- **Slot 0 起始偏移**：`64`
- **Slot 1 起始偏移**：`64 + slot_size`
- Windows 内核会按 4096 B 页边界向上取整实际映射大小，读端判断容量的唯一合法不等式为 `mapping_size >= 64 + 2 * slot_size`。

### 2.2 64 字节小端序帧头定义（`<4sIIIIIIIQQI12x`）

| 偏移 | 长度 | Python `struct` | C / C++ 类型 | 字段 | 约束与语义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `0..3` | 4 B | `4s` | `char[4]` | `magic` | 固定 ASCII `"LKVM"` (`0x4C 0x4B 0x56 0x4D`) |
| `4..7` | 4 B | `I` | `uint32_t` | `version` | 固定 `1` |
| `8..11` | 4 B | `I` | `uint32_t` | `slot_size` | 单槽容量字节数，`6144 <= slot_size <= 67108864` |
| `12..15` | 4 B | `I` | `uint32_t` | `active_slot` | 最新完整帧槽位索引，仅 `0` 或 `1` |
| `16..19` | 4 B | `I` | `uint32_t` | `width` | 画面宽度 `64..4096`（首帧前填 `0`） |
| `20..23` | 4 B | `I` | `uint32_t` | `height` | 画面高度 `64..2160`（首帧前填 `0`） |
| `24..27` | 4 B | `I` | `uint32_t` | `fmt_code` | 未压缩格式编码 `0..10`（见下表） |
| `28..31` | 4 B | `I` | `uint32_t` | `data_len` | 严格等于 `expected_len(fmt_code, width, height)` 且 `<= min(slot_size, 35389440)` |
| `32..39` | 8 B | `Q` | `uint64_t` | `seq` | 单调递增帧序号（`1, 2, ...`；`0` 表示尚未出首帧） |
| `40..47` | 8 B | `Q` | `uint64_t` | `timestamp_ns` | 发布时刻 `QPC` 单调纳秒 |
| `48..51` | 4 B | `I` | `uint32_t` | `writer_pid` | 写入进程真实 PID；正常关闭写 `0` |
| `52..63` | 12 B | `12x` | `uint8_t[12]` | `reserved` | 全填 `0` |

### 2.3 全部 11 种受支持的未压缩像素格式对照表

所有格式均要求 **自上而下（Top-Down）扫描、紧密排列（Stride = Row Bytes）**：

| `fmt_code` | 规范名 | 常见别名 | 布局与通道说明 | `expected_len` | 奇偶限制 | 1080p 大小 | 4K (3840×2160) | 读端 OpenCV 解码 |
| :---: | :--- | :--- | :--- | :--- | :--- | :---: | :---: | :--- |
| `0` | `YUY2` | `YUYV`, `YUNV` | 4:2:2 打包 `[Y0, U0, Y1, V0]` | `w * h * 2` | `w` 偶 | `4,147,200 B` | `16,588,800 B` | `COLOR_YUV2BGR_YUY2` |
| `1` | `BGR` | `BGR24` | 24-bit 打包 `[B, G, R]` | `w * h * 3` | 无 | `6,220,800 B` | `24,883,200 B` | 原生 3 通道零转换 |
| `2` | `NV12` | — | 4:2:0 半平面 `Y(w*h) + 交织UV(w*h/2)` | `(w * h * 3) // 2` | `w, h` 均偶 | `3,110,400 B` | `12,441,600 B` | `COLOR_YUV2BGR_NV12` |
| `3` | `BGRA` | `BGRX`, `BGR32`, `ARGB` 小端 32bpp | 32-bit 打包 `[B, G, R, A/X]` | `w * h * 4` | 无 | `8,294,400 B` | `33,177,600 B` | `COLOR_BGRA2BGR` |
| `4` | `RGB` | `RGB24` | 24-bit 打包 `[R, G, B]` | `w * h * 3` | 无 | `6,220,800 B` | `24,883,200 B` | `COLOR_RGB2BGR` |
| `5` | `RGBA` | `RGBX`, `RGB32` | 32-bit 打包 `[R, G, B, A/X]` | `w * h * 4` | 无 | `8,294,400 B` | `33,177,600 B` | `COLOR_RGBA2BGR` |
| `6` | `UYVY` | `HDYC`, `2vuy`, `Y422` | 4:2:2 打包 `[U0, Y0, V0, Y1]` | `w * h * 2` | `w` 偶 | `4,147,200 B` | `16,588,800 B` | `COLOR_YUV2BGR_UYVY` |
| `7` | `I420` | `YU12`, `IYUV`, `YUV420P` | 4:2:0 三平面 `Y + U(w/2*h/2) + V` | `(w * h * 3) // 2` | `w, h` 均偶 | `3,110,400 B` | `12,441,600 B` | `COLOR_YUV2BGR_I420` |
| `8` | `NV21` | — | 4:2:0 半平面 `Y(w*h) + 交织VU(w*h/2)` | `(w * h * 3) // 2` | `w, h` 均偶 | `3,110,400 B` | `12,441,600 B` | `COLOR_YUV2BGR_NV21` |
| `9` | `YV12` | — | 4:2:0 三平面 `Y + V(w/2*h/2) + U` | `(w * h * 3) // 2` | `w, h` 均偶 | `3,110,400 B` | `12,441,600 B` | `COLOR_YUV2BGR_YV12` |
| `10` | `YVYU` | — | 4:2:2 打包 `[Y0, V0, Y1, U0]` | `w * h * 2` | `w` 偶 | `4,147,200 B` | `16,588,800 B` | `COLOR_YUV2BGR_YVYU` |

> **推荐 `slot_size` 选型**：
> - `<= 1440p` 全格式或 `4K BGR/YUY2/NV12/I420`：推荐 `slot_size = 16 MiB` (`16,777,216 B`，向后兼容绝大多数读端；`4K BGR` 为 `24.88 MB`，如需输出 `4K BGR` 请至少设 `28 MiB`)。
> - `4K BGRA / RGBA (3840×2160` 或 `4096×2160)`：需将 `slot_size` 设为 `36 MiB` ~ `48 MiB`（`<= 64 MiB` 上限）。

### 2.4 场景选型指南与常见深坑避让

| 写入端采集来源 | 最佳直通格式 | 原因 |
| :--- | :---: | :--- |
| Windows DXGI Desktop Duplication / WGC / GDI / `mss` | `BGRA (3)` | 原生即是小端 `[B,G,R,A]`，写端去 `RowPitch` 后直接写即可，零色域转换开销 |
| USB 3.0 HDMI 采集卡（MSMF / DirectShow） | `YUY2 (0)` / `NV12 (2)` / `BGR (1)` | 与硬件驱动原始输出对齐；切勿把 `MJPG` 压缩流直接写进 SHM |
| DeckLink / Blackmagic 专业采集卡 / SDI | `UYVY (6)` / `BGRA (3)` | DeckLink `bmdFormat8BitYUV` 即是 `UYVY` |
| OpenCV `cv2.VideoCapture` / 视觉脚本 | `BGR (1)` | 零转换直通（`cv::Mat` 本身即 `[B,G,R]` 紧凑数组） |
| Electron / Chromium / Qt / Skia 离屏画布 | `RGBA (5)` 或 `BGRA (3)` | 与 Canvas/GPU 回读字节序一致，无须 R/B 对调 |
| FFmpeg / OBS / WebRTC / scrcpy 解码输出 | `NV12 (2)` / `I420 (7)` / `NV21 (8)` | 硬解默认半平面 / `YUV420P` 带宽最低（1080p 仅 3.11 MB） |

- **为什么禁止 MJPG / H.264 等压缩流？**：每帧字节长度不固定、需要有状态帧间参考或复杂多媒体解码器，存在攻击面且无法通过固定数学公式做硬长度校验；请务必在写入端解码为上述 11 种未压缩格式之一后发布。
- **BT.601 Studio Range 对齐**：全部 7 种 YUV 格式由读端按 BT.601 Studio Range 解码（实测与 GPU Shader 平均像素差 `~0.13/255`）。

---

## 3. 读端安全硬上限与违限处置规范

UnifiedMonitor 在读端强制执行两阶段映射与严格边界防护：

| 安全校验项 | 强制合法范围 / 条件 | 越界或违限时的读端行为 |
| :--- | :--- | :--- |
| **内核打开权限** | `FILE_MAP_READ` 只读打开 | 永不创建、写入或 `unlink()` 共享内存 |
| **两阶段头窥探** | Phase 1 仅 `MapViewOfFile(64 B)` + `VirtualQuery + ReadProcessMemory` | 非 `LKVM v1` 立即抛 `ShmProtocolError`，绝不映射大视图 |
| **`slot_size` 边界** | `6,144 B <= slot_size <= 67,108,864 B` (64 MiB) | 在映射槽位之前直接抛 `ShmBoundsError`，零 OOM 风险 |
| **映射视图总容量** | `mapping_size >= 64 + 2 * slot_size` | 拒绝映射并报错 `ShmProtocolError` |
| **画面分辨率边界** | `64 <= width <= 4096` 且 `64 <= height <= 2160` | 探测/扫描返回 `bounds_ok=false`；运行中立即停流保护 |
| **格式与精确长度** | `fmt_code ∈ 0..10` 且 `data_len == expected_len <= min(slot_size, 35,389,440)` | 丢弃异常帧并触发参数越界告警 |
| **零指针泄露隔离** | 检查 `0 <= offset` 且 `offset + len <= mapping_size` 后拷贝进读端自有内存 | 绝不把共享内存内部视图指针直接传给推理或渲染管线 |
| **写端心跳与存活** | `writer_pid != 0`、进程存活、静默时间 `< 2.0 s` | 超限立即弹窗告警，置 `writer_stalled=true`，自动锁定控鼠输出 |

---

## 4. 无锁并发状态机与生命周期处理

### 4.1 写端 4 步发布顺序

```text
Step 1: next_slot = 1 - active_slot
Step 2: memcpy(slot[next_slot], raw_frame_bytes, data_len)   // 先完整写非活动槽
Step 3: memory_release_barrier()                             // 防 CPU / 编译器乱序
Step 4: memcpy(header, new_header_64B, 64)                   // active_slot=next_slot, seq+=1, QPC ts_ns
```

### 4.2 读端防撕裂 提交判据（6 步状态机）

读端读取前保存帧头副本 `H1`，拷贝槽位像素进私有内存后再次读取帧头副本 `H2`，满足以下二选一才提交帧：
- **情况 A**：`H2[0..47] == H1[0..47]`（静止未切换；允许期间 `writer_pid` 清零）
- **情况 B**：拷贝期间写端刚好推进了整 1 帧进入另一槽位且几何格式完全未变（`seq2 == seq1 + 1 && slot2 == 1 - slot1 && slot_size/w/h/fmt/data_len 均相等`）。  
其他任何情况（如一次跳过 ≥ 2 帧或分辨率切换瞬间）立刻丢弃本轮拷贝并在内层快速重试。

### 4.3 运行期动态切换与重连

- **切分辨率 / 切格式**：只要新帧 `expected_len <= slot_size`，无需重建共享内存对象，直接写 `next_slot` 并更新帧头里的 `(width, height, fmt_code, data_len)` 即可。
- **重建写入端（`seq` 从 1 重新计数）**：当所有句柄关闭后写入端重启时，读端发现 `seq < last_seq` 会自动归零 `last_seq = 0` 并立即恢复追帧。

---

## 5. 坐标映射与 `UGP1` 安全加密控鼠对接

共享内存模式下 UnifiedMonitor 仅获取纯像素矩阵而不掌控目标窗口物理坐标：
1. 服务端默认禁止本机直控鼠标（拦截理由 `shm_requires_external_ipc`）。
2. 请在网页端卡片 3 切换为 **「🛡️ 安全加密对外输出 (接收端)」**，使您的外部上位机通过 `UGP1` 加密命名管道接收实时坐标。
3. 在 `shm` 模式下，`UGP1` 解密后的 JSON 控制帧关键字段：
   - `source_kind` = `"shm"`
   - `client_rect` = `[0, 0, frame_width, frame_height]`
   - `client_point` = `[cx, cy]`（算法经贝塞尔平滑后的目标像素坐标）
   - `action` = `"MOVE"` / `"CLICK"` / `"NONE"`，`action_id` 为点击去重单调序号
4. **转为硬件 HID / PiKVM 绝对坐标（`-32768 .. 32767`）**：

   ```python
   def frame_pixel_to_pikvm_abs(x: float, y: float, width: int, height: int) -> tuple[int, int]:
       nx = max(0.0, min(1.0, (float(x) + 0.5) / float(width)))
       ny = max(0.0, min(1.0, (float(y) + 0.5) / float(height)))
       ax = max(-32768, min(32767, round(nx * 65535.0) - 32768))
       ay = max(-32768, min(32767, round(ny * 65535.0) - 32768))
       return int(ax), int(ay)
   ```

   > 若外挂采集程序裁切过屏幕区域，请尽量投喂**未经缩放的原始全屏帧**，或由上位机还原裁切偏移与缩放比后再发送 HID 坐标。

---

## 6. 多语言可直接编译的写入端参考实现

### 6.1 Python（使用 `UnifiedShmWriter` SDK — 支持 DXGI `RowPitch` 去填充）

```python
import numpy as np
from shm_writer_sdk import FMT_BGRA, UnifiedShmWriter

# 任意自定义名称，UnifiedMonitor 会自动扫描发现
with UnifiedShmWriter(name="MyAgentCapture_v1", slot_size=16 * 1024 * 1024) as writer:
    # 场景 A：直接发布紧密排列的 BGRA / BGR / RGB / YUY2 / NV12 / I420 等数组
    bgra = np.zeros((1080, 1920, 4), dtype=np.uint8)
    writer.publish_bgra(bgra)

    # 场景 B：DXGI Desktop Duplication 带对齐填充 row_pitch 时，一行去填充并发布
    # writer.publish_packed_strided(FMT_BGRA, width=1366, height=768, frame_bytes=dxgi_ptr, row_pitch=5632)
```

### 6.2 Python（~40 行零依赖纯标准库精简版 — 适合 AI Agent 直接嵌入）

```python
from multiprocessing.shared_memory import SharedMemory
import os, struct, time

HDR = struct.Struct("<4sIIIIIIIQQI12x")
SLOT_SIZE = 16 * 1024 * 1024  # 16 MiB (4K BGRA/RGBA 请设 >= 36*1024*1024, 上限 64 MiB)

shm = SharedMemory(name="ThirdPartyCap_v1", create=True, size=64 + 2 * SLOT_SIZE)
pid, seq, active_slot = os.getpid(), 0, 1
HDR.pack_into(shm.buf, 0, b"LKVM", 1, SLOT_SIZE, 0, 0, 0, 1, 0, 0, 0, pid)

def publish_frame(fmt_code: int, width: int, height: int, tight_bytes: bytes) -> int:
    global seq, active_slot
    next_slot = 1 - active_slot
    off = 64 + next_slot * SLOT_SIZE
    shm.buf[off : off + len(tight_bytes)] = tight_bytes
    seq += 1
    HDR.pack_into(
        shm.buf, 0, b"LKVM", 1, SLOT_SIZE, next_slot,
        width, height, fmt_code, len(tight_bytes), seq, time.perf_counter_ns(), pid
    )
    active_slot = next_slot
    return seq

def close_writer() -> None:
    struct.pack_into("<I", shm.buf, 48, 0)  # writer_pid = 0
    shm.close()
```

### 6.3 C++17（完整可编译 Win32 RAII 类，支持 4K + `RowPitch` 去填充 + 防溢出 QPC）

```cpp
#include <windows.h>
#include <atomic>
#include <cstdint>
#include <cstring>
#include <string>

#pragma pack(push, 1)
struct LkvmHeader {
    char     magic[4];      // "LKVM"
    uint32_t version;       // 1
    uint32_t slot_size;     // 6144 .. 67108864
    uint32_t active_slot;   // 0 or 1
    uint32_t width;         // 64 .. 4096
    uint32_t height;        // 64 .. 2160
    uint32_t fmt_code;      // 0..10 (e.g. 0=YUY2, 1=BGR, 2=NV12, 3=BGRA, 7=I420...)
    uint32_t data_len;      // exact tight byte length
    uint64_t seq;           // monotonic 1, 2, 3...
    uint64_t timestamp_ns;  // QPC monotonic nanoseconds
    uint32_t writer_pid;    // GetCurrentProcessId(), 0 on clean close
    uint8_t  reserved[12];  // 0
};
#pragma pack(pop)
static_assert(sizeof(LkvmHeader) == 64, "LkvmHeader must be 64 bytes");

class LkvmWriter {
public:
    static inline uint64_t qpc_ns() noexcept {
        static LARGE_INTEGER freq = []() { LARGE_INTEGER f; QueryPerformanceFrequency(&f); return f; }();
        LARGE_INTEGER now;
        QueryPerformanceCounter(&now);
        const uint64_t f = static_cast<uint64_t>(freq.QuadPart);
        const uint64_t t = static_cast<uint64_t>(now.QuadPart);
        // Overflow-safe ns conversion matching Python time.perf_counter_ns()
        return (t / f) * 1000000000ULL + ((t % f) * 1000000000ULL) / f;
    }

    LkvmWriter(const std::wstring& name, uint32_t slot_size = 16u * 1024u * 1024u)
        : slot_size_(slot_size), pid_(GetCurrentProcessId()) {
        const uint64_t total = 64ULL + 2ULL * static_cast<uint64_t>(slot_size_);
        h_map_ = CreateFileMappingW(
            INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
            static_cast<DWORD>(total >> 32), static_cast<DWORD>(total & 0xFFFFFFFFULL),
            name.c_str()
        );
        if (h_map_) {
            base_ = static_cast<uint8_t*>(MapViewOfFile(h_map_, FILE_MAP_ALL_ACCESS, 0, 0, static_cast<SIZE_T>(total)));
        }
        if (base_) {
            std::memset(&hdr_, 0, sizeof(hdr_));
            std::memcpy(hdr_.magic, "LKVM", 4);
            hdr_.version = 1;
            hdr_.slot_size = slot_size_;
            hdr_.writer_pid = pid_;
            std::memcpy(base_, &hdr_, sizeof(hdr_));
        }
    }

    ~LkvmWriter() { Close(); }
    LkvmWriter(const LkvmWriter&) = delete;
    LkvmWriter& operator=(const LkvmWriter&) = delete;

    bool IsOpen() const noexcept { return base_ != nullptr; }

    // For packed formats (0,1,3,4,5,6,10) with optional DXGI row_pitch stripping; pass row_pitch=0 if tight.
    bool PublishFrame(uint32_t fmt_code, uint32_t w, uint32_t h, const uint8_t* src, uint32_t data_len, uint32_t row_pitch = 0, uint32_t tight_row_bytes = 0) noexcept {
        if (!base_ || !src || data_len == 0 || data_len > slot_size_) return false;
        const uint32_t next_slot = 1u - active_slot_;
        uint8_t* dst = base_ + 64ULL + static_cast<size_t>(next_slot) * slot_size_;

        if (row_pitch > 0 && tight_row_bytes > 0 && row_pitch != tight_row_bytes) {
            if (row_pitch < tight_row_bytes || static_cast<uint64_t>(tight_row_bytes) * h != data_len) return false;
            for (uint32_t r = 0; r < h; ++r) {
                std::memcpy(dst + static_cast<size_t>(r) * tight_row_bytes, src + static_cast<size_t>(r) * row_pitch, tight_row_bytes);
            }
        } else {
            std::memcpy(dst, src, data_len);
        }

        std::atomic_thread_fence(std::memory_order_release);

        hdr_.active_slot = next_slot;
        hdr_.width = w;
        hdr_.height = h;
        hdr_.fmt_code = fmt_code;
        hdr_.data_len = data_len;
        hdr_.seq += 1ULL;
        hdr_.timestamp_ns = qpc_ns();
        hdr_.writer_pid = pid_;
        std::memcpy(base_, &hdr_, sizeof(hdr_));

        active_slot_ = next_slot;
        return true;
    }

    void Close() noexcept {
        if (base_) {
            reinterpret_cast<volatile LkvmHeader*>(base_)->writer_pid = 0;
            std::atomic_thread_fence(std::memory_order_release);
            UnmapViewOfFile(base_);
            base_ = nullptr;
        }
        if (h_map_) {
            CloseHandle(h_map_);
            h_map_ = nullptr;
        }
    }

private:
    HANDLE h_map_{nullptr};
    uint8_t* base_{nullptr};
    uint32_t slot_size_{0};
    uint32_t pid_{0};
    uint32_t active_slot_{1};
    LkvmHeader hdr_{};
};
```

### 6.4 C# / .NET（完整 `LkvmWriter : IDisposable` 类）

```csharp
using System;
using System.Diagnostics;
using System.IO.MemoryMappedFiles;
using System.Runtime.InteropServices;
using System.Threading;

[StructLayout(LayoutKind.Sequential, Pack = 1, Size = 64)]
public struct LkvmHeader {
    public uint Magic;        // 0x4D564B4C ("LKVM" little-endian)
    public uint Version;      // 1
    public uint SlotSize;
    public uint ActiveSlot;
    public uint Width;
    public uint Height;
    public uint FmtCode;      // 0..10
    public uint DataLen;
    public ulong Seq;
    public ulong TimestampNs;
    public uint WriterPid;    // 0 on Dispose
    private ulong _pad1;
    private uint _pad2;
}

public sealed class LkvmWriter : IDisposable {
    private readonly uint _slotSize;
    private readonly uint _pid = (uint)Environment.ProcessId;
    private MemoryMappedFile? _mmf;
    private MemoryMappedViewAccessor? _view;
    private uint _activeSlot = 1;
    private LkvmHeader _hdr;

    public LkvmWriter(string shmName, uint slotSize = 16 * 1024 * 1024) {
        _slotSize = slotSize;
        long total = 64L + 2L * _slotSize;
        _mmf = MemoryMappedFile.CreateOrOpen(shmName, total);
        _view = _mmf.CreateViewAccessor(0, total);
        _hdr = new LkvmHeader {
            Magic = 0x4D564B4Cu, Version = 1u, SlotSize = _slotSize, WriterPid = _pid
        };
        _view.Write(0, ref _hdr);
    }

    private static ulong QpcNs() {
        long t = Stopwatch.GetTimestamp(), f = Stopwatch.Frequency;
        return (ulong)(t / f) * 1_000_000_000UL + (ulong)(((t % f) * 1_000_000_000L) / f);
    }

    public bool Publish(uint fmtCode, uint width, uint height, byte[] tightBytes) {
        if (_view == null || tightBytes.Length <= 0 || tightBytes.Length > _slotSize) return false;
        uint nextSlot = 1u - _activeSlot;
        long offset = 64L + nextSlot * (long)_slotSize;
        _view.WriteArray(offset, tightBytes, 0, tightBytes.Length);
        Thread.MemoryBarrier();
        _hdr.ActiveSlot = nextSlot;
        _hdr.Width = width;
        _hdr.Height = height;
        _hdr.FmtCode = fmtCode;
        _hdr.DataLen = (uint)tightBytes.Length;
        _hdr.Seq += 1UL;
        _hdr.TimestampNs = QpcNs();
        _hdr.WriterPid = _pid;
        _view.Write(0, ref _hdr);
        _activeSlot = nextSlot;
        return true;
    }

    public void Dispose() {
        if (_view != null) {
            _hdr.WriterPid = 0;
            _view.Write(0, ref _hdr);
            _view.Dispose();
            _view = null;
        }
        _mmf?.Dispose();
        _mmf = null;
    }
}
```

---

## 7. 一键自检命令与常见故障排查矩阵

### 7.1 一键命令行自检（无需启动主程序即可联调）

```powershell
# 1. 自动扫描当前桌面会话中全部活跃 LKVM v1 共享内存源
python SHM_Writer_SDK/shm_writer_sdk.py --scan --json

# 2. 启动任意自定义格式/名称的合规模拟写入流（支持 YUY2/BGR/NV12/BGRA/RGB/RGBA/UYVY/I420/NV21/YV12/YVYU）
python SHM_Writer_SDK/shm_writer_sdk.py --demo --name MyCustomFeed_01 --width 1920 --height 1080 --fmt BGRA --fps 60

# 3. 对第三方写入端执行 8 项协议合规与防撕裂压测审计（返回码 0 为全通过）
python SHM_Writer_SDK/shm_writer_sdk.py --check MyCustomFeed_01
```

### 7.2 常见问题排查速查表

| 报错或画面异常现象 | 根因定位 | 解决方案 |
| :--- | :--- | :--- |
| **`PermissionError` / `ERROR_ACCESS_DENIED (5)`** | UAC 权限不匹配，或加了 `Global\` 前缀 | 确保写入端与 UnifiedMonitor 均在当前用户同权限下运行，且共享内存名不带 `Global\` |
| **`ShmBoundsError`（容量/分辨率越界）** | `slot_size < 6144` 或 `> 64 MiB`，或分辨率超出 `64..4096 × 64..2160` | 将 `slot_size` 设在 `6144 .. 67108864`，并保证单帧 `data_len <= 35389440` |
| **画面倾斜、条纹撕裂斜切** | 直接把带 DXGI/GDI 行对齐字节填充的缓冲区写入槽位 | 按行裁掉末尾填充字节（确保 `stride == width * bpp`），或调用 `writer.publish_packed_strided(...)` |
| **画面上下倒置** | GDI `BITMAPINFOHEADER` 使用了正 `biHeight`（Bottom-Up DIB） | 把 `biHeight` 改为 `-height` 或在写端垂直翻转后再写入 |
| **红蓝颜色互换（人物偏蓝）** | `BGRA/RGB/RGBA` 与 `fmt_code` 对错号，或 YUV 误填 `NV12/NV21`、`I420/YV12` | 对照第 2.3 节检查字节顺序：`BGRA=3`、`RGB=4`、`RGBA=5`、`NV12=2`、`I420=7`、`NV21=8`、`YV12=9` |
| **`data_len` 与理论长度不匹配** | 写入端误传了 MJPG 等压缩帧，或 YUV422 奇宽 / YUV420 奇高 | 必须传 11 种未压缩格式之一，且注意 4:2:2 要求宽偶数、4:2:0 要求宽高均为偶数 |
| **频繁弹出「共享内存停止写入告警」** | 写入静止桌面时停止发帧 > 2.0s，或 `writer_pid` 填错/进程退出 | 即使画面未变化，请以 >= 2 fps 周期重写心跳帧并递增 `seq`；填入真实 `PID` |
