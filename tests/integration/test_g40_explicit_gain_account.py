"""Real inventory approval keeps the user-selected gain account."""
from decimal import Decimal
from uuid import uuid4

from account_codes import INVENTORY_GOODS, NON_OPERATING_INCOME, PENDING_PROPERTY_GAINS_LOSSES
from factories import api_create_product
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def test_actual_gain_approval_preserves_explicit_income_account(client, db):
    account_id = get_account_id()
    headers = make_headers(operator="user", account_id=account_id)
    product, _ = api_create_product(client, headers, name="合成显式盘盈科目")
    adjusted = client.put(f"/api/inventory/{product}", headers=headers, json={
        "quantity": 2, "unit_cost": 100, "adjust_date": "2026-09-15",
        "reason": "合成实物盘盈", "idempotency_key": uuid4().hex,
        "approved": False, "gain_account_code": NON_OPERATING_INCOME,
    })
    assert adjusted.status_code == 200, adjusted.text
    adj_id = adjusted.json()["adjustment_id"]
    approved = client.post(f"/api/inventory/{product}/approve", headers=headers, json={
        "adj_id": adj_id, "disposition": "gain", "approve_date": "2026-09-30",
        "gain_account_code": NON_OPERATING_INCOME,
    })
    assert approved.status_code == 200, approved.text
    assert approved.json()["direction"] == "gain"

    # Read actual posted lines, not the response's reported money. The stock
    # and bridge must balance while the specifically chosen 6301 is credited.
    db.rollback()
    from finance_integration import get_existing_ledger_id
    ledger_id = get_existing_ledger_id(db, account_id)
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).join(AccountMove, AccountMove.id == AccountMoveLine.move_id).filter(
        AccountMove.ledger_id == ledger_id, LedgerAccount.ledger_id == ledger_id,
        AccountMove.source_id == adj_id, AccountMove.state == "posted",
    ).all()
    amounts = {}
    for line, account in rows:
        debit, credit = amounts.get(account.code, (Decimal(0), Decimal(0)))
        amounts[account.code] = (debit + line.debit_l2, credit + line.credit_l2)
    assert amounts == {
        INVENTORY_GOODS: (Decimal("200.00"), Decimal("0")),
        PENDING_PROPERTY_GAINS_LOSSES: (Decimal("200.00"), Decimal("200.00")),
        NON_OPERATING_INCOME: (Decimal("0"), Decimal("200.00")),
    }
