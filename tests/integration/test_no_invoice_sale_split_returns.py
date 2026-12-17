"""原销售未收，单一库存商品分批退货。每一批跨月逐单查回凭证，不发生退款。"""
from decimal import Decimal as D

import pytest

import models
from helpers import get_account_id
from tests.factories import ensure_default_account
from tests.integration.test_no_invoice_sale import (
    _customer_id, _headers, _post_no_invoice_sale, _seed_stock, _stock,
)


@pytest.mark.parametrize("kind,rate,tax_code,first,second,third", [
    ("general", "0.13", "222101", "2.60", "2.61", "2.60"),
    ("small_scale", "0.01", "222103", "0.22", "0.23", "0.22"),
])
@pytest.mark.parametrize("batches", [(1, 1, 1), (2, 1), (1, 2)])
def test_split_returns_close_original_gross_tax_and_net(
        client, db, fresh_tables, kind, rate, tax_code, first, second, third, batches):
    aid = get_account_id()
    ensure_default_account(db, account_id=aid, taxpayer_type=kind, identity="confirmed")
    db.commit()
    product_id = _seed_stock(client, quantity=3, unit_price="12.34")
    original = _post_no_invoice_sale(client, customer_id=_customer_id(client), tax_rate=rate, items=[
        {"product_id": product_id, "quantity": 3, "gross_unit_price": "22.62"}])
    assert original.status_code == 200, original.text
    order_id = original.json()["data"]["sale_id"]
    sale = db.get(models.SaleOrder, order_id)
    taxes = list(map(D, (first, second, third)))
    assert sale.total_price_l1 == D("67.86") and sale.tax_amount_l1 == sum(taxes)
    move = db.query(models.AccountMove).filter_by(
        source_type="sale_order", source_id=order_id, state="posted").one()
    ledger_id = move.ledger_id

    def submit(month, qty):
        return client.post(f"/api/sales/{order_id}/return", headers=_headers(), json={
            "return_date": f"2026-{month:02d}-15", "reason": f"第{month}月未收款实物退货",
            "items": [{"product_id": product_id, "quantity": qty}],
        })

    def records():
        db.expire_all()
        return db.query(models.SaleReturn).filter_by(
            original_order_id=order_id, ledger_id=ledger_id).order_by(models.SaleReturn.id).all()

    def snapshot():
        db.expire_all()
        tables = (models.SaleReturn, models.SaleReturnItem, models.ReturnAllocation, models.StockMove,
                  models.Inventory, models.AccountMove, models.AccountMoveLine,
                  models.LedgerAccountBalance, models.Receipt, models.BankTransaction)
        return [db.execute(table.__table__.select().order_by(table.id)).all() for table in tables]

    before = snapshot()
    total = 0
    for i, qty in enumerate(batches):
        response = submit(6 + i, qty)
        assert response.status_code == 200, response.text
        docs = records()
        assert len(docs) == i + 1
        doc = docs[-1]
        gross = D("22.62") * qty
        tax = sum(taxes[total:total + qty])
        cost = D("12.34") * qty
        total += qty
        assert doc.total_with_tax_l1 == gross
        assert len(doc.items) == 1 and doc.items[0].total_price_l1 == gross - tax
        voucher = db.query(models.AccountMove).filter_by(
            ledger_id=ledger_id, source_type="sale_return", source_id=doc.id, state="posted").one()
        assert voucher.date_l1.month == 6 + i
        lines = {db.get(models.LedgerAccount, line.ledger_account_id).code:
                 (line.debit_l2, line.credit_l2) for line in voucher.line_ids}
        assert len(voucher.line_ids) == len(lines) == 5
        assert lines == {"6001": (gross - tax, 0), tax_code: (tax, 0), "1122": (0, gross),
                         "1405": (cost, 0), "6401": (0, cost)}
        assert _stock(client, product_id)["quantity"] == total

    after = snapshot()
    assert after[-2:] == before[-2:]
    extra = submit(9, 1)
    assert extra.status_code == 422 and "累计退货数量" in extra.text
    assert snapshot() == after
