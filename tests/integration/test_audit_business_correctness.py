from datetime import datetime
from decimal import Decimal

import pytest

import models
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import extract_data, get_account_id, uniq
from models_finance import AccountMove
from tests.integration.test_atomic_no_invoice_receipt import setup  # noqa: F401
from tests.integration.test_mcp_ai_receipt_scope import _receipt_call, _sale_receipt_input
from tests.integration.test_red_invoice_lines import _post_red, _red_items, _reverse
from tests.integration.test_red_return_pool_evidence_r1 import HEADERS, _pool, _purchase, _sale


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



def _seed_mixed_cost(client, db, *, invoice):
    supplier_id, supplier_json = api_create_supplier(client, HEADERS)
    supplier = extract_data(supplier_json)["name"]
    product, _ = api_create_product(client, HEADERS)
    if invoice:
        low_cost = _purchase(client, supplier, product, 5, "10.00")
    else:
        order = client.post("/api/purchases/no-invoice", headers=HEADERS, json={
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid",
            "purpose": "resale", "evidence": "虚构签收单", "idempotency_key": uniq("residual"),
            "items": [{"product_id": product, "quantity": 5, "unit_price": "10.00"}],
        })
        assert order.status_code == 200, order.text
        low_cost = order.json()["data"]["purchase_id"]
    _purchase(client, supplier, product, 5, "100.00")
    _sale(client, product, 5, "100.00")
    db.expire_all()
    assert (_pool(db, product).quantity_l4, _pool(db, product).total_value_l4) == (5, Decimal("275"))
    return low_cost, product


def _assert_no_residual_return(response, db, low, product, before):
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "INVENTORY_COST_BASIS_INVALID" and error["data"]["residual_value"] == 225
    assert _ledger(db) == before
    assert (_pool(db, product).quantity_l4, _pool(db, product).total_value_l4) == (5, Decimal("275"))
    assert db.get(models.PurchaseOrder, low).status == "completed"


def test_purchase_return_cannot_leave_zero_quantity_with_residual(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=True)
    before = _ledger(db)
    response = client.post(f"/api/purchases/{low}/return", headers=HEADERS, json={
        "return_date": "2026-06-20", "reason": "虚构退货",
        "items": [{"product_id": product, "quantity": 5}],
    })
    _assert_no_residual_return(response, db, low, product, before)
    assert db.query(models.PurchaseReturn).filter_by(original_order_id=low).count() == 0


def test_purchase_cancel_cannot_leave_zero_quantity_with_residual(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=False)
    before = _ledger(db)
    response = client.post(f"/api/purchases/{low}/cancel", headers=HEADERS)
    _assert_no_residual_return(response, db, low, product, before)
    original = client.get(f"/api/purchases/{low}", headers=HEADERS)
    assert original.status_code == 200 and original.json()["status"] == "completed"


def test_linked_purchase_invoice_correction_cannot_leave_residual(client, db):
    low, product = _seed_mixed_cost(client, db, invoice=True)
    invoice = db.query(models.Invoice).filter_by(related_order_id=low, direction="in", is_red_invoice=False).one()
    invoice_id = invoice.id
    rows = _red_items(invoice, [(0, 5, "-50.00", "0.00", "-50.00")])
    draft = _post_red(client, invoice, rows)
    assert draft.status_code == 200, draft.text
    red_id = extract_data(draft.json())["id"]
    before = _ledger(db)
    response = _reverse(client, invoice_id, red_id)
    _assert_no_residual_return(response, db, low, product, before)
    assert not db.get(models.Invoice, invoice_id).is_reversed
    assert db.get(models.Invoice, red_id).related_original_invoice_id == invoice_id


@pytest.mark.parametrize("kind, same_day", [("purchases", "2026-06-01"), ("sales", "2026-06-15")])
def test_return_cannot_precede_original_but_same_day_works(client, db, kind, same_day):
    supplier = extract_data(api_create_supplier(client, HEADERS)[1])["name"]
    product, _ = api_create_product(client, HEADERS)
    purchase = _purchase(client, supplier, product, 3, "10.00")
    sale = _sale(client, product, 1, "100.00") if kind == "sales" else None
    order_id = purchase if kind == "purchases" else sale
    facts = {"items": [{"product_id": product, "quantity": 1}], "reason": "虚构日期检查"}
    before = _ledger(db)
    endpoint = f"/api/{kind}/{order_id}/return"
    rejected = client.post(endpoint, headers=HEADERS, json={**facts, "return_date": "2026-05-31"})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["data"]["original_business_date"] == same_day
    assert _ledger(db) == before
    accepted = client.post(endpoint, headers=HEADERS, json={**facts, "return_date": same_day})
    assert accepted.status_code == 200, accepted.text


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
