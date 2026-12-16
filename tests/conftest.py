"""公共测试配置：Windows 实机用例在非 Windows 环境自动跳过。

CI 只跑 Linux 纯逻辑单测；需要真实串口、全局热键或客户区抓屏的用例请标注
`@pytest.mark.windows`，在 Linux 上会被自动 skip，而不是失败。
"""

from __future__ import annotations

import sys

import pytest

WINDOWS_ONLY_REASON = "需要 Windows 实机（真实串口 / 全局热键 / 客户区抓屏）"


def pytest_collection_modifyitems(config, items):
    if sys.platform == "win32":
        return
    skip_marker = pytest.mark.skip(reason=WINDOWS_ONLY_REASON)
    for item in items:
        if "windows" in item.keywords:
            item.add_marker(skip_marker)
