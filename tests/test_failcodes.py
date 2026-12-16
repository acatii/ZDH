"""稳定失败码：8 个真实触发点 + 未知兜底、分钟聚合与可检索性。"""

from __future__ import annotations

from core.failcodes import (
    FAIL_CODE_LABELS,
    FailCode,
    FailCodeAggregator,
    as_fail_code,
)


def test_eight_real_fail_codes_and_unknown_are_stable():
    # 已发布的值永久冻结：只允许追加新码，绝不允许改动/删除既有取值
    published = {
        "F001_STUCK",
        "F002_WHIFF",
        "F003_LIE_DETECT",
        "F004_FRAME_STALE",
        "F005_SERIAL_DISCONNECT",
        "F006_PORT_COOLDOWN",
        "F007_CLIMB_RETRY_EXHAUSTED",
        "F008_POST_CAST_CONFLICT",
    }
    added = {"F009_ANCHOR_DEGRADED"}
    assert published <= {code.value for code in FailCode}
    assert {code.value for code in FailCode} == published | added | {"F999_UNKNOWN"}
    assert FailCode.ANCHOR_DEGRADED.value == "F009_ANCHOR_DEGRADED"
    assert set(FAIL_CODE_LABELS) == set(FailCode)
    assert FAIL_CODE_LABELS[FailCode.ANCHOR_DEGRADED] == "玩家锚点降级"
    assert as_fail_code("F001_STUCK") is FailCode.STUCK
    assert as_fail_code("F009_ANCHOR_DEGRADED") is FailCode.ANCHOR_DEGRADED
    assert as_fail_code("NOPE") is FailCode.UNKNOWN


def test_aggregator_counts_total_and_per_minute():
    aggregator = FailCodeAggregator()
    aggregator.record(FailCode.STUCK, now=0.0)
    aggregator.record(FailCode.STUCK, now=1.0)
    aggregator.record(FailCode.WHIFF, now=61.0)

    assert aggregator.counts() == {
        "F001_STUCK": 2,
        "F002_WHIFF": 1,
    }
    assert aggregator.minute_counts(0) == {"F001_STUCK": 2}
    assert aggregator.minute_counts(1) == {"F002_WHIFF": 1}

    summary = aggregator.drain_completed_minutes(now=120.0)
    assert summary is not None
    assert "F001_STUCK=2" in summary
    assert "F002_WHIFF=1" in summary
    assert aggregator.drain_completed_minutes(now=120.0) is None
