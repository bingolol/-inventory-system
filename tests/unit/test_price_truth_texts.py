"""价税分离口径的文本表示点与真相源一致性断言（T5/#117）

规则声明（AS-02）、AI 提示文案、MCP prompts 是价税分离规则的文字版
表示点：改真相源口径（backend/utils/price.py）时必须同步文本，
本测试在文本漂移时变红提醒。

两个方向并存是 ADR 0004 的设计，不是矛盾：
- split_amounts（÷(1+税率)）：系统生成销项票的开票边界推导；
- without_tax_from（含税−票面税额）：外部进项票票面税额优先（BR-27）。
"""
from decimal import Decimal
from pathlib import Path


from utils.price import split_amounts, tax_from_rate, with_tax_from, without_tax_from

BACKEND = Path(__file__).resolve().parents[2] / "backend"
REPO = BACKEND.parent


def _read(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def test_price_truth_source_exports_expected_apis():
    # 文本表示点引用的四个入口必须真实存在，防止文案悬空。
    # 只断 callable 是恒真（import 成功即成立），这里钉住各自的方向语义。
    assert split_amounts(Decimal("113.00"), Decimal("0.13")) == (
        Decimal("100.00"), Decimal("13.00"))
    assert tax_from_rate(Decimal("100.00"), Decimal("0.13")) == Decimal("13.00")
    assert with_tax_from(Decimal("100.00"), Decimal("13.00")) == Decimal("113.00")
    assert without_tax_from(Decimal("113.00"), Decimal("13.00")) == Decimal("100.00")


def test_as02_invariant_matches_split_direction():
    # AS-02 不变式描述 split_amounts 的推导方向（÷(1+税率)）
    assert "amount_without_tax = amount_with_tax ÷ (1 + tax_rate)" in _read(
        "backend/rules/rules_definition.py"
    )


def test_accounting_engine_ai_instruction_matches_price_apis():
    # AI 错误提示文案与 split_amounts 的两个产出方向一致
    source = _read("backend/accounting_engine.py")
    assert "不含税金额 = 含税金额 / (1 + 税率)" in source
    assert "税额 = 含税金额 - 不含税金额" in source


def test_mcp_prompt_keeps_face_tax_priority():
    # MCP 侧 BR-27 口径：票面税额优先，系统不推导。
    # 引导词改写后表述变成「票面是事实…税额取原件原文，不编造、不推导」，
    # 判据跟到新措辞上，规则本身不变。
    text = _read("mcp_server/prompts.py")
    assert "票面是事实" in text
    assert "税额取原件原文" in text and "不推导" in text
