# MAC 项目交接说明（知识库 + 代码全量）

> 打包时间：2026-12-10 ｜ 打包范围：`d:\ai\MAC` 全量副本（含 UnifiedMonitor）
> 本文件面向「换一台电脑继续做」的人或 AI。先读第 1、2 节即可跑起来，第 5 节是当前进度与待办。

## 1. 包内结构

```
E:\MAC_交接_20261210\
├─ 交接说明.md                 ← 本文件
├─ 校验清单.txt                ← 文件数/体积/SHA256，用于确认拷贝完整
└─ MAC\                        ← 原 d:\ai\MAC 全量副本
   ├─ knowledge_base\          ★ 知识库唯一真源
   │  ├─ kb_data_*.py            知识条目源码（docs/core/eng/external/mined/advisor/arch）
   │  ├─ build_kb.py             构建脚本：生成 .db / .xlsx / export/*
   │  ├─ external_sources\       外部参考工程源码镜像（AI2/AI3，约 3.8MB，183 文件）
   │  ├─ export\                 json / csv / index_*（build_kb 产物，勿手改）
   │  └─ 冒险岛自动化知识库.db      SQLite 成品库（1510 行）
   ├─ tools\
   │  ├─ build_arch_doc.py      DB → 总架构与设计文档.md
   │  └─ verify_h.py            拟人化验收（H01 字段对账 / H10 ln(t) KS）
   ├─ 总架构与设计文档.md        ★ 主文档（313KB / 7136 行，由 DB 渲染，勿手改）
   ├─ 归档\                     合并统一版旧稿（doc_ref 的「合并文档#N.M」指向此处）
   ├─ 哈基米的回答\             顾问问答原件（A01~F03 docx + 按日期的回答）+ _提问清单\
   ├─ .trae\skills\             mac-advisor-question-curation（顾问提问闭环 skill）
   ├─ 无黄点的定位算法_...\\     ★ 运行时主代码（src/ 五层，Python 3.11）
   ├─ 冒险岛资源\ / 边缘检测\    地图与视觉素材
   ├─ player_localization_standalone_withguide\
   ├─ UnifiedMonitor_v1.2.4_win64\   测谎监控二进制（约 299MB，无源码）
   └─ 焚绝_0921\ 等             历史结构文档
```

## 2. 新电脑三步跑起来

```powershell
# ① 装依赖（主代码只用到这些；版本以 requirements-source.txt 为准）
pip install openpyxl            # 知识库构建必需（写 .xlsx）
pip install numpy opencv-python # 跑主代码才需要

# ② 重建知识库（可选，成品 .db 已随包带上；改了 kb_data_*.py 才需要）
cd <包>\MAC
python knowledge_base\build_kb.py
python tools\build_arch_doc.py

# ③ 自检
python tools\verify_h.py h01 --path logs\rng_sample.jsonl   # 需先跑出样本文件
```

- 预期输出：`sources 55 / topics 158 / knowledge 308 / parameters 599 / formulas 48 / snippets 92 / pitfalls 89 / map_edges 12 / training_items 32 / modules 62 / glossary 55 / total rows 1510`，以及 `OUT: ...\总架构与设计文档.md`。
- 构建脚本已改为 `__file__` 相对定位，**整包放在任意盘/任意目录都能重建**；`sources` 表里的仓库内路径已统一改写成相对路径（2026-12-10），`E:\AI` 外部路径保持绝对。
- 环境基线：Windows + PowerShell 5 + Python 3.11.9（本项目验证过的版本）。

## 3. 知识库怎么改（唯一正确姿势）

```
改 knowledge_base\kb_data_*.py
  → python knowledge_base\build_kb.py     （重建 .db / .xlsx / export/*）
  → python tools\build_arch_doc.py        （渲染 总架构与设计文档.md）
```

四条硬约束：

1. **禁止手改生成物**：`总架构与设计文档.md`、`.db`、`.xlsx`、`export\*` 全部是产物，手改会在下次构建时丢失。
2. **章节编号冻结**：topics 的 N/M 编号被 572+ 条 doc_ref 引用，不得重排；新增内容一律追加到对应章末尾。
3. **只追加**：`kb_data_*` 之间按模块拆分，新增条目追加到各自列表尾部，不改既有条目的 doc_ref。
4. **每条必须有 doc_ref**：构建后空 doc_ref 必须为 0（本次交付已核验 0）。

## 4. 文档入口（按需要查）

| 想知道 | 看哪里 |
| :--- | :--- |
| 系统分层/坐标/并发 | 总架构与设计文档 第 1 章 |
| 定位、识别、拓扑、战斗 | 第 2~7 章 |
| 拟人化（疲劳/发呆/失败反射/调优） | 第 18 章（唯一权威章节） |
| 参数总表 / 失败码 / 术语 | 附录 D / E / F |
| 顾问问答与待办索引 | `哈基米的回答\_提问清单\README.md` |
| 每轮审查结论（N1~N23） | `哈基米的回答\_提问清单\第*轮回答审查与续问.md` |

## 5. 当前进度与待办

已完成（18.9 落地顺序表，步 1~4 全部完成）：

1. 随机源收敛：`src/behavior/random_source.py`，`combat_fsm` 11 处 + 其余 5 文件 8 处 `random.*` 全部收敛，`app.py` 单实例下发。
2. 拟人化三件套：`random_source` / `input_humanizer` / `idle`，接线到 `combat_fsm._service_rest_task` 与 `platform_patrol_fsm` 的 P5 空闲期。
3. 疲劳四态 `src/behavior/fatigue.py`：两组滞回、双入口、睡满重置、10Hz 节流、中断折算回血，并接 `combat_fsm`（k_dur 缩放停留 / k_prob 折算节流）+ RESTING 派发门（2.5s 落地超时、来怪即醒）。
4. 失败反射 `src/engine/session_memory.py` + `force_base`（最小等价落在 `fatigue.py`，本仓库无 `SceneTuner`）。

未完成：

- 18.9 步 5 及之后（需先列全表确认剩余步）。
- 「Boss 图禁躺」缺数据源：`src` 全量无 `boss_map` 信号。
- H10 四态占比验收需实机跑满 72h；当前仅静态复算 RESTING≈4.76%。
- `UnifiedMonitor` 只有二进制，无法重新构建。

## 6. 两个容易踩的坑

1. **PowerShell 5 语法**：没有 `&&` / `||`，多命令用 `;`；多行 Python 写成临时 `.py` 再执行，别塞 `python -c` 长字符串。
2. **外部路径**：本包不含 `E:\AI\AI2\MaplePilot*`（拟人化基础层的参考工程）。知识库 18 章大量 `REF_MAPLEPILOT*` 引用指向它；若新机器上没有这份参考工程，**只能读 `knowledge_base\external_sources\` 的镜像**（已含 `behavior/`、`safety/`、`spatial/graph.py` 等），不要以为镜像缺失就是源码缺失。

## 7. 本次打包做了什么

- 2026-12-10 收口 18.9 步 4：`force_base` 最小等价 + A04 `EdgeType` 本地收口（详见 `总架构与设计文档` 18.6.3 / 18.7.2 / 18.8.3 与 `_提问清单\第八轮回答审查与续问.md` 第六节）。
- `build_kb.py` 新增 `_portable_path()`：`sources` 表内仓库路径改相对，55 条中 48 条绝对路径全部转相对，实现整库可迁移。
- 全量重建：1510 行、空 doc_ref 0；代码自检 33 项通过。
