"""M7 自检工具：离线/全量探测、缺失能力降级、报告渲染与退出码。

全部用例在 Linux 上可跑：探测器通过自检上下文注入，不依赖真实 Windows/串口/游戏窗口。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import selfcheck
from tools.selfcheck import (
    STATUS_FAIL,
    STATUS_PASS,
    STATUS_SKIP,
    STATUS_WARN,
    SelfCheckContext,
    check_admin,
    check_capture,
    check_dependencies,
    check_firmware,
    check_hotkeys,
    check_map,
    check_models,
    check_physics,
    check_python,
    check_serial,
    check_skills,
    check_storage,
    check_user_config,
    check_windows,
    run_selfcheck,
    write_report,
)

ROOT = Path(__file__).resolve().parents[1]


def _deps(**overrides: str | None) -> dict[str, str | None]:
    base: dict[str, str | None] = {
        "numpy": "2.5.3",
        "cv2": "4.13.0",
        "serial": "3.5",
        "mss": "10.1.0",
        "PIL": None,
        "ultralytics": None,
        "torch": None,
    }
    base.update(overrides)
    return base


def _ctx(tmp_path: Path, **overrides) -> SelfCheckContext:
    """构造一个「不会碰真实系统」的离线上下文，默认所有能力齐备。"""
    defaults = dict(
        mode=selfcheck.MODE_OFFLINE,
        root=ROOT,
        python_version=(3, 13, 5),
        python_executable="/usr/bin/python3",
        platform_name="linux",
        os_text="Linux-for-test",
        deps=_deps(),
        map_path=ROOT / "maps" / "default_map.json",
        skill_path=ROOT / "config" / "skills" / "warrior.json",
        physics_path=ROOT / "config" / "physics_profile.json",
        user_config_path=tmp_path / "missing_user_config.json",
        log_dir=tmp_path / "logs",
        blackbox_dir=tmp_path / "logs" / "blackbox",
        model_path=tmp_path / "models" / "best.pt",
        template_dir=tmp_path / "models" / "templates",
        writable_probe=lambda _path: "",
        disk_usage=lambda _path: type("Usage", (), {"free": 100 * 1024**3})(),
    )
    defaults.update(overrides)
    return SelfCheckContext(**defaults)


# ---------------- 注册表与整体报告 ----------------


def test_report_covers_all_required_checks(tmp_path):
    ctx = _ctx(tmp_path)
    report = run_selfcheck(ctx)

    ids = [result.check_id for result in report.results]
    assert ids == [
        "env.python",
        "env.deps",
        "env.admin",
        "env.os",
        "platform.window",
        "platform.capture",
        "hardware.serial",
        "hardware.firmware",
        "config.map",
        "config.skills",
        "config.physics",
        "config.ui",
        "config.user",
        "safety.hotkeys",
        "storage.logs",
        "resources.models",
    ]
    assert report.ok, "默认能力齐备时不应有 FAIL"
    markdown = report.to_markdown()
    assert "# ZDH 自检报告" in markdown
    assert "本次跳过的检查" in markdown
    assert "验收包说明" in markdown


def test_report_json_is_serializable_and_has_counts(tmp_path):
    report = run_selfcheck(_ctx(tmp_path))
    payload = json.loads(report.to_json())
    assert payload["mode"] == selfcheck.MODE_OFFLINE
    assert sum(payload["counts"].values()) == len(payload["results"])
    assert payload["ok"] is True
    assert all("status_label" in item for item in payload["results"])


def test_unexpected_check_exception_is_reported_not_raised(tmp_path):
    def _boom(_ctx):
        raise RuntimeError("探测内部错误")

    result = selfcheck._run_one(_boom, _ctx(tmp_path))
    assert result.status == STATUS_FAIL
    assert "检查执行异常" in result.summary
    assert "探测内部错误" in result.summary


# ---------------- Python / 依赖 / 权限 / 系统 ----------------


@pytest.mark.parametrize(
    "version, expected",
    [((3, 11, 9), STATUS_FAIL), ((3, 12, 8), STATUS_FAIL), ((3, 13, 5), STATUS_PASS), ((3, 14, 0), STATUS_WARN)],
)
def test_python_version_policy(tmp_path, version, expected):
    assert check_python(_ctx(tmp_path, python_version=version)).status == expected


def test_python_missing_executable_fails(tmp_path):
    result = check_python(_ctx(tmp_path, python_executable=""))
    assert result.status == STATUS_FAIL
    assert "解释器" in result.summary


def test_missing_required_dependency_fails_with_install_hint(tmp_path):
    ctx = _ctx(tmp_path, deps=_deps(numpy=None))
    result = check_dependencies(ctx)
    assert result.status == STATUS_FAIL
    assert "numpy" in result.summary
    assert "pip install -r requirements.txt" in result.hint


def test_optional_dependencies_missing_only_mentions_degrade(tmp_path):
    result = check_dependencies(_ctx(tmp_path))
    assert result.status == STATUS_PASS
    assert "可选未装" in result.summary


def test_admin_probe_exception_is_fail_not_crash(tmp_path):
    def _raise() -> bool:
        raise OSError("权限探测失败")

    ctx = _ctx(tmp_path, platform_name="win32", admin_probe=_raise)
    result = check_admin(ctx)
    assert result.status == STATUS_FAIL
    assert "管理员权限探测异常" in result.summary


def test_admin_missing_is_warn_on_windows(tmp_path):
    ctx = _ctx(tmp_path, platform_name="win32", admin_probe=lambda: False)
    assert check_admin(ctx).status == STATUS_WARN
    assert check_admin(_ctx(tmp_path, platform_name="win32", admin_probe=lambda: True)).status == STATUS_PASS


def test_non_windows_skips_admin_window_capture_hotkeys(tmp_path):
    ctx = _ctx(tmp_path)
    assert check_admin(ctx).status == STATUS_SKIP
    assert check_windows(ctx).status == STATUS_SKIP
    assert check_capture(ctx).status == STATUS_SKIP
    assert check_hotkeys(ctx).status == STATUS_SKIP


# ---------------- 窗口 / 抓屏 / 串口 / 固件 ----------------


def test_window_enumeration_matches_game_title(tmp_path):
    ctx = _ctx(
        tmp_path,
        platform_name="win32",
        window_title="MapleStory",
        window_lister=lambda: ["MapleStory", "记事本"],
    )
    result = check_windows(ctx)
    assert result.status == STATUS_PASS
    assert "MapleStory" in result.summary

    missed = check_windows(
        _ctx(tmp_path, platform_name="win32", window_title="MapleStory", window_lister=lambda: ["记事本"])
    )
    assert missed.status == STATUS_WARN


def test_window_enumeration_exception_is_fail(tmp_path):
    def _raise() -> list[str]:
        raise RuntimeError("EnumWindows 失败")

    result = check_windows(_ctx(tmp_path, platform_name="win32", window_lister=_raise))
    assert result.status == STATUS_FAIL
    assert "窗口枚举失败" in result.summary


@pytest.mark.parametrize("probe_status, expected", [("ok", STATUS_PASS), ("warn", STATUS_WARN), ("fail", STATUS_FAIL)])
def test_capture_probe_status_mapping(tmp_path, probe_status, expected):
    ctx = _ctx(
        tmp_path,
        platform_name="win32",
        capture_probe=lambda: (probe_status, "抓屏结论"),
    )
    assert check_capture(ctx).status == expected


def test_capture_probe_exception_is_fail(tmp_path):
    def _raise():
        raise RuntimeError("mss 初始化失败")

    result = check_capture(_ctx(tmp_path, platform_name="win32", capture_probe=_raise))
    assert result.status == STATUS_FAIL
    assert "抓屏探测异常" in result.summary


def test_serial_ports_empty_warns_and_present_passes(tmp_path):
    empty = check_serial(_ctx(tmp_path, serial_lister=lambda: []))
    assert empty.status == STATUS_WARN
    found = check_serial(_ctx(tmp_path, serial_lister=lambda: ["COM3"]))
    assert found.status == STATUS_PASS
    assert "COM3" in found.summary


def test_firmware_requires_full_mode_and_port(tmp_path):
    assert check_firmware(_ctx(tmp_path)).status == STATUS_SKIP
    assert check_firmware(_ctx(tmp_path, mode=selfcheck.MODE_FULL)).status == STATUS_SKIP


@pytest.mark.parametrize(
    "firmware_status, expected",
    [("ok", STATUS_PASS), ("outdated", STATUS_WARN), ("unversioned", STATUS_WARN), ("pending", STATUS_FAIL)],
)
def test_firmware_status_mapping(tmp_path, firmware_status, expected):
    ctx = _ctx(
        tmp_path,
        mode=selfcheck.MODE_FULL,
        serial_port="COM3",
        firmware_probe=lambda port: (firmware_status, f"端口 {port} 结论"),
    )
    assert check_firmware(ctx).status == expected


def test_firmware_open_failure_is_fail(tmp_path):
    def _raise(_port: str):
        raise OSError("拒绝访问 COM3")

    result = check_firmware(
        _ctx(tmp_path, mode=selfcheck.MODE_FULL, serial_port="COM3", firmware_probe=_raise)
    )
    assert result.status == STATUS_FAIL
    assert "打开失败" in result.summary


# ---------------- 档案体检 ----------------


def test_map_missing_warns_and_broken_map_fails(tmp_path):
    missing = check_map(_ctx(tmp_path, map_path=tmp_path / "absent_map.json"))
    assert missing.status == STATUS_WARN
    assert "单平台占位" in missing.summary

    broken = tmp_path / "broken_map.json"
    broken.write_text("{not-json", encoding="utf-8")
    result = check_map(_ctx(tmp_path, map_path=broken))
    assert result.status == STATUS_FAIL
    assert "地图体检未通过" in result.summary


def test_map_default_passes(tmp_path):
    result = check_map(_ctx(tmp_path))
    assert result.status in (STATUS_PASS, STATUS_WARN), "默认地图应能加载（允许 WARNING）"
    assert "平台" in result.summary


def test_skills_unverified_warns_and_invalid_fails(tmp_path):
    unverified = check_skills(_ctx(tmp_path))
    assert unverified.status == STATUS_WARN
    assert "待实机标定" in unverified.summary

    broken = tmp_path / "skills.json"
    broken.write_text('{"schema_version": 1}', encoding="utf-8")
    assert check_skills(_ctx(tmp_path, skill_path=broken)).status == STATUS_FAIL

    missing = check_skills(_ctx(tmp_path, skill_path=tmp_path / "absent.json"))
    assert missing.status == STATUS_WARN


def test_physics_missing_warns_and_default_passes(tmp_path):
    missing = check_physics(_ctx(tmp_path, physics_path=tmp_path / "absent.json"))
    assert missing.status == STATUS_WARN
    assert "内置估计" in missing.summary
    assert check_physics(_ctx(tmp_path)).status in (STATUS_PASS, STATUS_WARN)


def test_user_config_missing_warns_valid_passes_corrupt_fails(tmp_path):
    missing = check_user_config(_ctx(tmp_path))
    assert missing.status == STATUS_WARN

    from config.user_config import default_user_config

    valid = tmp_path / "user_config.json"
    valid.write_text(
        json.dumps(default_user_config().to_mapping(), ensure_ascii=False), encoding="utf-8"
    )
    assert check_user_config(_ctx(tmp_path, user_config_path=valid)).status == STATUS_PASS

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{broken", encoding="utf-8")
    result = check_user_config(_ctx(tmp_path, user_config_path=corrupt))
    assert result.status == STATUS_FAIL
    assert "用户配置损坏" in result.summary


# ---------------- 存储与模型 ----------------


def test_storage_unwritable_fails(tmp_path):
    result = check_storage(_ctx(tmp_path, writable_probe=lambda _path: "目录不可写：/root（权限拒绝）"))
    assert result.status == STATUS_FAIL
    assert "不可写" in result.summary


def test_storage_low_disk_warns(tmp_path):
    ctx = _ctx(tmp_path, disk_usage=lambda _path: type("Usage", (), {"free": 10 * 1024**2})())
    result = check_storage(ctx)
    assert result.status == STATUS_WARN
    assert "磁盘仅剩" in result.summary


def test_storage_disk_probe_error_warns(tmp_path):
    def _raise(_path):
        raise OSError("statvfs 不可用")

    result = check_storage(_ctx(tmp_path, disk_usage=_raise))
    assert result.status == STATUS_WARN
    assert "可写" in result.summary


def test_models_missing_warns_templates_pass(tmp_path):
    missing = check_models(_ctx(tmp_path))
    assert missing.status == STATUS_WARN
    assert "不主动攻击" in missing.summary

    templates = tmp_path / "models" / "templates"
    templates.mkdir(parents=True)
    (templates / "mushroom.png").write_bytes(b"png")
    result = check_models(_ctx(tmp_path, template_dir=templates))
    assert result.status == STATUS_PASS
    assert "模板" in result.summary


def test_models_templates_in_subfolders_pass(tmp_path):
    """模板按怪物分文件夹存放（models/templates/100101/*.png）时也要算找到。"""
    templates = tmp_path / "models" / "templates"
    monster = templates / "100101"
    monster.mkdir(parents=True)
    (monster / "100101_1.png").write_bytes(b"png")
    (monster / "100101_2.png").write_bytes(b"png")

    result = check_models(_ctx(tmp_path, template_dir=templates))
    assert result.status == STATUS_PASS
    assert result.detail["template_count"] == 2


# ---------------- 报告落盘与 CLI ----------------


def test_write_report_creates_json_and_markdown(tmp_path):
    report = run_selfcheck(_ctx(tmp_path))
    json_path = tmp_path / "out" / "report.json"
    md_path = tmp_path / "out" / "report.md"
    written_json, written_md = write_report(report, json_path, md_path)

    assert written_json == json_path and written_md == md_path
    assert json.loads(json_path.read_text(encoding="utf-8"))["ok"] is True
    assert md_path.read_text(encoding="utf-8").startswith("# ZDH 自检报告")


@pytest.mark.parametrize(
    "argv, platform_name, expected",
    [
        (["--offline"], "win32", selfcheck.MODE_OFFLINE),
        (["--full"], "linux", selfcheck.MODE_FULL),
        ([], "win32", selfcheck.MODE_FULL),
        ([], "linux", selfcheck.MODE_OFFLINE),
    ],
)
def test_resolve_mode(argv, platform_name, expected):
    args = selfcheck.build_arg_parser().parse_args(argv)
    assert selfcheck.resolve_mode(args, platform_name) == expected


def test_main_offline_returns_zero_without_writing(tmp_path, capsys):
    code = selfcheck.main(
        ["--offline", "--no-write", "--quiet", "--log-dir", str(tmp_path / "logs")]
    )
    assert code == 0
    assert capsys.readouterr().out == ""


def test_main_writes_reports_and_returns_success(tmp_path, capsys):
    json_path = tmp_path / "selfcheck.json"
    md_path = tmp_path / "selfcheck.md"
    code = selfcheck.main(
        [
            "--offline",
            "--log-dir",
            str(tmp_path / "logs"),
            "--json",
            str(json_path),
            "--markdown",
            str(md_path),
            "--quiet",
        ]
    )
    assert code == 0
    assert json_path.is_file() and md_path.is_file()
    assert "JSON 报告" in capsys.readouterr().out


def test_main_init_failure_returns_two(monkeypatch):
    def _raise(_args):
        raise RuntimeError("初始化失败")

    monkeypatch.setattr(selfcheck, "make_context", _raise)
    assert selfcheck.main(["--offline", "--no-write", "--quiet"]) == 2
