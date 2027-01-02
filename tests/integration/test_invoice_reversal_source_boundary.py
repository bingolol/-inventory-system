"""Real red invoice reversal uses only the original same-book sale and locked cost."""
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from errors import BusinessError, ErrorCode
from services.general_ledger_identity import get_existing_ledger_id
from helpers import get_account_id, get_stock, make_headers
from models import Inventory, Invoice, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.invoice_source import resolve_invoice_source_link
from services.red_invoice import sale_original_cost
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_red_invoice_lines import (
    _business_rows, _post_red, _red_items, _reverse, _sale_invoice,
)

pytestmark = pytest.mark.integration


def test_formal_red_sale_uses_original_cost_after_stock_price_changes_and_replays_once(client, db):
    _switch_to_general(client)
    aid = get_account_id()
    original, pid = _sale_invoice(client, db, quantity=3)
    oid = original.related_order_id
    original_move = db.query(StockMove).filter_by(
        account_id=aid, source_type="sale_order", source_id=oid, product_id=pid,
    ).one()
    original_move_id = original_move.id
    assert original_move.quantity_l1 == Decimal("-3")
    assert abs(original_move.total_cost_l2) == Decimal("150")
    assert get_stock(client, pid, headers=_headers()) == 97

    # A later genuine inventory increase changes present average cost but
    # must not overwrite the old sale's independently locked cost.
    adjusted = client.put(f"/api/inventory/{pid}", headers=_headers(), json={
        "quantity": 107, "adjust_date": "2026-06-16",
        "reason": "合成真实入库盘盈，改变当前均价",
        "unit_cost": "100", "idempotency_key": "invoice-red-source-test-adjustment",
        "approved": False, "gain_account_code": "6601",
    })
    assert adjusted.status_code == 200, adjusted.text
    db.expire_all()
    current = db.query(Inventory).filter_by(account_id=aid, product_id=pid).one()
    assert current.quantity_l4 == 107
    assert current.total_value_l4 == Decimal("5850")
    assert current.average_cost_l4 != Decimal("50")

    other = client.post("/api/accounts", headers=make_headers(account_id=aid), json={
        "name": "合成异账来源", "code": "RED-SOURCE-OTHER", "type": "company",
        "taxpayer_type": "general", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    other_id = other.json()["id"]
    before = _business_rows(db)
    # The actual source reader is scoped to the explicit book, never its
    # caller's cached order object, and cannot mutate any business table.
    assert resolve_invoice_source_link(db, aid, None, None) is None
    order = resolve_invoice_source_link(db, aid, "sale_order", oid)
    assert order.account_id == aid and order.id == oid
    assert sale_original_cost(db, aid, order, order.items[0]) == Decimal("150")
    for account, kind, key in (
        (other_id, "sale_order", oid), (aid, "sale_order", None),
        (aid, "sale_order", True), (aid, "not-an-actual-business-type", oid),
    ):
        with pytest.raises(BusinessError) as rejected:
            resolve_invoice_source_link(db, account, kind, key)
        assert rejected.value.code is ErrorCode.VALIDATION_ERROR
    with pytest.raises(BusinessError) as rejected:
        sale_original_cost(db, aid, order, SimpleNamespace(product_id=pid + 10000))
    assert rejected.value.code is ErrorCode.VALIDATION_ERROR
    assert not db.new and not db.dirty and not db.deleted
    assert _business_rows(db) == before

    # Red evidence is initially only an invoice. The formal parent registers
    # one actual inventory/voucher child using the old cost, not today's average.
    original = db.get(Invoice, original.id)
    red_response = _post_red(client, original, _red_items(
        original, [(0, 1, "-100.00", "-13.00", "-113.00")]),
    )
    assert red_response.status_code == 200, red_response.text
    red_id = red_response.json()["data"]["id"]
    before_reverse = _business_rows(db)
    assert db.get(Invoice, red_id).booked_date_l1 is None
    wrong = client.post(f"/api/invoices/{original.id}/reverse", headers=_headers(), json={
        "red_invoice_id": red_id, "reason": "",
    })
    assert wrong.status_code == 422, wrong.text
    assert wrong.json()["error"]["code"] == "VALIDATION_ERROR", wrong.text
    assert "实际红票冲红原因须明确" in wrong.json()["error"]["data"]["details"], wrong.text
    assert _business_rows(db) == before_reverse

    first = _reverse(client, original.id, red_id)
    assert first.status_code == 200, first.text
    db.expire_all()
    assert get_stock(client, pid, headers=_headers()) == 108
    locked = db.get(StockMove, original_move_id)
    assert (locked.quantity_l1, abs(locked.total_cost_l2)) == (Decimal("-3"), Decimal("150"))
    returned = db.query(StockMove).filter_by(
        account_id=aid, source_type="sale_order_reversal", source_id=red_id, product_id=pid,
    ).one()
    assert returned.quantity_l1 == Decimal("1")
    assert returned.total_cost_l2 == Decimal("50")
    assert (returned.cause_source_type, returned.cause_source_id) == ("invoice", red_id)
    assert db.get(Invoice, red_id).booked_date_l1 == date(2026, 6, 20)
    assert db.get(Invoice, original.id).is_reversed is False
    ledger_id = get_existing_ledger_id(db, aid)
    voucher = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type="invoice", source_id=red_id, move_type="sale_return", state="posted",
    ).one()
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == ledger_id).all()
    assert {code: (dr, cr) for code, dr, cr in rows} == {
        "1122": (Decimal("0"), Decimal("113")),
        "6001": (Decimal("100"), Decimal("0")),
        "222101": (Decimal("13"), Decimal("0")),
        "1405": (Decimal("50"), Decimal("0")),
        "6401": (Decimal("0"), Decimal("50")),
    }
    assert db.query(Inventory).filter_by(account_id=aid, product_id=pid).one().total_value_l4 == Decimal("5900")
    after = _business_rows(db)
    replay = _reverse(client, original.id, red_id)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["original_invoice_id"] == first.json()["data"]["original_invoice_id"]
    assert replay.json()["data"]["red_invoice_id"] == red_id
    assert _business_rows(db) == after
