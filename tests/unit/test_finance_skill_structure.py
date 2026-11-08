"""记账 skill 的结构约束：短入口 + 按需流程，不复制参数表、不留冲突指令。

钉住三条口径：
1. 主文件只放每次都要遵守的规则，业务步骤在 references/ 里按需读；
2. 字段名、必填项、合法值以运行时工具契约为准，skill 不抄一份；
3. 不留自相矛盾的指令（如「缺日期必须问」与「缺日期用今天」并存）。
"""
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / ".agents" / "skills" / "finance-agent"
SKILL_FILE = SKILL_DIR / "SKILL.md"
REFERENCES = SKILL_DIR / "references"

EXPECTED_REFERENCES = {"expense.md", "purchase-sales.md", "invoice.md",
                       "settlement.md", "period-tax.md"}

# 主文件上限：超过就说明又在往里堆流程细节了
MAIN_FILE_MAX_LINES = 120


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _all_files():
    return [SKILL_FILE] + sorted(REFERENCES.glob("*.md"))


def test_main_file_stays_short_and_points_to_references():
    lines = _read(SKILL_FILE).splitlines()
    assert len(lines) <= MAIN_FILE_MAX_LINES, f"主文件 {len(lines)} 行，超过 {MAIN_FILE_MAX_LINES}"
    text = _read(SKILL_FILE)
    for name in EXPECTED_REFERENCES:
        assert f"references/{name}" in text, f"主文件没有指向 {name}"


def test_reference_files_exist_and_are_not_empty():
    found = {path.name for path in REFERENCES.glob("*.md")}
    assert found == EXPECTED_REFERENCES, found
    for path in REFERENCES.glob("*.md"):
        assert len(_read(path).strip()) > 200, path.name


def test_skill_does_not_copy_tool_parameter_tables():
    """合法值清单、必填字段表都不许抄：抄一份就会与工具契约漂移。"""
    from enums import EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES

    offenders = []
    for path in _all_files():
        text = _read(path)
        # 完整枚举清单被整段抄写（连续出现 4 个及以上成员）
        for values in (EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES):
            for start in range(len(values) - 3):
                window = values[start:start + 4]
                if all(value in text for value in window):
                    offenders.append((path.name, window))
    assert offenders == [], f"skill 抄写了枚举清单：{offenders}"


def test_skill_states_tool_contract_wins_on_conflict():
    text = _read(SKILL_FILE)
    assert "以运行时工具契约为准" in text
    assert "以工具契约为准" in text


def test_skill_has_no_conflicting_date_instructions():
    """缺日期只能「问」，不能同时存在「用今天」的兜底。"""
    for path in _all_files():
        text = _read(path)
        assert "不传则用今天" not in text, path.name
        assert "默认今天" not in text, path.name
        assert "date.today" not in text, path.name


def test_skill_does_not_hand_write_accounting_formulas():
    """核算公式与科目判断指向后端，skill 不写一套可执行的公式。"""
    text = _read(SKILL_FILE)
    # 主文件里不该出现具体税率数字或科目编码表
    assert not re.search(r"\b\d+%\s*[×x]\s*\d+%", text), "主文件出现手算税率组合"
    assert "6601" not in text and "2241" not in text, "主文件出现科目编码"
