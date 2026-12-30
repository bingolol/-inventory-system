"""#466 取消拦截：已有有效退货的销售/采购单不得整单取消。

验收口径：
- 销售 200 件、卖 2 退 1 后整单取消被拒：库存保持 199、应收保持 101；
- 采购第一单 2 件、第二单 5 件，第一单退 1 后整单取消被拒：库存保持 6 件；
- 分批退货与全退都有结论：部分退按部分退拒绝，全部退完按全退拒绝；
- 五入口（网页 PUT 状态、助手 MCP、批量 items 路径、普通改状态、专用 /cancel）同一拒绝；
- 拒绝前后原业务状态、库存、往来、凭证、退货记录完全不变；
- 红字发票实物退货（按行冲回）后同样拦截整单取消；
- 无退货的正常单据取消不受影响。
"""
import uuid
from decimal import Decimal

import pytest

import models
from commands.base import dispatch
from commands.orders import UpdateOrderFields
from errors import BusinessError, ErrorCode
from factories import (
    api_create_customer,
    api_create_product,
    api_create_sale,
    api_create_supplier,
)
from helpers import get_account_id, make_headers
from models_finance import AccountMove, LedgerAccount

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    """每个用例从干净账本开始，退货单号与库存互不干扰。"""
    yield


def _buy(client, product_id, supplier_id, quantity, unit_price="50.00", date="2026-06-01"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": date,
        "payment_method": "company", "payment_status": "unpaid",
        "purpose": "resale", "evidence": "虚构签收单",
        "idempotency_key": uuid.uuid4().hex,
        "items": [{"product_id": product_id, "quantity": quantity, "unit_price": unit_price}],
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _sell(client, product_id, customer_id, quantity, price="101.00", date="2026-06-05"):
    resp = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id, "business_date": date,
        "payment_status": "unpaid", "idempotency_key": uuid.uuid4().hex,
        "items": [{"product_id": product_id, "quantity": quantity, "gross_unit_price": price}],
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["sale_id"]


def _return_sale(client, order_id, product_id, quantity, date="2026-06-09"):
    return client.post(f"/api/sales/{order_id}/return", headers=H, json={
        "return_date": date, "reason": "虚构部分退货",
        "items": [{"product_id": product_id, "quantity": quantity}],
    })


def _return_purchase(client, order_id, product_id, quantity, date="2026-06-09"):
    return client.post(f"/api/purchases/{order_id}/return", headers=H, json={
        "return_date": date, "reason": "虚构部分退货",
        "items": [{"product_id": product_id, "quantity": quantity}],
    })


def _ar(client, customer_id):
    resp = client.get(f"/api/finance/receivable/partner/{customer_id}",
                      params={"partner_type": "customer", "as_of_date": "2026-12-31"},
                      headers=H)
    assert resp.status_code == 200, resp.text
    return Decimal(str(resp.json()["balance"]))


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
        "stock": [(row.quantity_l4, Decimal(str(row.total_value_l4)))
                  for row in db.query(models.Inventory).order_by(models.Inventory.id)],
        "journal": [(move.source_type, bool(move.is_reversal), move.source_id) for move in moves],
        "net": {code: value for code, value in balances.items() if value != 0},
        "sales": [(row.id, row.status, row.payment_status)
                  for row in db.query(models.SaleOrder).order_by(models.SaleOrder.id)],
        "purchases": [(row.id, row.status, row.payment_status)
                      for row in db.query(models.PurchaseOrder).order_by(models.PurchaseOrder.id)],
        "stock_moves": db.query(models.StockMove).count(),
        "sale_returns": db.query(models.SaleReturn).count(),
        "purchase_returns": db.query(models.PurchaseReturn).count(),
        "return_allocations": db.query(models.ReturnAllocation).count(),
        "invoices": [(row.id, bool(row.is_reversed))
                     for row in db.query(models.Invoice).order_by(models.Invoice.id)],
    }


def _seed_sale_with_return(client):
    """200 件 @50 入库 → 卖 2 件 @101 → 退 1 件：库存 199，应收 101。"""
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    _buy(client, product_id, supplier_id, 200)
    customer_id, _ = api_create_customer(client, H)
    sale_id = _sell(client, product_id, customer_id, 2)
    resp = _return_sale(client, sale_id, product_id, 1)
    assert resp.status_code == 200, resp.text
    return {"sale_id": sale_id, "product_id": product_id, "customer_id": customer_id}


def _seed_purchase_with_return(client):
    """第一单 2 件 @50、第二单 5 件 @50；第一单退 1 件：库存 6，应付 300。"""
    product_id, _ = api_create_product(client, H)
    supplier_id, _ = api_create_supplier(client, H)
    first_id = _buy(client, product_id, supplier_id, 2)
    _buy(client, product_id, supplier_id, 5)
    resp = _return_purchase(client, first_id, product_id, 1)
    assert resp.status_code == 200, resp.text
    return {"purchase_id": first_id, "product_id": product_id, "supplier_id": supplier_id}


def _assert_error(resp, code, **data_checks):
    assert resp.status_code == 409, resp.text
    error = resp.json()["error"]
    assert error["code"] == code
    for key, value in data_checks.items():
        assert error["data"][key] == value, (key, error["data"])
    return error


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


class TestSaleCancelWithReturns:
    def test_partial_return_cancel_rejected_keeps_199_and_ar_101(self, client, db):
        ctx = _seed_sale_with_return(client)
        sid = ctx["sale_id"]
        sale_return = db.query(models.SaleReturn).filter_by(original_order_id=sid).one()
        before = _snapshot(db)
        assert _ar(client, ctx["customer_id"]) == Decimal("101.00")

        resp = client.post(f"/api/sales/{sid}/cancel", headers=H)
        error = _assert_error(
            resp, "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
            returned_quantity=1, remaining_quantity=1, original_quantity=2,
            mcp_tool="return_sale_order",
        )
        message = error["message"]
        assert sale_return.return_no in message
        assert "已退 1 件" in message and "未退 1 件" in message and "原单 2 件" in message
        assert "退货流程" in message and "return_sale_order" in message
        returns = error["data"]["returns"]
        assert returns[0]["kind"] == "sale_return"
        assert returns[0]["id"] == sale_return.id
        assert returns[0]["quantity"] == 1

        assert _snapshot(db) == before
        db.expire_all()
        stock = db.query(models.Inventory).one()
        assert (stock.quantity_l4, Decimal(str(stock.total_value_l4))) == (199, Decimal("9950.00"))
        assert _ar(client, ctx["customer_id"]) == Decimal("101.00")

    def test_five_entries_all_reject_with_same_error(self, client, db, mcp):
        ctx = _seed_sale_with_return(client)
        sid, pid = ctx["sale_id"], ctx["product_id"]
        before = _snapshot(db)

        # 1) 网页：PUT 状态
        _assert_error(client.put(f"/api/sales/{sid}", headers=H, json={"status": "cancelled"}),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=sid)
        # 2) 助手：MCP cancel_sale_order
        with pytest.raises(BusinessError) as caught:
            mcp.cancel_sale_order({"order_id": sid})
        assert caught.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert caught.value.data["order_id"] == sid
        # 3) 批量入口：items=[] 整单作废 + items 非空同时改状态取消
        _assert_error(client.put(f"/api/sales/{sid}", headers=H, json={"items": []}),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=sid)
        _assert_error(client.put(f"/api/sales/{sid}", headers=H, json={
            "items": [{"product_id": pid, "quantity": 2, "gross_unit_price": "101.00"}],
            "status": "cancelled",
        }), "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=sid)
        # 4) 普通修改状态：直接派发 UpdateOrderFields
        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateOrderFields(
                order_type="sale", account_id=get_account_id(), operator="user",
                order_id=sid, status="cancelled",
            ), db)
        assert caught.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        # 5) 专用取消入口：POST /cancel
        _assert_error(client.post(f"/api/sales/{sid}/cancel", headers=H),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=sid)

        assert _snapshot(db) == before

    def test_batch_returns_and_full_return_have_conclusions(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H)
        _buy(client, product_id, supplier_id, 200)
        customer_id, _ = api_create_customer(client, H)
        sale_id = _sell(client, product_id, customer_id, 3)
        assert _ar(client, customer_id) == Decimal("303.00")

        for returned, remaining in [(1, 2), (2, 1)]:
            resp = _return_sale(client, sale_id, product_id, 1)
            assert resp.status_code == 200, resp.text
            before = _snapshot(db)
            error = _assert_error(
                client.post(f"/api/sales/{sale_id}/cancel", headers=H),
                "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
                returned_quantity=returned, remaining_quantity=remaining, original_quantity=3)
            assert "部分退货" in error["message"]
            assert _snapshot(db) == before

        resp = _return_sale(client, sale_id, product_id, 1)
        assert resp.status_code == 200, resp.text
        before = _snapshot(db)
        error = _assert_error(
            client.post(f"/api/sales/{sale_id}/cancel", headers=H),
            "ORDER_CANCEL_FULLY_RETURNED",
            returned_quantity=3, remaining_quantity=0, original_quantity=3)
        assert "已全部退货" in error["message"]
        assert len(error["data"]["returns"]) == 3
        assert _snapshot(db) == before
        db.expire_all()
        stock = db.query(models.Inventory).one()
        assert (stock.quantity_l4, Decimal(str(stock.total_value_l4))) == (200, Decimal("10000.00"))
        assert _ar(client, customer_id) == Decimal("0")

    def test_service_product_return_blocks_cancel(self, client, db):
        product_id, _ = api_create_product(client, H, track_inventory=False)
        customer_id, _ = api_create_customer(client, H)
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=2,
            unit_price="100.00", tax_rate=0, business_date="2026-06-15")
        before_return = _snapshot(db)
        invalid = _return_sale(client, order_id, product_id, 1, date="2026-06-09")
        assert invalid.status_code == 422, invalid.text
        error = invalid.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["field"] == "return_date"
        assert error["data"]["return_date"] == "2026-06-09"
        assert error["data"]["original_business_date"] == "2026-06-15"
        assert _snapshot(db) == before_return

        resp = _return_sale(client, order_id, product_id, 1, date="2026-06-16")
        assert resp.status_code == 200, resp.text
        assert db.query(models.SaleReturn).count() == before_return["sale_returns"] + 1
        before = _snapshot(db)

        error = _assert_error(
            client.post(f"/api/sales/{order_id}/cancel", headers=H),
            "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
            returned_quantity=1, remaining_quantity=1, original_quantity=2)
        assert error["data"]["returns"][0]["kind"] == "sale_return"
        assert _snapshot(db) == before

    def test_red_invoice_return_blocks_cancel(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H)
        _buy(client, product_id, supplier_id, 100)
        customer_id, _ = api_create_customer(client, H)
        order_id, _ = api_create_sale(
            client, H, product_id, customer_id, qty=5,
            unit_price="100.00", tax_rate=0, business_date="2026-06-15")
        db.expire_all()
        original = db.query(models.Invoice).filter(
            models.Invoice.related_order_type == "sale_order",
            models.Invoice.related_order_id == order_id,
            models.Invoice.is_red_invoice.is_(False),
        ).one()
        item = original.items[0]
        red_no = f"RED-466-{uuid.uuid4().hex[:8].upper()}"
        red_resp = client.post("/api/invoices/quick", headers=H, json={
            "certification_status": "n_a",
            "invoice_no": red_no,
            "direction": "out", "invoice_type": original.invoice_type,
            "amount_with_tax": "-200.00", "amount_without_tax": "-200.00",
            "tax_rate": None, "tax_amount": "0.00",
            "counterparty_name": original.counterparty_name,
            "seller_name": original.seller_name or "",
            "buyer_name": original.buyer_name or "",
            "issue_date": "2026-06-20", "is_red_invoice": True,
            "related_original_invoice_id": original.id,
            "change_type": "return", "change_date": "2026-06-20",
            "items": [{
                "product_id": product_id, "quantity": 2,
                "unit_price": str(item.unit_price_l1), "tax_rate": str(item.tax_rate_l1),
                "amount_without_tax": "-200.00", "tax_amount": "0.00",
                "amount_with_tax": "-200.00", "original_invoice_item_id": item.id,
            }],
        })
        assert red_resp.status_code == 200, red_resp.text
        red_id = red_resp.json()["data"]["id"]
        reverse = client.post(f"/api/invoices/{original.id}/reverse", headers=H,
                              json={"red_invoice_id": red_id, "reason": "实物退货"})
        assert reverse.status_code == 200, reverse.text

        before = _snapshot(db)
        error = _assert_error(
            client.post(f"/api/sales/{order_id}/cancel", headers=H),
            "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
            returned_quantity=2, remaining_quantity=3, original_quantity=5)
        record = error["data"]["returns"][0]
        assert record["kind"] == "invoice"
        assert record["id"] == red_id
        assert record["no"] == red_no
        assert record["quantity"] == 2
        assert "红字发票" in error["message"]
        db.expire_all()
        red_invoice = db.get(models.Invoice, red_id)
        # 日期取红冲实际记账日期（booked_date_l1），不换用开票日期顶替
        assert record["date"] == red_invoice.booked_date_l1.strftime("%Y-%m-%d")
        assert record.get("missing") is not True
        assert _snapshot(db) == before

    def test_红字发票缺失时落显式缺口不输出空单号(self, db):
        from services.order_cancel_guard import _return_records, _return_record_text

        class _Alloc:
            return_type = "invoice"
            return_id = 999999
            quantity = 2

        records = _return_records(db, get_account_id(), "sale", [], [_Alloc()], [])
        assert records[0]["kind"] == "invoice"
        assert records[0]["no"] is None
        assert records[0]["missing"] is True
        assert "红字发票 #999999" in records[0]["missing_reason"]
        assert records[0]["date"] is None
        text = _return_record_text(records[0])
        assert "（缺失）" in text and "日期未知" in text


class TestPurchaseCancelWithReturns:
    def test_partial_return_cancel_rejected_keeps_stock_6(self, client, db):
        ctx = _seed_purchase_with_return(client)
        pid = ctx["purchase_id"]
        purchase_return = db.query(models.PurchaseReturn).filter_by(original_order_id=pid).one()
        before = _snapshot(db)
        assert before["stock"] == [(6, Decimal("300.00"))]
        assert before["net"].get("2202") == Decimal("-300.00")

        resp = client.post(f"/api/purchases/{pid}/cancel", headers=H)
        error = _assert_error(
            resp, "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
            returned_quantity=1, remaining_quantity=1, original_quantity=2,
            mcp_tool="return_purchase_order",
        )
        message = error["message"]
        assert purchase_return.return_no in message
        assert "已退 1 件" in message and "未退 1 件" in message and "原单 2 件" in message
        assert "退货流程" in message and "return_purchase_order" in message
        returns = error["data"]["returns"]
        assert returns[0]["kind"] == "purchase_return"
        assert returns[0]["id"] == purchase_return.id
        assert returns[0]["quantity"] == 1

        assert _snapshot(db) == before
        assert before["stock"] == [(6, Decimal("300.00"))]

    def test_five_entries_all_reject_with_same_error(self, client, db, mcp):
        ctx = _seed_purchase_with_return(client)
        pid, product_id = ctx["purchase_id"], ctx["product_id"]
        before = _snapshot(db)

        # 1) 网页：PUT 状态
        _assert_error(client.put(f"/api/purchases/{pid}", headers=H, json={"status": "cancelled"}),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=pid)
        # 2) 助手：MCP cancel_purchase_order
        with pytest.raises(BusinessError) as caught:
            mcp.cancel_purchase_order({"order_id": pid})
        assert caught.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert caught.value.data["order_id"] == pid
        # 3) 批量入口：items=[] 整单作废 + items 非空同时改状态取消
        _assert_error(client.put(f"/api/purchases/{pid}", headers=H, json={"items": []}),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=pid)
        _assert_error(client.put(f"/api/purchases/{pid}", headers=H, json={
            "items": [{"product_id": product_id, "quantity": 2,
                       "unit_price": "50.00", "tax_rate": "0"}],
            "status": "cancelled",
        }), "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=pid)
        # 4) 普通修改状态：直接派发 UpdateOrderFields
        with pytest.raises(BusinessError) as caught:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=get_account_id(), operator="user",
                order_id=pid, status="cancelled",
            ), db)
        assert caught.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        # 5) 专用取消入口：POST /cancel
        _assert_error(client.post(f"/api/purchases/{pid}/cancel", headers=H),
                      "ORDER_CANCEL_HAS_PARTIAL_RETURNS", order_id=pid)

        assert _snapshot(db) == before

    def test_batch_returns_and_full_return_have_conclusions(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H)
        purchase_id = _buy(client, product_id, supplier_id, 2)
        assert _snapshot(db)["stock"] == [(2, Decimal("100.00"))]

        resp = _return_purchase(client, purchase_id, product_id, 1)
        assert resp.status_code == 200, resp.text
        before = _snapshot(db)
        error = _assert_error(
            client.post(f"/api/purchases/{purchase_id}/cancel", headers=H),
            "ORDER_CANCEL_HAS_PARTIAL_RETURNS",
            returned_quantity=1, remaining_quantity=1, original_quantity=2)
        assert "部分退货" in error["message"]
        assert _snapshot(db) == before

        resp = _return_purchase(client, purchase_id, product_id, 1)
        assert resp.status_code == 200, resp.text
        before = _snapshot(db)
        error = _assert_error(
            client.post(f"/api/purchases/{purchase_id}/cancel", headers=H),
            "ORDER_CANCEL_FULLY_RETURNED",
            returned_quantity=2, remaining_quantity=0, original_quantity=2)
        assert "已全部退货" in error["message"]
        assert _snapshot(db) == before
        assert before["stock"] == [(0, Decimal("0.00"))]
        assert "2202" not in before["net"]


class TestCancelWithoutReturnsStillWorks:
    def test_sale_and_purchase_without_returns_cancel_ok(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H)
        purchase_id = _buy(client, product_id, supplier_id, 5)
        customer_id, _ = api_create_customer(client, H)
        sale_id = _sell(client, product_id, customer_id, 2)

        sale_cancel = client.post(f"/api/sales/{sale_id}/cancel", headers=H)
        assert sale_cancel.status_code == 200, sale_cancel.text
        db.expire_all()
        assert db.get(models.SaleOrder, sale_id).status == "cancelled"

        purchase_cancel = client.post(f"/api/purchases/{purchase_id}/cancel", headers=H)
        assert purchase_cancel.status_code == 200, purchase_cancel.text
        db.expire_all()
        assert db.get(models.PurchaseOrder, purchase_id).status == "cancelled"
