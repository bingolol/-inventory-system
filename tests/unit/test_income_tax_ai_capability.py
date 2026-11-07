"""#294 所得税历史申报快照入口的 AI 能力登记形状。"""
from ai_gateway import AI_CAPABILITIES, _match


def test_income_tax_declaration_capability_registered_and_open():
    cap = next(c for c in AI_CAPABILITIES
               if c.method == "POST" and c.path == "/api/tax/income-tax-declaration")
    assert cap.canonical is True
    assert cap.params_hint
    assert _match("POST", "/api/tax/income-tax-declaration") is cap
    # 文案红线：本地快照不报送；历史事实显式传值；覆盖需确认；申报日期缺证留空
    assert "不报送" in cap.desc
    assert "确认" in cap.desc
    assert "declared_at" in cap.params_hint
    assert "YYYY" in cap.params_hint