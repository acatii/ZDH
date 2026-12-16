"""血蓝配置链路：解析、优先级、注入感知与 1000 帧出厂可跑验收。"""

from __future__ import annotations

import json
import logging

import numpy as np
import pytest

import run_bot
from capture.source import MockFrameSource
from config.vitals import (
    DEFAULT_VITALS,
    VitalsProfile,
    parse_hsv_range,
    parse_roi,
)
from core.contracts import DetectionBox
from hardware.backend import MockInputBackend
from runtime.runner import DefaultPerceptionAdapter

HP_ROI = (10, 10, 100, 10)
HP_HSV = ((0, 150, 120), (10, 255, 255))
MP_ROI = (10, 25, 100, 10)
MP_HSV = ((100, 120, 120), (130, 255, 255))


def _bar_image(hp_fill: float = 1.0, mp_fill: float = 1.0) -> np.ndarray:
    """160x40 的合成画面：上方红血条、下方蓝条。"""
    image = np.full((40, 160, 3), 100, dtype=np.uint8)
    image[10:20, 10 : 10 + int(round(100 * hp_fill))] = (0, 0, 255)
    image[25:35, 10 : 10 + int(round(100 * mp_fill))] = (255, 0, 0)
    return image


# ---------------- 解析与校验 ----------------

def test_parse_roi_and_hsv_accept_valid_text():
    assert parse_roi("10, 20, 300, 16") == (10, 20, 300, 16)
    assert parse_hsv_range("0,150,120,10,255,255") == ((0, 150, 120), (10, 255, 255))


@pytest.mark.parametrize(
    "text",
    ["10,20,300", "a,20,30,40", "-1,0,10,10", "0,0,0,10"],
)
def test_parse_roi_rejects_invalid_text(text):
    with pytest.raises(ValueError):
        parse_roi(text)


@pytest.mark.parametrize(
    "text",
    ["0,150,120,10,255", "0,150,120,400,255,255", "20,150,120,10,255,255"],
)
def test_parse_hsv_rejects_invalid_text(text):
    with pytest.raises(ValueError):
        parse_hsv_range(text)


def test_vitals_profile_from_mapping_rejects_missing_and_unknown_fields():
    data = {
        "hp_roi": list(HP_ROI),
        "hp_hsv": [list(HP_HSV[0]), list(HP_HSV[1])],
        "mp_roi": list(MP_ROI),
        "mp_hsv": [list(MP_HSV[0]), list(MP_HSV[1])],
    }
    profile = VitalsProfile.from_mapping(data)
    assert profile.hp_roi == HP_ROI
    assert profile.to_mapping() == data

    with pytest.raises(ValueError, match="缺少必填字段"):
        VitalsProfile.from_mapping({"hp_roi": list(HP_ROI)})
    with pytest.raises(ValueError, match="未知字段"):
        VitalsProfile.from_mapping({**data, "hp_roi2": [0, 0, 1, 1]})


def test_shipped_default_config_matches_builtin_preset():
    payload = json.loads(run_bot.DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
    assert VitalsProfile.from_mapping(payload["vitals"]) == DEFAULT_VITALS, (
        "config/default_bot.json 与内置预设必须保持一致，避免二次维护漂移"
    )


# ---------------- 配置优先级 ----------------

def test_build_runner_injects_cli_vitals(tmp_path):
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_bar_image()]),
        hp_roi=HP_ROI,
        hp_hsv_range=HP_HSV,
        mp_roi=MP_ROI,
        mp_hsv_range=MP_HSV,
        blackbox_dir=tmp_path,
    )

    assert isinstance(runner._perceiver, DefaultPerceptionAdapter)
    assert runner._perceiver._hp_roi == HP_ROI
    assert runner._perceiver._mp_hsv_range == MP_HSV


def test_build_runner_reads_unified_config_file(tmp_path):
    config_path = tmp_path / "bot.json"
    config_path.write_text(
        json.dumps(
            {
                "vitals": {
                    "hp_roi": list(HP_ROI),
                    "hp_hsv": [list(HP_HSV[0]), list(HP_HSV[1])],
                    "mp_roi": list(MP_ROI),
                    "mp_hsv": [list(MP_HSV[0]), list(MP_HSV[1])],
                },
                "detect_interval": 4,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    templates = tmp_path / "templates"
    templates.mkdir()
    import cv2

    cv2.imwrite(str(templates / "slime.png"), np.full((8, 8, 3), 200, np.uint8))

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_bar_image()]),
        template_dir=templates,
        config_path=config_path,
        blackbox_dir=tmp_path,
    )

    assert runner._perceiver._hp_roi == HP_ROI
    assert runner._perceiver._mp_roi == MP_ROI
    # 模板模式会把识别器包进后台线程，配置在被包装的同步识别器上
    assert runner._perceiver._target_detector._detector._config.detect_interval == 4


def test_build_runner_cli_overrides_config_file(tmp_path, monkeypatch):
    # 固定成不存在的模板目录：本用例只验证血蓝覆盖，不希望受本机 models/templates 内容影响
    monkeypatch.setattr(
        run_bot, "DEFAULT_TEMPLATE_DIR", tmp_path / "no_templates"
    )
    config_path = tmp_path / "bot.json"
    config_path.write_text(
        json.dumps({"vitals": DEFAULT_VITALS.to_mapping(), "detect_interval": 7}),
        encoding="utf-8",
    )

    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_bar_image()]),
        config_path=config_path,
        hp_roi=HP_ROI,
        hp_hsv_range=HP_HSV,
        detect_interval=2,
        blackbox_dir=tmp_path,
    )

    assert runner._perceiver._hp_roi == HP_ROI
    # 未覆盖的蓝条沿用配置文件
    assert runner._perceiver._mp_roi == DEFAULT_VITALS.mp_roi
    assert runner._perceiver._target_detector is None


def test_build_runner_rejects_half_pair_vitals(tmp_path):
    with pytest.raises(ValueError, match="必须同时提供"):
        run_bot.build_runner(
            dry_run=True,
            frame_source=MockFrameSource([_bar_image()]),
            hp_roi=HP_ROI,
            blackbox_dir=tmp_path,
        )


def test_parser_accepts_vitals_and_detect_interval():
    parser = run_bot._build_arg_parser()
    args = parser.parse_args(
        [
            "--dry-run",
            "--hp-roi",
            "10,10,100,10",
            "--hp-hsv",
            "0,150,120,10,255,255",
            "--mp-roi",
            "10,25,100,10",
            "--mp-hsv",
            "100,120,120,130,255,255",
            "--detect-interval",
            "5",
        ]
    )
    assert args.hp_roi == HP_ROI
    assert args.hp_hsv == HP_HSV
    assert args.mp_roi == MP_ROI
    assert args.detect_interval == 5


def test_parser_rejects_bad_roi_text():
    parser = run_bot._build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--dry-run", "--hp-roi", "10,20"])


# ---------------- 出厂可跑验收 ----------------

def test_dry_run_1000_frames_hp_known_without_p0(tmp_path):
    """连续 1000 帧血量必须 >=0，且 Arbiter 不得再因血量未知返回 P0。"""
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([_bar_image()], loop=True),
        hp_roi=HP_ROI,
        hp_hsv_range=HP_HSV,
        mp_roi=MP_ROI,
        mp_hsv_range=MP_HSV,
        blackbox_dir=tmp_path,
    )
    assert isinstance(runner._backend, MockInputBackend)

    # 合成画面没有真实小地图：固定注入黄点观测，避免因“定位盲区”而触发与血蓝无关的 P0
    runner._perceiver._tracker.detect = lambda frame: DetectionBox(
        "minimap_frame", 0, 0, 160, 40, 0.95, "white_frame"
    )
    runner._perceiver._tracker.update = lambda frame, roi=None: DetectionBox(
        "yellow_dot", 70, 0, 74, 4, 0.9, "minimap_dot"
    )

    for index in range(1000):
        snapshot, intent, _cmd = runner.step_once(now=1.0 + index * 0.03)
        assert snapshot.hp_ratio >= 0.0, f"第 {index} 帧血量未知"
        assert snapshot.hp_ratio == pytest.approx(1.0, abs=0.02)
        assert intent.intent_type != "emergency_stop", intent.reason


def test_hp_unknown_warning_is_actionable(tmp_path, caplog):
    """ROI 未命中血条时必须给出可照抄的中文校准命令，而不是静默急停。"""
    runner = run_bot.build_runner(
        dry_run=True,
        frame_source=MockFrameSource([np.full((40, 160, 3), 100, np.uint8)]),
        hp_roi=(1000, 1000, 20, 10),
        hp_hsv_range=HP_HSV,
        mp_roi=(1000, 1020, 20, 10),
        mp_hsv_range=MP_HSV,
        blackbox_dir=tmp_path,
    )

    with caplog.at_level(logging.WARNING, logger="runtime.runner"):
        snapshot, intent, _cmd = runner.step_once(now=1.0)

    assert snapshot.hp_ratio < 0.0
    assert intent.intent_type == "emergency_stop"
    message = "\n".join(record.getMessage() for record in caplog.records)
    assert "血量未知" in message
    assert "--hp-roi" in message and "--hp-hsv" in message
    assert "160x40" in message
