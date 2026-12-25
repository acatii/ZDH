"""跨地图通用动作记忆：把边抽象成「几何特征桶」，学习与地图无关的动作参数先验。

与 `spatial/memory.py` 的单图边经验互补：
- 单图记忆按 edge_id 记住「这张图这条边」的实测结果；
- 这里按几何桶（助跑距离 / 绳底贴边程度 / 绳高 / 跳跃跨距）记住「这类动作」的经验，
  换到全新地图时无需重新踩坑，可直接带入提前收键量与触发点偏移的软先验。

本模块只做统计与打分，不寻路、不发任何键鼠指令，也不参与 P0~P3 安全判定。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from spatial.memory import DEFAULT_EDGE_PENALTY_MAX_SEC
from spatial.topology import PlatformNode, TopologyEdge

logger = logging.getLogger(__name__)

MOTION_SCHEMA_VERSION = 1
#: 跨图先验生效门槛：同一几何桶至少观测到这么多次才允许影响决策
MOTION_MIN_SAMPLES = 3
#: 惩罚达到满额所需的样本量（不足则按比例缩放置信度）
MOTION_PENALTY_FULL_SAMPLES = 5
#: 参数 EMA 平滑系数
MOTION_EMA_ALPHA = 0.3
#: 与单图记忆一致的硬限幅
MOTION_TRIGGER_X_OFFSET_LIMIT = 48.0
MOTION_RELEASE_LEAD_LIMIT = 32.0
#: 几何分桶粒度
MOTION_DX_BUCKET_PX = 16.0
MOTION_HEIGHT_BUCKET_PX = 64.0
#: 绳底距平台边缘的分类阈值
EDGE_TIGHT_PX = 24.0
EDGE_SAFE_PX = 64.0
#: 绳底悬在平台外侧的分界：[-32, 0) 为近距悬空（可空中抓绳），< -32 为远距悬空
EDGE_OFF_NEAR_PX = 32.0
DEFAULT_MOTION_MEMORY_PATH = Path("logs") / "memory" / "global_motion_memory.json"


def _bucket(value: float, size: float) -> int:
    """四舍五入到固定桶宽，保证跨地图的同量级几何落进同一个桶。"""
    if size <= 0:
        raise ValueError(f"分桶宽度必须为正：{size}")
    return int(round(float(value) / size))


def _edge_anchor(edge: TopologyEdge) -> tuple[float, float]:
    """边的「起跳点 / 落点」横坐标：优先实测字段，缺失时退回触发点与目标点。"""
    trigger_x = (float(edge.trigger_x_min) + float(edge.trigger_x_max)) / 2.0
    takeoff_x = float(edge.takeoff_x) if edge.takeoff_x is not None else trigger_x
    land_x = float(edge.land_x) if edge.land_x is not None else float(edge.target_x)
    return takeoff_x, land_x


def edge_geometry_key(
    edge: TopologyEdge,
    from_node: PlatformNode | None = None,
    to_node: PlatformNode | None = None,
) -> str:
    """把一条边抽象为地图无关的几何桶键（同类动作 + 同量级几何 → 同键）。

    - `climb_up`：`climb_up|dx=…|edge=<class>|h=…`
      - `dx` = 绳 x − 触发点 x（助跑距离，16px 桶）；
      - `edge` = 绳底距平台左右边缘的较小距离，分五档：
        `off_far`（< -32，绳远离平台）、`off_near`（[-32, 0)，绳贴平台外侧悬空，
        必须空中抓绳）、`tight`（[0, 24)）、`mid`（[24, 64]）、`safe`（> 64）、`unk`；
      - `h` = 绳高（|绳顶 − 绳底|，64px 桶）。
    - `jump_up`：`jump_up|dx=…|dy=…`（水平差 / 竖直高度差，16px 桶）；
    - `jump_across`：`jump_across|gap=…|dy=…`（跨距 / 高度差，16px 桶）；
    - 其它动作：`{action}|generic`。
    """
    action = str(edge.action or "unknown")
    takeoff_x, land_x = _edge_anchor(edge)
    if action == "climb_up":
        rope_x = land_x
        trigger_x = (float(edge.trigger_x_min) + float(edge.trigger_x_max)) / 2.0
        dx = _bucket(rope_x - trigger_x, MOTION_DX_BUCKET_PX)
        if from_node is None:
            edge_class = "unk"
        else:
            gap = min(rope_x - float(from_node.x_min), float(from_node.x_max) - rope_x)
            if gap < -EDGE_OFF_NEAR_PX:
                edge_class = "off_far"
            elif gap < 0.0:
                edge_class = "off_near"
            elif gap < EDGE_TIGHT_PX:
                edge_class = "tight"
            elif gap <= EDGE_SAFE_PX:
                edge_class = "mid"
            else:
                edge_class = "safe"
        base_y = None
        if from_node is not None:
            base_y = from_node.height_at(rope_x)
            if base_y is None:
                base_y = float(from_node.y)
        elif edge.exit_y is not None:
            base_y = float(edge.exit_y)
        top_y = float(edge.land_y) if edge.land_y is not None else None
        if base_y is not None and top_y is not None:
            height = _bucket(abs(top_y - base_y), MOTION_HEIGHT_BUCKET_PX)
        elif top_y is not None and to_node is not None:
            height = _bucket(abs(top_y - float(to_node.y)), MOTION_HEIGHT_BUCKET_PX)
        else:
            height = 0
        return f"climb_up|dx={dx}|edge={edge_class}|h={height}"
    if action == "jump_up":
        dx = _bucket(land_x - takeoff_x, MOTION_DX_BUCKET_PX)
        base_y = None
        if edge.exit_y is not None:
            base_y = float(edge.exit_y)
        elif from_node is not None:
            base_y = float(from_node.y)
        rise = 0.0 if base_y is None or edge.land_y is None else base_y - float(edge.land_y)
        return f"jump_up|dx={dx}|dy={_bucket(rise, MOTION_DX_BUCKET_PX)}"
    if action == "jump_across":
        gap = _bucket(land_x - takeoff_x, MOTION_DX_BUCKET_PX)
        base_y = None
        if edge.exit_y is not None:
            base_y = float(edge.exit_y)
        elif from_node is not None:
            base_y = float(from_node.y)
        dy = 0.0 if base_y is None or edge.land_y is None else base_y - float(edge.land_y)
        return f"jump_across|gap={gap}|dy={_bucket(dy, MOTION_DX_BUCKET_PX)}"
    return f"{action}|generic"


class MotionPriorMemory:
    """按几何桶累计动作结果，输出成功率、参数先验与冷启动软惩罚。"""

    def __init__(self, ema_alpha: float = MOTION_EMA_ALPHA) -> None:
        if not 0.0 < ema_alpha <= 1.0:
            raise ValueError(f"EMA 平滑系数必须落在 (0, 1]：{ema_alpha}")
        self._ema_alpha = float(ema_alpha)
        self._buckets: dict[str, dict[str, Any]] = {}

    # ---------------- 写入 ----------------

    def record(self, geom_key: str, event: dict[str, Any]) -> None:
        """记录一次该几何桶的执行结果（成功/失败 + 可选参数）。"""
        key = str(geom_key or "")
        if not key:
            return
        stats = self._buckets.setdefault(
            key,
            {
                "attempts": 0,
                "success": 0,
                "fail": 0,
                "updated_at": 0.0,
            },
        )
        stats["attempts"] = int(stats["attempts"]) + 1
        if event.get("result") == "success":
            stats["success"] = int(stats["success"]) + 1
        else:
            stats["fail"] = int(stats["fail"]) + 1
        # 一旦写入实机样本，这个桶就不再是「仿真先验」：否则下次预训练会把它当仿真桶覆盖掉，
        # 把实机调准的参数冲掉；来源痕迹用 had_sim_prior 保留，便于追溯
        if str(stats.get("source", "real")) == "sim_prior":
            stats["had_sim_prior"] = True
        stats["source"] = "real"
        self._ema_param(
            stats,
            "trigger_x_offset_ema",
            event.get("trigger_x_offset"),
            MOTION_TRIGGER_X_OFFSET_LIMIT,
            symmetric=True,
        )
        self._ema_param(
            stats, "release_lead_ema", event.get("release_lead"), MOTION_RELEASE_LEAD_LIMIT
        )
        updated_at = event.get("updated_at")
        stats["updated_at"] = (
            float(updated_at) if isinstance(updated_at, (int, float)) else 0.0
        )

    def _ema_param(
        self,
        stats: dict[str, Any],
        key: str,
        value: Any,
        limit: float,
        *,
        symmetric: bool = False,
    ) -> None:
        if not isinstance(value, (int, float)):
            return
        low = -limit if symmetric else 0.0
        clipped = min(limit, max(low, float(value)))
        previous = stats.get(key)
        # 首次采样直接取裁剪后的原值：从 0 起做 EMA 会把首个真值稀释成 0.3 倍；
        # 结果按 0.001px 取整，避免浮点累积误差让「24.0px」变成 23.999999996
        stats[key] = (
            clipped
            if previous is None
            else round(
                (1.0 - self._ema_alpha) * float(previous) + self._ema_alpha * clipped, 3
            )
        )

    # ---------------- 只读查询 ----------------

    def attempts(self, geom_key: str) -> int:
        return int((self._buckets.get(geom_key) or {}).get("attempts", 0))

    def lookup(self, geom_key: str, min_samples: int = MOTION_MIN_SAMPLES) -> dict | None:
        """样本达标才返回先验；成功率用 Beta(1,1) 平滑，避免小样本 0/1 极端值。"""
        stats = self._buckets.get(str(geom_key or ""))
        if not stats:
            return None
        attempts = int(stats.get("attempts", 0))
        if attempts < max(1, int(min_samples)):
            return None
        success = int(stats.get("success", 0))
        return {
            "success_rate": (success + 1.0) / (attempts + 2.0),
            "trigger_x_offset": float(stats.get("trigger_x_offset_ema", 0.0)),
            "release_lead": max(
                0.0,
                min(MOTION_RELEASE_LEAD_LIMIT, float(stats.get("release_lead_ema", 0.0))),
            ),
            "attempts": attempts,
        }

    def penalty(self, geom_key: str, min_samples: int = MOTION_MIN_SAMPLES) -> float:
        """冷启动软惩罚：失败率刚过半为 0，全失败封顶 DEFAULT_EDGE_PENALTY_MAX_SEC。"""
        stats = self._buckets.get(str(geom_key or ""))
        if not stats:
            return 0.0
        attempts = int(stats.get("attempts", 0))
        if attempts < max(1, int(min_samples)):
            return 0.0
        ratio = int(stats.get("fail", 0)) / attempts
        if ratio <= 0.5:
            return 0.0
        base = min(
            DEFAULT_EDGE_PENALTY_MAX_SEC, (ratio - 0.5) * 2.0 * DEFAULT_EDGE_PENALTY_MAX_SEC
        )
        # 置信度缩放：样本越少越不敢重罚，避免 3 次的冷门桶和几千次的大桶同权。
        # 仿真桶的有效样本量取「全服同几何出现次数」，否则 attempts 恒为 3 的仿真桶
        # 永远拿不到满额惩罚，高频危险几何反而被低估。
        if str(stats.get("source", "real")) == "sim_prior":
            effective = max(1, int(stats.get("map_edge_count", 1) or 1))
        else:
            effective = attempts
        conf = min(1.0, effective / float(MOTION_PENALTY_FULL_SAMPLES))
        return round(base * conf, 3)

    @property
    def buckets(self) -> tuple[str, ...]:
        return tuple(sorted(self._buckets))

    # ---------------- 持久化 ----------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": MOTION_SCHEMA_VERSION,
            "ema_alpha": self._ema_alpha,
            "buckets": self._buckets,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MotionPriorMemory":
        if not isinstance(data, dict):
            raise ValueError("跨图动作记忆 JSON 顶层必须为对象")
        version = data.get("schema_version")
        if version != MOTION_SCHEMA_VERSION:
            raise ValueError(f"不支持的跨图动作记忆版本：{version!r}")
        memory = cls(ema_alpha=float(data.get("ema_alpha", MOTION_EMA_ALPHA)))
        buckets = data.get("buckets")
        if buckets is not None and not isinstance(buckets, dict):
            raise ValueError("跨图动作记忆 buckets 必须为对象")
        for key, item in (buckets or {}).items():
            if not isinstance(item, dict):
                raise ValueError("跨图动作记忆 bucket 条目非法")
            entry: dict[str, Any] = {
                "attempts": int(item.get("attempts", 0)),
                "success": int(item.get("success", 0)),
                "fail": int(item.get("fail", 0)),
                "trigger_x_offset_ema": float(item.get("trigger_x_offset_ema", 0.0)),
                "release_lead_ema": float(item.get("release_lead_ema", 0.0)),
                "updated_at": float(item.get("updated_at", 0.0)),
            }
            # 保留仿真先验附带的元数据（source / sim_success_rate / map_edge_count）：
            # 否则实机跑一轮再保存就会把「这是仿真先验还是实机实测」的信息丢掉
            for extra_key, extra_value in item.items():
                entry.setdefault(str(extra_key), extra_value)
            memory._buckets[str(key)] = entry
        return memory

    def save(self, path: str | os.PathLike[str]) -> None:
        """原子写入：先写 .tmp 再 os.replace，避免掉电/中断留下半个 JSON。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        temp.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temp, target)

    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "MotionPriorMemory":
        target = Path(path)
        payload = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(payload)

    @classmethod
    def load_or_empty(cls, path: str | os.PathLike[str]) -> "MotionPriorMemory":
        """加载失败（缺失/损坏/版本不符）时告警并回退空记忆，绝不阻塞主循环。"""
        target = Path(path)
        if not target.is_file():
            logger.info("跨图动作记忆文件不存在，将从零开始积累：%s", target)
            return cls()
        try:
            memory = cls.load(target)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning(
                "跨图动作记忆加载失败，将使用空记忆继续（%s）：%s", target, exc
            )
            return cls()
        logger.info(
            "已加载跨图动作记忆：%s（几何桶=%d）", target, len(memory.buckets)
        )
        return memory
