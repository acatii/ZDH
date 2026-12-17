"""物理参数档案：把散落在代码里的物理魔数收敛成可标定、可复现的只读档案。

只做 schema 校验、JSON 读写与单位/范围说明，不含任何计时器、状态机或硬件调用；
不读游戏内存、不解析客户端封包，所有"实测"值都只能来自画面事件标定。

档案形态（config/physics_profile.json）：
    {
      "schema_version": 1,
      "fields": {
        "max_speed": {"value": 125.0, "unit": "世界单位/秒",
                      "range": [0.0, 2000.0], "source": "实测"},
        ...
      }
    }

约定：
- `value` 必须是数字且落在 schema 范围内，否则抛中文 ValueError（铁律 4）；
- `source` 只能是「内置估计」或「实测」，避免把估计值伪装成实测；
- 缺字段不静默：按内置估计降级，同时记 warning 并写入 `degraded_fields`；
- 整份档案缺失时同样降级为内置估计，并给出可直接照抄的生成命令。
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SOURCE_BUILTIN = "内置估计"
SOURCE_MEASURED = "实测"
VALID_SOURCES = frozenset({SOURCE_BUILTIN, SOURCE_MEASURED})
DEFAULT_PHYSICS_PATH = Path("config/physics_profile.json")
CALIBRATE_PHYSICS_COMMAND = "python tools/calibrate_physics.py --write"

# 执行器观测延迟默认值：唯一来源，仲裁上下文与执行器都从这里取，避免两处各写一个魔数。
DEFAULT_OBS_LAG_SEC = 0.04


@dataclass(frozen=True, slots=True)
class PhysicsFieldSpec:
    """单个物理字段的 schema 条目：单位、合法范围、内置估计与用途说明。"""

    name: str
    unit: str
    minimum: float
    maximum: float
    default: float
    description: str

    def range_text(self) -> str:
        return f"[{self.minimum:g}, {self.maximum:g}] {self.unit}"


PHYSICS_SCHEMA: tuple[PhysicsFieldSpec, ...] = (
    PhysicsFieldSpec(
        "max_speed",
        "世界单位/秒",
        0.0,
        2000.0,
        125.0,
        "平地全速位移；MAC 交接 v83 实测 v_x=125 px/s（100% 移速，T16_15）",
    ),
    PhysicsFieldSpec(
        "push_accel",
        "世界单位/秒²",
        0.0,
        5000.0,
        1400.0,
        "起步加速度；MAC 交接 v83 实测 a_push≈1400 px/s²（T17_2）",
    ),
    PhysicsFieldSpec(
        "drag_accel",
        "世界单位/秒²",
        0.0,
        5000.0,
        800.0,
        "松键刹车减速度；MAC 交接 v83 实测 a_drag≈800 px/s²（T17_2）",
    ),
    PhysicsFieldSpec(
        "jump_speed",
        "世界单位/秒",
        0.0,
        2000.0,
        555.0,
        "起跳垂直初速；MAC 交接 v83 实测 |v_y0|=555 px/s（T16_15）",
    ),
    PhysicsFieldSpec(
        "gravity",
        "世界单位/秒²",
        0.0,
        10000.0,
        2000.0,
        "跳跃重力加速度；MAC 交接 v83 实测 g=2000 px/s²（T16_15）",
    ),
    PhysicsFieldSpec(
        "climb_speed",
        "世界单位/秒",
        0.0,
        1000.0,
        110.0,
        "爬绳速度；MAC 交接 v83 实测 v_climb 100~120 px/s，取中值 110（T16_15）",
    ),
    PhysicsFieldSpec(
        "teleport_dist",
        "世界单位",
        0.0,
        2000.0,
        260.0,
        "瞬移/突进落点距离；由画面位移实测",
    ),
    PhysicsFieldSpec(
        "teleport_lock",
        "秒",
        0.0,
        5.0,
        0.25,
        "瞬移后不可再次输入的锁定时长；由画面事件间隔实测",
    ),
    PhysicsFieldSpec(
        "feet_offset",
        "世界单位",
        -200.0,
        200.0,
        0.0,
        "小地图黄点中心到角色脚底的世界坐标偏移（向下为正）；多平台均值实测",
    ),
    PhysicsFieldSpec(
        "obs_lag",
        "秒",
        0.0,
        1.0,
        DEFAULT_OBS_LAG_SEC,
        "按键到画面可见反应的观测延迟；由两个画面事件帧差实测",
    ),
    PhysicsFieldSpec(
        "pixel_scale",
        "世界单位/像素",
        0.01,
        100.0,
        1.0,
        "怪框像素差换算到世界距离的比例；由已知世界距离 ÷ 画面像素距离实测",
    ),
    PhysicsFieldSpec(
        "world_scale",
        "世界单位/米",
        1.0,
        10000.0,
        100.0,
        "世界单位到米的换算；仅用于把实测速度换算成米/秒展示，不影响决策",
    ),
)

_SCHEMA_BY_NAME: dict[str, PhysicsFieldSpec] = {spec.name: spec for spec in PHYSICS_SCHEMA}
PHYSICS_FIELD_NAMES: tuple[str, ...] = tuple(spec.name for spec in PHYSICS_SCHEMA)


def field_spec(name: str) -> PhysicsFieldSpec:
    """按字段名取 schema；未知字段名直接抛中文错误。"""
    spec = _SCHEMA_BY_NAME.get(str(name))
    if spec is None:
        raise ValueError(f"未知物理字段：{name}（支持：{', '.join(PHYSICS_FIELD_NAMES)}）")
    return spec


def _as_number(value: Any, name: str, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 字段 {name} 的值必须是数字：{value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} 字段 {name} 的值必须是有限数字：{value!r}")
    return number


def _check_range(number: float, spec: PhysicsFieldSpec, label: str) -> float:
    if not (spec.minimum <= number <= spec.maximum):
        raise ValueError(
            f"{label} 字段 {spec.name} 超出允许范围 {spec.range_text()}：{number:g}"
        )
    return number


@dataclass(frozen=True, slots=True)
class PhysicsProfile:
    """一份完整的物理档案：全部字段值 + 每个字段的来源 + 降级记录，只读。"""

    schema_version: int
    values: Mapping[str, float]
    sources: Mapping[str, str]
    degraded_fields: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"物理档案 schema_version 不匹配：期望 {SCHEMA_VERSION}，实际 {self.schema_version}"
            )
        missing = [name for name in PHYSICS_FIELD_NAMES if name not in self.values]
        if missing:
            raise ValueError(f"物理档案缺少字段：{missing}")
        unknown = sorted(set(self.values) - set(PHYSICS_FIELD_NAMES))
        if unknown:
            raise ValueError(f"物理档案含未知字段：{unknown}")
        resolved: dict[str, float] = {}
        for name in PHYSICS_FIELD_NAMES:
            spec = _SCHEMA_BY_NAME[name]
            resolved[name] = _check_range(
                _as_number(self.values[name], name, "物理档案"), spec, "物理档案"
            )
        resolved_sources: dict[str, str] = {}
        for name in PHYSICS_FIELD_NAMES:
            source = self.sources.get(name, SOURCE_BUILTIN)
            if source not in VALID_SOURCES:
                raise ValueError(
                    f"物理档案字段 {name} 的来源非法：{source!r}"
                    f"（只能是 {SOURCE_BUILTIN}/{SOURCE_MEASURED}）"
                )
            resolved_sources[name] = source
        object.__setattr__(self, "values", MappingProxyType(resolved))
        object.__setattr__(self, "sources", MappingProxyType(resolved_sources))
        object.__setattr__(self, "degraded_fields", tuple(self.degraded_fields))

    # ---------------- 字段访问 ----------------

    def value(self, name: str) -> float:
        return self.values[field_spec(name).name]

    def source(self, name: str) -> str:
        return self.sources[field_spec(name).name]

    @property
    def max_speed(self) -> float:
        return self.values["max_speed"]

    @property
    def push_accel(self) -> float:
        return self.values["push_accel"]

    @property
    def drag_accel(self) -> float:
        return self.values["drag_accel"]

    @property
    def jump_speed(self) -> float:
        return self.values["jump_speed"]

    @property
    def gravity(self) -> float:
        return self.values["gravity"]

    @property
    def climb_speed(self) -> float:
        return self.values["climb_speed"]

    @property
    def teleport_dist(self) -> float:
        return self.values["teleport_dist"]

    @property
    def teleport_lock(self) -> float:
        return self.values["teleport_lock"]

    @property
    def feet_offset(self) -> float:
        return self.values["feet_offset"]

    @property
    def obs_lag(self) -> float:
        return self.values["obs_lag"]

    @property
    def pixel_scale(self) -> float:
        return self.values["pixel_scale"]

    @property
    def world_scale(self) -> float:
        return self.values["world_scale"]

    def measured_fields(self) -> tuple[str, ...]:
        """已实机实测的字段名，供启动日志判断档案可信度。"""
        return tuple(name for name in PHYSICS_FIELD_NAMES if self.sources[name] == SOURCE_MEASURED)


def default_physics_profile() -> PhysicsProfile:
    """内置估计档案：整份档案缺失时的兜底，来源全部标为「内置估计」。"""
    return PhysicsProfile(
        schema_version=SCHEMA_VERSION,
        values={name: _SCHEMA_BY_NAME[name].default for name in PHYSICS_FIELD_NAMES},
        sources={name: SOURCE_BUILTIN for name in PHYSICS_FIELD_NAMES},
    )


def _resolve_fields(
    fields: Any,
    *,
    label: str,
    warn: Callable[[str], None],
) -> PhysicsProfile:
    if not isinstance(fields, Mapping):
        raise ValueError(f"{label} 的 fields 必须是对象：{type(fields).__name__}")
    unknown = sorted(set(str(key) for key in fields) - set(PHYSICS_FIELD_NAMES))
    if unknown:
        raise ValueError(
            f"{label} 含未知物理字段：{unknown}（支持：{', '.join(PHYSICS_FIELD_NAMES)}）"
        )

    values: dict[str, float] = {}
    sources: dict[str, str] = {}
    degraded: list[str] = []
    for spec in PHYSICS_SCHEMA:
        entry = fields.get(spec.name)
        if entry is None:
            values[spec.name] = spec.default
            sources[spec.name] = SOURCE_BUILTIN
            degraded.append(spec.name)
            warn(
                f"{label} 缺少物理字段 {spec.name}，已降级为内置估计 "
                f"{spec.default:g}{spec.unit}（来源：{SOURCE_BUILTIN}）；"
                f"请补齐该字段或用 {CALIBRATE_PHYSICS_COMMAND} 重新生成"
            )
            continue
        if not isinstance(entry, Mapping):
            raise ValueError(f"{label} 字段 {spec.name} 必须是对象：{entry!r}")
        unknown_entry = sorted(
            set(str(key) for key in entry) - {"value", "unit", "range", "source", "note"}
        )
        if unknown_entry:
            raise ValueError(f"{label} 字段 {spec.name} 含未知属性：{unknown_entry}")
        if "value" not in entry:
            values[spec.name] = spec.default
            sources[spec.name] = SOURCE_BUILTIN
            degraded.append(spec.name)
            warn(
                f"{label} 字段 {spec.name} 缺少 value，已降级为内置估计 "
                f"{spec.default:g}{spec.unit}；请补齐或用 {CALIBRATE_PHYSICS_COMMAND} 重新生成"
            )
            continue

        number = _check_range(
            _as_number(entry.get("value"), spec.name, label), spec, label
        )
        unit = entry.get("unit")
        if unit is not None and str(unit) != spec.unit:
            raise ValueError(
                f"{label} 字段 {spec.name} 的单位不匹配：期望「{spec.unit}」，实际「{unit}」"
            )
        raw_range = entry.get("range")
        if raw_range is not None:
            if not isinstance(raw_range, (list, tuple)) or len(raw_range) != 2:
                raise ValueError(
                    f"{label} 字段 {spec.name} 的 range 必须是 [最小值, 最大值]：{raw_range!r}"
                )
            low, high = (
                _as_number(raw_range[0], spec.name, label),
                _as_number(raw_range[1], spec.name, label),
            )
            if (low, high) != (spec.minimum, spec.maximum):
                raise ValueError(
                    f"{label} 字段 {spec.name} 的 range 与 schema 不一致：期望 "
                    f"{spec.range_text()}，实际 [{low:g}, {high:g}]"
                )
        source = entry.get("source", SOURCE_BUILTIN)
        if source not in VALID_SOURCES:
            raise ValueError(
                f"{label} 字段 {spec.name} 的来源非法：{source!r}"
                f"（只能是 {SOURCE_BUILTIN}/{SOURCE_MEASURED}）"
            )
        values[spec.name] = number
        sources[spec.name] = str(source)

    return PhysicsProfile(
        schema_version=SCHEMA_VERSION,
        values=values,
        sources=sources,
        degraded_fields=tuple(degraded),
    )


def physics_profile_from_mapping(
    data: Any,
    *,
    label: str = "config/physics_profile.json",
    warn: Callable[[str], None] = logger.warning,
) -> PhysicsProfile:
    """从 JSON 对象构造档案；结构非法抛中文错误，缺字段降级并告警。"""
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} 顶层必须是对象：{type(data).__name__}")
    unknown = sorted(set(str(key) for key in data) - {"schema_version", "description", "fields"})
    if unknown:
        raise ValueError(f"{label} 含未知顶层字段：{unknown}（支持：schema_version/description/fields）")
    if "schema_version" not in data:
        raise ValueError(f"{label} 缺少 schema_version（当前要求 {SCHEMA_VERSION}）")
    raw_version = data.get("schema_version")
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise ValueError(f"{label} 的 schema_version 必须是整数：{raw_version!r}")
    if raw_version != SCHEMA_VERSION:
        raise ValueError(
            f"{label} 的 schema_version 不兼容：期望 {SCHEMA_VERSION}，实际 {raw_version}"
        )
    if "fields" not in data:
        raise ValueError(f"{label} 缺少 fields（应包含全部物理字段）")
    return _resolve_fields(data.get("fields"), label=label, warn=warn)


def load_physics_profile(
    path: str | Path | None = None,
    *,
    warn: Callable[[str], None] = logger.warning,
) -> PhysicsProfile:
    """读取物理档案；文件缺失时降级为内置估计并给出可操作的中文提示。"""
    resolved = Path(path) if path is not None else DEFAULT_PHYSICS_PATH
    if not resolved.is_file():
        warn(
            f"物理档案不存在：{resolved}，已整份降级为内置估计（速度/延迟均为估计值，"
            f"可能影响寻路与刹车判断）；请运行 {CALIBRATE_PHYSICS_COMMAND} 生成实测档案"
        )
        return default_physics_profile()
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"物理档案 JSON 解析失败：{resolved}（{exc}）") from exc
    return physics_profile_from_mapping(data, label=str(resolved), warn=warn)


def dump_physics_profile(profile: PhysicsProfile) -> dict[str, Any]:
    """导出可写入 JSON 的档案结构（含单位、范围、来源），供标定工具落盘。"""
    fields: dict[str, Any] = {}
    for spec in PHYSICS_SCHEMA:
        fields[spec.name] = {
            "value": float(profile.values[spec.name]),
            "unit": spec.unit,
            "range": [spec.minimum, spec.maximum],
            "source": profile.sources[spec.name],
            "note": spec.description,
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "description": "物理参数档案：距离=世界单位，时间=秒；实测值由 tools/calibrate_physics.py 写入",
        "fields": fields,
    }


def write_physics_profile(profile: PhysicsProfile, path: str | Path | None = None) -> Path:
    """把档案原子写入磁盘（先写临时文件再替换），返回真实落盘路径。"""
    resolved = Path(path) if path is not None else DEFAULT_PHYSICS_PATH
    resolved.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dump_physics_profile(profile), ensure_ascii=False, indent=2)
    temporary = resolved.with_suffix(resolved.suffix + ".tmp")
    temporary.write_text(payload + "\n", encoding="utf-8")
    temporary.replace(resolved)
    return resolved
