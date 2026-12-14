"""capture：线程1 屏幕/采集卡抓帧，输出帧到覆盖式槽位；含 Mock 回放源。严禁在此做识别或决策。"""

from capture.window_source import WindowFrameSource

__all__ = ["WindowFrameSource"]
