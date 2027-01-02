from datetime import datetime
from decimal import Decimal

import pytest

import models
from factories import api_create_customer, api_create_product, api_create_sale, api_create_supplier
from helpers import extract_data, get_account_id, uniq
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn, SaleReturn
from tests.integration.test_atomic_no_invoice_receipt import setup  # noqa: F401
from tests.integration.test_mcp_ai_receipt_scope import _receipt_call, _sale_receipt_input
from tests.integration.test_red_invoice_lines import _post_quick, _post_red, _red_items, _reverse
from tests.integration.test_red_return_pool_evidence_r1 import HEADERS, _pool
from tests.integration.test_source_history_protected_deletions import _snap
from finance_integration import get_existing_ledger_id


def _ledger(db):
    db.expire_all()
    return (
        tuple(db.query(model).count() for model in (
            models.Receipt, models.Payment, models.BankTransaction, AccountMove,
            models.StockMove, models.PurchaseReturn, models.SaleReturn,
        )),
        tuple(db.query(models.BankAccount.id, models.BankAccount.balance_l4)
              .order_by(models.BankAccount.id).all()),
    )


def test_same_day_two_real_receipts_and_changed_bank_conflicts(client, db, setup):
    payload, headers, another = setup
    receipt = _sale_receipt_input(client, setup)
    first = {**receipt, "bank_account_id": payload["bank_account_id"], "amount": "113.00"}
    before = _ledger(db)
    posted = client.post("/api/receipts", json=first, headers=headers)
    assert posted.status_code == 200, posted.text
    second = client.post("/api/receipts", json={**first, "idempotency_key": uniq("other-receipt")}, headers=headers)
    assert second.status_code == 200, second.text
    original_id = posted.json()["entity_id"]
    assert second.json()["entity_id"] != original_id
    after = _ledger(db)
    assert after[0][:4] == (before[0][0] + 2, before[0][1], before[0][2] + 2, before[0][3] + 2)
    replay = client.post("/api/receipts", json=first, headers=headers)
    assert replay.status_code == 200, replay.text
    assert replay.json()["_idempotent"] and replay.json()["entity_id"] == original_id
    changed = {**first, "bank_account_id": another}
    rejected = client.post("/api/receipts", json=changed, headers=headers)
    assert rejected.status_code == 409, rejected.text
    for error in (rejected.json()["error"], *(_receipt_call(changed, dry)["error"] for dry in (True, False))):
        assert error["code"] == "DUPLICATE_ENTRY"
        assert error["data"]["field"] == "bank_account_id"
        assert error["data"]["original_bank_account_id"] == first["bank_account_id"]
    assert _ledger(db) == after


def test_exact_customer_and_remaining_share_list_and_totals(client, setup):
    payload, headers, _ = setup
    data = payload["sale"]
    customer_id = data["customer_id"]
    name = client.get(f"/api/customers/{customer_id}", headers=headers).json()["name"]
    duplicate, _ = api_create_customer(client, headers, name=name, confirm_duplicate_name=True)
    substring, _ = api_create_customer(client, headers, name=name + " 二店", confirm_duplicate_name=True)
    for index, customer in enumerate((customer_id, duplicate, substring)):
        sale = {**data, "customer_id": customer, "payment_status": "unpaid", "idempotency_key": uniq("cust-exact")}
        response = client.post("/api/sales/no-invoice", json=sale, headers=headers)
        assert response.status_code == 200, response.text
        if index == 0:
            sale_id = response.json()["data"]["sale_id"]
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "receipt_date": payload["receipt_date"], "receipt_method": "company",
        "bank_account_id": payload["bank_account_id"], "amount": "26.00",
    }, headers=headers)
    assert receipt.status_code == 200, receipt.text
    for params, want in [({"customer_name": name}, 3), ({"customer_id": customer_id}, 1)]:
        found = client.get("/api/sales", params={**params, "include_receivable": True}, headers=headers)
        assert found.status_code == 200, found.text
        result = found.json()
        assert result["total"] == want
        assert Decimal(result["summary"]["total_price"]) == want * Decimal("226")
        matching = [order for order in result["items"] if order["id"] == sale_id]
        assert len(matching) == 1 and matching[0]["customer_id"] == customer_id
        assert Decimal(matching[0]["remaining_receivable"]) == Decimal("200")



def _purchase(client, supplier_id, supplier_name, product, qty, unit_price, *, day="2026-06-01"):
    # Actual invoice source, explicit confirmed trade-purpose and counterparty.
    # The existing quick-entry fixture is also used by the red-line suite.
    amount = (Decimal(unit_price) * qty).quantize(Decimal("0.01"))
    response = _post_quick(client, {
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": uniq("BUSINESS-PURCHASE"), "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": str(amount), "tax_amount": "0.00", "tax_rate": "0.00",
        "counterparty_name": supplier_name, "seller_name": supplier_name, "buyer_name": "本公司",
        "issue_date": day, "business_date": day,
        "purchase_order_action": "auto_create", "payment_method": "company", "purpose": "resale",
        "partner_id": supplier_id,
        "items": [{"product_id": product, "quantity": qty, "unit_price": unit_price,
                   "tax_rate": "0.00", "tax_amount": "0.00", "amount_with_tax": str(amount)}],
    })
    assert response.status_code == 200, response.text
    return extract_data(response.json())["related_order_id"]


def _sale(client, product, qty, unit_price, *, day="2026-06-15"):
    customer, info = api_create_customer(client, HEADERS)
    name = extract_data(info)["name"]
    order_id, _ = api_create_sale(
        client, HEADERS, product, customer, qty=qty, unit_price=unit_price, tax_rate=0,
        business_date=day, partner_id=customer, counterparty_name=name, buyer_name=name,
    )
    return order_id


def _seed_mixed_cost(client, db, *, invoice, high_price="100.00", high_day="2026-06-01",
                     expected_value=Decimal("275"), sale_day="2026-06-15", distinct_high_supplier=False):
    supplier_id, supplier_json = api_create_supplier(client, HEADERS)
    supplier = extract_data(supplier_json)["name"]
    product, _ = api_create_product(client, HEADERS)
    if invoice:
        low_cost = _purchase(client, supplier_id, supplier, product, 5, "10.00")
    else:
        order = client.post("/api/purchases/no-invoice", headers=HEADERS, json={
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid",
            "purpose": "resale", "evidence": "虚构签收单", "idempotency_key": uniq("residual"),
            "items": [{"product_id": product, "quantity": 5, "unit_price": "10.00"}],
        })
        assert order.status_code == 200, order.text
        low_cost = order.json()["data"]["purchase_id"]
    high_supplier_id, high_supplier = supplier_id, supplier
    if distinct_high_supplier:
        high_supplier_id, high_supplier_json = api_create_supplier(client, HEADERS)
        high_supplier = extract_data(high_supplier_json)["name"]
        assert high_supplier_id != supplier_id
    high = _purchase(client, high_supplier_id, high_supplier, product, 5, high_price, day=high_day)
    sale = _sale(client, product, 5, "100.00", day=sale_day)
    db.expire_all()
    aid = get_account_id()
    low_order = db.query(models.PurchaseOrder).filter_by(account_id=aid, id=low_cost).one()
    high_order = db.query(models.PurchaseOrder).filter_by(account_id=aid, id=high).one()
    assert low_order.status == high_order.status == "completed"
    assert low_order.supplier_id == supplier_id and high_order.supplier_id == high_supplier_id
    assert low_order.inventory_account_code_l3 == high_order.inventory_account_code_l3 == "1405"
    assert low_order.total_price_l1 == Decimal("50.00")
    assert high_order.total_price_l1 == Decimal(high_price) * 5
    assert low_order.purchase_date_l1.date().isoformat() == "2026-06-01"
    assert high_order.purchase_date_l1.date().isoformat() == high_day
    sale_order = db.query(models.SaleOrder).filter_by(account_id=aid, id=sale, status="completed").one()
    assert sale_order.sale_date_l1.date().isoformat() == sale_day
    assert (_pool(db, product).quantity_l4, _pool(db, product).total_value_l4) == (5, expected_value)
    return low_cost, product


def _snapshot(db):
    return _ledger(db), _snap(db)


def _assert_no_residual_return(response, db, low, product, before):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVENTORY_COST_BASIS_INVALID" and error["data"]["residual_value"] == 225
    assert error["data"]["product_id"] == product
    assert _snapshot(db) == before
    assert (_pool(db, product).quantity_l4, _pool(db, product).total_value_l4) == (5, Decimal("275"))
    assert db.get(models.PurchaseOrder, low).status == "completed"


def test_purchase_return_cannot_leave_zero_quantity_with_residual(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=True)
    before = _snapshot(db)
    response = client.post(f"/api/purchases/{low}/return", headers=HEADERS, json={
        "return_date": "2026-06-20", "reason": "虚构退货",
        "idempotency_key": uniq("residual-return"),
        "items": [{"product_id": product, "quantity": 5}],
    })
    _assert_no_residual_return(response, db, low, product, before)
    assert db.query(models.PurchaseReturn).filter_by(original_order_id=low).count() == 0


def _assert_historical_cancel_rejected(response, db, low, product, before, expected_value, residual):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVENTORY_COST_BASIS_INVALID"
    assert error["data"]["business_date"] == "2026-06-01"
    assert error["data"]["product_id"] == product and error["data"]["action"] == "冲红"
    assert "后已有非单纯采购入库的库存事实" in error["data"]["details"]
    assert "STOP_RETRYING" in error["ai_instruction"]
    # The earlier date guard is independently required; the original residual
    # fact is still proved from the exact source movement and unmodified pool.
    movement = db.query(models.StockMove).filter_by(account_id=get_account_id(), product_id=product,
        source_type="purchase_order", source_id=low).one()
    pool = _pool(db, product)
    assert (movement.quantity_l1, movement.total_cost_l2) == (5, Decimal("50.00"))
    assert (pool.quantity_l4, pool.total_value_l4) == (5, expected_value)
    assert pool.quantity_l4 - movement.quantity_l1 == 0
    assert pool.total_value_l4 - movement.total_cost_l2 == residual
    assert db.get(models.PurchaseOrder, low).status == "completed"
    assert _snapshot(db) == before


@pytest.mark.parametrize("sale_day", ["2026-06-01", "2026-06-15"])
def test_purchase_cancel_cannot_leave_zero_quantity_with_residual(client, db, sale_day):
    low, product = _seed_mixed_cost(client, db, invoice=False, sale_day=sale_day)
    before = _snapshot(db)
    response = client.post(f"/api/purchases/{low}/cancel", headers=HEADERS)
    if sale_day == "2026-06-01":
        # No later dated fact: reject exactly the actual zero-quantity residual.
        _assert_no_residual_return(response, db, low, product, before)
    else:
        # Same former scenario: the later posted sale blocks historical cancel
        # before value proof; both original financial facts remain unchanged.
        _assert_historical_cancel_rejected(response, db, low, product, before, Decimal("275"), Decimal("225"))
    original = client.get(f"/api/purchases/{low}", headers=HEADERS)
    assert original.status_code == 200 and original.json()["status"] == "completed"


def test_purchase_cancel_same_cost_cannot_reprice_later_completed_sale(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=False, high_price="10.00",
                                    high_day="2026-06-02", expected_value=Decimal("50"))
    before = _snapshot(db)
    response = client.post(f"/api/purchases/{low}/cancel", headers=HEADERS)
    _assert_historical_cancel_rejected(response, db, low, product, before, Decimal("50"), Decimal("0"))
    original = client.get(f"/api/purchases/{low}", headers=HEADERS)
    assert original.status_code == 200 and original.json()["status"] == "completed"


def test_linked_purchase_invoice_correction_cannot_leave_residual(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=True)
    invoice = db.query(models.Invoice).filter_by(
        account_id=get_account_id(), related_order_type="purchase_order", related_order_id=low,
        direction="in", is_red_invoice=False,
    ).one()
    invoice_id = invoice.id
    rows = _red_items(invoice, [(0, 5, "-50.00", "0.00", "-50.00")])
    draft = _post_red(client, invoice, rows)
    assert draft.status_code == 200, draft.text
    red_id = extract_data(draft.json())["id"]
    before = _snapshot(db)
    response = _reverse(client, invoice_id, red_id)
    _assert_no_residual_return(response, db, low, product, before)
    assert not db.get(models.Invoice, invoice_id).is_reversed
    red = db.get(models.Invoice, red_id)
    assert red.related_original_invoice_id == invoice_id and red.booked_date_l1 is None


@pytest.mark.parametrize("route", ["return", "cancel", "red"])
def test_exact_original_cost_can_clear_inventory_without_residual(client, db, route):
    """The residual guard must not reject a real zero-quantity AND zero-value close."""
    # Return/red use two distinct dates. The direct cancel takes the original
    # purchase date: use two genuinely independent same-day suppliers and a
    # same-day sale, so no later already-posted cost may be rewritten.
    low, product = _seed_mixed_cost(client, db, invoice=route != "cancel",
                                    high_price="10.00",
                                    high_day="2026-06-01" if route == "cancel" else "2026-06-02",
                                    sale_day="2026-06-01" if route == "cancel" else "2026-06-15",
                                    distinct_high_supplier=route == "cancel",
                                    expected_value=Decimal("50.00"))
    aid = get_account_id()
    if route == "return":
        response = client.post(f"/api/purchases/{low}/return", headers=HEADERS, json={
            "return_date": "2026-06-20", "reason": "真实零残值退货",
            "idempotency_key": uniq("exact-zero-return"),
            "items": [{"product_id": product, "quantity": 5}],
        })
        assert response.status_code == 200, response.text
        assert Decimal(response.json()["data"]["return_receipt"]["total_with_tax"]) == Decimal("50.00")
    elif route == "cancel":
        response = client.post(f"/api/purchases/{low}/cancel", headers=HEADERS)
        assert response.status_code == 200, response.text
        db.expire_all()
        assert db.get(models.PurchaseOrder, low).status == "cancelled"
        assert db.query(AccountMove).filter_by(
            ledger_id=get_existing_ledger_id(db, aid), source_type="purchase_order",
            source_id=low, state="posted", is_reversal=True,
        ).count() == 1
    else:
        invoice = db.query(models.Invoice).filter_by(
            account_id=aid, related_order_type="purchase_order", related_order_id=low,
            direction="in", is_red_invoice=False,
        ).one()
        original_id = invoice.id
        draft = _post_red(client, invoice, _red_items(invoice, [(0, 5, "-50.00", "0.00", "-50.00")]))
        assert draft.status_code == 200, draft.text
        red_id = extract_data(draft.json())["id"]
        response = _reverse(client, original_id, red_id)
        assert response.status_code == 200, response.text
        db.expire_all()
        red = db.get(models.Invoice, red_id)
        assert red.related_original_invoice_id == original_id and red.booked_date_l1 is not None
    assert response.status_code == 200, response.text
    db.expire_all()
    pool = _pool(db, product)
    assert (pool.quantity_l4, pool.total_value_l4, pool.average_cost_l4) == (0, Decimal("0.00"), Decimal("0.00"))
    reverse = db.query(models.StockMove).filter_by(
        account_id=aid, product_id=product, source_type="purchase_order_reversal",
    ).one()
    assert reverse.quantity_l1 == -5 and reverse.total_cost_l2 == Decimal("50.00")


@pytest.mark.parametrize("kind, same_day", [("purchases", "2026-06-01"), ("sales", "2026-06-15")])
def test_return_cannot_precede_original_but_same_day_works(client, db, kind, same_day):
    supplier_id, supplier_json = api_create_supplier(client, HEADERS)
    supplier = extract_data(supplier_json)["name"]
    product, _ = api_create_product(client, HEADERS)
    purchase = _purchase(client, supplier_id, supplier, product, 3, "10.00")
    sale = _sale(client, product, 1, "100.00") if kind == "sales" else None
    order_id = purchase if kind == "purchases" else sale
    facts = {"items": [{"product_id": product, "quantity": 1}], "reason": "虚构日期检查",
             "idempotency_key": uniq("date-return")}
    before = _snapshot(db)
    endpoint = f"/api/{kind}/{order_id}/return"
    rejected = client.post(endpoint, headers=HEADERS, json={**facts, "return_date": "2026-05-31"})
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert error["data"]["field"] == "return_date"
    assert error["data"]["original_business_date"] == same_day
    assert _snapshot(db) == before
    accepted_input = {**facts, "return_date": same_day}
    accepted = client.post(endpoint, headers=HEADERS, json=accepted_input)
    assert accepted.status_code == 200, accepted.text
    data = accepted.json()["data"]
    assert data["idempotent_replay"] is False
    receipt = data["return_receipt"]
    aid = get_account_id()
    ledger_id = get_existing_ledger_id(db, aid)
    return_model, return_kind, original_kind, direction, gross, qty = (
        (PurchaseReturn, "purchase_return", "purchase_order", -1, Decimal("10.00"), 2)
        if kind == "purchases" else
        (SaleReturn, "sale_return", "sale_order", 1, Decimal("100.00"), 3)
    )
    db.expire_all()
    document = db.query(return_model).filter_by(
        ledger_id=ledger_id, id=receipt["return_id"], original_order_id=order_id, status="posted",
    ).one()
    assert document.return_date_l1.date().isoformat() == same_day
    assert document.total_with_tax_l1 == gross and Decimal(receipt["total_with_tax"]) == gross
    voucher = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, id=document.move_id, source_type=return_kind,
        source_id=document.id, state="posted", is_reversal=False,
    ).one()
    assert voucher.date_l1.isoformat() == same_day
    lines = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id==AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id==voucher.id, LedgerAccount.ledger_id==ledger_id).all()
    assert lines and sum(line.debit_l2 for line, _ in lines) == sum(line.credit_l2 for line, _ in lines)
    stock = db.query(models.StockMove).filter_by(
        account_id=aid, product_id=product, source_type=original_kind + "_reversal",
        cause_source_type=return_kind, cause_source_id=document.id,
    ).one()
    assert stock.ref_source_id == order_id and stock.quantity_l1 == direction
    assert stock.total_cost_l2 == Decimal("10.00") and stock.move_date_l1.date().isoformat() == same_day
    assert (_pool(db, product).quantity_l4, _pool(db, product).total_value_l4) == (qty, Decimal(qty * 10))
    after = _snapshot(db)
    replay = client.post(endpoint, headers=HEADERS, json=accepted_input)
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["idempotent_replay"] is True
    assert replay.json()["data"]["return_receipt"] == receipt
    assert _snapshot(db) == after


def test_historical_cash_read_can_page_without_writes(client, db):
    # Synthetic historical fixture: never enable or use a cash write endpoint.
    aid = get_account_id()
    day = datetime(2026, 6, 22)
    db.add_all([models.CashFlowTransaction(
        account_id=aid, type="inflow", amount_l1=Decimal("1"), flow_category_l2="operating",
        transaction_date_l1=day, description=f"隔离历史测试 #{index}",
    ) for index in range(21)])
    db.commit()
    params = {"start_date": "2026-06-22", "end_date": "2026-06-22", "page_size": 20}
    pages = [
        client.get("/api/cash-flows/transactions", headers=HEADERS, params={**params, "page": page})
        for page in (1, 2)
    ]
    for result in pages:
        assert result.status_code == 200, result.text
    first, second = [result.json() for result in pages]
    assert first["total"] == second["total"] == 21
    assert [len(first["items"]), len(second["items"])] == [20, 1]
    assert len({row["id"] for row in [*first["items"], *second["items"]]}) == 21

def test_same_dialog_key_cannot_rebook_after_original_is_reversed(client, db, setup):
    payload, headers, _ = setup
    facts = {
        **_sale_receipt_input(client, setup),
        "bank_account_id": payload["bank_account_id"],
        "idempotency_key": "fund-transactions.receipt-intent.v1:" + uniq("lost-response"),
    }
    created = client.post("/api/receipts", json=facts, headers=headers)
    assert created.status_code == 200, created.text
    receipt_id = created.json()["entity_id"]
    reverse = client.post(f"/api/receipts/{receipt_id}/reverse", headers=headers)
    assert reverse.status_code == 200, reverse.text
    before = _ledger(db)
    retry = client.post("/api/receipts", json=facts, headers=headers)
    assert retry.status_code == 409, retry.text
    assert retry.json()["error"]["data"]["status"] == "reversed"
    assert _ledger(db) == before

    second = client.post("/api/receipts", json={
        **facts, "idempotency_key": "fund-transactions.receipt-intent.v1:" + uniq("distinct-proved-receipt"),
    }, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["entity_id"] != receipt_id
