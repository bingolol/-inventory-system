"""无票采购后补发票 auto_create 重复入库硬拦截（#316）

口径：无票采购已按含税实付全额入存货成本；事后补开进项发票若选
purchase_order_action=auto_create，且命中疑似同一笔（同账本、同供应商、
同含税合计、同生效业务日期的无票采购单），硬拒绝并提示改用 link_existing
关联原单——不创建发票、不创建采购单、不动库存，不留绕行口。
金额 / 日期 / 供应商任一不同即不命中，合法 auto_create 路径保持可用。

用例统一用税额 0 的普通发票：不含税=含税，入库成本无价税分离歧义。
"""
import uuid
from decimal import Decimal

from errors import ErrorCode
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, PurchaseOrder, StockMove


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


def _supplier(client):
    supplier_id, supplier = api_create_supplier(client, _headers())
    # 响应是 OperationResult 包装：{success, entity_id, data: {name, ...}}
    name = supplier["data"]["name"] if "data" in supplier else supplier["name"]
    return supplier_id, name


def _product(client):
    product_id, _ = api_create_product(client, _headers())
    return product_id


def _post_invoice(client, *, counterparty_name, product_id, unit_price,
                  issue_date="2026-06-01", business_date=None):
    """创建进项发票（0 税、单行 10 件），含税合计 = 10 × unit_price。"""
    amount = (Decimal(unit_price) * 10).quantize(Decimal("0.01"))
    payload = {
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-316-{uuid.uuid4().hex[:8]}",
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": str(amount),
        "tax_amount": "0.00",
        "tax_rate": "0.00",
        "counterparty_name": counterparty_name,
        "seller_name": counterparty_name,
        "buyer_name": "本账本",
        "issue_date": issue_date,
        "business_date": issue_date,
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": unit_price, "tax_rate": "0.00"}],
    }
    if business_date is not None:
        payload["business_date"] = business_date
    return client.post("/api/invoices/quick", json=payload, headers=_headers())


def _inventory(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == product_id,
    ).one()


class TestAutoCreateDuplicateGuard:
    """每个用例独立成类：conftest 的 _reset_db 按 class 重置库，全局计数断言才成立。"""

    def test_same_supplier_amount_date_rejected(self, client, db):
        """四条全中：硬拒绝，发票/采购单/库存/流水全部不动。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]
        db.expire_all()
        move_count = db.query(StockMove).count()

        resp2 = _post_invoice(client, counterparty_name=supplier_name,
                              product_id=product_id, unit_price="100.00")
        assert resp2.status_code == 409, resp2.text
        error = resp2.json()["error"]
        assert error["code"] == ErrorCode.PURCHASE_ORDER_DUPLICATE_NO_INVOICE_MATCH.value
        assert "link_existing" in error["message"], error["message"]
        assert supplier_name in error["message"]
        assert error["ai_instruction"].startswith("STOP_RETRYING")
        assert str(order_id) in error["data"]["matched_order_ids"]
        matched = error["data"]["matched_purchase_orders"]
        assert [m["id"] for m in matched] == [order_id]
        assert matched[0]["order_no"]

        db.expire_all()
        assert db.query(Invoice).count() == 0, "命中拒绝不得创建发票"
        assert db.query(PurchaseOrder).count() == 1, "命中拒绝不得新建采购单"
        inventory = _inventory(db, product_id)
        assert inventory.quantity_l4 == 10
        assert inventory.total_value_l4 == Decimal("1000.00")
        assert db.query(StockMove).count() == move_count, "命中拒绝不得产生库存流水"

class TestAutoCreateDifferentAmount:

    def test_different_amount_auto_creates(self, client, db):
        """金额不同不命中：合法 auto_create 照常建单入库，原单不动。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        original_order_id = resp.json()["data"]["purchase_id"]

        resp2 = _post_invoice(client, counterparty_name=supplier_name,
                              product_id=product_id, unit_price="121.20")
        assert resp2.status_code == 200, resp2.text
        new_order_id = resp2.json()["data"]["related_order_id"]
        assert new_order_id and new_order_id != original_order_id

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2
        assert db.query(Invoice).count() == 1
        original = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == original_order_id).one()
        assert original.total_price_l1 == Decimal("1000.00")
        assert original.source_type == "no_invoice"
        new_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == new_order_id).one()
        assert new_order.total_price_l1 == Decimal("1212.00")
        inventory = _inventory(db, product_id)
        assert inventory.quantity_l4 == 20
        assert inventory.total_value_l4 == Decimal("2212.00")

class TestAutoCreateDifferentDate:

    def test_different_date_auto_creates(self, client, db):
        """日期不同不命中：同供应商同金额也放行，新单落在发票日期。"""
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text

        resp2 = _post_invoice(client, counterparty_name=supplier_name,
                              product_id=product_id, unit_price="100.00",
                              issue_date="2026-06-02")
        assert resp2.status_code == 200, resp2.text
        new_order_id = resp2.json()["data"]["related_order_id"]

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2
        assert db.query(Invoice).count() == 1
        new_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == new_order_id).one()
        assert str(new_order.purchase_date_l1)[:10] == "2026-06-02"

class TestAutoCreateDifferentSupplier:

    def test_different_supplier_auto_creates(self, client, db):
        """供应商不同不命中：同金额同日期也放行，新单挂新供应商。"""
        supplier_id, _ = _supplier(client)
        other_supplier_id, other_supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text

        resp2 = _post_invoice(client, counterparty_name=other_supplier_name,
                              product_id=product_id, unit_price="100.00")
        assert resp2.status_code == 200, resp2.text
        new_order_id = resp2.json()["data"]["related_order_id"]

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2
        assert db.query(Invoice).count() == 1
        new_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == new_order_id).one()
        assert new_order.supplier_id == other_supplier_id

class TestAutoCreateCancelledPurchase:
    """已取消的无票采购（BR-19 冲红+回库存）不占库存，不得拦合法 auto_create。"""

    def test_cancelled_purchase_does_not_block(self, client, db):
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        cancelled_id = resp.json()["data"]["purchase_id"]

        cancelled = client.post(
            f"/api/purchases/{cancelled_id}/cancel", headers=_headers())
        assert cancelled.status_code == 200, cancelled.text
        db.expire_all()
        assert db.query(PurchaseOrder).filter(
            PurchaseOrder.id == cancelled_id).one().status == "cancelled"

        resp2 = _post_invoice(client, counterparty_name=supplier_name,
                              product_id=product_id, unit_price="100.00")
        assert resp2.status_code == 200, resp2.text
        new_order_id = resp2.json()["data"]["related_order_id"]
        assert new_order_id and new_order_id != cancelled_id

        db.expire_all()
        assert db.query(PurchaseOrder).count() == 2
        assert db.query(Invoice).count() == 1
        new_order = db.query(PurchaseOrder).filter(
            PurchaseOrder.id == new_order_id).one()
        assert new_order.status != "cancelled"


class TestNoInvoiceItemsEditMessage:
    """明细编辑被拒时的文案分流：两路线都不放开编辑，但去处不同。

    无票单没有发票可红冲 → 取消重录；发票驱动 → 行明细与发票成对，
    走红冲原票重新生成，不能让用户去「更正发票」（发票那边同样锁着）。
    """

    def _items_payload(self, product_id):
        return [{"product_id": product_id, "quantity": 20, "unit_price": "100.00",
                 "tax_rate": "0.00"}]

    def test_no_invoice_edit_names_cancel_reentry_not_invoice(self, client):
        supplier_id, _ = _supplier(client)
        product_id = _product(client)
        resp = _post_no_invoice(
            client, supplier_id=supplier_id,
            items=[{"product_id": product_id, "quantity": 10, "unit_price": "100.00"}],
        )
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["purchase_id"]

        resp2 = client.put(f"/api/purchases/{order_id}",
                           json={"items": self._items_payload(product_id)},
                           headers=_headers())
        assert resp2.status_code == 422, resp2.text
        payload = resp2.json()
        error = payload["error"] if "error" in payload else payload["entity"]["error"]
        assert error["code"] == ErrorCode.VALIDATION_ERROR.value, error
        details = error["data"]["details"]
        assert "无票采购单不支持明细编辑" in details, details
        assert "取消" in details and "重新录入" in details, details
        # 无票单没有发票可更正，不得把用户引向发票更正
        assert "更正发票" not in details, details

    def test_invoiced_edit_points_to_red_flush_not_invoice_correction(self, client):
        supplier_id, supplier_name = _supplier(client)
        product_id = _product(client)
        resp = _post_invoice(client, counterparty_name=supplier_name,
                             product_id=product_id, unit_price="100.00")
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        resp2 = client.put(f"/api/purchases/{order_id}",
                           json={"items": self._items_payload(product_id)},
                           headers=_headers())
        assert resp2.status_code == 409, resp2.text
        payload = resp2.json()
        error = payload["error"] if "error" in payload else payload["entity"]["error"]
        assert error["code"] == ErrorCode.ORDER_ITEMS_FOLLOW_INVOICE.value, error
        message = error["message"]
        assert "红冲原发票" in message, message
        # 发票侧同样锁着行明细，不能再把用户引去「更正发票」
        assert "更正发票" not in message, message
