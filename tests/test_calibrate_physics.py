"""物理标定工具的纯计算、dry-run 与写盘验证（不依赖游戏画面）。"""

from __future__ import annotations

import pytest

from config.physics_profile import (
    SOURCE_BUILTIN,
    SOURCE_MEASURED,
    default_physics_profile,
    load_physics_profile,
    write_physics_profile,
)
from tools.calibrate_physics import (
    main,
    measure_accel,
    measure_brake,
    measure_climb,
    measure_feet_offset,
    measure_jump,
    measure_obs_lag,
    measure_pixel_scale,
    measure_speed,
    measure_teleport,
)


def test_measure_functions_follow_documented_formulas():
    assert measure_obs_lag(30.0, 120, 123)["obs_lag"] == pytest.approx(0.1)
    assert measure_feet_offset([(168.0, 180.0), (172.0, 185.0)])["feet_offset"] == pytest.approx(
        12.5
    )
    assert measure_speed(240.0, 1.2)["max_speed"] == pytest.approx(200.0)
    assert measure_brake(240.0, 0.4)["drag_accel"] == pytest.approx(600.0)
    assert measure_accel(240.0, 0.6)["push_accel"] == pytest.approx(400.0)
    assert measure_jump(90.0, 0.3)["jump_speed"] == pytest.approx(600.0)
    assert measure_climb(120.0, 0.8)["climb_speed"] == pytest.approx(150.0)
    teleport = measure_teleport(260.0, 0.25)
    assert teleport == {"teleport_dist": 260.0, "teleport_lock": 0.25}
    assert measure_pixel_scale(100.0, 40.0)["pixel_scale"] == pytest.approx(2.5)


def test_measure_rejects_inconsistent_inputs():
    with pytest.raises(ValueError, match="早于按键事件帧"):
        measure_obs_lag(30.0, 130, 120)
    with pytest.raises(ValueError, match="至少 2 个采样点"):
        measure_feet_offset([(168.0, 180.0)])
    with pytest.raises(ValueError, match="用时必须为正"):
        measure_speed(100.0, 0.0)
    with pytest.raises(ValueError, match="像素距离必须为正"):
        measure_pixel_scale(100.0, 0.0)


def test_main_dry_run_reports_result_without_writing(tmp_path, capsys):
    output = tmp_path / "physics_profile.json"

    code = main(
        [
            "--obs-lag",
            "--fps",
            "30",
            "--event-frame",
            "100",
            "--move-frame",
            "103",
            "--output",
            str(output),
        ]
    )

    printed = capsys.readouterr().out
    assert code == 0
    assert not output.exists(), "dry-run 不得写档案"
    assert "dry-run" in printed
    assert "obs_lag" in printed


def test_main_write_marks_only_measured_field(tmp_path):
    output = tmp_path / "physics_profile.json"
    write_physics_profile(default_physics_profile(), output)

    code = main(
        [
            "--speed",
            "--distance",
            "240",
            "--seconds",
            "1.0",
            "--output",
            str(output),
            "--write",
        ]
    )

    assert code == 0
    reloaded = load_physics_profile(output)
    assert reloaded.max_speed == pytest.approx(240.0)
    assert reloaded.source("max_speed") == SOURCE_MEASURED
    assert reloaded.source("drag_accel") == SOURCE_BUILTIN
    assert reloaded.measured_fields() == ("max_speed",)


def test_main_rejects_write_with_dry_run(tmp_path):
    with pytest.raises(SystemExit):
        main(["--write", "--dry-run", "--speed", "--distance", "1", "--seconds", "1"])


def test_main_requires_a_mode():
    with pytest.raises(SystemExit):
        main([])


def test_main_lists_schema(capsys):
    assert main(["--list"]) == 0
    printed = capsys.readouterr().out
    assert "max_speed" in printed
    assert "obs_lag" in printed
    assert "可复现步骤" in printed
