"""银行流水号/期初日期：未冲红唯一，冲红后同号同日期可重录。"""
import uuid
from datetime import date

import models
from helpers import get_entity_id


def _create_bank(client, book, number):
    from tests.integration.test_ledger_identity import _scoped

    response = _scoped(client, "POST", "/api/bank-accounts", book, json={
        "balance": 0, "bank_name": "虚构唯一银行", "account_number": number,
    })
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _create_tx(client, book, bank_account_id, reference_no):
    from tests.integration.test_ledger_identity import _scoped

    return _scoped(client, "POST", "/api/bank-transactions", book, json={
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
    from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot

    book = _new(client, "真实流水唯一约束账")
    account_id = book["id"]

    def snapshot():
        db.rollback()
        return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))
    bank_id = _create_bank(client, book, f"6222{uuid.uuid4().int % 10**8:08d}")
    reference_no = f"REF-{uuid.uuid4().hex[:8].upper()}"

    first = _create_tx(client, book, bank_id, reference_no)
    assert first.status_code == 200, first.text
    transaction_id = get_entity_id(first.json())

    before = snapshot()
    duplicate = _create_tx(client, book, bank_id, reference_no)
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "BANK_TRANSACTION_DUPLICATE"
    assert snapshot() == before

    reversed_response = _scoped(client, "POST",
        f"/api/bank-transactions/{transaction_id}/reverse", book)
    assert reversed_response.status_code == 200, reversed_response.text

    db.expire_all()
    assert db.get(models.BankTransaction, transaction_id).is_reversed is True
    mirror = db.query(models.BankTransaction).filter_by(
        account_id=account_id, source_type="reversal", source_id=transaction_id).one()
    assert mirror.bank_account_id == bank_id and mirror.transaction_type == "outflow"
    assert mirror.amount_l1 == db.get(models.BankTransaction, transaction_id).amount_l1
    assert db.get(models.BankAccount, bank_id).balance_l4 == 0

    # 原流水已标记冲红，同号可以重录
    again = _create_tx(client, book, bank_id, reference_no)
    assert again.status_code == 200, again.text

    # 另一个银行账户下同号互不影响
    other_bank_id = _create_bank(client, book, f"6223{uuid.uuid4().int % 10**8:08d}")
    other = _create_tx(client, book, other_bank_id, reference_no)
    assert other.status_code == 200, other.text

    db.expire_all()
    rows = db.query(models.BankTransaction).filter(
        models.BankTransaction.account_id == account_id,
        models.BankTransaction.reference_no == reference_no,
    ).all()
    assert len(rows) == 3  # 原流水（冲红）+ 重录 + 另一账户
    assert sum(1 for row in rows if not row.is_reversed) == 2
    assert {row.bank_account_id for row in rows if not row.is_reversed} == {bank_id, other_bank_id}
    assert db.get(models.BankAccount, bank_id).balance_l4 == 100
    assert db.get(models.BankAccount, other_bank_id).balance_l4 == 100


def test_opening_balance_same_date_requires_confirm_then_replaces(client, db):
    """同日期同完整事实只读回；异事实才须真实预演确认并保留原件。"""
    from decimal import Decimal
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    from tests.integration.test_ledger_identity import _new, _scoped, _physical_snapshot

    book = _new(client, "真实同日期唯一期初账")
    account_id = book["id"]

    def post(payload):
        return _scoped(client, "POST", "/api/opening-balances", book, json=payload)

    def snapshot():
        db.rollback()
        return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))

    original = _opening_payload("2026-01-01")
    first = post(original)
    assert first.status_code == 200, first.text
    first_id = first.json()["entity_id"]
    first_voucher = first.json()["data"]["journal_move_id"]
    assert first_id == first.json()["data"]["id"] and first_voucher > 0
    assert first.json()["data"]["existing_fact_readback"] is False
    before = snapshot()

    duplicate = post(original)
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["entity_id"] == first_id
    assert duplicate.json()["data"]["journal_move_id"] == first_voucher
    assert duplicate.json()["data"]["existing_fact_readback"] is True
    assert "未重复登记" in duplicate.json()["summary"]
    assert snapshot() == before

    changed = {**original, "bank_balance": "150.00", "paid_in_capital": "150.00"}
    not_confirmed = post(changed)
    assert not_confirmed.status_code == 409, not_confirmed.text
    assert not_confirmed.json()["error"]["code"] == "OPENING_BALANCE_SHADOW_CONFIRM_REQUIRED"
    assert not_confirmed.json()["error"]["data"]["previous_id"] == first_id
    assert snapshot() == before

    no_review = post({**changed, "force": True})
    assert no_review.status_code == 409, no_review.text
    assert no_review.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE"
    assert snapshot() == before

    preview = _scoped(client, "POST", "/api/opening-balances/preview", book,
                      json={key: val for key, val in changed.items() if key != "force"})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["can_apply"] is body["requires_confirm"] is True
    assert body["action"] == "replace" and body["date"] == "2026-01-01"
    proof = body["review"]
    assert proof["account_id"] == account_id and proof["ledger_uid"] == book["ledger_uid"]
    assert proof["expected_current_ids"] == [first_id]
    assert snapshot() == before

    payload = {**changed, "force": True,
               "expected_current_ids": proof["expected_current_ids"],
               "expected_preview_fingerprint": proof["expected_preview_fingerprint"]}
    again = post(payload)
    assert again.status_code == 200, again.text
    new_id = again.json()["entity_id"]
    assert new_id != first_id
    assert again.json()["data"]["existing_fact_readback"] is False
    new_voucher = again.json()["data"]["journal_move_id"]
    assert new_voucher != first_voucher

    db.expire_all()
    active = db.query(models.OpeningBalance).filter(
        models.OpeningBalance.account_id == account_id,
        models.OpeningBalance.is_reversed == False,
    ).all()
    assert len(active) == 1 and active[0].id == new_id
    assert active[0].date_l1 == date(2026, 1, 1)
    assert active[0].bank_balance_l1 == Decimal("150.00")
    assert db.get(models.OpeningBalance, first_id).is_reversed is True

    old_move = db.get(AccountMove, first_voucher)
    new_move = db.get(AccountMove, new_voucher)
    assert old_move.ledger_id == new_move.ledger_id
    assert old_move.source_id == first_id and new_move.source_id == new_id
    mirror, = db.query(AccountMove).filter_by(
        ledger_id=old_move.ledger_id, reversed_entry_id=first_voucher,
        is_reversal=True, state="posted").all()
    assert mirror.source_id == first_id and mirror.date_l1 == old_move.date_l1
    assert db.query(AccountMove).filter_by(
        ledger_id=old_move.ledger_id, source_type="opening_balance", state="posted").count() == 3
    amounts = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMove.ledger_id == old_move.ledger_id,
        LedgerAccount.ledger_id == old_move.ledger_id,
        AccountMove.state == "posted", LedgerAccount.code == "1002").all()
    assert sum((debit-credit for debit, credit in amounts), Decimal("0")) == Decimal("150")
    completed = snapshot()
    retry = post(payload)
    assert retry.status_code == 200 and retry.json()["entity_id"] == new_id, retry.text
    assert retry.json()["data"]["existing_fact_readback"] is True
    assert snapshot() == completed
