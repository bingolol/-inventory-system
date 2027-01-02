"""Shared layout is a read-only dependency of both planning and real posting."""
from decimal import Decimal

import pytest

from accounting_engine import AccountingError
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.journal_layout import JournalLayoutBuilder
from tests.integration.test_bank_source_period_boundaries import account, call, post, snapshot


def test_layout_read_only_and_exact_actual_bank_posting(client, db, fresh_tables):
    aid = account(client, "JOURNAL-LAYOUT-BOUNDARY", "company")
    bank = call(client, "POST", "/bank-accounts", aid, json={
        "bank_name": "合成布局边界银行", "account_number": "LAYOUT-01", "balance": 0,
    })["id"]
    tx = call(client, "POST", "/bank-transactions", aid, json={
        "bank_account_id": bank, "transaction_type": "inflow", "amount": "30.00",
        "transaction_date": "2026-08-06", "client_request_id_l1": "layout-interest",
    })
    before = snapshot(client, db, aid, bank)
    layout = JournalLayoutBuilder(db)
    lines, journal, checks = layout.build("bank_fee_entry", {"amount": "30.00", "direction": "in"})
    expected = sorted((row["account_code"], row["debit"], row["credit"]) for row in lines)
    assert expected == [("1002", Decimal("30.00"), Decimal("0")),
                        ("6603", Decimal("0"), Decimal("30.00"))]
    assert journal == "BNK" and checks["balance_check"]
    assert snapshot(client, db, aid, bank) == before
    with pytest.raises(AccountingError):
        layout.build("bank_fee_entry", {"amount": "30.00", "direction": "unknown"})
    assert snapshot(client, db, aid, bank) == before
    bad = post(client, aid, f"/bank-transactions/{tx['id']}/recognize", entry_type="bank_fee")
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "BANK_TRANSACTION_DIRECTION_MISMATCH", bad.text
    assert snapshot(client, db, aid, bank) == before
    correct = post(client, aid, f"/bank-transactions/{tx['id']}/recognize", entry_type="interest_income")
    assert correct.status_code == 200, correct.text
    move_id = correct.json()["data"]["move_id"]
    db.expire_all()
    move = db.get(AccountMove, move_id)
    assert move.state == "posted" and move.source_id == tx["id"]
    actual = sorted((code, row.debit_l2, row.credit_l2) for row, code in
                    db.query(AccountMoveLine, LedgerAccount.code).join(
                        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id
                    ).filter(AccountMoveLine.move_id == move_id, LedgerAccount.ledger_id == move.ledger_id))
    assert actual == expected
