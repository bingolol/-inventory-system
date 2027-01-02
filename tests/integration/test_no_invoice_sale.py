"""无票销售正式入口 —— 库存/凭证/幂等/校验端到端回归

口径：无票销售按实际成交**含税**金额确认收入，按业务日期所属身份的征收率价税分离；
小规模进 222103、一般纳税人进 222101；不生成 Invoice、不伪造票号；
库存出库与 COGS 锁定与发票驱动销售同一套（SaleItem.unit_cost_l2 是唯一成本真相源）。
同一 idempotency_key 重复提交返回原销售单，不重复出库或过账。

旧入口防线不在本票放宽：POST /api/sales 与直接 CreateOrder 仍被拒。
"""
import uuid
from decimal import Decimal

import pytest

from commands.base import dispatch
from commands.orders import CreateOrder
from errors import BusinessError, ErrorCode
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import BankTransaction, Inventory, Invoice, OperationLog, Receipt, SaleOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _key():
    return f"no-invoice-sale-{uuid.uuid4().hex[:12]}"


def _post_no_invoice_sale(client, **overrides):
    payload = {
        "business_date": "2026-06-05",
        "payment_status": "unpaid",
        "items": overrides.pop("items"),
        "idempotency_key": overrides.pop("idempotency_key", _key()),
    }
    payload.update(overrides)
    return client.post("/api/sales/no-invoice", json=payload, headers=_headers())


def _customer_id(client):
    customer_id, _ = api_create_customer(client, _headers())
    return customer_id


def _stock(client, product_id):
    response = client.get("/api/inventory", params={"page": 1, "page_size": 500},
                          headers=_headers())
    assert response.status_code == 200, response.text
    row = next((item for item in response.json()["items"]
                if item["product_id"] == product_id), None)
    return row


def _voucher_amounts(db, order_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "sale_order",
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,  # noqa: E712 - SQLAlchemy 列比较
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"销售单 #{order_id} 未生成凭证"
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }


def _seed_stock(client, quantity=10, unit_price="100.00"):
    """用无票采购入库，得到有实际成本的库存（含收据说明）。"""
    supplier_id, _ = api_create_supplier(client, _headers())
    product_id, _ = api_create_product(client, _headers())
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-06-01",
        "payment_method": "company",
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": quantity,
                   "unit_price": unit_price}],
        "idempotency_key": f"seed-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=_headers())
    assert response.status_code == 200, response.text
    return product_id


class TestNoInvoiceSaleBookkeeping:
    def test_sale_splits_tax_from_gross_and_posts_income(self, client, db):
        product_id = _seed_stock(client)
        customer_id = _customer_id(client)

        # 含税成交 226 × 5 件 = 1130；小规模减按 1% 征收 → 不含税 1118.81、销项税 11.19
        resp = _post_no_invoice_sale(
            client, customer_id=customer_id,
            items=[{"product_id": product_id, "quantity": 5,
                    "gross_unit_price": "226.00"}],
            evidence="微信收款截图 2026-06-05",
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        order_id = data["sale_id"]
        assert data["source_type"] == "no_invoice"

        db.expire_all()
        order = db.query(SaleOrder).filter(SaleOrder.id == order_id).one()
        assert order.auto_generated_from is None, "无票销售不得伪造发票号"
        assert order.source_type == "no_invoice"
        assert order.has_invoice_l1 is False
        assert order.total_price_l1 == Decimal("1130.00")
        assert order.tax_amount_l1 == Decimal("11.19")

        # 不生成发票
        assert db.query(Invoice).count() == 0

        # 库存减 5，成本按移动加权 100/件 → 500
        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 5
        assert inventory.total_value_l4 == Decimal("500.00")

        move = db.query(StockMove).filter(
            StockMove.source_type == "sale_order",
            StockMove.source_id == order_id,
            StockMove.product_id == product_id,
        ).one()
        # 符号约定：成本恒为绝对值，方向由数量符号表达（出库为负）
        assert move.quantity_l1 == -5
        assert move.total_cost_l2 == Decimal("500.00")

        amounts = _voucher_amounts(db, order_id)
        assert amounts["1122"] == (Decimal("1130.00"), Decimal("0.00"))
        assert amounts["6001"] == (Decimal("0.00"), Decimal("1118.81"))
        assert amounts["222103"] == (Decimal("0.00"), Decimal("11.19"))
        assert amounts["6401"] == (Decimal("500.00"), Decimal("0.00"))
        assert amounts["1405"] == (Decimal("0.00"), Decimal("500.00"))

    def test_customer_is_optional_for_walk_in_sale(self, client, db):
        product_id = _seed_stock(client)
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 1,
                    "gross_unit_price": "101.00"}],
        )
        assert resp.status_code == 200, resp.text
        db.expire_all()
        order = db.query(SaleOrder).filter(
            SaleOrder.id == resp.json()["data"]["sale_id"]).one()
        assert order.customer_id is None

    def test_general_taxpayer_uses_output_tax_account(self, client, db, fresh_tables):
        """一般纳税人无票销售按显式税率分离，销项进 222101。"""
        from factories import add_confirmed_identity_baseline
        from models import Account

        db.expire_all()
        account = db.query(Account).filter(Account.id == get_account_id()).one()
        account.taxpayer_type_l3 = "general"
        add_confirmed_identity_baseline(db, get_account_id(), taxpayer_type="general")
        db.commit()

        product_id = _seed_stock(client)
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 1,
                    "gross_unit_price": "113.00"}],
            tax_rate="0.13",
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["sale_id"]
        db.expire_all()
        amounts = _voucher_amounts(db, order_id)
        assert amounts["222101"] == (Decimal("0.00"), Decimal("13.00"))
        assert amounts["6001"] == (Decimal("0.00"), Decimal("100.00"))

    def test_general_taxpayer_without_rate_is_rejected(self, client, db, fresh_tables):
        from factories import add_confirmed_identity_baseline
        from models import Account

        db.expire_all()
        account = db.query(Account).filter(Account.id == get_account_id()).one()
        account.taxpayer_type_l3 = "general"
        add_confirmed_identity_baseline(db, get_account_id(), taxpayer_type="general")
        db.commit()

        product_id = _seed_stock(client)
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 1,
                    "gross_unit_price": "113.00"}],
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.TRUTH_SOURCE_FIELD_MISSING.value


class TestNoInvoiceSaleIdempotency:
    def test_same_key_returns_original_without_double_posting(self, client, db):
        product_id = _seed_stock(client)
        key = _key()
        payload = dict(
            items=[{"product_id": product_id, "quantity": 4,
                    "gross_unit_price": "113.00"}],
            idempotency_key=key,
        )
        first = _post_no_invoice_sale(client, **payload)
        assert first.status_code == 200, first.text
        order_id = first.json()["data"]["sale_id"]
        assert first.json()["data"]["idempotent_replay"] is False

        second = _post_no_invoice_sale(client, **payload)
        assert second.status_code == 200, second.text
        assert second.json()["data"]["sale_id"] == order_id
        assert second.json()["data"]["idempotent_replay"] is True

        db.expire_all()
        assert db.query(SaleOrder).count() == 1
        inventory = db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).one()
        assert inventory.quantity_l4 == 6, "幂等重放不得重复出库"
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == order_id,
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert len(moves) == 1, "幂等重放不得重复过账"

        replay_logs = db.query(OperationLog).filter(
            OperationLog.account_id == get_account_id(),
            OperationLog.entity_type == "sale_order",
            OperationLog.entity_id == order_id,
            OperationLog.detail.like("%幂等命中%"),
        ).all()
        assert len(replay_logs) == 1, "幂等命中必须留审计"


class TestNoInvoiceSaleValidation:
    def test_missing_idempotency_key_rejected(self, client):
        product_id = _seed_stock(client)
        resp = client.post("/api/sales/no-invoice", json={
            "business_date": "2026-06-05",
            "payment_status": "unpaid",
            "items": [{"product_id": product_id, "quantity": 1,
                       "gross_unit_price": "10.00"}],
        }, headers=_headers())
        # 只断 422 时，改必填表后这条会「照样绿」而约束已丢；
        # 钉住错误码 + 字段名，才是「缺幂等键」这条约束的判据
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "idempotency_key" in error["data"]["fields"], error

    @pytest.mark.parametrize("quantity", [0, -2])
    def test_non_positive_quantity_rejected(self, client, db, quantity):
        product_id = _seed_stock(client)
        orders_before = db.query(SaleOrder).count()
        moves_before = db.query(StockMove).count()
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": quantity,
                    "gross_unit_price": "10.00"}],
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "quantity" in error["data"]["fields"], error
        db.expire_all()
        assert db.query(SaleOrder).count() == orders_before
        assert db.query(StockMove).count() == moves_before

    @pytest.mark.parametrize("price", ["0", "-1.00"])
    def test_non_positive_price_rejected(self, client, db, price):
        product_id = _seed_stock(client)
        orders_before = db.query(SaleOrder).count()
        moves_before = db.query(StockMove).count()
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 1,
                    "gross_unit_price": price}],
        )
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR", error
        assert "gross_unit_price" in error["data"]["fields"], error
        db.expire_all()
        assert db.query(SaleOrder).count() == orders_before
        assert db.query(StockMove).count() == moves_before

    def test_insufficient_stock_rejected_and_audited(self, client, db):
        product_id = _seed_stock(client, quantity=2)
        resp = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 9,
                    "gross_unit_price": "113.00"}],
        )
        assert resp.status_code == 422, resp.text

        db.expire_all()
        assert db.query(SaleOrder).count() == 0
        rejection = db.query(OperationLog).filter(
            OperationLog.account_id == get_account_id(),
            OperationLog.operation == "failed",
            OperationLog.entity_type == "sale_order",
        ).all()
        assert len(rejection) == 1, "被拒绝的无票销售也要留审计"
        assert "无票销售被拒绝" in rejection[0].detail

    def test_unknown_customer_rejected(self, client, db):
        product_id = _seed_stock(client)
        resp = _post_no_invoice_sale(
            client, customer_id=999999,
            items=[{"product_id": product_id, "quantity": 1,
                    "gross_unit_price": "10.00"}],
        )
        assert resp.status_code == 422, resp.text
        db.expire_all()
        assert db.query(SaleOrder).count() == 0

    def test_duplicate_product_rows_rejected(self, client):
        product_id = _seed_stock(client)
        resp = _post_no_invoice_sale(
            client,
            items=[
                {"product_id": product_id, "quantity": 1, "gross_unit_price": "10.00"},
                {"product_id": product_id, "quantity": 2, "gross_unit_price": "10.00"},
            ],
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == ErrorCode.ORDER_DUPLICATE_PRODUCT.value


class TestInvoiceDrivenDefencesStayClosed:
    def test_post_sales_still_disabled(self, client):
        resp = client.post("/api/sales", json={
            "business_date": "2026-06-05",
            "payment_status": "paid",
            "has_invoice": True,
            "deduct_inventory": True,
            "items": [{"product_id": 1, "quantity": 1,
                       "unit_price": "10.00", "tax_rate": "0.01"}],
        }, headers=_headers())
        assert resp.status_code == 422, resp.text
        assert "已停用" in resp.text
        assert "no-invoice" in resp.text

    def test_direct_create_order_command_still_rejected(self, db):
        with pytest.raises(BusinessError) as excinfo:
            dispatch(CreateOrder(
                order_type="sale",
                account_id=get_account_id(),
                operator="user",
                deduct_inventory=True,
                payment_status="unpaid",
                has_invoice=False,
                payment_method="company",
                items=[{"product_id": 1, "quantity": 1, "unit_price_l1": "10.00",
                        "tax_rate_l1": "0.01"}],
            ), db)
        assert excinfo.value.code == ErrorCode.VALIDATION_ERROR

    def test_invoice_driven_sale_marks_source_invoice(self, client, db):
        """发票驱动的销售单落 source_type='invoice'：来源形态是事实，不靠有没有发票号反推。"""
        product_id = _seed_stock(client)
        customer_name = f"虚构客户-{uuid.uuid4().hex[:8]}"
        customer_id, _ = api_create_customer(client, _headers(), name=customer_name)
        invoice_no = f"NOINV-SALE-REF-{uuid.uuid4().hex[:8].upper()}"
        resp = client.post("/api/invoices/quick", json={
            "certification_status": "n_a",
            "is_red_invoice": False,
            "invoice_no": invoice_no,
            "direction": "out",
            "invoice_type": "ordinary",
            "amount_with_tax": "202.00",
            "tax_amount": "2.00",
            "tax_rate": "0.01",
            "counterparty_name": customer_name,
            "partner_id": customer_id,
            "seller_name": "本账本",
            "buyer_name": customer_name,
            "issue_date": "2026-06-10",
            "business_date": "2026-06-10",
            "sale_order_action": "auto_create",
            "items": [{"product_id": product_id, "quantity": 1,
                       "unit_price": "200.00", "tax_rate": "0.01"}],
        }, headers=_headers())
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        db.expire_all()
        order = db.query(SaleOrder).filter(SaleOrder.id == order_id).one()
        assert order.source_type == "invoice"
        assert order.idempotency_key is None


class TestNoInvoiceSaleCancelAndReturn:
    def test_cancel_reverses_stock_and_voucher(self, client, db):
        """取消无票销售：库存回补、凭证冲红，销售单保留审计轨迹。"""
        product_id = _seed_stock(client)
        created = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 3,
                    "gross_unit_price": "113.00"}],
        )
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["sale_id"]
        db.expire_all()
        assert _stock(client, product_id)["quantity"] == 7

        cancelled = client.post(f"/api/sales/{order_id}/cancel", headers=_headers())
        assert cancelled.status_code == 200, cancelled.text

        db.expire_all()
        assert _stock(client, product_id)["quantity"] == 10, "取消后库存必须回补"
        order = db.query(SaleOrder).filter(SaleOrder.id == order_id).one()
        assert order.status == "cancelled"
        reversal = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == order_id,
            AccountMove.is_reversal == True,  # noqa: E712
        ).all()
        assert len(reversal) == 1, "取消必须冲红原销售凭证"

    def test_return_restores_stock_and_reduces_revenue(self, client, db):
        """部分退货：库存回补、成本冲回、收入与销项按比例冲减。"""
        product_id = _seed_stock(client)
        created = _post_no_invoice_sale(
            client,
            items=[{"product_id": product_id, "quantity": 4,
                    "gross_unit_price": "113.00"}],
        )
        assert created.status_code == 200, created.text
        order_id = created.json()["data"]["sale_id"]

        returned = client.post(f"/api/sales/{order_id}/return", json={
            "return_date": "2026-06-20",
            "reason": "顾客退货 2 件",
            "idempotency_key": f"return-{uuid.uuid4().hex[:12]}",
            "items": [{"product_id": product_id, "quantity": 2}],
        }, headers=_headers())
        assert returned.status_code == 200, returned.text

        db.expire_all()
        assert _stock(client, product_id)["quantity"] == 8, "退货 2 件后库存应为 8"
        from services.report_statements import read_income_statement
        statement = read_income_statement(
            db, get_account_id(), "2026-06-01", "2026-06-30")
        # 含税 4 × 113 = 452.00，按 1% 分离：不含税 447.52、销项 4.48；
        # 退回 2 件（一半）→ 收入 223.76，销项按比例冲回 2.24。
        assert Decimal(str(statement["revenue"])) == Decimal("223.76")
        amounts = _voucher_amounts(db, order_id)
        assert amounts["6001"] == (Decimal("0.00"), Decimal("447.52"))


class TestNoInvoiceSaleInitialStatuses:
    @pytest.mark.parametrize("status", ["paid", "partial"])
    def test_http_new_no_invoice_sale_cannot_claim_money_received(self, client, db, status):
        product_id = _seed_stock(client)
        tracked = (SaleOrder, Receipt, BankTransaction, Invoice, StockMove, AccountMove)
        before = tuple(db.query(model).count() for model in tracked)
        request_key = _key()
        for _attempt in range(2):
            response = _post_no_invoice_sale(
                client, payment_status=status, idempotency_key=request_key,
                items=[{"product_id": product_id, "quantity": 1, "gross_unit_price": "180.00"}],
            )
            assert response.status_code == 422, response.text
            error = response.json()["error"]
            assert error["code"] == "VALIDATION_ERROR"
            assert error["data"]["field"] == "payment_status"
            assert error["data"]["allowed_values"] == ["unpaid", "pending"]
            assert "create_receipt" in error["ai_instruction"]
            db.expire_all()
            assert tuple(db.query(model).count() for model in tracked) == before

    def test_http_and_mcp_share_initial_statuses_for_the_sale_form(self, client):
        from enums import NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES
        from mcp_server import tools

        response = client.get("/api/enums", headers=_headers())
        assert response.status_code == 200, response.text
        values = response.json()["values"]
        expected = list(NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES)
        assert values["no_invoice_sale_initial_payment_statuses"] == expected == ["unpaid", "pending"]
        assert "paid" in values["payment_status"] and "partial" in values["payment_status"]
        template = next(t for t in tools.TOOL_TEMPLATES if t["name"] == "create_no_invoice_sale")
        assert template["inputSchema"]["properties"]["payment_status"]["enum"] == expected

    def test_http_pending_sale_can_record_receivable_without_cash(self, client, db):
        product_id = _seed_stock(client)
        receipts_before = db.query(Receipt).count()
        response = _post_no_invoice_sale(
            client, payment_status="pending",
            items=[{"product_id": product_id, "quantity": 1, "gross_unit_price": "180.00"}],
        )
        assert response.status_code == 200, response.text
        order_id = response.json()["data"]["sale_id"]
        assert response.json()["data"]["payment_status"] == "pending"
        assert db.query(Receipt).count() == receipts_before
        assert _voucher_amounts(db, order_id)["1122"] == (Decimal("180.00"), Decimal("0.00"))
