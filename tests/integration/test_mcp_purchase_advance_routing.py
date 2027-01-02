"""个人垫付进项不提供虚假预演；只用于合成的隔离账本。"""
import asyncio
import json

import models
from factories import api_create_product, api_create_supplier, headers
from mcp_server import server
from models_finance import AccountMove, AccountMoveLine
from tests.integration.test_cash_entry_parity import _set_account, authenticated_cash_mcp  # noqa: F401


def _call(facts, preview):
    result = asyncio.run(server.call_tool("create_purchase_order_with_invoice", {**facts, "dry_run": preview}))
    return json.loads((result if isinstance(result, list) else result.content)[0].text)


def test_personal_purchase_uses_original_documents_not_shortcut(client, db, authenticated_cash_mcp):
    supplier = "虚构材料经销商"
    api_create_supplier(client, headers(), name=supplier)
    pid, _ = api_create_product(client, headers(), name="材料101", track_inventory=True)
    _set_account()

    def snap():
        db.expire_all()
        tables = (models.InvoiceIntake, models.IntakeBusiness, models.Invoice, models.PurchaseOrder,
                  models.PersonalAdvance, models.Inventory, models.StockMove, models.Payment,
                  models.BankTransaction, AccountMove, AccountMoveLine)
        return tuple(tuple(db.execute(t.__table__.select().order_by(t.id)).fetchall()) for t in tables)

    common = dict(
        supplier_name=supplier, purchase_date="2026-09-28", issue_date="2026-10-02",
        invoice_no="26010100000000000101", invoice_type="special", amount_with_tax=101,
        tax_amount=1, purpose="materials", items=[dict(product_id=pid, quantity=1,
                                                       unit_price=100, tax_rate=.01, tax_amount=1)])
    before = snap()
    for preview in (True, False):
        response = _call(dict(**common, payment_method="private_advance"), preview)
        assert not response["ok"]
        error = response["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["required_path"] == "intake_business"
        assert "本次未新增" in error["message"]
        assert "get_intake_business" in error["ai_instruction"]
        assert "不改成公司付款" in error["ai_instruction"]
        assert snap() == before
    # Different hypothetical choice: the company is the buyer on an ordinary unpaid purchase.
    company = {**common, "invoice_no": "26010100000000000102", "payment_method": "company"}
    assert _call(company, True)["dry_run"] and snap() == before
    result = _call(company, False)
    assert result["ok"] and result["purchase_order_id"] and result["invoice_id"]
    assert db.query(models.PurchaseOrder).one().payment_status == "unpaid"
    assert db.query(models.PersonalAdvance).count() == db.query(models.Payment).count() == 0
    assert db.query(models.BankTransaction).count() == 0
