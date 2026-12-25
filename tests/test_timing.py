"""高精度定时器：进程级开关的配对、幂等与平台降级行为。"""

from __future__ import annotations

import sys

import pytest

from runtime import timing
from runtime.timing import (
    begin_high_resolution_timer,
    end_high_resolution_timer,
    high_resolution_active,
)


@pytest.fixture(autouse=True)
def _reset_timer_depth():
    """测试前后都把嵌套计数清零，避免污染其它用例。"""
    while high_resolution_active():
        end_high_resolution_timer()
    yield
    while high_resolution_active():
        end_high_resolution_timer()


def test_begin_and_end_are_paired_by_depth():
    if sys.platform != "win32":
        pytest.skip("仅 Windows 有进程级定时器精度开关")

    assert begin_high_resolution_timer() is True
    assert high_resolution_active() is True
    assert begin_high_resolution_timer() is True, "允许嵌套调用"
    end_high_resolution_timer()
    assert high_resolution_active() is True, "还有一层未释放"
    end_high_resolution_timer()
    assert high_resolution_active() is False


def test_extra_end_is_ignored():
    end_high_resolution_timer()
    end_high_resolution_timer()

    assert high_resolution_active() is False


def test_non_positive_period_is_rejected():
    if sys.platform != "win32":
        pytest.skip("仅 Windows 会走到参数校验")
    with pytest.raises(ValueError, match="定时器精度必须为正"):
        begin_high_resolution_timer(0)


def test_platform_flag_matches_system():
    assert timing._supported == (sys.platform == "win32")
