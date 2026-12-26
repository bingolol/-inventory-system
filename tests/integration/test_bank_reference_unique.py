"""银行流水号/期初日期：未冲红唯一，冲红后同号同日期可重录。"""
import uuid
from datetime import date

import models
from helpers import get_entity_id


def _account(db):
    account = models.Account(
        name="虚构唯一约束账本", code=f"UQ{uuid.uuid4().hex[:6]}",
        type="company", taxpayer_type_l3="small_scale",
        urban_tax_rate_tier_l3="city",
    )
    db.add(account)
    db.commit()
    return account.id


def _headers(account_id):
    return {"X-Account-ID": str(account_id), "X-Operator": "user"}


def _create_bank(client, headers, number):
    response = client.post("/api/bank-accounts", headers=headers, json={
        "balance": 0, "bank_name": "虚构唯一银行", "account_number": number,
    })
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _create_tx(client, headers, bank_account_id, reference_no):
    return client.post("/api/bank-transactions", headers=headers, json={
        "bank_account_id": bank_account_id,
        "transaction_type": "inflow",
        "amount": "100.00",
        "transaction_date": "2026-09-01",
        "description": "虚构唯一流水",
        "reference_no": reference_no,
    })


def _opening_payload(date_value):
    return {
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False,
        "date": date_value, "bank_balance": "100.00", "paid_in_capital": "100.00",
    }


def test_bank_reference_conflicts_until_reversed_then_allows_reentry(client, db):
    account_id = _account(db)
    headers = _headers(account_id)
    bank_id = _create_bank(client, headers, f"6222{uuid.uuid4().int % 10**8:08d}")
    reference_no = f"REF-{uuid.uuid4().hex[:8].upper()}"

    first = _create_tx(client, headers, bank_id, reference_no)
    assert first.status_code == 200, first.text
    transaction_id = get_entity_id(first.json())

    duplicate = _create_tx(client, headers, bank_id, reference_no)
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "BANK_TRANSACTION_DUPLICATE"

    reversed_response = client.post(
        f"/api/bank-transactions/{transaction_id}/reverse", headers=headers)
    assert reversed_response.status_code == 200, reversed_response.text

    # 原流水已标记冲红，同号可以重录
    again = _create_tx(client, headers, bank_id, reference_no)
    assert again.status_code == 200, again.text

    # 另一个银行账户下同号互不影响
    other_bank_id = _create_bank(client, headers, f"6223{uuid.uuid4().int % 10**8:08d}")
    other = _create_tx(client, headers, other_bank_id, reference_no)
    assert other.status_code == 200, other.text

    rows = db.query(models.BankTransaction).filter(
        models.BankTransaction.account_id == account_id,
        models.BankTransaction.reference_no == reference_no,
    ).all()
    assert len(rows) == 3  # 原流水（冲红）+ 重录 + 另一账户
    assert sum(1 for row in rows if not row.is_reversed) == 2


def test_opening_balance_same_date_requires_confirm_then_replaces(client, db):
    """同日期再提交按替换口径：先要求确认，确认后冲红旧期初、新期初同日生效。"""
    account_id = _account(db)
    headers = _headers(account_id)

    first = client.post("/api/opening-balances", headers=headers,
                        json=_opening_payload("2026-01-01"))
    assert first.status_code == 200, first.text
    first_id = get_entity_id(first.json())

    duplicate = client.post("/api/opening-balances", headers=headers,
                            json=_opening_payload("2026-01-01"))
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"

    payload = _opening_payload("2026-01-01")
    payload["force"] = True
    again = client.post("/api/opening-balances", headers=headers, json=payload)
    assert again.status_code == 200, again.text
    new_id = get_entity_id(again.json())
    assert new_id != first_id

    active = db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == account_id,
        models.OpeningBalance.is_reversed == False,
    ).all()
    assert len(active) == 1 and active[0].id == new_id
    assert active[0].date_l1 == date(2026, 1, 1)
    assert db.get(models.OpeningBalance, first_id).is_reversed is True
