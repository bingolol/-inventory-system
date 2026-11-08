"""银行流水直录接口在 AI 能力白名单里的登记形状。

POST /api/bank-transactions canonical=True（bigboss 2026-11-08 确认开放）：
AI 走与前端同一批正式业务接口，能力发现接口同列。本用例钉住登记存在、
放行状态不能被顺手改回、以及入参提示可用。
"""
from ai_gateway import AI_CAPABILITIES, _match


def test_bank_direct_entry_registered_and_open():
    caps = [cap for cap in AI_CAPABILITIES
            if cap.method == "POST" and cap.path == "/api/bank-transactions"]
    assert len(caps) == 1, "银行流水直录接口必须登记且只登记一条"
    cap = caps[0]
    assert cap.canonical is True, "直录接口的放行状态被改了"
    assert cap.params_hint, "缺入参提示，AI 无从照填入参"
    assert _match("POST", "/api/bank-transactions") is cap
