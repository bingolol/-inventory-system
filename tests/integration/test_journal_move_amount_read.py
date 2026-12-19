"""The journal list and detail preserve the booked amount without changing postings."""
from datetime import date
from decimal import Decimal

from helpers import get_account_id, make_headers
from models_finance import AccountMove
from operation_result import EntityType
from services.finance_reads import ensure_ledger_id


def test_journal_list_and_details_keep_stored_nonzero_and_zero_amounts(client, db):
    account_id = get_account_id()
    ledger_id = ensure_ledger_id(db, account_id)
    headers = make_headers(account_id=account_id)
    voucher_date = date(2026, 9, 15)
    fixtures = [
        AccountMove(ledger_id=ledger_id, move_type=EntityType.BANK_FEE_ENTRY.value,
                    name="非零金额读取样本", date_l1=voucher_date, amount_total_l2=Decimal("6.25")),
        AccountMove(ledger_id=ledger_id, move_type=EntityType.PERIOD_CLOSE.value,
                    name="真实零金额读取样本", date_l1=voucher_date, amount_total_l2=Decimal("0.00")),
    ]
    db.add_all(fixtures)
    db.commit()
    expected = {row.id: row.amount_total_l2 for row in fixtures}
    assert set(expected.values()) == {Decimal("6.25"), Decimal("0.00")}

    path = "/api/finance/journal/moves"
    response = client.get(path, headers=headers, params={
        "date_from": voucher_date.isoformat(), "date_to": voucher_date.isoformat(),
    })
    assert response.status_code == 200, response.text
    listed = {row["id"]: row for row in response.json()["items"]}
    for ident, amount in expected.items():
        detail = client.get(f"{path}/{ident}", headers=headers)
        assert detail.status_code == 200, detail.text
        assert "amount_total_l2" not in listed[ident] and "amount_total_l2" not in detail.json()
        assert Decimal(detail.json()["amount_total"]) == amount
        assert Decimal(listed[ident]["amount_total"]) == amount
        db.expire_all()
        assert db.get(AccountMove, ident).amount_total_l2 == amount
