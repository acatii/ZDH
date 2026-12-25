"""core/log_throttle.py 的单元测试。

覆盖：窗口内重复被丢弃 / 窗口过期放行 / 不同 key 互不影响 / reset 立即可见 /
非法窗口拒绝 / log() 返回值与真实打印次数一致。
"""

from __future__ import annotations

import logging

import pytest

from core.log_throttle import DEFAULT_THROTTLE_SEC, LogThrottle


def test_default_window_matches_project_convention():
    assert DEFAULT_THROTTLE_SEC == pytest.approx(5.0)
    assert LogThrottle().interval_sec == pytest.approx(DEFAULT_THROTTLE_SEC)


def test_allow_drops_repeats_inside_window_and_reopens_after():
    throttle = LogThrottle(interval_sec=2.0)

    assert throttle.allow("k", now=100.0) is True
    assert throttle.allow("k", now=101.9) is False
    assert throttle.allow("k", now=102.0) is True


def test_allow_keeps_keys_independent():
    throttle = LogThrottle(interval_sec=5.0)

    assert throttle.allow("a", now=10.0) is True
    assert throttle.allow("b", now=10.0) is True
    assert throttle.allow("a", now=11.0) is False


def test_reset_makes_window_visible_again():
    throttle = LogThrottle(interval_sec=5.0)
    assert throttle.allow("k", now=1.0) is True
    assert throttle.allow("k", now=2.0) is False

    throttle.reset()

    assert throttle.allow("k", now=2.5) is True


def test_log_reports_whether_it_printed(caplog):
    throttle = LogThrottle(interval_sec=5.0)
    logger = logging.getLogger("tests.log_throttle")

    with caplog.at_level(logging.WARNING, logger="tests.log_throttle"):
        assert throttle.log(logger, logging.WARNING, "k", "首条 %s", "参数") is True
        assert throttle.log(logger, logging.WARNING, "k", "第二条") is False
        assert throttle.log(logger, logging.WARNING, "k", "第三条", interval_sec=0.0) is True

    assert [rec.getMessage() for rec in caplog.records] == ["首条 参数", "第三条"]
    assert all(rec.name == "tests.log_throttle" for rec in caplog.records)


def test_negative_interval_is_rejected():
    with pytest.raises(ValueError):
        LogThrottle(interval_sec=-0.5)
