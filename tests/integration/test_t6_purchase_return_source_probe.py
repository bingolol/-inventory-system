"""Synthetic actual HTTP; return accounting must invert the evidenced source accounts."""
from decimal import Decimal

import pytest

from factories import api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import make_headers, get_account_id
from models import PurchaseOrder, Inventory, StockMove, PersonalAdvance
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn
from tests.integration.test_source_history_protected_deletions import _snap

H = make_headers("user", account_id=1)


def amounts(db, move):
    return {code: debit - credit for code, debit, credit in db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2
    ).join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == move.ledger_id).all()}


def _require_personal_advance(db, aid, order, stock_code, advancer_name):
    advance = db.query(PersonalAdvance).filter_by(
        account_id=aid, settled_entity_type="purchase_order", settled_entity_id=order.id,
    ).one()
    assert advance.advancer_name == advancer_name
    assert advance.advance_date_l1.date().isoformat() == "2026-06-01"
    assert advance.amount_l1 is None and advance.amount_l2 == Decimal("100.00")
    assert advance.debit_account_code == stock_code
    assert advance.is_reversed is False and advance.repayment_status == "unpaid"
    assert advance.paid_amount_l4 == 0 and advance.remaining_amount == Decimal("100.00")
    assert db.query(AccountMove).filter_by(
        ledger_id=get_existing_ledger_id(db, aid), source_type="personal_advance", source_id=advance.id,
    ).count() == 0
    return advance.id


def _purchase(client, db, supplier, product, purpose, method):
    payload = {
        "supplier_id": supplier, "business_date": "2026-06-01", "payment_method": method,
        "payment_status": "unpaid", "purpose": purpose,
        "items": [{"product_id": product, "quantity": 4, "unit_price": "25.00"}],
        "idempotency_key": "T6-RETURN-SOURCE-" + purpose + "-" + method,
    }
    if method == "private_advance":
        before = _snap(db)
        rejected = client.post("/api/purchases/no-invoice", headers=H, json=payload)
        assert rejected.status_code == 422, rejected.text
        error = rejected.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "实际个人全额垫付须明确垫付人、实际垫付日且供应商已付清" in error["data"]["details"]
        assert _snap(db) == before
        payload.update(payment_status="paid", advancer_name="具体合成垫付人", advance_date="2026-06-01")
    original = client.post("/api/purchases/no-invoice", headers=H, json=payload)
    assert original.status_code == 200, original.text
    return original.json()["data"]["purchase_id"]


@pytest.mark.parametrize("purpose,payment_method,stock_code,debt_code", [
    ("materials", "company", "1403", "2202"),
    ("resale", "private_advance", "1405", "2241"),
    ("resale", "company", "1405", "2202"),
])
def test_return_uses_actual_original_purchase_accounts(
    client, db, purpose, payment_method, stock_code, debt_code,
):
    aid = get_account_id()
    supplier, _ = api_create_supplier(client, H)
    product, _ = api_create_product(client, H)
    oid = _purchase(client, db, supplier, product, purpose, payment_method)
    db.expire_all()
    order = db.get(PurchaseOrder, oid)
    ledger = get_existing_ledger_id(db, aid)
    assert order.account_id == aid and order.supplier_id == supplier
    assert order.total_price_l1 == Decimal("100.00") and order.status == "completed"
    assert order.payment_status == ("paid" if payment_method == "private_advance" else "unpaid")
    move = db.query(AccountMove).filter_by(
        ledger_id=ledger, source_type="purchase_order", source_id=oid, state="posted", is_reversal=False,
    ).one()
    assert move.date_l1.isoformat() == "2026-06-01"
    source_codes = amounts(db, move)
    assert source_codes == {stock_code: Decimal("100.00"), debt_code: Decimal("-100.00")}
    move_id = move.id
    original_stock = db.query(StockMove).filter_by(
        account_id=aid, source_type="purchase_order", source_id=oid, product_id=product,
    ).one()
    assert original_stock.quantity_l1 == 4 and original_stock.total_cost_l2 == Decimal("100.00")
    original_stock_id = original_stock.id
    inv = db.query(Inventory).filter_by(account_id=aid, product_id=product).one()
    assert inv.quantity_l4 == 4 and inv.total_value_l4 == Decimal("100.00")
    if payment_method == "private_advance":
        advance_id = _require_personal_advance(db, aid, order, stock_code, "具体合成垫付人")
        assert db.get(PersonalAdvance, advance_id).settled_entity_id == oid
    else:
        assert db.query(PersonalAdvance).filter_by(
            account_id=aid, settled_entity_type="purchase_order", settled_entity_id=oid,
        ).count() == 0
        advance_id = None
    before = _snap(db)
    path = f"/api/purchases/{oid}/return"
    payload = {
        "return_date": "2026-06-02", "reason": "合成原件部分退货",
        "items": [{"product_id": product, "quantity": 1}],
    }
    rejected = client.post(path, headers=H, json=payload)
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "VALIDATION_ERROR" and error["data"]["field"] == "idempotency_key"
    assert _snap(db) == before
    payload["idempotency_key"] = f"T6-RET-{purpose}-{payment_method}"

    returned = client.post(path, headers=H, json=payload)
    db.expire_all()
    docs = db.query(PurchaseReturn).filter_by(ledger_id=ledger, original_order_id=oid).all()
    inv = db.query(Inventory).filter_by(account_id=aid, product_id=product).one()
    if payment_method == "private_advance":
        # A real paid personal advance is a per-person obligation, not a
        # supplier payable. Independent return cannot reduce it implicitly.
        assert returned.status_code == 422, returned.text
        detail = returned.json()["error"]
        assert detail["code"] == "VALIDATION_ERROR"
        assert detail["data"] == {
            "details": "该采购已有个人垫付明细，独立退货不能同步准确冲减按人债务；请核对偿还后正式更正",
            "purchase_order_id": oid, "advance_id": advance_id,
        }
        assert not docs and inv.quantity_l4 == 4 and inv.total_value_l4 == Decimal("100.00")
        assert _require_personal_advance(db, aid, order, stock_code, "具体合成垫付人") == advance_id
        assert _snap(db) == before
    else:
        assert returned.status_code == 200, returned.text
        assert len(docs) == 1 and inv.quantity_l4 == 3 and inv.total_value_l4 == Decimal("75.00")
        doc = docs[0]
        assert doc.supplier_id == supplier and doc.status == "posted"
        assert doc.total_with_tax_l1 == Decimal("25.00") and doc.return_date_l1.date().isoformat() == "2026-06-02"
        reverse = db.get(AccountMove, doc.move_id)
        assert (reverse.ledger_id, reverse.source_type, reverse.source_id, reverse.state) == (
            ledger, "purchase_return", doc.id, "posted",
        )
        assert reverse.date_l1.isoformat() == "2026-06-02"
        assert amounts(db, reverse) == {stock_code: Decimal("-25.00"), debt_code: Decimal("25.00")}
        stock = db.query(StockMove).filter_by(
            account_id=aid, product_id=product, source_type="purchase_order_reversal",
            cause_source_type="purchase_return", cause_source_id=doc.id,
        ).one()
        assert stock.ref_source_id == oid and stock.source_id == doc.id
        assert stock.quantity_l1 == -1 and stock.total_cost_l2 == Decimal("25.00")
        assert stock.move_date_l1.date().isoformat() == "2026-06-02"
        data = returned.json()["data"]
        receipt = data["return_receipt"]
        assert data["idempotent_replay"] is False
        assert receipt["return_id"] == doc.id and receipt["order_id"] == oid
        assert receipt["move_id"] == reverse.id and Decimal(receipt["total_with_tax"]) == Decimal("25.00")
        after = _snap(db)
        for table in ("bank_transactions", "bank_accounts", "payments", "personal_advances",
                      "personal_advance_repayments", "personal_advance_repayment_allocations"):
            assert before[table] == after[table]
        replayed = client.post(path, headers=H, json=payload)
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()["data"]["idempotent_replay"] is True
        assert replayed.json()["data"]["return_receipt"] == receipt
        assert _snap(db) == after
        changed = client.post(path, headers=H, json={**payload, "reason": "另一项事实"})
        assert changed.status_code == 409, changed.text
        assert changed.json()["error"]["code"] == "DUPLICATE_ENTRY"
        assert "原次退货事实不同" in changed.json()["error"]["data"]["details"]
        assert _snap(db) == after

    assert db.get(PurchaseOrder, oid).status == "completed"
    assert amounts(db, db.get(AccountMove, move_id)) == source_codes
    stock = db.get(StockMove, original_stock_id)
    assert stock.quantity_l1 == 4 and stock.total_cost_l2 == Decimal("100.00")
