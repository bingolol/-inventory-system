"""集成测试：采购单 API (routers/purchases.py)"""
import uuid
from decimal import Decimal
from helpers import get_account_id, get_entity_id, extract_data, field
from factories import api_create_product, api_create_supplier

from helpers import make_headers

HEADERS = make_headers()


_PUR_INV_COUNTER = 0


def _next_purchase_inv_no():
    """生成唯一进项发票号（进程内计数器 + uuid，避免冲突）"""
    global _PUR_INV_COUNTER
    _PUR_INV_COUNTER += 1
    return f"INV-IN-{uuid.uuid4().hex[:8]}-{_PUR_INV_COUNTER}"


def _create_purchase_via_invoice(client, headers, supplier_name, product_id,
                                 qty, unit_price, tax_rate, business_date="2026-06-01"):
    """通过 POST /api/invoices/quick (direction=in, purchase_order_action=auto_create)
    创建发票驱动自动生成采购单，返回采购单 ID。

    unit_price 视为不含税单价，据此计算 tax_amount / amount_with_tax。
    """
    unit_price_d = Decimal(str(unit_price))
    tax_rate_d = Decimal(str(tax_rate))
    amount_without_tax = (unit_price_d * qty).quantize(Decimal("0.01"))
    tax_amount = (amount_without_tax * tax_rate_d).quantize(Decimal("0.01"))
    amount_with_tax = (amount_without_tax + tax_amount).quantize(Decimal("0.01"))

    resp = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": _next_purchase_inv_no(),
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": str(amount_with_tax),
        "tax_amount": str(tax_amount),
        "tax_rate": str(tax_rate_d),
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "本公司",
        "issue_date": business_date,
        "business_date": business_date,
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price_d), "tax_rate": str(tax_rate_d)}],
        "purchase_order_action": "auto_create",
        "payment_method": "company",
    }, headers=headers)
    assert resp.status_code in (200, 201), f"通过发票创建采购单失败: {resp.text}"
    data = extract_data(resp.json())
    purchase_id = data.get("related_order_id")
    assert purchase_id is not None, f"发票未生成采购单: {resp.text}"
    return purchase_id, resp.json()


def _supplier_name(sjson):
    """从 api_create_supplier 返回的响应中提取供应商名称"""
    data = extract_data(sjson)
    return data.get("name") if isinstance(data, dict) else "测试供应商"


class TestListPurchases:
    def test_list_default(self, client):
        resp = client.get("/api/purchases", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()
        assert "total" in data
        assert "items" in data

    def test_list_with_filters(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        purchase_id, _ = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=3, unit_price=10, tax_rate=0.13)
        resp = client.get("/api/purchases?status=completed&start_date=2026-01-01&end_date=2026-12-31", headers=HEADERS)
        assert resp.status_code == 200
        # 过滤效果断言（#122）：新建的 completed 单必须命中
        item_ids = {item["id"] for item in resp.json()["items"]}
        assert purchase_id in item_ids

    def test_list_pagination(self, client):
        """分页必须真切：page_size=2 时每页正好 2 条、两页不重叠、total 与全量条数一致。"""
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        for _ in range(3):
            _create_purchase_via_invoice(
                client, HEADERS, _supplier_name(sjson), pid, qty=1, unit_price=10,
                tax_rate=0.13)

        # 全量口径：分页的 total 必须等于不带分页时拿到的条数
        all_items = client.get("/api/purchases?page_size=1000", headers=HEADERS).json()
        total = all_items["total"]
        assert total == len(all_items["items"]), all_items
        assert total >= 3, all_items

        first = client.get("/api/purchases?page=1&page_size=2", headers=HEADERS)
        assert first.status_code == 200
        body = first.json()
        assert body["total"] == total, body
        assert len(body["items"]) == 2, body

        second = client.get("/api/purchases?page=2&page_size=2", headers=HEADERS)
        assert second.status_code == 200
        second_ids = {item["id"] for item in second.json()["items"]}
        first_ids = {item["id"] for item in body["items"]}
        # 第二页不得与第一页重叠（分页偏移真的生效）
        assert second_ids.isdisjoint(first_ids), (first_ids, second_ids)
        # 两页合计必须正好是全量前 4 条（顺序稳定，不重不漏）
        assert first_ids | second_ids == {item["id"] for item in all_items["items"][:4]}


class TestGetPurchase:
    def test_get_not_found(self, client):
        resp = client.get("/api/purchases/99999", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "ORDER_NOT_FOUND", resp.text

    def test_get_created_purchase(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        purchase_id, _ = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=5, unit_price=10, tax_rate=0.13)
        resp2 = client.get(f"/api/purchases/{purchase_id}", headers=HEADERS)
        assert resp2.status_code == 200
        # 详情与创建参数比对（#122）：价税合计 56.50（50 + 6.50，采购单 L1 含税口径）
        data = resp2.json()
        assert data["total_price"] == "56.50"
        assert data["supplier_name"] == _supplier_name(sjson)


class TestCreatePurchase:
    def test_create_success(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        _, resp_json = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=3, unit_price=15, tax_rate=0.13)
        data = extract_data(resp_json)
        # 自 transaction/test_采购全流程.py 收敛而来的强断言（R-1 合并保留并集）
        assert data["related_order_type"] == "purchase_order"
        assert get_entity_id(resp_json) is not None


class TestUpdatePurchase:
    def test_update_status_to_cancelled(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        purchase_id, _ = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=2, unit_price=10, tax_rate=0.13)
        resp2 = client.put(f"/api/purchases/{purchase_id}", json={"status": "cancelled"}, headers=HEADERS)
        assert resp2.status_code == 200
        # 状态生效回读（#122）
        assert client.get(f"/api/purchases/{purchase_id}", headers=HEADERS).json()["status"] == "cancelled"

    def test_update_not_found(self, client):
        resp = client.put("/api/purchases/99999", json={"notes": "测试"}, headers=HEADERS)
        assert resp.status_code == 404, resp.text
        assert field(resp.json(), "error", "code") == "ORDER_NOT_FOUND", resp.text


class TestCancelPurchase:
    def test_cancel_not_found(self, client):
        resp = client.post("/api/purchases/99999/cancel", headers=HEADERS)
        assert resp.status_code == 404, resp.text
        assert field(resp.json(), "error", "code") == "ORDER_NOT_FOUND", resp.text

    def test_cancel_success(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        purchase_id, _ = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=1, unit_price=10, tax_rate=0.13)
        resp2 = client.post(f"/api/purchases/{purchase_id}/cancel", headers=HEADERS)
        assert resp2.status_code == 200
        # 状态生效回读（#122）
        assert client.get(f"/api/purchases/{purchase_id}", headers=HEADERS).json()["status"] == "cancelled"


class TestDeletePurchase:
    def test_delete_not_found(self, client):
        resp = client.delete("/api/purchases/99999", headers=HEADERS)
        assert resp.status_code == 404 and "ORDER_NOT_FOUND" in resp.text

    def test_delete_with_items_blocked(self, client):
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        purchase_id, _ = _create_purchase_via_invoice(
            client, HEADERS, _supplier_name(sjson), pid, qty=1, unit_price=10, tax_rate=0.13)
        resp2 = client.delete(f"/api/purchases/{purchase_id}", headers=HEADERS)
        assert resp2.status_code == 403


def _create_sale_via_invoice(client, product_id, qty, unit_price, tax_rate=0):
    """销项发票自动生成销售单（同 factories.api_create_sale 的造数口径）"""
    from factories import api_create_sale
    sale_id, _ = api_create_sale(client, HEADERS, product_id, customer_id=None,
                                 qty=qty, unit_price=unit_price, tax_rate=tax_rate)
    return sale_id


def _error_body(resp):
    """409 错误体可能被 AI Gateway 包进 entity 信封（同 test_legal_value_messages 口径）"""
    payload = resp.json()
    if "error" in payload:
        return payload["error"]
    entity = payload.get("entity") or {}
    assert "error" in entity, f"错误响应结构变化：{payload}"
    return entity["error"]


class TestCancelCostPoolGuard:
    """整单取消的库存价值穿底守卫（PURCHASE_CANCEL_COST_POOL_INSUFFICIENT）

    库存池被销售出库按移动加权消耗后，取消采购按原流水成本冲回会把
    Inventory.total_value_l4 冲成负数；守卫在库存事件处理器里拒绝，
    unit_of_work 整体回滚：单据状态不变、无冲红库存流水、无冲红凭证。
    场景（数量守卫放行、价值穿底）：A 单 5@10 + B 单 5@2 → 池 60 →
    销售 5 件按均价 6 出库 → 池 qty 5 / value 30 → 取消 A 需冲回 50。
    """

    def _pool(self, db, product_id):
        from models import Inventory
        return db.query(Inventory).filter(
            Inventory.account_id == get_account_id(),
            Inventory.product_id == product_id,
        ).first()

    def test_cancel_rejected_and_rolls_back(self, client, db):
        from models import AccountMove, StockMove

        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        supplier_name = _supplier_name(sjson)
        purchase_a, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=10, tax_rate=0)
        purchase_b, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=2, tax_rate=0)
        sale_id = _create_sale_via_invoice(client, pid, qty=5, unit_price=6)

        pool = self._pool(db, pid)
        assert pool.quantity_l4 == 5, pool.quantity_l4
        assert Decimal(str(pool.total_value_l4)) == Decimal("30.00"), pool.total_value_l4

        resp = client.post(f"/api/purchases/{purchase_a}/cancel", headers=HEADERS)
        assert resp.status_code == 409, resp.text
        error = _error_body(resp)
        assert error["code"] == "PURCHASE_CANCEL_COST_POOL_INSUFFICIENT", error
        # 文案要素：商品名、当前库存价值、需冲回金额、指引
        detail = error["data"]
        assert detail["current_value"] == 30.0, detail
        assert detail["reversal_amount"] == 50.0, detail
        assert "30.00" in error["message"] and "50.00" in error["message"], error["message"]
        assert "红冲" in error["message"], error["message"]

        # 回滚钉子：单据状态不变、无冲红库存流水、无冲红凭证、库存价值未被改写
        assert client.get(f"/api/purchases/{purchase_a}", headers=HEADERS).json()["status"] == "completed"
        assert db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == purchase_a,
        ).count() == 0
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == purchase_a,
            AccountMove.is_reversal == True,  # noqa: E712
        ).count() == 0
        db.expire_all()
        pool = self._pool(db, pid)
        assert Decimal(str(pool.total_value_l4)) == Decimal("30.00"), pool.total_value_l4
        assert pool.quantity_l4 == 5, pool.quantity_l4

    def test_cancel_succeeds_after_sale_reversed(self, client, db):
        """先取消消耗池子的销售单，取消采购即恢复放行（守卫不堵合法路径）"""
        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        supplier_name = _supplier_name(sjson)
        purchase_a, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=10, tax_rate=0)
        purchase_b, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=2, tax_rate=0)
        sale_id = _create_sale_via_invoice(client, pid, qty=5, unit_price=6)

        # 池子被消耗：取消采购被守卫拦下
        resp = client.post(f"/api/purchases/{purchase_a}/cancel", headers=HEADERS)
        assert resp.status_code == 409, resp.text

        # 红冲相关销售单 → 池子补回 qty 10 / value 60
        resp = client.post(f"/api/sales/{sale_id}/cancel", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        pool = self._pool(db, pid)
        assert pool.quantity_l4 == 10, pool.quantity_l4
        assert Decimal(str(pool.total_value_l4)) == Decimal("60.00"), pool.total_value_l4

        # 取消采购放行：按原成本冲回后价值仍非负
        resp = client.post(f"/api/purchases/{purchase_a}/cancel", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert client.get(f"/api/purchases/{purchase_a}", headers=HEADERS).json()["status"] == "cancelled"
        db.expire_all()
        pool = self._pool(db, pid)
        assert pool.quantity_l4 == 5, pool.quantity_l4
        assert Decimal(str(pool.total_value_l4)) == Decimal("10.00"), pool.total_value_l4

    def test_cancel_rejects_one_cent_residual_when_inventory_would_empty(self, client, db):
        """一分比较容差不是过账许可：库存清零时必须价值一起归零。

        A 单 1@10.00 + B 单 1@9.99，卖 1 件实际结转成本 10.00。
        剩 1 件、价值 9.99，按原成本冲回 A 将使库存 0 件、账面 -0.01；
        取消与实际退货均拒绝，本次所有业务表原样保留。"""
        from models import (
            AccountMove, AccountMoveLine, BankAccount, BankTransaction, CashFlowTransaction,
            Inventory, Invoice, InvoiceItem, Payment, PurchaseItem, PurchaseOrder, PurchaseReturn,
            Receipt, ReturnAllocation, SaleItem, SaleOrder, SaleReturn, StockMove,
        )

        _, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        supplier_name = _supplier_name(sjson)
        purchase_a, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=1, unit_price=10, tax_rate=0)
        purchase_b, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=1, unit_price=9.99, tax_rate=0)
        sale_id = _create_sale_via_invoice(client, pid, qty=1, unit_price=12)

        # 比较业务表所有字段而不是只看行数；拒绝审计日志不属于业务过账。
        def snapshot():
            db.expire_all()
            return {
                model.__tablename__: db.execute(model.__table__.select().order_by(model.__table__.c.id)).all()
                for model in (
                    Inventory, StockMove, AccountMove, AccountMoveLine, PurchaseOrder, PurchaseItem,
                    SaleOrder, SaleItem, Invoice, InvoiceItem, PurchaseReturn, SaleReturn,
                    ReturnAllocation, Payment, Receipt, BankAccount, BankTransaction, CashFlowTransaction,
                )
            }

        db.expire_all()
        pool = self._pool(db, pid)
        assert pool.quantity_l4 == 1
        assert Decimal(str(pool.total_value_l4)) == Decimal("9.99")
        sale_move = db.query(StockMove).filter_by(product_id=pid, source_type="sale_order", source_id=sale_id).one()
        assert Decimal(str(sale_move.total_cost_l2)) == Decimal("10.00")
        before = snapshot()

        cancel = client.post(f"/api/purchases/{purchase_a}/cancel", headers=HEADERS)
        assert cancel.status_code == 422, cancel.text
        error = _error_body(cancel)
        assert error["code"] == "INVENTORY_COST_BASIS_INVALID"
        assert Decimal(str(error["data"]["residual_value"])) == Decimal("-0.01")
        assert snapshot() == before

        returned = client.post(f"/api/purchases/{purchase_a}/return", headers=HEADERS, json={
            "return_date": "2026-06-16", "reason": "合成退货对照",
            "items": [{"product_id": pid, "quantity": 1}],
        })
        assert returned.status_code == 422, returned.text
        error = _error_body(returned)
        assert error["code"] == "INVENTORY_COST_BASIS_INVALID"
        assert Decimal(str(error["data"]["residual_value"])) == Decimal("-0.01")
        assert snapshot() == before

        # 独立的正向动作：合成 B 本身有取消依据，原成本恰好等于池余值；不得吞分。
        cancelled = client.post(f"/api/purchases/{purchase_b}/cancel", headers=HEADERS)
        assert cancelled.status_code == 200, cancelled.text
        db.expire_all()
        pool = self._pool(db, pid)
        assert pool.quantity_l4 == 0
        assert Decimal(str(pool.total_value_l4)) == Decimal("0.00")
        assert db.get(PurchaseOrder, purchase_a).status == "completed"
        assert db.get(SaleOrder, sale_id).status == "completed"
        assert db.get(PurchaseOrder, purchase_b).status == "cancelled"

    def test_put_status_only_cancel_rejected_and_rolls_back(self, client, db):
        """R2b/B-1：PUT 无明细改状态取消同一守卫罩住。

        PUT {"status":"cancelled"} 走 CancelOrder → purchase_order.cancelled
        事件 → R1 的取消池守卫；本用例把「改状态取消也在守卫射程内」钉在
        HTTP 层（与 POST /cancel 同款拒绝与回滚）。
        """
        from models import StockMove

        sid, sjson = api_create_supplier(client, HEADERS)
        pid, _ = api_create_product(client, HEADERS)
        supplier_name = _supplier_name(sjson)
        purchase_a, _ = _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=10, tax_rate=0)
        _create_purchase_via_invoice(
            client, HEADERS, supplier_name, pid, qty=5, unit_price=2, tax_rate=0)
        _create_sale_via_invoice(client, pid, qty=5, unit_price=6)

        resp = client.put(f"/api/purchases/{purchase_a}",
                          json={"status": "cancelled"}, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert _error_body(resp)["code"] == "PURCHASE_CANCEL_COST_POOL_INSUFFICIENT", \
            _error_body(resp)

        # 回滚钉子：单据状态不变、无冲红库存流水
        assert client.get(f"/api/purchases/{purchase_a}", headers=HEADERS).json()["status"] == "completed"
        db.expire_all()
        assert db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == purchase_a,
        ).count() == 0
        pool = self._pool(db, pid)
        assert Decimal(str(pool.total_value_l4)) == Decimal("30.00"), pool.total_value_l4
        assert pool.quantity_l4 == 5, pool.quantity_l4
