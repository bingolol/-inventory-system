"""#472 期初亏损（缺陷 11）：负数未分配利润可入账，读侧不再误报缺分录。

接口层验证三组数据（正、零、负）都能过账并出表；
负值按方向记入 4104 借方，资产负债表仍平衡。
"""
from decimal import Decimal

import pytest

import models
from helpers import get_account_id, make_headers
from models_finance import AccountMoveLine, LedgerAccount


@pytest.fixture(autouse=True)
def _fresh_per_test(fresh_tables):
    yield


def _opening(client, headers, **overrides):
    payload = {
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": "0", "accounts_receivable": "0",
        "inventory_value": "0", "fixed_assets_original": "0",
        "accumulated_depreciation": "0", "intangible_assets_original": "0",
        "accumulated_amortization": "0", "accounts_payable": "0",
        "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": "0", "retained_earnings": "0", "force": False,
    }
    payload.update(overrides)
    return client.post("/api/opening-balances", json=payload, headers=headers)


def _net(db, code):
    """当前账本某科目的（借方合计, 贷方合计）。"""
    from finance_integration import get_or_create_ledger_id

    db.rollback()
    ledger_id = get_or_create_ledger_id(db, get_account_id())
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code).all()
    debit = sum((Decimal(str(r[0] or 0)) for r in rows), Decimal("0"))
    credit = sum((Decimal(str(r[1] or 0)) for r in rows), Decimal("0"))
    return debit, credit


def test_loss_opening_is_posted_and_sheet_shows_negative_retained(client, db):
    """银行 90、实收资本 100、未分配利润 −10：可正常入账，报表不再报缺分录。"""
    h = make_headers(operator="user", account_id=get_account_id())
    resp = _opening(client, h, bank_balance="90", paid_in_capital="100",
                    retained_earnings="-10")
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert Decimal(str(data["retained_earnings"])) == Decimal("-10")

    assert _net(db, "1002") == (Decimal("90"), Decimal("0"))
    assert _net(db, "3001") == (Decimal("0"), Decimal("100"))
    assert _net(db, "4104") == (Decimal("10"), Decimal("0"))

    sheet = client.get("/api/financial-reports/balance-sheet",
                       params={"date": "2026-09-30"}, headers=h)
    assert sheet.status_code == 200, sheet.text
    body = sheet.json()
    assert Decimal(str(body["retained_earnings"])) == Decimal("-10")
    assert Decimal(str(body["total_equity"])) == Decimal("90")
    assert Decimal(str(body["total_assets"])) == Decimal("90")
    assert body["balanced"] is True


@pytest.mark.parametrize("bank, capital, retained, expected_4104", [
    pytest.param("90", "100", "-10", (Decimal("10"), Decimal("0")), id="loss"),
    pytest.param("100", "100", "0", (Decimal("0"), Decimal("0")), id="zero"),
    pytest.param("110", "100", "10", (Decimal("0"), Decimal("10")), id="profit"),
])
def test_positive_zero_negative_retained_earnings_all_post_and_balance(
        client, db, bank, capital, retained, expected_4104):
    h = make_headers(operator="user", account_id=get_account_id())
    resp = _opening(client, h, bank_balance=bank, paid_in_capital=capital,
                    retained_earnings=retained)
    assert resp.status_code == 200, resp.text
    assert Decimal(str(resp.json()["data"]["retained_earnings"])) == Decimal(retained)
    assert _net(db, "4104") == expected_4104
    assert _net(db, "1002") == (Decimal(bank), Decimal("0"))
    assert _net(db, "3001") == (Decimal("0"), Decimal(capital))

    sheet = client.get("/api/financial-reports/balance-sheet",
                       params={"date": "2026-09-30"}, headers=h)
    assert sheet.status_code == 200, sheet.text
    body = sheet.json()
    assert Decimal(str(body["retained_earnings"])) == Decimal(retained)
    assert Decimal(str(body["total_equity"])) == Decimal(capital) + Decimal(retained)
    assert body["balanced"] is True


def test_negative_retained_earnings_enters_balance_equation_as_signed_value(client, db):
    """未分配利润 −5 是负权益，不是 0：银行 90 ≠ 实收资本 100 − 5，仍按不平拒绝。"""
    h = make_headers(operator="user", account_id=get_account_id())
    resp = _opening(client, h, bank_balance="90", paid_in_capital="100",
                    retained_earnings="-5")
    assert resp.status_code == 422, resp.text
    assert "BALANCE_SHEET_UNBALANCED" in resp.text
    assert db.query(models.OpeningBalance).count() == 0
