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
                       "settlement.md", "period-tax.md", "asset-inventory.md"}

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


def _enum_lists_in(text):
    """找出文本里的「清单形态」片段：同一行内以顿号/逗号/斜杠分隔的连续取值。"""
    for line in text.splitlines():
        # 只取分隔符串起来的片段，正常叙述里的单个词不算清单
        for chunk in re.split(r"[（）()，。；;]", line):
            parts = [part.strip().strip("「」\"'`") for part in re.split(r"[、/]", chunk)]
            parts = [part for part in parts if part]
            if len(parts) >= 2:
                yield parts


def test_skill_does_not_copy_tool_parameter_tables():
    """合法值清单不许整份照抄：抄一份就会与工具契约漂移。

    判据是「清单被整段抄写」——真相源里连续的 N 个成员在同一行按同序出现。
    这条只拦照抄，不拦正常举例：说明性文字里零散提到几个业务词（「房租、水电」、
    「销售费用还是管理费用」）是必要的表达，拦掉会把 skill 逼成不敢提业务词，
    反过来降低助手的理解能力。
    """
    from enums import EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES

    offenders = []
    for path in _all_files():
        for line in _read(path).splitlines():
            for values in (EXPENSE_CATEGORIES, EXPENSE_FUNCTIONAL_CATEGORIES):
                run = 0
                for value in values:
                    if value in line:
                        run += 1
                        if run >= 4:
                            offenders.append((path.name, values[values.index(value) - 3:values.index(value) + 1]))
                            break
                    else:
                        run = 0
    assert offenders == [], f"skill 整段照抄了枚举清单：{offenders}"


def test_skill_states_tool_contract_wins_on_conflict():
    """skill 必须写明「冲突时以工具契约为准」——这条决定助手遇到不一致时的动作。"""
    text = _read(SKILL_FILE)
    assert "以运行时工具契约为准" in text
    # 只断「冲突」二字会被「无冲突」「不冲突」满足；钉住冲突时的两个具体动作：
    # 判据取工具契约 + 把冲突报告出来。
    assert "冲突时以工具契约为准" in text, "skill 没说冲突时以哪一侧为准"
    assert "报告" in text and "冲突" in text, "skill 没说冲突要报告"
    assert "无冲突" not in text and "不冲突" not in text, "skill 出现否定式冲突表述"


def test_skill_is_mcp_only_with_no_http_fallback():
    """系统只接受前端与 MCP 两个入口：没有工具时说明缺口，不许改用 HTTP。

    AI 侧 HTTP 写通道已关闭（X-Operator 非 user 一律 403），skill 里不能再留
    「没有工具就走 HTTP 模板」的兜底指引——那会让 AI 反复撞 403。
    """
    text = _read(SKILL_FILE)
    assert "只用 MCP 业务工具" in text
    assert "没有所需工具时说明缺口" in text
    # 旧兜底路径必须消失，且不得再指向已归档的模板
    assert "docs/操作/模板" not in text, "skill 仍指向已归档的 HTTP 模板"
    assert "使用可访问的正式 HTTP 接口" not in text, "skill 仍留 HTTP 兜底指引"


def test_skill_has_no_conflicting_date_instructions():
    """缺日期只能「问」，不能同时存在「用今天」的兜底。"""
    for path in _all_files():
        text = _read(path)
        assert "不传则用今天" not in text, path.name
        assert "默认今天" not in text, path.name
        assert "date.today" not in text, path.name


def test_month_close_guidance_uses_preview_for_bank_reconciliation():
    """未开始对账与未确认调节表的月结行为不同，指引不能一概要求确认。"""
    period_tax = _read(REFERENCES / "period-tax.md")
    settlement = _read(REFERENCES / "settlement.md")
    assert "读取月结预检" in period_tax
    assert "有调节表未确认会阻断月结" in period_tax
    assert "未开始对账不等于已对账" in period_tax
    assert "本月银行调节表必须已确认" not in period_tax
    assert "月结要求此状态" not in settlement


def test_skill_does_not_hand_write_accounting_formulas():
    """核算公式与科目判断指向后端，skill 不写一套可执行的公式。"""
    text = _read(SKILL_FILE)
    # 主文件里不该出现具体税率数字或科目编码表
    assert not re.search(r"\b\d+%\s*[×x]\s*\d+%", text), "主文件出现手算税率组合"
    assert "6601" not in text and "2241" not in text, "主文件出现科目编码"


def test_expense_tool_contract_keeps_tool_level_parameters():
    """从模型派生 schema 时，工具层参数（dry_run）不能被派生逻辑抹掉。

    只按 ExpenseCreate 的字段生成 properties，会把「预演」这个能力从契约里
    删掉——代码里还在用，助手却看不见，等于能力被隐藏。
    """
    from mcp_server.tools import TOOL_TEMPLATES

    template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
    schema = template["inputSchema"]
    assert "dry_run" in schema["properties"], "工具层参数 dry_run 从契约里消失了"
    assert schema["properties"]["dry_run"]["type"] == "boolean"
    assert "dry_run" not in schema.get("required", []), "dry_run 是可选参数"


def test_expense_tool_contract_declares_payment_method_enum():
    """付款方式决定贷方科目，契约里必须给出合法值，不能让助手自己试。"""
    from enums import PAYMENT_METHOD_VALUES
    from mcp_server.tools import TOOL_TEMPLATES

    template = next(t for t in TOOL_TEMPLATES if t["name"] == "create_expense")
    field = template["inputSchema"]["properties"]["payment_method"]
    assert field["enum"] == list(PAYMENT_METHOD_VALUES), field
