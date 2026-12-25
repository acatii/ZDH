"""逐帧路径的日志节流：同一现象在窗口期内只打印一次。

为什么需要它：采集与感知在故障期会**以帧率**重复同一条告警——全黑加载帧、小地图配准
失败、白框内容区抽取失败、抓屏异常。60 帧下每帧一条就是每秒 60 行，日志文件瞬间膨胀，
真正的告警被淹没，日志 I/O 还会反过来吃掉主循环预算。

使用边界：
- 只用于「同样的现象反复出现」的路径；状态切换（恢复/退出/升级）必须直接打一条，
  否则会掩盖关键转折点；
- 调用方传入自己的 `logger`，保证日志归属仍是原模块，不改变既有按模块过滤的日志配置。
"""

from __future__ import annotations

import logging
import time

#: 默认节流窗口（秒）：与项目既有的「5s 去重」约定一致
DEFAULT_THROTTLE_SEC = 5.0


class LogThrottle:
    """按 key 记录上次放行时刻，窗口内的重复日志直接丢弃。

    线程安全说明：只用于「单属主」路径（采集线程或感知线程各自持有一份），
    跨线程共享同一个实例需要调用方自行加锁；`dict` 的读写本身不会损坏，
    最坏情况是窗口边界多打一条，不影响正确性。
    """

    __slots__ = ("_interval_sec", "_last_at")

    def __init__(self, interval_sec: float = DEFAULT_THROTTLE_SEC) -> None:
        if interval_sec < 0.0:
            raise ValueError(f"节流窗口不得为负：{interval_sec}")
        self._interval_sec = float(interval_sec)
        self._last_at: dict[str, float] = {}

    @property
    def interval_sec(self) -> float:
        """默认节流窗口（秒）。"""
        return self._interval_sec

    def allow(
        self,
        key: str,
        now: float | None = None,
        interval_sec: float | None = None,
    ) -> bool:
        """该 key 此刻是否允许打印；返回 True 时同时刷新时间戳。"""
        window = self._interval_sec if interval_sec is None else float(interval_sec)
        timestamp = time.monotonic() if now is None else float(now)
        last = self._last_at.get(key)
        if last is not None and timestamp - last < window:
            return False
        self._last_at[key] = timestamp
        return True

    def log(
        self,
        logger: logging.Logger,
        level: int,
        key: str,
        message: str,
        *args: object,
        interval_sec: float | None = None,
    ) -> bool:
        """按节流规则打印；实际打印返回 True，被丢弃返回 False。"""
        if not self.allow(key, interval_sec=interval_sec):
            return False
        logger.log(level, message, *args)
        return True

    def reset(self) -> None:
        """清空节流记录（例如换图/重连后需要立刻再次看到现象）。"""
        self._last_at.clear()
