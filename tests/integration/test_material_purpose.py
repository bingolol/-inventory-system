"""采购用途→存货科目回归：快捷发票与助手采购入口。

materials（维修/生产材料）→ 1403 原材料；resale（转售商品）→ 1405 库存商品；
采购单、库存流水、采购凭证使用同一科目；个人垫付贷 2241、不动公司银行。
"""
import uuid
from decimal import Decimal

import pytest

import models
from errors import BusinessError
from factories import api_create_product
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _payload(product_id, *, purpose="resale", payment_method="company", **overrides):
    payload = {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"MAT-{uuid.uuid4().hex[:10]}",
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": "101.00",
        "tax_rate": "0.01",
        "tax_amount": "1.00",
        "counterparty_name": "虚构用途供应商",
        "seller_name": "虚构用途供应商",
        "buyer_name": "虚构用途公司",
        "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "purchase_order_action": "auto_create",
        "payment_method": payment_method,
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
    }
    if purpose is not None:
        payload["purpose"] = purpose
    if payment_method == "private_advance":
        payload.update(business_date="2026-06-15", advancer_name="虚构垫付人",
                       advance_date="2026-06-20")
    payload.update(overrides)
    return payload


def _quick_purchase(client, product_id, **kwargs):
    return client.post("/api/invoices/quick", json=_payload(product_id, **kwargs),
                       headers=_headers())


def _order(db, data):
    return db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == data["related_order_id"]).one()


def _voucher(db, order_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"采购单 #{order_id} 未生成凭证"
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }


class TestQuickPurchasePurpose:
    def test_materials_private_advance_uses_raw_materials(self, client, db):
        """维修材料+个人垫付：借 1403，贷 2241，不产生银行流水或付款单"""
        aid = get_account_id()
        product_id, _ = api_create_product(client, _headers(), name="虚构维修材料")
        bank_before = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == aid).count()

        response = _quick_purchase(client, product_id, purpose="materials",
                                   payment_method="private_advance")
        assert response.status_code == 200, response.text
        order = _order(db, response.json()["data"])

        assert order.inventory_account_code_l3 == "1403"
        assert order.payment_method == "private_advance"
        amounts = _voucher(db, order.id)
        assert amounts["1403"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2241"] == (Decimal("0"), Decimal("101.00"))
        assert "222102" not in amounts, "普通发票税额不得计入可抵扣进项税额"
        assert "1001" not in amounts and "1002" not in amounts, "个人垫付不得动公司银行/现金"

        move = db.query(models.StockMove).filter(
            models.StockMove.source_type == "purchase_order",
            models.StockMove.source_id == order.id,
            models.StockMove.product_id == product_id,
        ).one()
        assert move.total_cost_l2 == Decimal("101.00")
        inventory = db.query(models.Inventory).filter(
            models.Inventory.account_id == aid,
            models.Inventory.product_id == product_id,
        ).one()
        assert inventory.total_value_l4 == Decimal("101.00")

        bank_after = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == aid).count()
        assert bank_after == bank_before
        assert db.query(models.Payment).filter(
            models.Payment.account_id == aid,
            models.Payment.settled_entity_type == "purchase_order",
            models.Payment.settled_entity_id == order.id,
        ).count() == 0

    def test_materials_private_advance_creates_linked_advance_detail(self, client, db):
        """维修材料+个人垫付：同步生成采购单关联的垫付明细"""
        aid = get_account_id()
        product_id, _ = api_create_product(client, _headers(), name="虚构垫付材料")

        response = _quick_purchase(client, product_id, purpose="materials",
                                   payment_method="private_advance")
        assert response.status_code == 200, response.text
        order = _order(db, response.json()["data"])

        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.account_id == aid,
            models.PersonalAdvance.settled_entity_type == "purchase_order",
            models.PersonalAdvance.settled_entity_id == order.id,
        ).one()
        assert advance.advancer_name == "虚构垫付人"
        assert advance.amount_l1 == Decimal("101.00")

    def test_resale_purchase_uses_inventory_goods(self, client, db):
        """转售商品：借 1405 库存商品，贷 2202 应付账款"""
        product_id, _ = api_create_product(client, _headers(), name="虚构转售商品")
        response = _quick_purchase(client, product_id, purpose="resale")
        assert response.status_code == 200, response.text
        order = _order(db, response.json()["data"])

        assert order.inventory_account_code_l3 == "1405"
        amounts = _voucher(db, order.id)
        assert amounts["1405"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2202"] == (Decimal("0"), Decimal("101.00"))
        assert "1403" not in amounts

    def test_missing_purpose_keeps_legacy_inventory_goods(self, client, db):
        """未填用途按旧入口 1405 处理，不静默改旧语义"""
        product_id, _ = api_create_product(client, _headers(), name="虚构未填用途商品")
        response = _quick_purchase(client, product_id, purpose=None)
        assert response.status_code == 200, response.text
        order = _order(db, response.json()["data"])

        assert order.inventory_account_code_l3 == "1405"
        assert _voucher(db, order.id)["1405"] == (Decimal("101.00"), Decimal("0"))

    def test_unknown_purpose_is_rejected_without_writes(self, client, db):
        """不支持的用途明确拒绝，且不留下发票/采购单"""
        product_id, _ = api_create_product(client, _headers(), name="虚构非法用途商品")
        invoice_no = f"MAT-BAD-{uuid.uuid4().hex[:10]}"
        response = _quick_purchase(client, product_id, purpose="service",
                                   invoice_no=invoice_no)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert db.query(models.Invoice).filter(
            models.Invoice.invoice_no == invoice_no).count() == 0

    def test_materials_with_service_line_posts_expense_not_inventory(self, client, db):
        """服务/非库存行仍按费用入账，不因用途=materials 误记存货"""
        product_id, _ = api_create_product(client, _headers(), name="虚构维修服务",
                                           track_inventory=False)
        response = _quick_purchase(client, product_id, purpose="materials")
        assert response.status_code == 200, response.text
        order = _order(db, response.json()["data"])

        amounts = _voucher(db, order.id)
        assert amounts["6601"] == (Decimal("101.00"), Decimal("0"))
        assert amounts["2202"] == (Decimal("0"), Decimal("101.00"))
        assert "1403" not in amounts and "1405" not in amounts
        assert db.query(models.StockMove).filter(
            models.StockMove.source_type == "purchase_order",
            models.StockMove.source_id == order.id,
        ).count() == 0


def _use_mcp_account():
    from mcp_server import tools
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({
        "account_id": get_account_id(), "instance_id": identity["instance_id"],
    })
    return tools


def _mcp_purchase_arguments(product_id, *, purpose="resale", **overrides):
    arguments = {

        "certification_status": 'n_a', "is_red_invoice": False,
        "supplier_name": "虚构用途供应商",
        "purchase_date": "2026-06-15",
        "issue_date": "2026-06-15",
        "invoice_no": f"MCP-MAT-{uuid.uuid4().hex[:10]}",
        "invoice_type": "ordinary",
        "amount_with_tax": "101.00",
        "tax_amount": "1.00",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.01"}],
        "payment_method": "company",
    }
    if purpose is not None:
        arguments["purpose"] = purpose
    arguments.update(overrides)
    return arguments


class TestAssistantPurchasePurpose:
    def test_materials_purchase_posts_raw_materials(self, client, db):
        """助手采购 materials：采购单与凭证同为 1403"""
        tools = _use_mcp_account()
        product_id, _ = api_create_product(client, _headers(), name="虚构助手材料")

        result = tools.create_purchase_order_with_invoice(
            _mcp_purchase_arguments(product_id, purpose="materials"))
        assert result["ok"] is True
        assert result["purpose"] == "materials"
        assert result["inventory_account_code"] == "1403"
        order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == result["purchase_order_id"]).one()
        assert order.inventory_account_code_l3 == "1403"
        assert _voucher(db, order.id)["1403"] == (Decimal("101.00"), Decimal("0"))

    def test_unknown_purpose_is_rejected(self, client):
        """助手采购未知用途拒绝，不创建收件/发票"""
        tools = _use_mcp_account()
        product_id, _ = api_create_product(client, _headers(), name="虚构助手非法用途")
        arguments = _mcp_purchase_arguments(product_id, purpose="self_use")

        with pytest.raises(BusinessError) as failure:
            tools.create_purchase_order_with_invoice(arguments)
        assert failure.value.code.value == "VALIDATION_ERROR"
        assert "用途" in failure.value.data["details"]

    def test_missing_purpose_keeps_legacy_inventory_goods(self, client, db):
        """助手未填用途沿用 1405，并在返回值中明示科目"""
        tools = _use_mcp_account()
        product_id, _ = api_create_product(client, _headers(), name="虚构助手未填用途")

        result = tools.create_purchase_order_with_invoice(
            _mcp_purchase_arguments(product_id, purpose=None))
        assert result["inventory_account_code"] == "1405"
        order = db.query(models.PurchaseOrder).filter(
            models.PurchaseOrder.id == result["purchase_order_id"]).one()
        assert order.inventory_account_code_l3 == "1405"
        assert _voucher(db, order.id)["1405"] == (Decimal("101.00"), Decimal("0"))
