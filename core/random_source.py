"""可复现随机源：一次抽样完全由 (seed, stream, tag, tick, index) 五元组决定。

拟人化的「走神概率、走神时长、休息冷却、微调脉冲方向」都需要可回放：
只要 seed 相同、调用顺序相同，重放得到的每个值完全一致，并且每次抽样都会
留下五元组记录，供黑匣子/日志复盘。

设计取舍：
- 不使用内置 ``random.Random`` 的全局状态，而是对五元组做 BLAKE2b 摘要，
  因此某个 stream 的抽样次数变化不会污染其他 stream 的结果；
- 记录环形缓冲有上限，``drain()`` 取走并清空，避免长跑占用内存；
- 只做「取值与记账」，不做任何决策。
"""

from __future__ import annotations

import hashlib
import logging
from collections import deque
from dataclasses import dataclass

DEFAULT_SEED = 20240101
DEFAULT_MAX_RECORDS = 1024

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RandomDraw:
    """一次随机抽样的完整复现信息（五元组 + 实际取值）。"""

    seed: int
    stream: str
    tag: str
    tick: int
    index: int
    value: float

    def to_token(self) -> str:
        """压成一行短文本，便于写进日志/黑匣子的 debug_meta。"""
        return (
            f"{self.seed}:{self.stream}:{self.tag}:{self.tick}:{self.index}"
            f"={self.value:.6f}"
        )


class RandomSource:
    """确定性随机源：同 seed 同调用序列 → 同结果；每帧可显式推进 tick。"""

    def __init__(self, seed: int = DEFAULT_SEED, max_records: int = DEFAULT_MAX_RECORDS) -> None:
        if max_records < 1:
            raise ValueError(f"随机记录上限必须 >= 1：{max_records}")
        self._seed = int(seed)
        self._max_records = int(max_records)
        self._tick = 0
        self._counters: dict[tuple[str, str, int], int] = {}
        self._records: deque[RandomDraw] = deque(maxlen=self._max_records)
        self._total = 0

    # ---------------- 只读属性 ----------------

    @property
    def seed(self) -> int:
        return self._seed

    @property
    def tick(self) -> int:
        return self._tick

    @property
    def total_draws(self) -> int:
        """累计抽样次数（不受环形缓冲淘汰影响）。"""
        return self._total

    def recent(self, limit: int | None = None) -> tuple[RandomDraw, ...]:
        """当前缓冲内的抽样记录（旧 → 新），不改变缓冲。"""
        records = tuple(self._records)
        if limit is None or limit >= len(records):
            return records
        return records[-int(limit) :]

    def drain(self) -> tuple[RandomDraw, ...]:
        """取走并清空当前记录；供每帧写入黑匣子/日志。"""
        records = tuple(self._records)
        self._records.clear()
        return records

    # ---------------- tick 推进 ----------------

    def set_tick(self, tick: int) -> None:
        self._tick = max(0, int(tick))

    def next_tick(self) -> int:
        """推进一帧（主循环每帧调用一次），返回新 tick。"""
        self._tick += 1
        return self._tick

    # ---------------- 抽样 ----------------

    def draw(self, stream: str, tag: str = "") -> float:
        """返回 [0, 1) 均匀分布值，并记录五元组。"""
        return self._record_and_value(stream, tag)

    def uniform(self, low: float, high: float, stream: str, tag: str = "") -> float:
        """返回 [low, high) 均匀分布值（low > high 时自动交换）。"""
        lower = float(low)
        upper = float(high)
        if lower > upper:
            lower, upper = upper, lower
        return lower + (upper - lower) * self._record_and_value(stream, tag)

    def randint(self, low: int, high: int, stream: str, tag: str = "") -> int:
        """返回 [low, high] 闭区间整数（low > high 时自动交换）。"""
        lower = int(low)
        upper = int(high)
        if lower > upper:
            lower, upper = upper, lower
        span = upper - lower + 1
        index = min(span - 1, int(self._record_and_value(stream, tag) * span))
        return lower + index

    def chance(self, probability: float, stream: str, tag: str = "") -> bool:
        """以 probability 的概率返回 True；p<=0 直接 False，p>=1 直接 True（不消耗抽样）。"""
        p = min(1.0, max(0.0, float(probability)))
        if p <= 0.0:
            return False
        if p >= 1.0:
            return True
        return self._record_and_value(stream, tag) < p

    # ---------------- 内部 ----------------

    def _record_and_value(self, stream: str, tag: str) -> float:
        name = str(stream)
        label = str(tag)
        key = (name, label, self._tick)
        index = self._counters.get(key, 0)
        self._counters[key] = index + 1
        value = self._value(name, label, self._tick, index)
        self._records.append(
            RandomDraw(
                seed=self._seed,
                stream=name,
                tag=label,
                tick=self._tick,
                index=index,
                value=value,
            )
        )
        self._total += 1
        # 日志也是可回放载体：DEBUG 级记录五元组，排查时开 debug 即可复现
        logger.debug(
            "random seed=%d stream=%s tag=%s tick=%d index=%d value=%.6f",
            self._seed,
            name,
            label,
            self._tick,
            index,
            value,
        )
        return value

    def _value(self, stream: str, tag: str, tick: int, index: int) -> float:
        """五元组 → [0,1) 值；与调用顺序无关，跨进程稳定。"""
        material = f"{self._seed}|{stream}|{tag}|{tick}|{index}".encode("utf-8")
        digest = hashlib.blake2b(material, digest_size=8).digest()
        return int.from_bytes(digest, "big") / float(1 << 64)
