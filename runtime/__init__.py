"""runtime：主循环总装、黑匣子、桌面提醒、热键与独立安全看门狗。不得承载业务决策。"""

from runtime.alerts import DesktopAlertNotifier
from runtime.blackbox import BlackboxRecord, BlackboxRecorder
from runtime.hotkeys import HotkeyToggle
from runtime.runner import (
    BotRunner,
    DefaultPerceptionAdapter,
    PerceptionAdapter,
)
from runtime.watchdog import SafetyWatchdog

__all__ = [
    "BlackboxRecord",
    "BlackboxRecorder",
    "BotRunner",
    "DefaultPerceptionAdapter",
    "DesktopAlertNotifier",
    "HotkeyToggle",
    "PerceptionAdapter",
    "SafetyWatchdog",
]
