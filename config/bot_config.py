"""双模式配置体系：小白默认预设 + 进阶局部微调 + 高危参数安全护栏。

- `BotConfig.standard(...)`：一行生成"小白全功能默认"配置，开箱即用；
- `BotConfig.advanced(..., overrides={...})`：在默认预设上按 "分组.字段" 路径局部覆盖；
- `__post_init__` 统一执行 Clamp：手滑把安全边距/急停阈值改崩也会被夹回安全下限。

本模块只有纯数据与校验，不含任何计时器、状态机或硬件调用。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from config.skill_profile import JobSkillProfile

logger = logging.getLogger(__name__)

#: 支持的目标帧率档位（UI 只给这两个按钮）
SUPPORTED_TARGET_FPS = (30, 60)

# 安全护栏下限（改崩也能被夹回来）
EDGE_MARGIN_FLOOR = 10.0
MIN_FAILED_POTIONS_FLOOR = 2
STUCK_TIMEOUT_FLOOR_SEC = 1.0
EDGE_BLOCK_TTL_FLOOR_SEC = 5.0
BLIND_TIMEOUT_FLOOR_SEC = 0.1
MIN_POTION_THRESHOLD = 0.2
MAX_POTION_THRESHOLD = 0.95
# 紧急血量：低于该值直接 P0 停手，必须严格低于喝药阈值；0 表示不启用
MIN_EMERGENCY_HP_THRESHOLD = 0.0
EMERGENCY_HP_GAP = 0.01
IDLE_PAUSE_COOLDOWN_FLOOR_SEC = 2.0
IDLE_PROBE_INTERVAL_FLOOR_SEC = 0.02
IDLE_PROBE_INTERVAL_CEIL_SEC = 1.0
REST_RECOVER_CAP_CEIL = 0.85
REST_INTERRUPT_COOLDOWN_CEIL_SEC = 600.0
REST_WAKE_JITTER_CEIL = 0.10

_TUNING_GROUPS = ("combat", "fatigue", "humanize", "safety", "performance")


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
    """精力与疲劳：消耗/恢复速率、三档阈值、就地休息与打断冷却。"""

    # 完整精力周期 1~2 小时：默认按活跃 80 分钟从 1.0 消耗到休息阈值 0.25，
    # 再加安全区随机休息 3~10 分钟，总周期约 83~90 分钟。
    energy_drain_per_sec: float = 0.00015625
    energy_gain_per_sec: float = 4.0
    patrol_energy_threshold: float = 0.65
    rest_energy_threshold: float = 0.25
    recover_energy_threshold: float = 0.90
    # 安全区休息时长随机区间：3~10 分钟
    min_rest_sec: float = 180.0
    max_rest_sec: float = 600.0
    # 怪物刷新间隙的短休息：1~10 秒，随机间隔触发
    short_rest_sec: tuple[float, float] = (1.0, 10.0)
    short_rest_interval_sec: tuple[float, float] = (300.0, 900.0)
    # 就地休息被打断时，按已休息时长比例补回的精力上限（低于 recover 阈值，
    # 保证"没睡够"不会被误当成"睡饱了"）
    rest_recover_cap: float = 0.85
    # 被打断后进入的"先清怪、别立刻再睡"共享冷却区间（秒）
    rest_interrupt_cooldown: tuple[float, float] = (45.0, 60.0)
    # 自然睡醒时的额外随机抖动；下限恒为 recover_energy_threshold，绝不低于它
    rest_wake_jitter: float = 0.0
    # 精力连续影响刷怪效率与失误：精力 0 时的额外攻击间隔与失误概率上限
    attack_interval_penalty_sec: float = 0.65
    attack_miss_prob_max: float = 0.30
    edge_mistake_prob_max: float = 0.30


@dataclass(frozen=True, slots=True)
class HumanizeTuning:
    """拟人化：锁敌粘性、扫图惯性、失败边遗忘冷却、手速、走神与 P5 微调。"""

    target_stickiness: float = 1.5
    direction_inertia: float = 0.8
    edge_block_ttl_sec: float = 45.0
    reaction_delay_sec: float = 0.08
    idle_pause_probability: float = 0.03
    idle_pause_duration: tuple[float, float] = (0.2, 0.6)
    idle_pause_cooldown_sec: float = 12.0
    idle_pause_probe_interval_sec: float = 0.1
    nudge_interval_sec: float = 8.0
    nudge_pulse_ms: int = 60


@dataclass(frozen=True, slots=True)
class SafetyTuning:
    """安全护栏：喝药阈值、急停计数、卡死判定、避嫌与悬崖边距。"""

    potion_hp_threshold: float = 0.45
    potion_mp_threshold: float = 0.30
    emergency_hp_threshold: float = 0.0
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
class PerformanceTuning:
    """性能档：决定主循环目标帧率（好机器用 60，差机器用 30）。"""

    #: 目标 FPS：只允许 30 或 60，其他值按最近档位归一。
    #: 默认 60：采集与感知都跑在后台线程，主循环实测 <1ms/帧，
    #: 跑 30 帧等于把抓到的另一半画面白扔（信息获取速度被主循环浪费掉）。
    target_fps: int = 60

    @property
    def step_interval_sec(self) -> float:
        """主循环目标步长（秒）。"""
        return 1.0 / float(self.target_fps)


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
    performance: PerformanceTuning = field(default_factory=PerformanceTuning)

    def __post_init__(self) -> None:
        if not self.map_id:
            raise ValueError("地图 ID 不得为空")
        self._clamp_safety()
        self._clamp_humanize()
        self._clamp_combat()
        self._clamp_fatigue()
        self._clamp_performance()

    def _clamp_performance(self) -> None:
        raw = int(self.performance.target_fps)
        # 只保留两个实测档位：选错了就归到更稳的一档，不引入未验证的中间值
        target = min(SUPPORTED_TARGET_FPS, key=lambda fps: abs(fps - raw))
        if target != raw:
            logger.warning("目标帧率 %d 不在支持档位 %s，已归一为 %d", raw, SUPPORTED_TARGET_FPS, target)
        object.__setattr__(self, "performance", replace(self.performance, target_fps=target))

    def _clamp_safety(self) -> None:
        safety = self.safety
        potion_hp = min(
            MAX_POTION_THRESHOLD, max(MIN_POTION_THRESHOLD, safety.potion_hp_threshold)
        )
        object.__setattr__(
            self,
            "safety",
            replace(
                safety,
                edge_margin=max(EDGE_MARGIN_FLOOR, safety.edge_margin),
                max_failed_potions=max(MIN_FAILED_POTIONS_FLOOR, safety.max_failed_potions),
                stuck_timeout_sec=max(STUCK_TIMEOUT_FLOOR_SEC, safety.stuck_timeout_sec),
                blind_timeout_sec=max(BLIND_TIMEOUT_FLOOR_SEC, safety.blind_timeout_sec),
                potion_hp_threshold=potion_hp,
                potion_mp_threshold=min(
                    MAX_POTION_THRESHOLD, max(MIN_POTION_THRESHOLD, safety.potion_mp_threshold)
                ),
                emergency_hp_threshold=min(
                    potion_hp - EMERGENCY_HP_GAP,
                    max(MIN_EMERGENCY_HP_THRESHOLD, safety.emergency_hp_threshold),
                ),
            ),
        )

    def _clamp_humanize(self) -> None:
        humanize = self.humanize
        low, high = humanize.idle_pause_duration
        low = max(0.0, float(low))
        high = max(low, float(high))
        object.__setattr__(
            self,
            "humanize",
            replace(
                humanize,
                edge_block_ttl_sec=max(EDGE_BLOCK_TTL_FLOOR_SEC, humanize.edge_block_ttl_sec),
                idle_pause_probability=min(0.5, max(0.0, humanize.idle_pause_probability)),
                idle_pause_duration=(low, high),
                idle_pause_cooldown_sec=max(
                    IDLE_PAUSE_COOLDOWN_FLOOR_SEC, humanize.idle_pause_cooldown_sec
                ),
                idle_pause_probe_interval_sec=min(
                    IDLE_PROBE_INTERVAL_CEIL_SEC,
                    max(IDLE_PROBE_INTERVAL_FLOOR_SEC, humanize.idle_pause_probe_interval_sec),
                ),
                nudge_interval_sec=max(1.0, humanize.nudge_interval_sec),
                nudge_pulse_ms=min(200, max(0, int(humanize.nudge_pulse_ms))),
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
        # 打断补回上限必须低于"睡饱"阈值，否则会出现刚被打断就想再睡的抖动
        cap = min(
            REST_RECOVER_CAP_CEIL,
            recover - 0.01,
            max(rest, float(fatigue.rest_recover_cap)),
        )
        cooldown_low, cooldown_high = fatigue.rest_interrupt_cooldown
        cooldown_low = min(
            REST_INTERRUPT_COOLDOWN_CEIL_SEC, max(0.0, float(cooldown_low))
        )
        cooldown_high = min(
            REST_INTERRUPT_COOLDOWN_CEIL_SEC, max(cooldown_low, float(cooldown_high))
        )
        min_rest = max(0.0, float(fatigue.min_rest_sec))
        max_rest = max(min_rest, float(fatigue.max_rest_sec))
        short_low = min(10.0, max(0.0, float(fatigue.short_rest_sec[0])))
        short_high = min(10.0, max(short_low, float(fatigue.short_rest_sec[1])))
        interval_low = max(0.0, float(fatigue.short_rest_interval_sec[0]))
        interval_high = max(interval_low, float(fatigue.short_rest_interval_sec[1]))
        object.__setattr__(
            self,
            "fatigue",
            replace(
                fatigue,
                rest_energy_threshold=rest,
                patrol_energy_threshold=patrol,
                recover_energy_threshold=recover,
                rest_recover_cap=cap,
                min_rest_sec=min_rest,
                max_rest_sec=max_rest,
                short_rest_sec=(short_low, short_high),
                short_rest_interval_sec=(interval_low, interval_high),
                rest_interrupt_cooldown=(cooldown_low, cooldown_high),
                rest_wake_jitter=min(
                    REST_WAKE_JITTER_CEIL, max(0.0, float(fatigue.rest_wake_jitter))
                ),
                attack_interval_penalty_sec=min(
                    5.0, max(0.0, float(fatigue.attack_interval_penalty_sec))
                ),
                attack_miss_prob_max=min(
                    1.0, max(0.0, float(fatigue.attack_miss_prob_max))
                ),
                edge_mistake_prob_max=min(
                    1.0, max(0.0, float(fatigue.edge_mistake_prob_max))
                ),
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
