"""M7 验收包与文档一致性：链接可打开、清单结构完整、无伪造通过、无规避检测类宣称。

这些是「文档即交付物」的回归测试：改了文档或清单结构，必须同步改这里。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ACCEPTANCE = ROOT / "acceptance"
DOCS = ROOT / "docs"

ID_PATTERN = re.compile(r"^(FN|ST|PF|PK|UI|DOC)-\d{2}$")
FI_PATTERN = re.compile(r"^FI-\d{2}$")
LINK_PATTERN = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
STATUS_VALUES = {"待实机确认", "离线已验证", "通过", "不通过", "阻塞"}

REQUIRED_ACCEPTANCE_FILES = (
    "README.md",
    "checklist.md",
    "fault_injection.md",
    "soak_test.md",
    "signoff.md",
    "release_checklist.md",
)

REQUIRED_DOC_FILES = ("handover.md", "known_limits.md", "faq.md", "support.md")

DIMENSIONS = {
    "FN": "功能",
    "ST": "稳定性",
    "PF": "性能",
    "PK": "打包",
    "UI": "配置页",
    "DOC": "文档",
}

FAULT_SCENARIOS = (
    "拔串口",
    "关闭游戏窗口",
    "最小化",
    "全黑帧",
    "脱图",
    "物理急停",
    "进程崩溃",
    "配置损坏",
    "地图缺失",
    "模型缺失",
)

EVASION_TERMS = (
    "反检测",
    "过检测",
    "防封",
    "抗封",
    "规避检测",
    "绕过检测",
    "anti-detection",
    "bypass detection",
)
NEGATION_MARKERS = ("不", "无", "没有", "禁止", "不得", "非", "绝不")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _table_rows(text: str) -> list[list[str]]:
    """把 Markdown 表格行拆成单元格（跳过表头分隔行）。"""
    rows: list[list[str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or not stripped.endswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not cells or set(cells[0]) <= {"-", ":", " "}:
            continue
        rows.append(cells)
    return rows


def _markdown_files() -> list[Path]:
    files = [ROOT / "README.md"]
    files.extend(sorted(DOCS.glob("*.md")))
    files.extend(sorted(ACCEPTANCE.glob("*.md")))
    return [path for path in files if path.is_file()]


def find_evasion_claims(text: str) -> list[tuple[int, str]]:
    """返回疑似「检测对抗」宣称的行号与命中词。

    同行出现否定词（不/无/没有/禁止/不得/非/绝不）时视为合规声明而非宣称。
    这是启发式守卫：新增文档若描述实现事实，不会被误伤。
    """
    violations: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        lowered = line.lower()
        for term in EVASION_TERMS:
            if term.lower() not in lowered:
                continue
            if any(marker in line for marker in NEGATION_MARKERS):
                continue
            violations.append((lineno, term))
    return violations


# ---------------- 文件与结构 ----------------


@pytest.mark.parametrize("name", REQUIRED_ACCEPTANCE_FILES)
def test_acceptance_files_exist(name):
    assert (ACCEPTANCE / name).is_file(), f"缺少验收包文件：acceptance/{name}"


@pytest.mark.parametrize("name", REQUIRED_DOC_FILES)
def test_handover_docs_exist(name):
    assert (DOCS / name).is_file(), f"缺少移交文档：docs/{name}"


def test_acceptance_readme_explains_order_and_evidence():
    text = _read(ACCEPTANCE / "README.md")
    for keyword in ("验收顺序", "用时", "谁来做", "证据怎么留", "判定规则", "自动化工具"):
        assert keyword in text, f"验收说明缺少「{keyword}」"
    assert "tools/selfcheck.py" in text
    assert "tools/soak_report.py" in text


def test_checklist_covers_six_dimensions_with_valid_rows():
    text = _read(ACCEPTANCE / "checklist.md")
    rows = [row for row in _table_rows(text) if ID_PATTERN.match(row[0])]

    assert len(rows) >= 40, "六维清单条目过少"
    seen: set[str] = set()
    for row in rows:
        assert len(row) == 5, f"清单行必须有 5 列（ID/验收项/判定标准/证据要求/状态）：{row[0]}"
        assert row[0] not in seen, f"验收项编号重复：{row[0]}"
        seen.add(row[0])
        status = row[4].split("（", 1)[0].strip()
        assert status in STATUS_VALUES, f"{row[0]} 状态非法：{row[4]}"
        assert status != "通过", f"{row[0]} 不得在无实机证据时写「通过」"
        assert status != "不通过", f"{row[0]} 初始模板不应预填「不通过」"
        assert status != "阻塞", f"{row[0]} 初始模板不应预填「阻塞」"

    for prefix, label in DIMENSIONS.items():
        items = [row for row in rows if row[0].startswith(prefix + "-")]
        assert len(items) >= 6, f"{label}维度条目过少：{len(items)}"
        assert f"（{prefix}）" in text, f"缺少「{label}」维度标题"


def test_checklist_marks_blocking_and_offline_verified_items():
    text = _read(ACCEPTANCE / "checklist.md")
    assert "阻断" in text and "告警" in text
    assert "离线已验证" in text, "必须明确区分离线已验证与实机项"


def test_fault_injection_matrix_has_exactly_ten_scenarios():
    text = _read(ACCEPTANCE / "fault_injection.md")
    # 主矩阵为 6 列（ID/场景/注入方法/期望行为/证据/判定标准）且单元格非空；
    # 结果记录表（5 列但含空单元格）与自动化对应表（3 列）不参与计数
    rows = [
        row
        for row in _table_rows(text)
        if FI_PATTERN.match(row[0]) and len(row) == 6 and row[1] and row[2] and row[3]
    ]
    ids = [row[0] for row in rows]

    assert ids == [f"FI-{index:02d}" for index in range(1, 11)], f"故障注入矩阵必须恰好 10 项：{ids}"
    for row in rows:
        assert len(row) == 6, f"故障注入行必须有 6 列：{row[0]}"
        for cell in row:
            assert cell, f"{row[0]} 存在空单元格"
    scenario_text = " ".join(row[1] for row in rows)
    for scenario in FAULT_SCENARIOS:
        assert scenario in scenario_text, f"缺少故障场景：{scenario}"


def test_soak_test_has_flow_and_record_table():
    text = _read(ACCEPTANCE / "soak_test.md")
    for keyword in ("8h", "24h", "记录表", "前置条件", "中止条件", "soak_report.py"):
        assert keyword in text, f"长跑流程缺少「{keyword}」"
    for column in ("平均 fps", "step_ms p95", "内存 MB", "线程", "句柄", "重连次数", "急停次数"):
        assert column in text, f"记录表缺少列：{column}"


def test_signoff_template_has_required_fields():
    text = _read(ACCEPTANCE / "signoff.md")
    for keyword in ("版本", "构建产物", "六维结论", "关键门槛", "遗留风险", "结论", "签字", "附件清单"):
        assert keyword in text, f"签收表缺少「{keyword}」"


def test_release_checklist_has_two_column_conclusion():
    text = _read(ACCEPTANCE / "release_checklist.md")
    assert "离线已验证" in text
    assert "必须 Windows 实机确认" in text
    for keyword in ("版本与构建信息", "依赖版本核对", "已知限制核对", "阻塞项"):
        assert keyword in text, f"发布检查表缺少「{keyword}」"
    assert "未构建 exe" in text or "未执行" in text


def test_known_limits_marks_pending_real_machine_items():
    text = _read(DOCS / "known_limits.md")
    assert "待实机确认" in text
    assert "设计限制" in text
    assert "已验证（离线）" in text
    for keyword in ("Windows", "YOLO", "固件", "exe", "长跑"):
        assert keyword in text, f"已知限制缺少主题：{keyword}"


# ---------------- 链接与互相引用 ----------------


def test_all_relative_markdown_links_resolve():
    broken: list[str] = []
    for path in _markdown_files():
        for target in LINK_PATTERN.findall(_read(path)):
            link = target.split("#", 1)[0].strip()
            if not link or "://" in link or link.startswith(("mailto:", "#")):
                continue
            if not link.endswith(".md"):
                continue
            resolved = (path.parent / link).resolve()
            if not resolved.is_file():
                broken.append(f"{path.relative_to(ROOT)} → {link}")
    assert not broken, "存在失效的 Markdown 链接：\n" + "\n".join(broken)


def test_readme_links_handover_and_acceptance_package():
    text = _read(ROOT / "README.md")
    for link in (
        "docs/handover.md",
        "docs/known_limits.md",
        "docs/faq.md",
        "docs/support.md",
        "acceptance/README.md",
        "acceptance/checklist.md",
        "acceptance/fault_injection.md",
        "acceptance/soak_test.md",
        "acceptance/signoff.md",
        "acceptance/release_checklist.md",
    ):
        assert link in text, f"README 未链接 {link}"


@pytest.mark.parametrize(
    "doc", ["config_ui.md", "calibration_guide.md", "firmware_flashing.md", "packaging_plan.md"]
)
def test_existing_docs_link_back_to_handover_and_acceptance(doc):
    text = _read(DOCS / doc)
    assert "handover.md" in text, f"{doc} 未链接移交手册"
    assert "acceptance/" in text, f"{doc} 未链接验收包"
    assert "known_limits.md" in text, f"{doc} 未链接已知限制"


def test_handover_covers_required_operations():
    text = _read(DOCS / "handover.md")
    for keyword in ("安装", "首次配置", "运行", "停止", "换图", "刷固件", "升级", "日常运维入口"):
        assert keyword in text, f"移交手册缺少「{keyword}」"
    assert "tools/selfcheck.py" in text and "tools/soak_report.py" in text


def test_support_doc_explains_evidence_collection():
    text = _read(DOCS / "support.md")
    for keyword in ("日志", "黑匣子", "配置", "脱敏", "提交模板", "问题分级"):
        assert keyword in text, f"支持流程缺少「{keyword}」"


# ---------------- 合规表述 ----------------


def test_evasion_claim_scanner_works():
    assert find_evasion_claims("本工具可以规避检测、防封稳定")
    assert find_evasion_claims("本项目不提供任何规避检测能力") == []
    assert find_evasion_claims("正常的功能说明，没有任何问题") == []


def test_docs_do_not_claim_detection_evasion():
    violations: list[str] = []
    for path in _markdown_files():
        for lineno, term in find_evasion_claims(_read(path)):
            violations.append(f"{path.relative_to(ROOT)}:{lineno} 命中「{term}」")
    assert not violations, "禁止出现检测对抗类宣称：\n" + "\n".join(violations)


def test_acceptance_tools_exist():
    assert (ROOT / "tools" / "selfcheck.py").is_file()
    assert (ROOT / "tools" / "soak_report.py").is_file()
