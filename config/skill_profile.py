"""完整职业技能与维护配置档案 + 纯几何覆盖计算。

覆盖攻击、位移、状态增益（Buff）、喂宠维护与组合技规则；只描述"技能长什么样、
能打到哪、位移后落在哪、配置是否自洽"，不读画面、不按键、不做状态机、不写计时逻辑。
Arbiter 可以拿这里的几何结果做裁决，但本模块自身零副作用。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from spatial.topology import PlatformNode

DEFAULT_EDGE_MARGIN = 15.0
DEFAULT_SKILL_PATH = Path("config/skills/warrior.json")
SKILL_SCHEMA_VERSION = 1
SKILL_STATUS_UNVERIFIED = "待实机标定"
SKILL_STATUS_MEASURED = "实测"
VALID_SKILL_STATUSES = frozenset({SKILL_STATUS_UNVERIFIED, SKILL_STATUS_MEASURED})


class AttackKind(Enum):
    """攻击技能的形态分类。"""

    CENTERED_AOE = "centered_aoe"  # 以自身为中心打两边
    FRONT_AOE = "front_aoe"  # 只打前方群攻
    FRONT_SINGLE = "front_single"  # 只打前方高伤单体


class DashKind(Enum):
    """位移技能的形态分类。"""

    FREE_BLINK = "free_blink"  # 无条件瞬移
    TARGET_BLINK = "target_blink"  # 有怪才瞬移，落点造成伤害
    PUSH_RUSH = "push_rush"  # 带着怪一起推，造成伤害


class BuffKind(Enum):
    """状态增益的形态分类。"""

    SUSTAIN = "sustain"  # 持续短、冷却更短，要求尽量不断档
    BURST = "burst"  # 持续长、冷却不短于持续，冷却好且有怪才开


class ComboKind(Enum):
    """组合技的触发方式。"""

    SEQUENCE = "sequence"  # 先按 A，随后 window_sec 内接 B
    STACK_UNLOCK = "stack_unlock"  # A 满 required_stacks 次后，window_sec 内一直按 B


@dataclass(frozen=True, slots=True)
class AttackSkillSpec:
    """单个攻击技能的几何与节奏参数。"""

    skill_id: str
    key: str
    kind: AttackKind
    range_front: float
    range_back: float
    range_up: float
    range_down: float
    damage_weight: float
    cooldown_sec: float
    cast_lock_sec: float
    can_hold: bool = True
    recovery_sec: float = 0.0
    hitbox_inset: float = 0.0

    def __post_init__(self) -> None:
        for name in (
            "range_front",
            "range_back",
            "range_up",
            "range_down",
            "cooldown_sec",
            "cast_lock_sec",
            "recovery_sec",
            "hitbox_inset",
        ):
            if getattr(self, name) < 0:
                raise ValueError(f"技能 {self.skill_id} 的 {name} 不得为负")
        if self.damage_weight <= 0:
            raise ValueError(f"技能 {self.skill_id} 的伤害权重必须为正")
        if self.kind is not AttackKind.CENTERED_AOE and self.range_back != 0:
            raise ValueError(f"仅 CENTERED_AOE 允许有背后射程：{self.skill_id}")

    @property
    def is_centered(self) -> bool:
        return self.kind is AttackKind.CENTERED_AOE


@dataclass(frozen=True, slots=True)
class DashSkillSpec:
    """单个位移技能的几何与节奏参数。"""

    skill_id: str
    key: str
    kind: DashKind
    dash_distance: float
    min_trigger_dist: float
    max_trigger_dist: float
    damage_weight: float
    cooldown_sec: float

    def __post_init__(self) -> None:
        if self.dash_distance <= 0:
            raise ValueError(f"位移距离必须为正：{self.skill_id}")
        if self.min_trigger_dist < 0:
            raise ValueError(f"最小触发距离不得为负：{self.skill_id}")
        if self.max_trigger_dist < self.min_trigger_dist:
            raise ValueError(f"最大触发距离小于最小触发距离：{self.skill_id}")
        if self.cooldown_sec < 0:
            raise ValueError(f"冷却时间不得为负：{self.skill_id}")
        if self.kind is DashKind.FREE_BLINK:
            if self.damage_weight != 0.0:
                raise ValueError(f"FREE_BLINK 不得带伤害权重：{self.skill_id}")
        elif self.damage_weight <= 0:
            raise ValueError(f"{self.kind.value} 的伤害权重必须为正：{self.skill_id}")


@dataclass(frozen=True, slots=True)
class BuffSkillSpec:
    """状态增益配置：持续时间、冷却与提前续期窗口。"""

    skill_id: str
    key: str
    kind: BuffKind
    duration_sec: float
    cooldown_sec: float
    renew_before_sec: float = 5.0
    cast_lock_sec: float = 0.0
    can_cast_moving: bool = False

    def __post_init__(self) -> None:
        if self.duration_sec <= 0:
            raise ValueError(f"增益持续时间必须为正：{self.skill_id}")
        if self.cooldown_sec < 0:
            raise ValueError(f"增益冷却不得为负：{self.skill_id}")
        if self.renew_before_sec < 0:
            raise ValueError(f"提前续期窗口不得为负：{self.skill_id}")
        if self.cast_lock_sec < 0:
            raise ValueError(f"施法锁定时长不得为负：{self.skill_id}")
        if self.kind is BuffKind.SUSTAIN and self.cooldown_sec >= self.duration_sec:
            raise ValueError(
                f"SUSTAIN 必须冷却短于持续才能不断档：{self.skill_id}"
                f"（cooldown={self.cooldown_sec}, duration={self.duration_sec}）"
            )
        if self.kind is BuffKind.BURST and self.cooldown_sec < self.duration_sec:
            raise ValueError(
                f"BURST 冷却不得短于持续时间：{self.skill_id}"
                f"（cooldown={self.cooldown_sec}, duration={self.duration_sec}）"
            )


@dataclass(frozen=True, slots=True)
class PetFeedSpec:
    """喂宠维护配置：固定间隔 + 抖动，供 Arbiter 决定低优先级维护动作。"""

    key: str
    interval_sec: float
    jitter_sec: float = 30.0
    enabled: bool = True

    def __post_init__(self) -> None:
        if self.interval_sec <= 0:
            raise ValueError(f"喂宠间隔必须为正：{self.interval_sec}")
        if self.jitter_sec < 0:
            raise ValueError(f"喂宠抖动不得为负：{self.jitter_sec}")


@dataclass(frozen=True, slots=True)
class ComboRuleSpec:
    """组合技规则：A 技能触发后如何衔接 B 技能。"""

    rule_id: str
    kind: ComboKind
    trigger_skill_id: str
    followup_skill_id: str
    required_stacks: int = 1
    window_sec: float = 1.0

    def __post_init__(self) -> None:
        if not self.rule_id:
            raise ValueError("组合技规则 ID 不得为空")
        if not self.trigger_skill_id or not self.followup_skill_id:
            raise ValueError(f"组合技引用的技能 ID 不得为空：{self.rule_id}")
        if self.required_stacks < 1:
            raise ValueError(f"组合技层数必须 >= 1：{self.rule_id}")
        if self.kind is ComboKind.SEQUENCE and self.required_stacks != 1:
            raise ValueError(f"SEQUENCE 的 required_stacks 必须为 1：{self.rule_id}")
        if self.window_sec <= 0:
            raise ValueError(f"组合技衔接窗口必须为正：{self.rule_id}")


@dataclass(frozen=True, slots=True)
class JobSkillProfile:
    """一个职业的完整技能档案：攻击 + 位移 + 增益 + 组合技 + 喂宠。"""

    attacks: tuple[AttackSkillSpec, ...]
    dashes: tuple[DashSkillSpec, ...] = ()
    buffs: tuple[BuffSkillSpec, ...] = ()
    combos: tuple[ComboRuleSpec, ...] = ()
    pet_feed: PetFeedSpec | None = None

    def __post_init__(self) -> None:
        seen_skills: set[str] = set()
        for skill in (*self.attacks, *self.dashes, *self.buffs):
            if skill.skill_id in seen_skills:
                raise ValueError(f"技能 ID 重复：{skill.skill_id}")
            seen_skills.add(skill.skill_id)

        seen_rules: set[str] = set()
        for rule in self.combos:
            if rule.rule_id in seen_rules:
                raise ValueError(f"组合技规则 ID 重复：{rule.rule_id}")
            seen_rules.add(rule.rule_id)
            for skill_id in (rule.trigger_skill_id, rule.followup_skill_id):
                if skill_id not in seen_skills:
                    raise ValueError(
                        f"组合技 {rule.rule_id} 引用了未定义的技能：{skill_id}"
                    )

    # ---------------- 查询 ----------------

    def get_skill_by_id(
        self, skill_id: str
    ) -> AttackSkillSpec | DashSkillSpec | BuffSkillSpec | None:
        """按 ID 查技能；未定义返回 None（调用方必须显式处理）。"""
        for skill in (*self.attacks, *self.dashes, *self.buffs):
            if skill.skill_id == skill_id:
                return skill
        return None

    def attack(self, skill_id: str) -> AttackSkillSpec | None:
        for skill in self.attacks:
            if skill.skill_id == skill_id:
                return skill
        return None

    def dash(self, skill_id: str) -> DashSkillSpec | None:
        for skill in self.dashes:
            if skill.skill_id == skill_id:
                return skill
        return None

    def buff(self, skill_id: str) -> BuffSkillSpec | None:
        for skill in self.buffs:
            if skill.skill_id == skill_id:
                return skill
        return None

    def combo(self, rule_id: str) -> ComboRuleSpec | None:
        for rule in self.combos:
            if rule.rule_id == rule_id:
                return rule
        return None

    # ---------------- 攻击覆盖 ----------------

    def count_hits(
        self,
        skill: AttackSkillSpec,
        px: float,
        py: float,
        facing: int,
        monsters: Sequence[tuple[float, float]],
    ) -> int:
        """纯几何统计该技能能命中多少只怪；facing 为 1 右 / -1 左。"""
        if facing not in (1, -1):
            raise ValueError(f"朝向必须是 1 或 -1：{facing}")
        hits = 0
        for monster_x, monster_y in monsters:
            dy = float(monster_y) - py
            if dy < 0:
                if -dy > skill.range_up:
                    continue
            elif dy > skill.range_down:
                continue

            forward = (float(monster_x) - px) * facing
            if forward >= 0:
                if forward <= skill.range_front:
                    hits += 1
            elif -forward <= skill.range_back:
                hits += 1
        return hits

    # ---------------- 位移安全 ----------------

    def is_dash_safe(
        self,
        dash: DashSkillSpec,
        px: float,
        facing: int,
        platform: PlatformNode,
        edge_margin: float = DEFAULT_EDGE_MARGIN,
    ) -> bool:
        """位移落点是否仍落在当前平台的安全区间内（距悬崖留出 edge_margin）。"""
        if facing not in (1, -1):
            raise ValueError(f"朝向必须是 1 或 -1：{facing}")
        if edge_margin < 0:
            raise ValueError(f"边缘余量不得为负：{edge_margin}")
        landing = px + facing * dash.dash_distance
        return (platform.x_min + edge_margin) <= landing <= (platform.x_max - edge_margin)

    def can_trigger_dash(
        self,
        dash: DashSkillSpec,
        px: float,
        py: float,
        facing: int,
        platform: PlatformNode,
        monsters: Sequence[tuple[float, float]],
    ) -> bool:
        """安全落点 + 触发条件（有怪类位移要求前方触发距离内存在怪物）。"""
        if not self.is_dash_safe(dash, px, facing, platform):
            return False
        if dash.kind is DashKind.FREE_BLINK:
            return True
        for monster_x, _monster_y in monsters:
            forward = (float(monster_x) - px) * facing
            if forward <= 0:
                continue
            if dash.min_trigger_dist <= forward <= dash.max_trigger_dist:
                return True
        return False


# ---------------- 技能档案文件加载 ----------------

_ATTACK_KIND_BY_VALUE = {kind.value: kind for kind in AttackKind}
_ALLOWED_TOP_LEVEL = {
    "schema_version",
    "job_id",
    "job_name",
    "description",
    "calibration_status",
    "skills",
}
_ALLOWED_SKILL_FIELDS = {
    "skill_id",
    "key",
    "kind",
    "reach_front",
    "reach_back",
    "reach_up",
    "reach_down",
    "damage_weight",
    "cooldown_sec",
    "cast_lock_sec",
    "recovery_sec",
    "hitbox_inset",
    "can_hold",
    "calibration_status",
    "note",
}
_REQUIRED_SKILL_FIELDS = (
    "skill_id",
    "key",
    "kind",
    "reach_front",
    "reach_back",
    "reach_up",
    "reach_down",
    "damage_weight",
    "cooldown_sec",
    "cast_lock_sec",
    "recovery_sec",
    "hitbox_inset",
)


def _skill_number(value: Any, name: str, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 的 {name} 必须是数字：{value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} 的 {name} 必须是有限数字：{value!r}")
    return number


def _skill_status(value: Any, name: str, label: str) -> str:
    status = str(value)
    if status not in VALID_SKILL_STATUSES:
        raise ValueError(
            f"{label} 的 {name} 标定状态非法：{status!r}"
            f"（只能是 {SKILL_STATUS_UNVERIFIED}/{SKILL_STATUS_MEASURED}，"
            "没有实测数据必须写「待实机标定」）"
        )
    return status


def job_profile_from_mapping(
    data: Any, *, label: str = "技能档案"
) -> tuple[JobSkillProfile, dict[str, str]]:
    """从 JSON 对象构造技能档案，返回（职业档案, 每个技能的标定状态）。"""
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} 顶层必须是对象：{type(data).__name__}")
    unknown = sorted(set(str(key) for key in data) - _ALLOWED_TOP_LEVEL)
    if unknown:
        raise ValueError(f"{label} 含未知顶层字段：{unknown}")
    if "schema_version" not in data:
        raise ValueError(f"{label} 缺少 schema_version（当前要求 {SKILL_SCHEMA_VERSION}）")
    version = data.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise ValueError(f"{label} 的 schema_version 必须是整数：{version!r}")
    if version != SKILL_SCHEMA_VERSION:
        raise ValueError(
            f"{label} 的 schema_version 不兼容：期望 {SKILL_SCHEMA_VERSION}，实际 {version}"
        )
    job_id = str(data.get("job_id") or "").strip()
    if not job_id:
        raise ValueError(f"{label} 缺少 job_id")
    default_status = _skill_status(
        data.get("calibration_status", SKILL_STATUS_UNVERIFIED), "calibration_status", label
    )

    raw_skills = data.get("skills")
    if not isinstance(raw_skills, (list, tuple)) or not raw_skills:
        raise ValueError(f"{label} 的 skills 必须是非空数组")

    attacks: list[AttackSkillSpec] = []
    statuses: dict[str, str] = {}
    for index, raw in enumerate(raw_skills):
        item_label = f"{label} 第 {index + 1} 个技能"
        if not isinstance(raw, Mapping):
            raise ValueError(f"{item_label} 必须是对象：{raw!r}")
        unknown_fields = sorted(set(str(key) for key in raw) - _ALLOWED_SKILL_FIELDS)
        if unknown_fields:
            raise ValueError(f"{item_label} 含未知字段：{unknown_fields}")
        missing = [name for name in _REQUIRED_SKILL_FIELDS if name not in raw]
        if missing:
            raise ValueError(f"{item_label} 缺少必填字段：{missing}")
        skill_id = str(raw.get("skill_id") or "").strip()
        if not skill_id:
            raise ValueError(f"{item_label} 的 skill_id 不得为空")
        kind_text = str(raw.get("kind") or "").strip()
        kind = _ATTACK_KIND_BY_VALUE.get(kind_text)
        if kind is None:
            raise ValueError(
                f"{item_label} 的攻击形态非法：{kind_text!r}"
                f"（支持：{', '.join(sorted(_ATTACK_KIND_BY_VALUE))}）"
            )
        status = _skill_status(
            raw.get("calibration_status", default_status), "calibration_status", item_label
        )
        attacks.append(
            AttackSkillSpec(
                skill_id=skill_id,
                key=str(raw.get("key") or ""),
                kind=kind,
                range_front=_skill_number(raw["reach_front"], "reach_front", item_label),
                range_back=_skill_number(raw["reach_back"], "reach_back", item_label),
                range_up=_skill_number(raw["reach_up"], "reach_up", item_label),
                range_down=_skill_number(raw["reach_down"], "reach_down", item_label),
                damage_weight=_skill_number(raw["damage_weight"], "damage_weight", item_label),
                cooldown_sec=_skill_number(raw["cooldown_sec"], "cooldown_sec", item_label),
                cast_lock_sec=_skill_number(raw["cast_lock_sec"], "cast_lock_sec", item_label),
                can_hold=bool(raw.get("can_hold", True)),
                recovery_sec=_skill_number(raw["recovery_sec"], "recovery_sec", item_label),
                hitbox_inset=_skill_number(raw["hitbox_inset"], "hitbox_inset", item_label),
            )
        )
        statuses[skill_id] = status

    return JobSkillProfile(attacks=tuple(attacks)), statuses


def load_job_profile(path: str | Path = DEFAULT_SKILL_PATH) -> tuple[JobSkillProfile, dict[str, str]]:
    """读取技能档案文件；缺失或结构非法一律抛中文错误，绝不猜技能参数。"""
    resolved = Path(path)
    if not resolved.is_file():
        raise ValueError(
            f"技能档案不存在：{resolved}；请放入职业档案（参考 {DEFAULT_SKILL_PATH}）"
            "或改用内置最小技能配置"
        )
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"技能档案 JSON 解析失败：{resolved}（{exc}）") from exc
    return job_profile_from_mapping(data, label=str(resolved))
