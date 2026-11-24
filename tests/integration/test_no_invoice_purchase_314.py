"""无票采购正式入口（#314）—— 库存/凭证/幂等/校验端到端回归

口径：无票采购按实际成交金额计入存货成本，不生成 Invoice、不产生 222102 进项税；
借存货科目（materials→1403 / resale→1405），贷 2202 应付账款或 2241 其他应付款
（按 payment_method 的结算事实）。同一 idempotency_key 重复提交返回原采购单。

旧入口防线不在本票放宽：POST /api/purchases 与直接 CreateOrder 仍被拒。
"""
import uuid
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.orders import CreateOrder
from errors import BusinessError, ErrorCode
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, OperationLog, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _key():
    return f"no-invoice-{uuid.uuid4().hex[:12]}"


def _post_no_invoice(client, **overrides):
    payload = {
        "supplier_id": overrides.pop("supplier_id"),
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": overrides.pop("items"),
        "idempotency_key": overrides.pop("idempotency_key", _key()),
    }
    payload.update(overrides)
    return client.post("/api/purchases/no-invoice", json=payload, headers=_headers())


def _supplier_id(client):
    supplier_id, _ = api_create_supplier(client, _headers())
    return supplier_id


def _voucher_amounts(db, order_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,  # noqa: E712 - SQLAlchemy 列比较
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


class TestNoInvoicePurchaseBookkeeping:
    def test_ten_units_actual_cost_no_invoice_no_input_tax(self, client, db):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())

        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        order_id = data["purchase_id"]

        assert data["source_type"] == "no_invoice"
        assert data["order_no"]

        db.expire_all()
        order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).one()
        assert order.auto_generated_from is None, "无票采购不得伪造发票号"
        assert order.source_type == "no_invoice"
        assert order.total_price_l1 == Decimal("1000.00")
        assert order.tax_amount_l1 == Decimal("0.00")
        assert order.input_tax_deducted_l1 is False
        assert order.inventory_account_code_l3 == "1405"

        # 不生成发票：无票采购没有票面
        assert db.query(Invoice).count() == 0

        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 10
        assert inventory.total_value_l4 == Decimal("1000.00")
        assert inventory.average_cost_l4 == Decimal("100.00")

        move = db.query(StockMove).filter(
            StockMove.source_type == "purchase_order",
            StockMove.source_id == order_id,
            StockMove.product_id == product_id,
        ).one()
        assert move.total_cost_l2 == Decimal("1000.00")

        amounts = _voucher_amounts(db, order_id)
        assert "222102" not in amounts, "无票采购不得产生可抵扣进项税额"
        assert amounts["1405"] == (Decimal("1000.00"), Decimal("0.00"))
        assert amounts["2202"] == (Decimal("0.00"), Decimal("1000.00"))

    def test_materials_purpose_debits_raw_materials(self, client, db):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())

        resp = _post_no_invoice(
            client, supplier_id=supplier_id, purpose="materials",
            items=[{"product_id": product_id, "quantity": 2, "unit_price": "30.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        db.expire_all()
        amounts = _voucher_amounts(db, order_id)
        assert amounts["1403"] == (Decimal("60.00"), Decimal("0.00"))
        assert amounts["2202"] == (Decimal("0.00"), Decimal("60.00"))

    def test_private_advance_credits_other_payables(self, client, db):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())

        resp = _post_no_invoice(
            client, supplier_id=supplier_id, payment_method="private_advance",
            items=[{"product_id": product_id, "quantity": 4, "unit_price": "25.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        db.expire_all()
        amounts = _voucher_amounts(db, order_id)
        assert "222102" not in amounts
        assert amounts["1405"] == (Decimal("100.00"), Decimal("0.00"))
        assert amounts["2241"] == (Decimal("0.00"), Decimal("100.00"))


class TestNoInvoicePurchaseIdempotency:
    def test_same_key_returns_original_order_without_double_posting(self, client, db):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        key = _key()

        first = _post_no_invoice(
            client, supplier_id=supplier_id, idempotency_key=key,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert first.status_code == 200, first.text
        order_id = first.json()["data"]["purchase_id"]
        assert first.json()["data"]["idempotent_replay"] is False

        second = _post_no_invoice(
            client, supplier_id=supplier_id, idempotency_key=key,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert second.status_code == 200, second.text
        assert second.json()["data"]["purchase_id"] == order_id
        assert second.json()["data"]["idempotent_replay"] is True

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 1
        assert db.query(PurchaseOrder).filter(
            PurchaseOrder.idempotency_key == key).count() == 1
        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 10, "幂等重放不得重复入库"
        assert inventory.total_value_l4 == Decimal("1000.00")

        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == order_id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert len(moves) == 1, "幂等重放不得重复过账"

        replay_logs = db.query(OperationLog).filter(
            OperationLog.account_id == get_account_id(),
            OperationLog.entity_type == "purchase_order",
            OperationLog.entity_id == order_id,
            OperationLog.detail.like("%幂等命中%"),
        ).all()
        assert len(replay_logs) == 1, "幂等命中必须留审计"


class TestNoInvoicePurchaseValidation:
    @pytest.mark.parametrize("quantity", [0, -3])
    def test_non_positive_quantity_rejected(self, client, db, quantity):
        """数量必须为正：0 与负数都拒（与销售侧同一口径）。"""
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        orders_before = db.query(PurchaseOrder).count()
        moves_before = db.query(StockMove).count()
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": quantity,
                    "unit_price": "100.00"}],
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "quantity" in error["data"]["fields"], error
        db.expire_all()
        assert db.query(PurchaseOrder).count() == orders_before
        assert db.query(StockMove).count() == moves_before

    @pytest.mark.parametrize("unit_price", ["0", "-1.00"])
    def test_non_positive_unit_price_rejected(self, client, db, unit_price):
        """单价必须为正：0 与负数都拒。"""
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        orders_before = db.query(PurchaseOrder).count()
        moves_before = db.query(StockMove).count()
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 1,
                    "unit_price": unit_price}],
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "unit_price" in error["data"]["fields"], error
        db.expire_all()
        assert db.query(PurchaseOrder).count() == orders_before
        assert db.query(StockMove).count() == moves_before

    def test_unknown_purpose_rejected_and_audited(self, client, db):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        resp = _post_no_invoice(
            client, supplier_id=supplier_id, purpose="gift",
            items=[{"product_id": product_id, "quantity": 1, "unit_price": "10.00"}],
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.VALIDATION_ERROR.value

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 0
        rejection = db.query(OperationLog).filter(
            OperationLog.account_id == get_account_id(),
            OperationLog.operation == "failed",
            OperationLog.entity_type == "purchase_order",
        ).all()
        assert len(rejection) == 1, "被拒绝的无票采购也要留审计"
        assert "无票采购被拒绝" in rejection[0].detail

    def test_service_product_rejected(self, client, db):
        supplier_id = _supplier_id(client)
        service_id, _ = api_create_product(
            client, _headers(), track_inventory=False, name=f"服务-{uuid.uuid4().hex[:6]}")
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": service_id, "quantity": 1, "unit_price": "500.00"}],
        )
        assert resp.status_code == 422, resp.text
        assert "服务类商品" in resp.text

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 0
        assert db.query(StockMove).count() == 0

    def test_duplicate_product_rows_rejected(self, client):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[
                {"product_id": product_id, "quantity": 1, "unit_price": "10.00"},
                {"product_id": product_id, "quantity": 2, "unit_price": "10.00"},
            ],
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.ORDER_DUPLICATE_PRODUCT.value

    def test_missing_idempotency_key_rejected(self, client):
        supplier_id = _supplier_id(client)
        product_id, _ = api_create_product(client, _headers())
        resp = client.post("/api/purchases/no-invoice", json={
            "supplier_id": supplier_id,
            "business_date": "2026-06-01",
            "payment_method": "company",
            "payment_status": "unpaid",
            "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 1, "unit_price": "10.00"}],
        }, headers=_headers())
        # 只断 422 时，改必填表后这条会「照样绿」而约束已丢；
        # 钉住错误码 + 字段名，才是「缺幂等键」这条约束的判据
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "idempotency_key" in error["data"]["fields"], error

    def test_unknown_supplier_rejected(self, client, db):
        product_id, _ = api_create_product(client, _headers())
        resp = _post_no_invoice(
            client, supplier_id=999999,
            items=[{"product_id": product_id, "quantity": 1, "unit_price": "10.00"}],
        )
        assert resp.status_code == 422, resp.text
        db.expire_all()
        assert db.query(PurchaseOrder).count() == 0


class TestInvoiceDrivenDefencesStayClosed:
    def test_invoice_driven_purchase_marks_source_invoice(self, client, db):
        """发票驱动的采购单落 source_type='invoice'：来源形态是事实，不靠有没有发票号反推。"""
        product_id, _ = api_create_product(client, _headers())
        invoice_no = f"NOINV-REF-{uuid.uuid4().hex[:8]}"
        resp = client.post("/api/invoices/quick", json={
            "certification_status": "n_a",
            "is_red_invoice": False,
            "invoice_no": invoice_no,
            "direction": "in",
            "invoice_type": "ordinary",
            "amount_with_tax": "101.00",
            "tax_amount": "1.00",
            "tax_rate": "0.01",
            "counterparty_name": "虚构供应商",
            "seller_name": "虚构供应商",
            "buyer_name": "本账本",
            "issue_date": "2026-06-15",
            "business_date": "2026-06-15",
            "purchase_order_action": "auto_create",
            "payment_method": "company",
            "items": [{"product_id": product_id, "quantity": 1,
                       "unit_price": "100.00", "tax_rate": "0.01"}],
        }, headers=_headers())
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        db.expire_all()
        order = db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id).one()
        assert order.source_type == "invoice"
        assert order.idempotency_key is None
        assert order.evidence is None

    def test_post_purchases_still_disabled(self, client):
        resp = client.post("/api/purchases", json={
            "business_date": "2026-06-01",
            "payment_method": "company",
            "items": [{"product_id": 1, "quantity": 1, "unit_price": "10.00",
                       "tax_rate": "0.00"}],
        }, headers=_headers())
        assert resp.status_code == 422, resp.text
        assert "已停用" in resp.text

    def test_direct_create_order_command_still_rejected(self, db):
        with pytest.raises(BusinessError) as excinfo:
            dispatch(CreateOrder(
                order_type="purchase",
                account_id=get_account_id(),
                operator="user",
                deduct_inventory=True,
                payment_status="unpaid",
                has_invoice=True,
                payment_method="company",
                items=[{"product_id": 1, "quantity": 1, "unit_price_l1": "10.00",
                        "tax_rate_l1": "0.00"}],
            ), db)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR
