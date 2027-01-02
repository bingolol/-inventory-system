"""单据删除重录后，相关业务只冲一次，留存原始金额和往来对象。"""
import pytest

import models
from factories import api_create_customer, api_create_product, api_create_supplier
from models_finance import AccountMove
from test_support.reconciliation_fixtures import business_snapshot
from tests.integration.test_cancel_cash_refund_476 import (
    H, _new_paid_purchase, _new_paid_sale, _seed_opening,
)


@pytest.mark.parametrize("kind", ["sales", "purchases"])
@pytest.mark.parametrize("partial", [True, False])
def test_red_lines_after_cancellation_do_not_reverse_order_twice(client, db, kind, partial):
    from tests.integration.test_red_invoice_lines import (
        _post_red, _purchase_invoice, _red_items, _reverse, _sale_invoice,
        _switch_to_general,
    )

    _switch_to_general(client)
    if kind == "sales":
        original, _ = _sale_invoice(client, db, quantity=3)
    else:
        original, _ = _purchase_invoice(client, db, quantities=(3,))
    cancel = client.post(f"/api/{kind}/{original.related_order_id}/cancel", headers=H)
    assert cancel.status_code == 200, cancel.text
    before = business_snapshot(db)
    assert len(before["stock"]) == 1 and before["stock"][0][0] == (100 if kind == "sales" else 0)
    assert before["stock"][0][1] == (5000 if kind == "sales" else 0)
    if partial:
        red = _post_red(client, original, _red_items(original, [(0, 1, "-100", "-13", "-113")]))
        assert red.status_code == 200, red.text
        red_id = red.json()["data"]["id"]
        result = _reverse(client, original.id, red_id)
        assert result.status_code == 422 and result.json()["error"]["code"] == "VALIDATION_ERROR", result.text
        assert "取消原单后" in result.text
        assert business_snapshot(db) == before
        assert db.get(models.Invoice, red_id).booked_date_l1 is None
        assert db.query(models.ReturnAllocation).count() == 0
        return
    else:
        full = _post_red(client, original, _red_items(original, [(0, 3, "-300", "-39", "-339")]))
        assert full.status_code == 200, full.text
        red_id = full.json()["data"]["id"]
        result = _reverse(client, original.id, red_id)
        assert result.status_code == 200, result.text
        db.expire_all()
        assert db.get(models.Invoice, red_id).booked_date_l1 is not None
        after = business_snapshot(db)
        assert after["stock"] == before["stock"]
        assert after["net"] == before["net"]
        assert after["journal"] == before["journal"]
        assert db.query(models.ReturnAllocation).count() == 0
        replay = _reverse(client, original.id, red_id)
        assert replay.status_code == 200, replay.text
        assert business_snapshot(db) == after


def test_service_sale_must_remain_cancellable(client, db):
    from tests.integration.test_outbound_tail_rounding_471 import _sell

    product, _ = api_create_product(client, H, track_inventory=False)
    customer, _ = api_create_customer(client, H)
    sale = _sell(client, customer, product, [(2, "101.00")])
    changed = client.put(f"/api/products/{product}", json={"track_inventory": True}, headers=H)
    assert changed.status_code == 409, changed.text
    assert db.get(models.Product, product).track_inventory_l3 is False
    result = client.post(f"/api/sales/{sale}/cancel", headers=H)
    assert result.status_code == 200, result.text
    assert db.query(models.StockMove).filter_by(product_id=product).count() == 0
    assert business_snapshot(db)["net"] == {}


@pytest.mark.parametrize("kind", ["sales", "purchases"])
@pytest.mark.parametrize("missing", ["cash", "order", "draft"])
def test_refund_without_original_voucher_is_atomic(client, db, kind, missing):
    product, _ = api_create_product(client, H)
    if kind == "sales":
        customer, _ = api_create_customer(client, H)
        bank = _seed_opening(client, items=[{"product_id": product, "quantity": 5, "unit_cost": "50"}])
        order, cash, _ = _new_paid_sale(client, product_id=product, customer_id=customer, bank_id=bank)
        order_type, cash_type = "sale_order", "receipt"
    else:
        supplier, _ = api_create_supplier(client, H)
        bank = _seed_opening(client)
        order, cash, _ = _new_paid_purchase(client, product_id=product, supplier_id=supplier, bank_id=bank)
        order_type, cash_type = "purchase_order", "payment"
    source, identity = (order_type, order) if missing == "order" else (cash_type, cash)
    move = db.query(AccountMove).filter_by(source_type=source, source_id=identity).one()
    # 历史凭证的引用丢失或从未过账，均不能用来生成反向凭证。
    db.load_history((move, {"state": "draft"} if missing == "draft" else {"source_id": None}))
    before = business_snapshot(db)
    result = client.post(f"/api/{kind}/{order}/cancel?cash_handling=refund", headers=H)
    if missing == "order":
        assert result.status_code == 422, result.text
        assert result.json()["error"]["code"] == "TRUTH_SOURCE_FIELD_MISSING", result.text
        assert result.json()["error"]["data"]["field"] == "original_voucher"
    else:
        assert result.status_code == 409, result.text
        assert result.json()["error"]["code"] == "DATA_INTEGRITY_ERROR", result.text
        assert "原收付款与原凭证" in result.text
    assert business_snapshot(db) == before


@pytest.mark.parametrize("kind", ["sales", "purchases"])
@pytest.mark.parametrize("with_lines", [True, False])
def test_red_invoice_without_order_voucher_does_not_change_stock(client, db, kind, with_lines):
    from tests.integration.test_red_invoice_lines import (
        _post_red, _purchase_invoice, _red_items, _reverse, _sale_invoice, _switch_to_general,
    )

    _switch_to_general(client)
    if kind == "sales":
        original, _ = _sale_invoice(client, db, quantity=3)
    else:
        original, _ = _purchase_invoice(client, db, quantities=(3,), invoice_type="ordinary")
    if with_lines:
        red = _post_red(client, original, _red_items(original, [(0, 1, "-100", "-13", "-113")]))
    else:
        red = client.post("/api/invoices", headers=H, json={
            "invoice_no": f"RED-{original.invoice_no}", "direction": original.direction,
            "invoice_type": original.invoice_type, "certification_status": "n_a",
            "counterparty_name": original.counterparty_name, "issue_date": "2026-06-15",
            "amount_without_tax": "-300", "tax_amount": "-39", "amount_with_tax": "-339",
            "tax_rate": None, "change_type": "correction", "items": [], "is_red_invoice": True,
            "related_original_invoice_id": original.id,
        })
    assert red.status_code == 200, red.text
    red_id = red.json()["data"]["id"]
    original_id = original.id
    move = db.query(AccountMove).filter_by(source_type=original.related_order_type,
                                           source_id=original.related_order_id).one()
    db.load_history((move, {"source_id": None}))
    before = business_snapshot(db)
    result = _reverse(client, original_id, red_id)
    assert result.status_code == 422, result.text
    error = result.json()["error"]
    if with_lines:
        assert error["code"] == "VALIDATION_ERROR", result.text
        assert "实际原订单有效凭证未唯一核实" in result.text
    else:
        assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING", result.text
        assert error["data"]["field"] == "original_voucher"
    assert business_snapshot(db) == before
    assert db.get(models.Invoice, red_id).booked_date_l1 is None
    assert not db.get(models.Invoice, original_id).is_reversed
    assert db.query(models.ReturnAllocation).count() == 0


@pytest.mark.parametrize("kind", ["expense", "fixed_asset"])
def test_red_invoice_missing_purchase_voucher_keeps_card_or_expense(client, db, kind):
    from tests.integration.test_red_invoice_lines import _reverse

    if kind == "expense":
        from tests.integration.test_invoice_update import _create_manual_invoice
        from tests.integration.test_payable_source_split_488 import _expense

        row_id = _expense(client, amount="113.00", date_str="2026-06-15")
        invoice_id = _create_manual_invoice(client, db=db)
        link = client.put(f"/api/invoices/{invoice_id}", headers=H,
                          json={"related_order_type": kind, "related_order_id": row_id})
        assert link.status_code == 200, link.text
        red = client.post("/api/invoices", headers=H, json={
            "invoice_no": "RED-EXPENSE", "direction": "in", "invoice_type": "ordinary",
            "certification_status": "n_a", "counterparty_name": "虚构供应商",
            "issue_date": "2026-06-20", "amount_without_tax": "-100", "tax_amount": "-13",
            "amount_with_tax": "-113", "tax_rate": None, "change_type": "correction",
            "items": [], "is_red_invoice": True, "related_original_invoice_id": invoice_id,
        })
        assert red.status_code == 200, red.text
        red_id = red.json()["data"]["id"]
        source = kind
    else:
        from tests.integration.test_invoice_reverse_fixed_asset import (
            _create_asset_invoice, _create_red_invoice,
        )

        product, _ = api_create_product(client, H)
        invoice_id, row_id = _create_asset_invoice(client, product)
        red_id = _create_red_invoice(client, invoice_id, row_id)
        assert db.get(models.FixedAsset, row_id).status == "在用"
        assert db.get(models.Invoice, invoice_id).related_order_id == row_id
        source = "fixed_asset_purchase"
    move = db.query(AccountMove).filter_by(source_type=source, source_id=row_id).one()
    db.load_history((move, {"source_id": None}))
    before = business_snapshot(db)
    result = _reverse(client, invoice_id, red_id)
    if kind == "expense":
        assert result.status_code == 409, result.text
        assert result.json()["error"]["code"] == "DATA_INTEGRITY_ERROR", result.text
        assert "费用原单缺少唯一同账同日正式凭证" in result.text
    else:
        assert result.status_code == 422, result.text
        assert result.json()["error"]["code"] == "JOURNAL_REVERSAL_INVALID", result.text
    assert business_snapshot(db) == before
    assert db.get(models.Invoice, red_id).booked_date_l1 is None
    assert not db.get(models.Invoice, invoice_id).is_reversed
    if kind == "expense":
        assert not db.get(models.Expense, row_id).is_reversed
    else:
        assert db.get(models.FixedAsset, row_id).status == "在用"
