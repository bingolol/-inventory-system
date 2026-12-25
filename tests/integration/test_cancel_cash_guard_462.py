"""#462 取消拦截：带有效收付款的销售/采购单直接取消一律拒绝。

验收口径：
- 五入口（网页 PUT 状态、助手 MCP、批量 items 路径、普通改状态、专用 /cancel）
  都返回 ORDER_HAS_ACTIVE_CASH_RECORDS，提示列出关联款项与处理入口；
- 拒绝前后库存、银行、凭证、收付款、单据状态完全一致（无半笔记录）；
- 先单独冲销收付款再取消：库存/银行/往来/总账回到预期，已冲销的不重复冲销；
- 无收付款的正常单据取消不受影响。
"""
import uuid
from decimal import Decimal

import pytest

import models
from commands.base import dispatch
from commands.orders import UpdateOrderFields
from enums import OrderStatus
from errors import BusinessError, ErrorCode
from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
    api_create_sale,
    api_create_supplier,
)
from helpers import field, get_account_id, make_headers
from models_finance import AccountMove, LedgerAccount

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始，期初余额日期不会互相冲突。"""
    yield


def _tag():
    return uuid.uuid4().hex[:8]


def _seed_opening(client, *, product_id=None, quantity=0, unit_cost="50.00", bank="1000.00"):
    """建银行账户并一次性建立期初：银行余额 +（可选）期初存货。"""
    bank_id, _ = api_create_bank_account(client, H)
    inventory_value = Decimal(str(quantity)) * Decimal(str(unit_cost))
    paid_in = Decimal(str(bank)) + inventory_value
    payload = {
        "date": "2026-01-01",
        "cash_balance": "0", "bank_balance": str(bank),
        "accounts_receivable": "0",
        "inventory_value": str(inventory_value),
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": str(paid_in), "retained_earnings": "0",
        "force": False,
    }
    if product_id is not None and quantity:
        payload["items"] = [{
            "product_id": product_id, "quantity": quantity, "unit_cost": unit_cost,
        }]
    resp = client.post("/api/opening-balances", json=payload, headers=H)
    assert resp.status_code == 200, resp.text
    return bank_id


def _setup_paid_sale(client):
    """200 件 @50 期初库存 + 银行 1000；销售 2 件 @101 共 202；收款 202。"""
    product_id, _ = api_create_product(client, H)
    bank_id = _seed_opening(client, product_id=product_id, quantity=200, unit_cost="50.00")
    customer_id, _ = api_create_customer(client, H)
    created = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-06-05", "payment_status": "unpaid",
        "customer_id": customer_id,
        "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
        "idempotency_key": uuid.uuid4().hex,
    }, headers=H)
    assert created.status_code == 200, created.text
    sale_id = created.json()["data"]["sale_id"]
    receipt = client.post("/api/receipts", json={
        "sale_order_id": sale_id, "amount": "202.00",
        "receipt_date": "2026-06-08T00:00:00",
        "receipt_method": "company", "bank_account_id": bank_id,
        "description": "虚构收款",
    }, headers=H)
    assert receipt.status_code in (200, 201), receipt.text
    receipt_id = field(receipt.json(), "entity_id")
    return {
        "sale_id": sale_id, "receipt_id": receipt_id, "product_id": product_id,
        "customer_id": customer_id, "bank_id": bank_id,
    }


def _setup_paid_purchase(client):
    """银行 1000；无票采购 2 件 @50 共 100；付款 100。"""
    bank_id = _seed_opening(client)
    supplier_id, _ = api_create_supplier(client, H)
    product_id, _ = api_create_product(client, H)
    created = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": "2026-06-01",
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
        "idempotency_key": f"seed-{_tag()}",
        "evidence": "虚构签收单 2026-06-01",
    }, headers=H)
    assert created.status_code == 200, created.text
    purchase_id = created.json()["data"]["purchase_id"]
    payment = client.post("/api/payments", json={
        "payment_method": "company", "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": purchase_id, "amount": "100.00",
        "payment_date": "2026-10-05T00:00:00",
        "bank_account_id": bank_id, "description": "虚构付款",
    }, headers=H)
    assert payment.status_code in (200, 201), payment.text
    payment_id = field(payment.json(), "entity_id")
    return {
        "purchase_id": purchase_id, "payment_id": payment_id,
        "product_id": product_id, "supplier_id": supplier_id, "bank_id": bank_id,
    }


def _snapshot(db):
    """业务状态全量快照：拒绝前后应逐项相等。"""
    db.expire_all()
    moves = db.query(AccountMove).filter_by(state="posted").order_by(AccountMove.id).all()
    codes = {row.id: row.code for row in db.query(LedgerAccount)}
    balances = {}
    for move in moves:
        for line in move.line_ids:
            code = codes[line.ledger_account_id]
            balances[code] = balances.get(code, Decimal("0")) + line.debit_l2 - line.credit_l2
    return {
        "stock": [
            (row.quantity_l4, Decimal(str(row.total_value_l4)))
            for row in db.query(models.Inventory).order_by(models.Inventory.id)
        ],
        "bank": [
            Decimal(str(row.balance_l4))
            for row in db.query(models.BankAccount).order_by(models.BankAccount.id)
        ],
        "journal": [
            (move.source_type, bool(move.is_reversal), move.source_id) for move in moves
        ],
        "net": {code: value for code, value in balances.items() if value != 0},
        "sales": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.SaleOrder).order_by(models.SaleOrder.id)
        ],
        "purchases": [
            (row.id, row.status, row.payment_status)
            for row in db.query(models.PurchaseOrder).order_by(models.PurchaseOrder.id)
        ],
        "receipts": [
            (row.id, Decimal(str(row.amount_l1)), row.settled_entity_type,
             row.settled_entity_id, row.description)
            for row in db.query(models.Receipt).order_by(models.Receipt.id)
        ],
        "payments": [
            (row.id, Decimal(str(row.amount_l1)), row.settled_entity_type,
             row.settled_entity_id, row.description)
            for row in db.query(models.Payment).order_by(models.Payment.id)
        ],
        "stock_moves": db.query(models.StockMove).count(),
        "bank_txs": db.query(models.BankTransaction).count(),
    }


def _assert_error_payload(error, *, kind_label, related_id, amount, ui_entry, mcp_tool):
    assert error["code"] == "ORDER_HAS_ACTIVE_CASH_RECORDS"
    message = error["message"]
    assert f"{kind_label} #{related_id}" in message, message
    assert amount in message, message
    assert ui_entry in message, message
    assert mcp_tool in message, message
    assert error["data"]["count"] == 1
    related = error["data"]["related"][0]
    assert related["id"] == related_id
    assert related["ui_entry"] == ui_entry
    assert related["mcp_tool"] == mcp_tool


def _assert_http_blocked(resp, **expected):
    assert resp.status_code == 409, resp.text
    _assert_error_payload(resp.json()["error"], **expected)


@pytest.fixture
def mcp(client, db):
    """选中默认账本，返回 MCP tools 模块。"""
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools
    finally:
        account_context._current_account_id = 0


class TestSaleCancelGuard:
    def test_专用取消入口被拒且原记录不变(self, client, db):
        ctx = _setup_paid_sale(client)
        before = _snapshot(db)
        resp = client.post(f"/api/sales/{ctx['sale_id']}/cancel", headers=H)
        _assert_http_blocked(
            resp, kind_label="收款", related_id=ctx["receipt_id"], amount="202.00",
            ui_entry="资金流水页 → 收款记录 → 冲销", mcp_tool="reverse_receipt",
        )
        assert _snapshot(db) == before

    def test_五个入口对销售单给出同一拒绝错误(self, client, db, mcp):
        ctx = _setup_paid_sale(client)
        sid, rid = ctx["sale_id"], ctx["receipt_id"]
        before = _snapshot(db)
        expected = dict(
            kind_label="收款", related_id=rid, amount="202.00",
            ui_entry="资金流水页 → 收款记录 → 冲销", mcp_tool="reverse_receipt",
        )

        # 1) 网页：PUT 状态（列表/表单取消走这里）
        _assert_http_blocked(
            client.put(f"/api/sales/{sid}", headers=H, json={"status": "cancelled"}), **expected)
        # 2) 助手：MCP cancel_sale_order
        with pytest.raises(BusinessError) as caught:
            mcp.cancel_sale_order({"order_id": sid})
        assert caught.value.code is ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        _assert_error_payload(caught.value.to_dict()["error"], **expected)
        # 3) 批量入口：items=[] 整单作废 + items 非空同时改状态取消
        _assert_http_blocked(
            client.put(f"/api/sales/{sid}", headers=H, json={"items": []}), **expected)
        _assert_http_blocked(
            client.put(f"/api/sales/{sid}", headers=H, json={
                "items": [{"product_id": ctx["product_id"], "quantity": 2,
                           "gross_unit_price": "101.00"}],
                "status": "cancelled",
            }), **expected)
        # 4) 普通修改状态：直接派发 UpdateOrderFields
        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateOrderFields(
                order_type="sale", account_id=get_account_id(), operator="user",
                order_id=sid, status="cancelled",
            ), db)
        assert caught.value.code is ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        _assert_error_payload(caught.value.to_dict()["error"], **expected)
        # 5) 专用取消入口：POST /cancel
        _assert_http_blocked(client.post(f"/api/sales/{sid}/cancel", headers=H), **expected)

        assert _snapshot(db) == before

    def test_多笔有效收款全部列出(self, client, db):
        ctx = _setup_paid_sale(client)
        second = client.post("/api/receipts", json={
            "sale_order_id": ctx["sale_id"], "amount": "50.00",
            "receipt_date": "2026-06-09T00:00:00",
            "receipt_method": "company", "bank_account_id": ctx["bank_id"],
            "description": "虚构第二笔收款",
        }, headers=H)
        assert second.status_code in (200, 201), second.text
        second_id = field(second.json(), "entity_id")

        resp = client.post(f"/api/sales/{ctx['sale_id']}/cancel", headers=H)
        assert resp.status_code == 409, resp.text
        error = resp.json()["error"]
        assert error["code"] == "ORDER_HAS_ACTIVE_CASH_RECORDS"
        assert error["data"]["count"] == 2
        ids = {row["id"] for row in error["data"]["related"]}
        assert ids == {ctx["receipt_id"], second_id}
        assert f"收款 #{ctx['receipt_id']}" in error["message"]
        assert f"收款 #{second_id}" in error["message"]

    def test_先冲销收款再取消回到预期且不重复冲销(self, client, db):
        ctx = _setup_paid_sale(client)
        sid, rid = ctx["sale_id"], ctx["receipt_id"]
        reverse = client.post(f"/api/receipts/{rid}/reverse", headers=H)
        assert reverse.status_code in (200, 201), reverse.text
        after_reverse = _snapshot(db)
        assert len([row for row in after_reverse["receipts"] if row[1] < 0]) == 1

        cancel = client.post(f"/api/sales/{sid}/cancel", headers=H)
        assert cancel.status_code == 200, cancel.text
        final = _snapshot(db)

        # 已冲销的收款不被取消流程重复冲销
        assert final["receipts"] == after_reverse["receipts"]
        assert len([row for row in final["receipts"] if row[1] < 0]) == 1
        assert sum(1 for st, rev, _ in final["journal"] if st == "receipt" and rev) == 1
        assert sum(1 for st, rev, _ in final["journal"] if st == "sale_order" and rev) == 1
        assert final["sales"] == [(sid, OrderStatus.CANCELLED, "unpaid")]
        assert final["stock"] == [(200, Decimal("10000.00"))]
        assert final["bank"] == [Decimal("1000.00")]
        assert final["net"] == {
            "1002": Decimal("1000.00"),
            "1405": Decimal("10000.00"),
            "3001": Decimal("-11000.00"),
        }
        assert final["stock_moves"] > 0
        bs = client.get("/api/financial-reports/balance-sheet?date=2026-12-31", headers=H)
        assert bs.status_code == 200, bs.text
        body = bs.json()
        assert body["balanced"] is True
        assert Decimal(str(body["monetary_funds"])) == Decimal("1000.00")
        assert Decimal(str(body["inventory"])) == Decimal("10000.00")
        assert Decimal(str(body["accounts_receivable"])) == 0

    def test_发票挂联收款同样拦截取消(self, client, db):
        product_id, _ = api_create_product(client, H, track_inventory=False)
        customer_id, _ = api_create_customer(client, H)
        name = client.get(f"/api/customers/{customer_id}", headers=H).json()["name"]
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=1, unit_price="100.00",
            tax_rate=0, business_date="2026-07-10",
            counterparty_name=name, buyer_name=name,
        )
        invoice = db.query(models.Invoice).filter(
            models.Invoice.related_order_type == "sale_order",
            models.Invoice.related_order_id == order_id,
            models.Invoice.direction == "out",
        ).first()
        assert invoice is not None
        bank_id, _ = api_create_bank_account(client, H)
        receipt = client.post("/api/receipts", json={
            "receipt_type": "sale", "related_entity_type": "invoice",
            "related_entity_id": invoice.id, "amount": "100.00",
            "receipt_date": "2026-07-20T00:00:00", "receipt_method": "company",
            "bank_account_id": bank_id, "description": "挂票收款",
        }, headers=H)
        assert receipt.status_code in (200, 201), receipt.text
        receipt_id = field(receipt.json(), "entity_id")

        resp = client.post(f"/api/sales/{order_id}/cancel", headers=H)
        _assert_http_blocked(
            resp, kind_label="收款", related_id=receipt_id, amount="100.00",
            ui_entry="资金流水页 → 收款记录 → 冲销", mcp_tool="reverse_receipt",
        )

    def test_无收款销售单正常取消(self, client, db):
        product_id, _ = api_create_product(client, H)
        _seed_opening(client, product_id=product_id, quantity=10, unit_cost="50.00")
        customer_id, _ = api_create_customer(client, H)
        created = client.post("/api/sales/no-invoice", json={
            "business_date": "2026-06-05", "payment_status": "unpaid",
            "customer_id": customer_id,
            "items": [{"product_id": product_id, "quantity": 2, "gross_unit_price": "101.00"}],
            "idempotency_key": uuid.uuid4().hex,
        }, headers=H)
        assert created.status_code == 200, created.text
        sale_id = created.json()["data"]["sale_id"]
        resp = client.post(f"/api/sales/{sale_id}/cancel", headers=H)
        assert resp.status_code == 200, resp.text
        db.expire_all()
        assert db.get(models.SaleOrder, sale_id).status == OrderStatus.CANCELLED


class TestPurchaseCancelGuard:
    def test_专用取消入口被拒且原记录不变(self, client, db):
        ctx = _setup_paid_purchase(client)
        before = _snapshot(db)
        resp = client.post(f"/api/purchases/{ctx['purchase_id']}/cancel", headers=H)
        _assert_http_blocked(
            resp, kind_label="付款", related_id=ctx["payment_id"], amount="100.00",
            ui_entry="资金流水页 → 付款记录 → 冲销", mcp_tool="reverse_payment",
        )
        assert _snapshot(db) == before

    def test_五个入口对采购单给出同一拒绝错误(self, client, db, mcp):
        ctx = _setup_paid_purchase(client)
        pid, pay_id = ctx["purchase_id"], ctx["payment_id"]
        before = _snapshot(db)
        expected = dict(
            kind_label="付款", related_id=pay_id, amount="100.00",
            ui_entry="资金流水页 → 付款记录 → 冲销", mcp_tool="reverse_payment",
        )

        # 1) 网页：PUT 状态
        _assert_http_blocked(
            client.put(f"/api/purchases/{pid}", headers=H, json={"status": "cancelled"}), **expected)
        # 2) 助手：MCP cancel_purchase_order
        with pytest.raises(BusinessError) as caught:
            mcp.cancel_purchase_order({"order_id": pid})
        assert caught.value.code is ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        _assert_error_payload(caught.value.to_dict()["error"], **expected)
        # 3) 批量入口：items=[] 整单作废 + items 非空同时改状态取消
        _assert_http_blocked(
            client.put(f"/api/purchases/{pid}", headers=H, json={"items": []}), **expected)
        _assert_http_blocked(
            client.put(f"/api/purchases/{pid}", headers=H, json={
                "items": [{"product_id": ctx["product_id"], "quantity": 2,
                           "unit_price": "50.00", "tax_rate": "0"}],
                "status": "cancelled",
            }), **expected)
        # 4) 普通修改状态：直接派发 UpdateOrderFields
        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=get_account_id(), operator="user",
                order_id=pid, status="cancelled",
            ), db)
        assert caught.value.code is ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        _assert_error_payload(caught.value.to_dict()["error"], **expected)
        # 5) 专用取消入口：POST /cancel
        _assert_http_blocked(client.post(f"/api/purchases/{pid}/cancel", headers=H), **expected)

        assert _snapshot(db) == before

    def test_先冲销付款再取消回到预期且不重复冲销(self, client, db):
        ctx = _setup_paid_purchase(client)
        pid, pay_id = ctx["purchase_id"], ctx["payment_id"]
        reverse = client.post(f"/api/payments/{pay_id}/reverse", headers=H)
        assert reverse.status_code in (200, 201), reverse.text
        after_reverse = _snapshot(db)
        assert len([row for row in after_reverse["payments"] if row[1] < 0]) == 1

        cancel = client.post(f"/api/purchases/{pid}/cancel", headers=H)
        assert cancel.status_code == 200, cancel.text
        final = _snapshot(db)

        assert final["payments"] == after_reverse["payments"]
        assert len([row for row in final["payments"] if row[1] < 0]) == 1
        assert sum(1 for st, rev, _ in final["journal"] if st == "payment" and rev) == 1
        assert sum(1 for st, rev, _ in final["journal"] if st == "purchase_order" and rev) == 1
        assert final["purchases"] == [(pid, OrderStatus.CANCELLED, "unpaid")]
        assert final["stock"] == [(0, Decimal("0.00"))]
        assert final["bank"] == [Decimal("1000.00")]
        assert final["net"] == {
            "1002": Decimal("1000.00"),
            "3001": Decimal("-1000.00"),
        }
        bs = client.get("/api/financial-reports/balance-sheet?date=2026-12-31", headers=H)
        assert bs.status_code == 200, bs.text
        body = bs.json()
        assert body["balanced"] is True
        assert Decimal(str(body["monetary_funds"])) == Decimal("1000.00")
        assert Decimal(str(body["inventory"])) == 0
        assert Decimal(str(body["accounts_payable"])) == 0

    def test_无付款采购单正常取消(self, client, db):
        _seed_opening(client)
        supplier_id, _ = api_create_supplier(client, H)
        product_id, _ = api_create_product(client, H)
        created = client.post("/api/purchases/no-invoice", json={
            "supplier_id": supplier_id, "business_date": "2026-06-01",
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
            "idempotency_key": f"seed-{_tag()}",
            "evidence": "虚构签收单 2026-06-01",
        }, headers=H)
        assert created.status_code == 200, created.text
        purchase_id = created.json()["data"]["purchase_id"]
        resp = client.post(f"/api/purchases/{purchase_id}/cancel", headers=H)
        assert resp.status_code == 200, resp.text
        db.expire_all()
        assert db.get(models.PurchaseOrder, purchase_id).status == OrderStatus.CANCELLED
