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


@dataclass(frozen=True, slots=True)
class FatigueFactors:
    """一帧的疲劳系数快照（只读，随 debug_meta 跨层传递）。"""

    k_prob: float
    k_dur: float
    energy: float


def fatigue_factors(energy: float) -> FatigueFactors:
    """把精力映射为拟人化系数：0.0 → 1.56，0.7 → 1.00，1.0 → 0.76。"""
    level = min(1.0, max(0.0, float(energy)))
    raw = 1.0 + (NEUTRAL_ENERGY - level) * FACTOR_SPAN
    factor = min(FACTOR_MAX, max(FACTOR_MIN, raw))
    return FatigueFactors(k_prob=factor, k_dur=factor, energy=level)
