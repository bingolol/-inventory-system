"""银行流水红冲端点的 AI 能力登记与确认摘要形状（#302）。"""
from ai_gateway import AI_CAPABILITIES, _match
from middleware.confirm_middleware import _make_summary


def test_bank_reverse_registered_and_open():
    caps = [c for c in AI_CAPABILITIES
            if c.method == "POST" and c.path == "/api/bank-transactions/{id}/reverse"]
    assert len(caps) == 1, "银行流水红冲端点必须登记且只登记一条"
    cap = caps[0]
    assert cap.canonical is True, "红冲端点放行状态被改了"
    assert _match("POST", "/api/bank-transactions/123/reverse") is cap


def test_confirm_summary_uses_chinese_resource_name():
    summary = _make_summary("POST", "/api/bank-transactions/5/reverse", None)
    assert summary == "红冲 银行流水 #5", f"确认摘要冒英文内部标识：{summary}"