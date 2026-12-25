"""拟人化疲劳系数：精力越低，动作越"慢半拍"，但绝不碰安全路径。

系数只允许作用在三个面：
1. 走神概率  idle_pause_probability × k_prob；
2. 走神时长  idle_pause_duration × k_dur；
3. P5 微调脉冲时长 × k_dur（经 ActionIntent.debug_meta 传给 Executor）。

明确禁止作用的面（由单元测试守住）：刹车增益、连续按住时长、攻击/喝药/
测谎/急停等任何 P0~P2 安全动作。

单调性要求「更累不得更快」：精力越低，k_prob / k_dur 只能不变或变大，
不会出现"越累越利索"的反直觉行为。
"""

from __future__ import annotations

from dataclasses import dataclass

FACTOR_MIN = 0.60
FACTOR_MAX = 1.80
NEUTRAL_ENERGY = 0.70
FACTOR_SPAN = 0.80
#: 精力连续影响刷怪效率：满精力 1.0，空精力降到该下限
EFFICIENCY_MIN = 0.55
#: 精力低于该值后逐步出现失误，越低失误概率越高
MISTAKE_ONSET_ENERGY = 0.85


@dataclass(frozen=True, slots=True)
class FatigueFactors:
    """一帧的疲劳系数快照（只读，随 debug_meta 跨层传递）。

    - efficiency：刷怪效率倍率，随精力线性下降（0.55~1.0）；
    - mistake_risk：失误风险 0~1，精力低于 onset 后逐步升高；
    - k_prob / k_dur：走神概率与时长系数。
    """

    k_prob: float
    k_dur: float
    energy: float
    efficiency: float = 1.0
    mistake_risk: float = 0.0


def fatigue_factors(energy: float) -> FatigueFactors:
    """把精力映射为连续系数：越累效率越低、失误风险越高、走神越久。"""
    level = min(1.0, max(0.0, float(energy)))
    raw = 1.0 + (NEUTRAL_ENERGY - level) * FACTOR_SPAN
    factor = min(FACTOR_MAX, max(FACTOR_MIN, raw))
    efficiency = EFFICIENCY_MIN + (1.0 - EFFICIENCY_MIN) * level
    mistake_risk = max(
        0.0, (MISTAKE_ONSET_ENERGY - level) / MISTAKE_ONSET_ENERGY
    )
    mistake_risk = min(1.0, mistake_risk)
    return FatigueFactors(
        k_prob=factor,
        k_dur=factor,
        energy=level,
        efficiency=efficiency,
        mistake_risk=mistake_risk,
    )
