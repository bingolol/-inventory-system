"""New purchase-advance receipt must prove it is unpaid from actual allocations."""
from decimal import Decimal

import models
from services import repayment_facts
from factories import api_create_product, api_create_supplier
from helpers import make_headers
from models_finance import AccountMove, AccountMoveLine


def test_new_purchase_advance_refuses_unexpected_active_allocation_source(client, db, fresh_tables, monkeypatch):
    h = make_headers(account_id=1)
    supplier_id, _ = api_create_supplier(client, h, name="虚构原次垫付核对供应商")
    product_id, _ = api_create_product(client, h, name="虚构原次垫付核对商品")
    tables = (models.Invoice, models.PurchaseOrder, models.PersonalAdvance, models.StockMove,
              models.PersonalAdvanceRepaymentAllocation, models.Payment, models.BankTransaction,
              AccountMove, AccountMoveLine, models.OperationLog)
    def snapshot():
        db.expire_all()
        return tuple(tuple(db.execute(model.__table__.select().order_by(model.id)).all()) for model in tables)
    before = snapshot()
    real = repayment_facts.active_allocated_for_advance
    calls = []
    def conflicting_source(db, account_id, advance_id):
        # Actual new rows have no active allocations. Inject conflicting source
        # evidence at readback only; do not fake cash, GL or the derived cache.
        value = real(db, account_id, advance_id)
        calls.append((account_id, advance_id, value))
        return value + Decimal("1.00")
    monkeypatch.setattr(repayment_facts, "active_allocated_for_advance", conflicting_source)
    response = client.post("/api/invoices/quick", headers=h, json={
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": "PA-RESULT-ACTIVE-ALLOCATION", "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "100.00", "tax_amount": "0.00", "tax_rate": "0",
        "counterparty_name": "虚构原次垫付核对供应商", "seller_name": "虚构原次垫付核对供应商",
        "buyer_name": "虚构公司", "issue_date": "2026-09-28", "business_date": "2026-09-27",
        "advance_date": "2026-10-02", "purchase_order_action": "auto_create", "payment_method": "private_advance",
        "partner_id": supplier_id, "purpose": "resale", "advancer_name": "虚构实际垫付人",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00", "tax_rate": "0"}],
    })
    assert calls and all(account_id == 1 and advance_id > 0 and value == 0 for account_id, advance_id, value in calls)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "RULE_VIOLATION", error
    assert error["data"]["stage"] == "pre_commit"
    assert any(v["rule_id"] == "BAD_RESULT_REFERENCE" and v["detail"] == "advance"
               for v in error["data"]["violations"]), error
    after = snapshot()
    assert after[:-1] == before[:-1]
    # The one required failure audit survives; no new success/financial audit.
    assert len(after[-1]) == len(before[-1]) + 1 and after[-1][:-1] == before[-1]
    last = db.query(models.OperationLog).order_by(models.OperationLog.id.desc()).first()
    assert last.account_id == 1 and last.operation == "failed" and last.entity_type == "pre_commit_check"
    assert "RULE_VIOLATION" in last.detail
