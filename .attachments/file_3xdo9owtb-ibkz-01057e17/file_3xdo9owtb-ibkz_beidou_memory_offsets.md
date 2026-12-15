# 北斗（`BeiDou.exe`）内存基地址与只读数据结构详表

> **目标客户端**：`BeiDou.exe`（CMS v079 / GMS v83，32 位 x86，默认镜像基址 `0x00400000`，指针宽度 `4` 字节）  
> **数据来源**：均整理自已实机验证通过的 [mem_audit_agent.py](file:///e:/mxdGemini3.8/mxd_kvm_bot/tools/mem_audit_agent.py#L49-L83)、[mem_audit_client.py](file:///e:/mxdGemini3.8/mxd_kvm_bot/tools/mem_audit_client.py#L244-L454) 与 [MEMORY_AUDIT_HANDOFF.md](file:///e:/mxdGemini3.8/mxd_kvm_bot/MEMORY_AUDIT_HANDOFF.md#L142-L169)。  
> **使用范围**：仅用于只读审计与状态观测（`OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION)` + `ReadProcessMemory`）。

---

## 1. 三大核心静态基地址总表

> [!NOTE]
> 以下均为相对于模块基址 `BeiDou.exe` 的静态 RVA；在无 ASLR 场景下模块基址固定为 `0x00400000`，重启游戏、换图或小退后指针链保持稳定，无需重新扫描。

| 单例对象 | 模块相对偏移 (RVA) | 十进制偏移 | 默认虚拟地址 (Base=`0x00400000`) | 用途 |
| :--- | :--- | :---: | :--- | :--- |
| **`TSingleton<CWvsContext>`** | `BeiDou.exe + 0x7E7918` | `8288536` | `0x00BE7918` | 角色属性（HP/MP/MaxHP/MaxMP、等级、职业、经验、地图 ID、角色名） |
| **`TSingleton<CUserLocal>`** | `BeiDou.exe + 0x7EBF98` | `8306584` | `0x00BEBF98` | 本地角色实时世界坐标 `(x, y)`、朝向与动作态 `m_nMoveAction` |
| **`TSingleton<CMobPool>`** | `BeiDou.exe + 0x7EBFA4` | `8306596` | `0x00BEBFA4` | 当前地图存活怪物链表 `ZList<ZRef<CMob>>`（全图怪物坐标、UID、模板、血量百分比） |

---

## 2. 指针链路总览图

```mermaid
flowchart LR
    BASE["BeiDou.exe (0x00400000)"]

    BASE -->|"+0x7EBF98"| UL["CUserLocal*"]
    UL -->|"+0x0570"| ACT["m_nMoveAction (int32)"]
    UL -->|"+0x116C / +0x1170"| POS["脚底坐标 x / y (int32)"]

    BASE -->|"+0x7E7918"| CTX["CWvsContext*"]
    CTX -->|"+0x211C / +0x2128"| BSTAT["m_basicStat MaxHP / MaxMP (ztl_i32_rotl5)"]
    CTX -->|"+0x20B8"| CD["CharacterData*"]
    CD -->|"+0x04/+0x33/+0x39/+0x61/+0x71/+0x91/+0xD1"| CDATTR["角色名/等级/职业/HP/MP/EXP/MapID"]

    BASE -->|"+0x7EBFA4"| POOL["CMobPool*"]
    POOL -->|"+0x24"| MCNT["mob_count (int32)"]
    POOL -->|"+0x28 (-0x10)"| NODE["ZList Node Header"]
    NODE -->|"+0x04"| NODE
    NODE -->|"+0x14"| MOB["CMob*"]
    MOB -->|"+0x17C/+0x510/+0x514/+0x520"| MOBATTR["uid / x / y / hp_pct"]
    MOB -->|"+0x188"| TMPL["CMobTemplate*"]
    TMPL -->|"+0x0C/+0x70/+0x7C"| TMPLATTR["template_id / level / max_hp"]
```

---

## 3. 各结构字段偏移明细

### 3.1 `TSingleton<CUserLocal>`（`[BeiDou.exe + 0x7EBF98]`）

先解引用 `ul_ptr = *(uint32*)(BeiDou.exe + 0x7EBF98)`：

| 字段 | 相对 `ul_ptr` 偏移 | 指针链表示 | 数据类型 | 字节数 | 说明 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `m_nMoveAction` | `+0x0570` | `[BeiDou.exe + 0x7EBF98] + 0x570` | `int32` | 4 | 角色动作与朝向：`bit 0 == 1` 为 `"left"`，`bit 0 == 0` 为 `"right"` |
| 角色脚底 `x` | `+0x116C` | `[BeiDou.exe + 0x7EBF98] + 0x116C` | `int32` | 4 | 精确脚底 foothold 世界坐标 X（整数像素） |
| 角色脚底 `y` | `+0x1170` | `[BeiDou.exe + 0x7EBF98] + 0x1170` | `int32` | 4 | 精确脚底 foothold 世界坐标 Y（站在平台上时即为平台面 `y`） |

**常见 `m_nMoveAction` 动作值参考**：

| `move_action` 值 | 朝向 (`bit 0`) | 对应状态 |
| :---: | :---: | :--- |
| `2` / `3` | 右 / 左 | 地面行走 |
| `4` / `5` | 右 / 左 | 地面站立（静止） |
| `6` / `7` | 右 / 左 | 跳跃 / 浮空 |
| `10` / `11` | 右 / 左 | 下趴（Prone） |
| `>= 16`（如 `16` / `17`） | 右 / 左 | 挂绳 / 爬梯（客户端高位动作态） |

---

### 3.2 `TSingleton<CWvsContext>`（`[BeiDou.exe + 0x7E7918]`）

先解引用 `ctx_ptr = *(uint32*)(BeiDou.exe + 0x7E7918)`：

#### A. 直接挂在 `CWvsContext` 下的面板上限（含装备加成）

| 字段 | 相对 `ctx_ptr` 偏移 | 指针链表示 | 编码类型 | 字节数 | 说明 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `m_basicStat.nMaxHP` | `+0x211C` | `[BeiDou.exe + 0x7E7918] + 0x211C` | `ztl_i32_rotl5` | 12 | 含装备/Buff 的真实最大 HP（推荐优先读取） |
| `m_basicStat.nMaxMP` | `+0x2128` | `[BeiDou.exe + 0x7E7918] + 0x2128` | `ztl_i32_rotl5` | 12 | 含装备/Buff 的真实最大 MP（推荐优先读取） |
| `CharacterData*` | `+0x20B8` | `*(uint32*)(ctx_ptr + 0x20B8)` | `uint32` | 4 | 指向角色详细数据结构 `cd_ptr` |

#### B. `CharacterData`（`cd_ptr = *(uint32*)(ctx_ptr + 0x20B8)`）

> [!IMPORTANT]
> `CharacterData` 内多个字段为 **1 字节未对齐偏移**（如 `+0x33`、`+0x61`、`+0x71`、`+0xD1`），属于 Nexon 原始 `#pragma pack(1)` 结构布局，并非偏移写错。

| 字段 | 相对 `cd_ptr` 偏移 | 指针链表示 | 编码类型 | 字节数 | 说明 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| 角色名 `name` | `+0x004` | `[... + 0x20B8] + 0x04` | `char[13]` (GBK) | 13 | `\0` 结尾，GBK 解码 |
| 等级 `level` | `+0x033` | `[... + 0x20B8] + 0x33` | `ztl_u8_xor` | 6 | 角色等级 (`0..255`) |
| 职业 `job` | `+0x039` | `[... + 0x20B8] + 0x39` | `ztl_i16_xor` | 8 | 职业 ID |
| 当前 `HP` | `+0x061` | `[... + 0x20B8] + 0x61` | `ztl_i16_xor` | 8 | 实时 HP |
| 基础 `MaxHP` | `+0x069` | `[... + 0x20B8] + 0x69` | `ztl_i16_xor` | 8 | 基础最大 HP（不含装备加成，作为 `+0x211C` 备用回退） |
| 当前 `MP` | `+0x071` | `[... + 0x20B8] + 0x71` | `ztl_i16_xor` | 8 | 实时 MP |
| 基础 `MaxMP` | `+0x079` | `[... + 0x20B8] + 0x79` | `ztl_i16_xor` | 8 | 基础最大 MP（作为 `+0x2128` 备用回退） |
| 经验值 `EXP` | `+0x091` | `[... + 0x20B8] + 0x91` | `ztl_i32_rotl5` | 12 | 当前经验值 |
| 地图 ID `map_id` | `+0x0D1` | `[... + 0x20B8] + 0xD1` | `ztl_i32_rotl5` | 12 | 当前所在地图 ID（如 `107000000`、`101000000`） |

---

### 3.3 `TSingleton<CMobPool>`（`[BeiDou.exe + 0x7EBFA4]`）

先解引用 `pool_ptr = *(uint32*)(BeiDou.exe + 0x7EBFA4)`：

#### A. 怪物池与 `ZList<ZRef<CMob>>` 链表遍历

| 字段 / 参数 | 偏移 | 类型 | 说明 |
| :--- | :--- | :--- | :--- |
| `count` | `pool_ptr + 0x24` | `int32` | 当前地图存活怪物总数（建议上限保护 `min(512, max(0, count))`） |
| `head_data` | `pool_ptr + 0x28` | `uint32` | 首节点数据区指针；**必须减 `0x10` 才得到节点头 `hdr = head_data - 0x10`** |
| `node_next` | `hdr + 0x04` | `uint32` | 指向下一个节点头 `next_hdr`（为空或越界时终止；注意用 `visited` 集合防环） |
| `node_mob` | `hdr + 0x14` | `uint32` | 指向 `CMob` 对象实例的指针 `mob_ptr`（`node_mob_deref = True`） |

#### B. `CMob` 实例字段（`mob_ptr`）

| 字段 | 相对 `mob_ptr` 偏移 | 编码类型 | 字节数 | 说明 |
| :--- | :--- | :--- | :---: | :--- |
| `uid` | `+0x17C` | `ztl_i32_rotl5` | 12 | 怪物实例唯一 ID（击杀后消失，重刷分配新 ID） |
| `CMobTemplate*` | `+0x188` | `uint32` | 4 | 指向怪物模板 `tptr`（同一怪种共享，可按 `tptr` 缓存） |
| 怪物 `x` | `+0x510` | `int32` | 4 | 怪物当前世界坐标 X |
| 怪物 `y` | `+0x514` | `int32` | 4 | 怪物当前世界坐标 Y |
| 血量百分比 `hp_pct` | `+0x520` | `int32` | 4 | `m_nHPIndicator`（`0..100`；经典 079/083 仅对普通怪下发百分比） |

#### C. `CMobTemplate` 模板字段（`tptr = *(uint32*)(mob_ptr + 0x188)`）

| 字段 | 相对 `tptr` 偏移 | 编码类型 | 字节数 | 说明 |
| :--- | :--- | :--- | :---: | :--- |
| `template_id` | `+0x0C` | `ztl_i32_rotl5` | 12 | 怪物模板 ID（如 `3110100` 青鳄鱼、`2130103` 青蛇） |
| `level` | `+0x70` | `ztl_i32_rotl5` | 12 | 怪物等级 |
| `max_hp` | `+0x7C` | `ztl_i32_rotl5` | 12 | 怪物最大 HP；估算实时血量 `est_hp = round(max_hp * hp_pct / 100.0)` |

---

## 4. Nexon `ZtlSecureTear` 解码算法与校验

所有加密字段均附带基于常量 `0xBAADF00D` 的校验和（Checksum）；若切图或并发写入瞬间读到撕裂数据，校验失败会安全返回 `None`，调用方跳过该帧即可。

```python
import struct
from typing import Optional

def _rotl32(v: int, n: int) -> int:
    v &= 0xFFFFFFFF
    n &= 31
    return ((v << n) | (v >> (32 - n))) & 0xFFFFFFFF if n else v

def _rotr32(v: int, n: int) -> int:
    v &= 0xFFFFFFFF
    n &= 31
    return ((v >> n) | (v << (32 - n))) & 0xFFFFFFFF if n else v

def decode_ztl_i32_rotl5(raw12: bytes, signed: bool = True) -> Optional[int]:
    """12 bytes: <key:u32, enc:u32, checksum:u32>"""
    key, enc, csum = struct.unpack_from("<III", raw12, 0)
    expected = (_rotr32(key ^ 0xBAADF00D, 5) + enc) & 0xFFFFFFFF
    if expected != csum:
        return None
    val = (_rotl32(enc, 5) ^ key) & 0xFFFFFFFF
    return int(val - 0x100000000) if (signed and val >= 0x80000000) else int(val)

def decode_ztl_i16_xor(raw8: bytes, signed: bool = True) -> Optional[int]:
    """8 bytes: <b0:u8, b1:u8, c0:u8, c1:u8, checksum:u32>"""
    b0, b1, c0, c1 = raw8[0], raw8[1], raw8[2], raw8[3]
    csum = struct.unpack_from("<I", raw8, 4)[0]
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    cs = (_rotr32(b1 ^ cs, 5) + c1) & 0xFFFFFFFF
    if cs != csum:
        return None
    raw16 = (b0 ^ c0) | ((b1 ^ c1) << 8)
    return int(raw16 - 0x10000) if (signed and raw16 >= 0x8000) else int(raw16)

def decode_ztl_u8_xor(raw6: bytes) -> Optional[int]:
    """6 bytes: <b0:u8, c0:u8, checksum:u32>"""
    b0, c0 = raw6[0], raw6[1]
    csum = struct.unpack_from("<I", raw6, 2)[0]
    cs = (_rotr32(b0 ^ 0xBAADF00D, 5) + c0) & 0xFFFFFFFF
    if cs != csum:
        return None
    return int((b0 ^ c0) & 0xFF)
```

---

## 5. 坐标约定与工程注意事项

> [!CAUTION]
> **脚底坐标 vs 小地图中心坐标差异（`feet_offset`）**：
> - 内存 `CUserLocal + 0x116C / 0x1170` 读出的是**精确脚底坐标**（站在平台上时 `mem_y == platform.y`）；
> - 本项目 `PlatformGraph.locate_player(wx, wy)` 内部会加 `physics.feet_offset`（默认 `56.0px`）。
> - 因此给导航图传入内存坐标时须转换：`obs_wx = mem_x`，`obs_wy = mem_y - physics.feet_offset`；给技能/怪物命中箱直接做脚底距离判定时则直接用 `(mem_x, mem_y)`。

- **挂绳态区分**：`move_action >= 16`（如 `16`/`17`）代表挂在绳索/梯子上，此时 `bit 0` 仍可读出左右位，但不能将其当作地面站立朝向。
- **单帧撕裂容错**：任何 `ztl_*` 解码返回 `None` 时应丢弃该字段本帧读数并沿用上一有效帧。
- **游戏重开后重新附着**：若副机 `BeiDou.exe` 关闭重开导致 PID 变化，需重启或重新附着副机上的 [mem_audit_agent.py](file:///e:/mxdGemini3.8/mxd_kvm_bot/tools/mem_audit_agent.py)（当前 `ensure_attached()` 在旧进程退出后不会自动回收失效句柄）。

---

## 6. `POST /set_addresses` 完整 JSON 预设（v2 协议）

可直接推送至 `http://<副机IP>:24950/set_addresses`（或运行 `python tools/mem_audit_client.py --url http://192.168.31.153:24950 --apply-beidou`）：

```json
{
  "pos_dtype": "int32",
  "pos_chain": { "module": "BeiDou.exe", "base_offset": "0x7EBF98", "offsets": ["0x116C"] },
  "facing_encoding": "move_action_lsb",
  "facing_chain": { "module": "BeiDou.exe", "base_offset": "0x7EBF98", "offsets": ["0x570"] },
  "hp_dtype": "ztl_i16_xor",
  "hp_chain": { "module": "BeiDou.exe", "base_offset": "0x7E7918", "offsets": ["0x20B8", "0x61"] },
  "max_hp_dtype": "ztl_i32_rotl5",
  "max_hp_chain": { "module": "BeiDou.exe", "base_offset": "0x7E7918", "offsets": ["0x211C"] },
  "mp_dtype": "ztl_i16_xor",
  "mp_chain": { "module": "BeiDou.exe", "base_offset": "0x7E7918", "offsets": ["0x20B8", "0x71"] },
  "max_mp_dtype": "ztl_i32_rotl5",
  "max_mp_chain": { "module": "BeiDou.exe", "base_offset": "0x7E7918", "offsets": ["0x2128"] },
  "mob_pool": {
    "pool_chain": { "module": "BeiDou.exe", "base_offset": "0x7EBFA4", "offsets": ["0x0"] },
    "count_offset": "0x24",
    "head_offset": "0x28",
    "head_adjust": "-0x10",
    "node_next_offset": "0x04",
    "node_mob_offset": "0x14",
    "node_mob_deref": true,
    "mob_uid_offset": "0x17C",
    "mob_uid_dtype": "ztl_i32_rotl5",
    "mob_template_ptr_offset": "0x188",
    "mob_template_id_offset": "0x0C",
    "mob_template_id_dtype": "ztl_i32_rotl5",
    "mob_template_max_hp_offset": "0x7C",
    "mob_max_hp_dtype": "ztl_i32_rotl5",
    "mob_x_offset": "0x510",
    "mob_y_offset": "0x514",
    "vec_pos_dtype": "int32",
    "mob_hp_pct_offset": "0x520"
  }
}
```
