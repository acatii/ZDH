"""双模式配置体系：小白默认预设 + 进阶局部微调 + 高危参数安全护栏。

- `BotConfig.standard(...)`：一行生成"小白全功能默认"配置，开箱即用；
- `BotConfig.advanced(..., overrides={...})`：在默认预设上按 "分组.字段" 路径局部覆盖；
- `__post_init__` 统一执行 Clamp：手滑把安全边距/急停阈值改崩也会被夹回安全下限。

本模块只有纯数据与校验，不含任何计时器、状态机或硬件调用。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from config.skill_profile import JobSkillProfile

# 安全护栏下限（改崩也能被夹回来）
EDGE_MARGIN_FLOOR = 10.0
MIN_FAILED_POTIONS_FLOOR = 2
STUCK_TIMEOUT_FLOOR_SEC = 1.0
EDGE_BLOCK_TTL_FLOOR_SEC = 5.0
BLIND_TIMEOUT_FLOOR_SEC = 0.1
MIN_POTION_THRESHOLD = 0.2
MAX_POTION_THRESHOLD = 0.95

_TUNING_GROUPS = ("combat", "fatigue", "humanize", "safety")


class ConfigMode(Enum):
    """配置模式：普通（小白默认）与进阶（局部微调）。"""

    NORMAL = "normal"
    ADVANCED = "advanced"


@dataclass(frozen=True, slots=True)
class CombatTuning:
    """战斗偏好：群攻门槛、单体优先、爆发时机、推怪聚怪。"""

    aoe_min_monsters: int = 2
    single_target_max: int = 1
    prefer_single_when_weak: bool = True
    weak_monster_hp_ratio: float = 0.35
    burst_min_monsters: int = 3
    push_gather_enabled: bool = True
    aoe_spread_ratio: float = 1.6
    hold_basic_attack: bool = True


@dataclass(frozen=True, slots=True)
class FatigueTuning:
    """精力与疲劳：消耗/恢复速率与三档阈值。"""

    energy_drain_per_sec: float = 1.5
    energy_gain_per_sec: float = 4.0
    patrol_energy_threshold: float = 0.65
    rest_energy_threshold: float = 0.25
    recover_energy_threshold: float = 0.90
    min_rest_sec: float = 8.0
    max_rest_sec: float = 25.0


@dataclass(frozen=True, slots=True)
class HumanizeTuning:
    """拟人化：锁敌粘性、扫图惯性、失败边遗忘冷却、手速与走神。"""

    target_stickiness: float = 1.5
    direction_inertia: float = 0.8
    edge_block_ttl_sec: float = 45.0
    reaction_delay_sec: float = 0.08
    idle_pause_probability: float = 0.03
    idle_pause_duration: tuple[float, float] = (0.2, 0.6)


@dataclass(frozen=True, slots=True)
class SafetyTuning:
    """安全护栏：喝药阈值、急停计数、卡死判定、避嫌与悬崖边距。"""

    potion_hp_threshold: float = 0.45
    potion_mp_threshold: float = 0.30
    potion_retry_sec: float = 0.5
    max_failed_potions: int = 4
    stuck_timeout_sec: float = 2.5
    blind_timeout_sec: float = 0.25
    other_player_avoid_radius: float = 160.0
    other_player_penalty: float = 4.0
    edge_margin: float = 15.0
    hp_key: str = "1"
    mp_key: str = "2"


@dataclass(frozen=True, slots=True)
class BotConfig:
    """一份完整的机器人运行配置。"""

    map_id: str
    skills: JobSkillProfile
    mode: ConfigMode = ConfigMode.NORMAL
    combat: CombatTuning = field(default_factory=CombatTuning)
    fatigue: FatigueTuning = field(default_factory=FatigueTuning)
    humanize: HumanizeTuning = field(default_factory=HumanizeTuning)
    safety: SafetyTuning = field(default_factory=SafetyTuning)

    def __post_init__(self) -> None:
        if not self.map_id:
            raise ValueError("地图 ID 不得为空")
        self._clamp_safety()
        self._clamp_humanize()
        self._clamp_combat()
        self._clamp_fatigue()

    def _clamp_safety(self) -> None:
        safety = self.safety
        object.__setattr__(
            self,
            "safety",
            replace(
                safety,
                edge_margin=max(EDGE_MARGIN_FLOOR, safety.edge_margin),
                max_failed_potions=max(MIN_FAILED_POTIONS_FLOOR, safety.max_failed_potions),
                stuck_timeout_sec=max(STUCK_TIMEOUT_FLOOR_SEC, safety.stuck_timeout_sec),
                blind_timeout_sec=max(BLIND_TIMEOUT_FLOOR_SEC, safety.blind_timeout_sec),
                potion_hp_threshold=min(
                    MAX_POTION_THRESHOLD, max(MIN_POTION_THRESHOLD, safety.potion_hp_threshold)
                ),
                potion_mp_threshold=min(
                    MAX_POTION_THRESHOLD, max(MIN_POTION_THRESHOLD, safety.potion_mp_threshold)
                ),
            ),
        )

    def _clamp_humanize(self) -> None:
        humanize = self.humanize
        object.__setattr__(
            self,
            "humanize",
            replace(
                humanize,
                edge_block_ttl_sec=max(EDGE_BLOCK_TTL_FLOOR_SEC, humanize.edge_block_ttl_sec),
                idle_pause_probability=min(0.5, max(0.0, humanize.idle_pause_probability)),
                reaction_delay_sec=max(0.0, humanize.reaction_delay_sec),
            ),
        )

    def _clamp_combat(self) -> None:
        combat = self.combat
        object.__setattr__(
            self,
            "combat",
            replace(
                combat,
                aoe_min_monsters=max(1, combat.aoe_min_monsters),
                burst_min_monsters=max(1, combat.burst_min_monsters),
                single_target_max=max(1, combat.single_target_max),
            ),
        )

    def _clamp_fatigue(self) -> None:
        fatigue = self.fatigue
        rest = min(0.90, max(0.05, fatigue.rest_energy_threshold))
        patrol = min(0.98, max(rest + 0.05, fatigue.patrol_energy_threshold))
        recover = min(1.0, max(patrol + 0.01, fatigue.recover_energy_threshold))
        object.__setattr__(
            self,
            "fatigue",
            replace(
                fatigue,
                rest_energy_threshold=rest,
                patrol_energy_threshold=patrol,
                recover_energy_threshold=recover,
            ),
        )

    # ---------------- 预设构造 ----------------

    @classmethod
    def standard(cls, map_id: str, skills: JobSkillProfile) -> BotConfig:
        """小白默认预设：全功能开启，全部参数取安全默认值。"""
        return cls(map_id=map_id, skills=skills, mode=ConfigMode.NORMAL)

    @classmethod
    def advanced(
        cls,
        map_id: str,
        skills: JobSkillProfile,
        overrides: dict[str, Any] | None = None,
    ) -> BotConfig:
        """进阶微调：在默认预设上按 "分组.字段" 覆盖，最后统一过安全护栏。"""
        config = cls.standard(map_id, skills)
        for path, value in (overrides or {}).items():
            key = str(path)
            group, _, fname = key.partition(".")
            if not fname:
                if group not in ("map_id", "mode"):
                    raise ValueError(f"未知覆盖项：{key}")
                object.__setattr__(config, group, value)
                continue
            if group not in _TUNING_GROUPS:
                raise ValueError(f"未知配置分组：{key}")
            sub = getattr(config, group)
            if not hasattr(sub, fname):
                raise ValueError(f"未知配置字段：{key}")
            object.__setattr__(config, group, replace(sub, **{fname: value}))
        object.__setattr__(config, "mode", ConfigMode.ADVANCED)
        config.__post_init__()
        return config
