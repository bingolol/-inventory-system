"""#157 第三条：税务核对公开入口的对照基准——有证取实际申报数，缺证回落计算建议值。

引擎直调用例只证明 `load_declared_values` 本身；软件与助手走的是 GET /api/tax/check，
端点一旦绕过它自己拼基准，引擎用例照样绿、界面却报 0.01 差异误报。

属期另开（2025-Q4 / 2026-Q2）而不是复用 2026-Q1：同模块 `test_accounting_check.py`
已把 2026-Q1 快照与那三张发票 seed 占死（VATDeclaration 按 insert-if-missing 复用既有行、
invoices.invoice_no 有唯一键），在既有文件里补端点用例只能钉住一侧。
"""
from datetime import date, datetime
from decimal import Decimal

import models_finance
from helpers import make_headers

HEADERS = make_headers()
SUGGESTION = Decimal("88.87")   # 计算建议值：缺证时的对照基准
ACTUAL = Decimal("88.80")       # 实际申报数：有证时的对照基准


def _seed_snapshot(db, period, period_start, period_end, declared):
    db.add(models_finance.VATDeclaration(
        account_id=1, period=period, taxpayer_type="small_scale",
        total_revenue_l1=Decimal("8880.00"), output_tax_l1=Decimal("88.80"),
        input_tax_l1=Decimal("0"), vat_payable_l1=SUGGESTION,
        declared_vat_l1=declared, carry_forward_l1=Decimal("0"),
        period_start=period_start, period_end=period_end,
        verification_status="verified" if declared is not None else "pending",
        snapshot_at=datetime(2026, 1, 7, 9, 0), created_at=datetime(2026, 1, 7, 9, 0),
    ))
    db.commit()


def _checks(client, period):
    response = client.get("/api/tax/check", params={"period": period}, headers=HEADERS)
    assert response.status_code == 200, response.text
    return {row["key"]: row for row in response.json()["checks"]}


def test_http_check_with_declared_evidence_uses_actual_amount(client, db):
    """有实际申报数 88.80：基准取实际数，不是建议值 88.87。"""
    _seed_snapshot(db, "2025-Q4", date(2025, 10, 1), date(2025, 12, 31), ACTUAL)

    checks = _checks(client, "2025-12")

    for key in ("unpaid_vat", "vat_payable_l1"):
        assert checks[key]["declared_exact"] == "88.80", key


def test_http_check_without_evidence_falls_back_to_suggestion(client, db):
    """缺证（declared_vat_l1 为 NULL）：基准回落计算建议值，不留空也不按 0 比。"""
    _seed_snapshot(db, "2026-Q2", date(2026, 4, 1), date(2026, 6, 30), None)

    checks = _checks(client, "2026-05")

    for key in ("unpaid_vat", "vat_payable_l1"):
        assert checks[key]["declared_exact"] == "88.87", key
