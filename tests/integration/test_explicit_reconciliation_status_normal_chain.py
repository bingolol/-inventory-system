"""A normal v2 business chain with actual keys and no unverified opening amount."""
from models import BankTransaction, Inventory, Payment, Receipt, StockMove
from models_finance import AccountMove, AccountMoveLine, SaleReturn
from tests.factories import api_create_bank_account, api_create_customer, api_create_product, api_create_supplier
from tests.integration.test_independent_reconciliation_475 import (
    _fingerprint, _h, _key, _no_invoice_purchase, _no_invoice_sale, _opening, _recon,
)


def test_confirmed_equal_business_chain_has_no_difference_or_pending(client, db, fresh_tables):
    h = _h()
    pid, _ = api_create_product(client, h)
    supplier_id, _ = api_create_supplier(client, h)
    customer_id, _ = api_create_customer(client, h)
    bank_id, _ = api_create_bank_account(client, h)
    # Fully identified opening inventory, no unspecified bank opening.
    _opening(client, bank="0", inventory="500", capital="500",
             items=[(pid, 10, "50")])
    purchase_id = _no_invoice_purchase(client, supplier_id, pid, 2, "50")
    sale_id = _no_invoice_sale(client, pid, 2, "113.00", customer_id=customer_id)

    return_path = f"/api/sales/{sale_id}/return"
    return_data = {
        "return_date": "2026-06-20", "reason": "合成正常退回一件",
        "items": [{"product_id": pid, "quantity": 1}], "idempotency_key": _key("return"),
    }
    returned = client.post(return_path, headers=h, json=return_data)
    assert returned.status_code == 200, returned.text
    original = returned.json()["data"]["return_receipt"]

    def snapshot():
        db.rollback()
        return {
            model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
            for model in (SaleReturn, StockMove, Inventory, AccountMove, AccountMoveLine,
                          BankTransaction, Receipt, Payment)
        }

    physical = snapshot()
    replay = client.post(return_path, headers=h, json=return_data)
    assert replay.status_code == 200 and replay.json()["data"]["idempotent_replay"], replay.text
    assert replay.json()["data"]["return_receipt"] == original
    assert snapshot() == physical
    conflict = client.post(return_path, headers=h, json={**return_data, "reason": "本次修改不是第二笔"})
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "DUPLICATE_ENTRY", conflict.text
    assert snapshot() == physical
    receipt = client.post("/api/receipts", headers=h, json={
        "receipt_type": "sale", "related_entity_type": "sale_order", "related_entity_id": sale_id,
        "amount": "113.00", "receipt_method": "company",
        "receipt_date": "2026-06-21T00:00:00", "bank_account_id": bank_id,
        "idempotency_key": _key("receipt"),
    })
    assert receipt.status_code in (200, 201), receipt.text
    payment = client.post("/api/payments", headers=h, json={
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id, "amount": "100.00",
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_date": "2026-06-25T00:00:00", "bank_account_id": bank_id,
        "idempotency_key": _key("payment"),
    })
    assert payment.status_code in (200, 201), payment.text

    before = _fingerprint(db)
    data = _recon(client, as_of="2026-06-30")
    assert data["status"] == "passed", data
    assert data["summary"]["differences"] == data["summary"]["pending"] == 0
    assert data["items"] == []
    assert _fingerprint(db) == before
