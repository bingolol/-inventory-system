"""#83 未来业务日期挂起与到期确认（白盒集成测试）

验证：
  1. 已真实开票、未来业务日期 → 销售单挂起；不进库存、不出凭证、不进本期报表；
     待办清单能发现该挂起单。
  2. 业务日期未到时确认被拒绝，且业务日期不被改到今天。
  3. 业务日期到期后确认 → 转完成并按原业务日期补记库存与凭证；报表含入；
     重复确认被拒绝且不会二次入账。
  4. 进项发票对称验证（采购单挂起 → 到期确认入库/入账）。
  5. 身份段计算口径集中映射的数值对比（一般纳税人 13% / 小规模 3%）。
  6. 未来日期的个人垫付采购被明确拒绝（没有采购凭证无法生成垫付明细）。
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

import models
from crud.reports import get_purchase_report, get_sale_report
from database import SessionLocal
from enums import OrderStatus, TaxpayerType
from errors import BusinessError
from factories import api_create_customer, api_create_opening_stock, api_create_product, api_create_supplier
from helpers import get_account_id, get_entity_id, headers, make_headers
from models_finance import AccountMove
from policy import business_date as business_date_policy
from policy.taxpayer_context import context_for_taxpayer_type
from services.business_todos import list_business_todos
from schemas.invoice import normalize_invoice_no
from utils.price import tax_from_rate
from tests.integration.test_source_history_protected_deletions import _snap
from tests.integration.test_purchase_invoice_linked_advance_result import _physical


def _future_date(days: int) -> date:
    return business_date_policy._today() + timedelta(days=days)


def _inv_no(prefix: str) -> str:
    return f"INV-{prefix}-{uuid.uuid4().hex[:8]}"


def _sale_payload(client, business_date: date) -> dict:
    product_id, _ = api_create_product(client, headers(), track_inventory=True)
    customer_id, _ = api_create_customer(client, headers(), name="测试买方公司")
    api_create_opening_stock(client, headers(), [(product_id, 20, "10.00")],
                             date=_future_date(-10).isoformat())
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": _inv_no("SUSP-OUT"),
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "1030.00",
        "tax_rate": "0.03",
        "tax_amount": "30.00",
        "counterparty_name": "测试买方公司",
        "seller_name": "本公司",
        "buyer_name": "测试买方公司",
        "issue_date": min(business_date, business_date_policy._today()).isoformat(),
        "business_date": business_date.isoformat(),
        "partner_id": customer_id,
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.03",
                   "tax_amount": "30.00", "amount_with_tax": "1030.00"}],
    }


def _purchase_payload(client, business_date: date, **overrides) -> dict:
    product_id, _ = api_create_product(client, headers(), track_inventory=True)
    supplier_id, _ = api_create_supplier(client, headers(), name="测试供应商")
    payload = {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": _inv_no("SUSP-IN"),
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": "226.00",
        "tax_rate": "0.13",
        "tax_amount": "26.00",
        "counterparty_name": "测试供应商",
        "seller_name": "测试供应商",
        "buyer_name": "本公司",
        "issue_date": min(business_date, business_date_policy._today()).isoformat(),
        "business_date": business_date.isoformat(),
        "partner_id": supplier_id,
        "purchase_order_action": "auto_create",
        "payment_method": "company", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 2,
                   "unit_price": "100.00", "tax_rate": "0.13",
                   "tax_amount": "26.00", "amount_with_tax": "226.00"}],
    }
    payload.update(overrides)
    return payload


def _post_invoice(client, payload: dict):
    return client.post("/api/invoices/quick", json=payload, headers=headers())


def _post_linked_invoice(client, payload):
    response = _post_invoice(client, payload)
    assert response.status_code == 200, response.text
    order_id = response.json()["data"]["related_order_id"]
    sale = payload["direction"] == "out"
    model = models.SaleOrder if sale else models.PurchaseOrder
    kind = "sale_order" if sale else "purchase_order"
    with SessionLocal() as db:
        aid = get_account_id()
        invoice = db.query(models.Invoice).filter_by(
            account_id=aid, id=get_entity_id(response.json()),
        ).one()
        assert invoice.invoice_no == normalize_invoice_no(payload["invoice_no"])
        order = db.query(model).filter_by(account_id=aid, id=order_id).one()
        assert invoice.issue_date_l1.date() == date.fromisoformat(payload["issue_date"])
        assert invoice.related_order_type == kind and invoice.related_order_id == order.id
        assert order.source_invoice_id == invoice.id and order.auto_generated_from == invoice.invoice_no
        assert order.payment_status == "unpaid"
        assert order.total_price_l1 == Decimal(payload["amount_with_tax"])
        assert (order.customer_id if sale else order.supplier_id) == payload["partner_id"]
        if sale:
            assert db.query(models.Receipt).filter_by(
                account_id=aid, settled_entity_type="sale_order", settled_entity_id=order.id,
            ).count() == 0
        else:
            assert order.payment_method == "company"
            assert db.query(models.Payment).filter_by(
                account_id=aid, settled_entity_type="purchase_order", settled_entity_id=order.id,
            ).count() == 0
    return order_id


def _snapshot():
    with SessionLocal() as db:
        return _snap(db)


def _inventory(db, aid, pid):
    return db.query(models.Inventory).filter_by(account_id=aid, product_id=pid).one_or_none()


def _todos(client, as_of):
    response = client.get("/api/business-todos", params={"as_of": as_of.isoformat()}, headers=headers())
    assert response.status_code == 200, response.text
    return {row["key"]: row for row in response.json()["items"]}


def _order_by_id(db, model, order_id: int):
    return db.query(model).filter(model.id == order_id).first()


def _moves_for(db, source_type: str, order_id: int):
    return db.query(models.StockMove).filter(
        models.StockMove.source_type == source_type,
        models.StockMove.source_id == order_id,
    ).all()


def _moves_count(db, source_type: str, order_id: int):
    return db.query(models.StockMove).filter(
        models.StockMove.source_type == source_type,
        models.StockMove.source_id == order_id,
    ).count()


def _vouchers(db, source_type: str, order_id: int):
    return db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == order_id,
    ).all()


@pytest.mark.usefixtures("fresh_tables")
class TestFutureBusinessDateSuspension:
    """未来业务日期挂起、排除本期出数、到期确认入账。"""

    def test_future_sale_invoice_suspends_and_excluded_from_current_report(self, client):
        """未来日期销项发票：单据可录入但挂起，不进库存/凭证/本期报表，待办可见。"""
        aid = get_account_id()
        future = _future_date(40)
        payload = _sale_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order is not None
            assert order.status == OrderStatus.SUSPENDED
            # 业务日期保持用户填写值，没有被悄悄改成今天
            assert order.sale_date_l1.date() == future
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
            stock = _inventory(db, aid, pid)
            assert stock.quantity_l4 == 20 and stock.total_value_l4 == Decimal("200.00")
            assert order_id not in {o.id for o in get_sale_report(db, aid)}

            todos = list_business_todos(db, aid, date.today())
            keys = {item["key"] for item in todos["items"]}
            assert f"suspended:sale_order:{order_id}" in keys
            task = next(item for item in todos["items"]
                        if item["key"] == f"suspended:sale_order:{order_id}")
            assert task["status"] == "pending_confirmation"
            assert task["source"]["due"] is False
            visible = _todos(client, date.today())[f"suspended:sale_order:{order_id}"]
            assert visible["status"] == "pending_confirmation"
            assert visible["source"]["business_date"] == future.isoformat()
            assert visible["source"]["due"] is False
        finally:
            db.close()

    def test_confirm_before_due_is_rejected_and_date_unchanged(self, client):
        """业务日期未到时确认被拒绝；不改日期、不入账。"""
        aid = get_account_id()
        future = _future_date(45)
        payload = _sale_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        before = _snapshot()
        confirm = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        # 钉单一码：原来只断 >= 400，500 也算过，分不出业务拒绝与服务器炸了
        assert confirm.status_code == 422, confirm.text
        assert confirm.json()["error"]["code"] == "VALIDATION_ERROR", confirm.text
        assert confirm.json()["error"]["data"]["business_date"] == future.isoformat()
        assert _snapshot() == before

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.SUSPENDED
            assert order.sale_date_l1.date() == future
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
            stock = _inventory(db, aid, pid)
            assert stock.quantity_l4 == 20 and stock.total_value_l4 == Decimal("200.00")
        finally:
            db.close()

    def test_confirm_after_due_posts_original_date_and_enters_report(self, client, monkeypatch):
        """到期确认：按原业务日期补记库存与凭证，报表含入，重复确认不二次入账。"""
        aid = get_account_id()
        future = _future_date(50)
        payload = _sale_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        db = SessionLocal()
        try:
            before = sum(Decimal(str(o.total_price_l1)) for o in get_sale_report(db, aid))
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        confirm = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        assert confirm.status_code == 200, confirm.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            assert order.sale_date_l1.date() == future

            moves = _moves_for(db, "sale_order", order_id)
            assert len(moves) == 1
            assert moves[0].move_date_l1.date() == future
            assert moves[0].quantity_l1 == -10 and moves[0].total_cost_l2 == Decimal("100.00")
            stock = _inventory(db, aid, pid)
            assert stock.quantity_l4 == 10 and stock.total_value_l4 == Decimal("100.00")

            vouchers = _vouchers(db, "sale_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future

            after = sum(Decimal(str(o.total_price_l1)) for o in get_sale_report(db, aid))
            assert after - before == Decimal("1030.00")
            assert order_id in {o.id for o in get_sale_report(db, aid)}
        finally:
            db.close()

        assert f"suspended:sale_order:{order_id}" not in _todos(client, future + timedelta(days=1))
        posted = _snapshot()
        again = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        assert again.status_code == 409, again.text
        assert again.json()["error"]["code"] == "ORDER_INVALID_STATE"
        assert again.json()["error"]["data"]["status"] == OrderStatus.COMPLETED
        assert _snapshot() == posted

        db = SessionLocal()
        try:
            assert len(_vouchers(db, "sale_order", order_id)) == 1
            assert len(_moves_for(db, "sale_order", order_id)) == 1
        finally:
            db.close()

    def test_cancelled_future_sale_cannot_reopen_even_when_due(self, client, monkeypatch):
        """销售挂起单据一经删除，到期前后均不可恢复。"""
        aid = get_account_id()
        future = _future_date(70)
        payload = _sale_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        cancel = client.post(f"/api/sales/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        cancelled = _snapshot()
        restore = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 409 and "ORDER_NOT_EDITABLE" in restore.text, restore.text
        assert _snapshot() == cancelled

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        confirmed = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        assert confirmed.status_code == 409, confirmed.text
        assert confirmed.json()["error"]["code"] == "ORDER_INVALID_STATE"
        assert confirmed.json()["error"]["data"]["status"] == OrderStatus.CANCELLED
        assert _snapshot() == cancelled
        restore = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 409 and "ORDER_NOT_EDITABLE" in restore.text, restore.text
        assert _snapshot() == cancelled

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
        finally:
            db.close()

    def test_cancelled_future_sale_field_update_with_items_cannot_mark_completed(self, client):
        """取消的未来日期销售单：PUT 带 items+status=completed 不得绕过到期门禁。"""
        aid = get_account_id()
        future = _future_date(80)
        payload = _sale_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        cancel = client.post(f"/api/sales/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        db = SessionLocal()
        try:
            moves_before = _moves_count(db, "sale_order", order_id)
            vouchers_before = len(_vouchers(db, "sale_order", order_id))
        finally:
            db.close()

        frozen = _snapshot()
        put = client.put(f"/api/sales/{order_id}", json={
            "status": "completed",
            "items": [{"product_id": pid, "quantity": 10,
                       "unit_price": "100.00", "tax_rate": "0.03"}],
        }, headers=headers())
        assert put.status_code == 409, put.text
        assert put.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _snapshot() == frozen

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "sale_order", order_id) == moves_before
            assert len(_vouchers(db, "sale_order", order_id)) == vouchers_before
        finally:
            db.close()

    def test_past_date_sale_invoice_blocks_items(self, client):
        """对照：已开票的过去日期销售单，同状态提交也受明细锁约束。"""
        aid = get_account_id()
        past = _future_date(-5)
        payload = _sale_payload(client, past)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        frozen = _snapshot()
        put = client.put(f"/api/sales/{order_id}", json={
            "status": "completed",
            "items": [{"product_id": pid, "quantity": 10,
                       "unit_price": "100.00", "tax_rate": "0.03"}],
        }, headers=headers())
        assert put.status_code == 409, put.text
        assert put.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _snapshot() == frozen
        assert "尚未到期" not in put.json()["error"]["message"]
        with SessionLocal() as db:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            assert order.sale_date_l1.date() == past
            assert len(_vouchers(db, "sale_order", order_id)) == 1
            assert _moves_count(db, "sale_order", order_id) == 1

    def test_cancelled_future_purchase_cannot_reopen_even_when_due(self, client, monkeypatch):
        """采购挂起单据一经删除，到期前后均不可恢复。"""
        aid = get_account_id()
        future = _future_date(75)
        payload = _purchase_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        cancel = client.post(f"/api/purchases/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        cancelled = _snapshot()
        restore = client.put(f"/api/purchases/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 409, restore.text
        assert restore.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _snapshot() == cancelled

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "purchase_order", order_id) == 0
            assert _vouchers(db, "purchase_order", order_id) == []
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        confirmed = client.post(f"/api/purchases/{order_id}/confirm-suspension", headers=headers())
        assert confirmed.status_code == 409, confirmed.text
        assert confirmed.json()["error"]["code"] == "ORDER_INVALID_STATE"
        assert confirmed.json()["error"]["data"]["status"] == OrderStatus.CANCELLED
        assert _snapshot() == cancelled
        restore = client.put(f"/api/purchases/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 409, restore.text
        assert restore.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
        assert _snapshot() == cancelled

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "purchase_order", order_id) == 0
            assert _vouchers(db, "purchase_order", order_id) == []
        finally:
            db.close()

    def test_future_purchase_invoice_suspends_and_confirm_posts(self, client, monkeypatch):
        """进项对称验证：采购单挂起→到期确认入库/入账，报表差额等于价税合计。"""
        aid = get_account_id()
        future = _future_date(55)
        payload = _purchase_payload(client, future)
        pid = payload["items"][0]["product_id"]
        order_id = _post_linked_invoice(client, payload)

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.SUSPENDED
            assert order.purchase_date_l1.date() == future
            assert _moves_count(db, "purchase_order", order_id) == 0
            assert _vouchers(db, "purchase_order", order_id) == []
            assert _inventory(db, aid, pid) is None
            assert order_id not in {o.id for o in get_purchase_report(db, aid)}
            todos = list_business_todos(db, aid, date.today())
            assert f"suspended:purchase_order:{order_id}" in {i["key"] for i in todos["items"]}
            before = sum(Decimal(str(o.total_price_l1)) for o in get_purchase_report(db, aid))
            visible = _todos(client, date.today())[f"suspended:purchase_order:{order_id}"]
            assert visible["status"] == "pending_confirmation"
            assert visible["source"]["business_date"] == future.isoformat()
            assert visible["source"]["due"] is False
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        confirm = client.post(f"/api/purchases/{order_id}/confirm-suspension", headers=headers())
        assert confirm.status_code == 200, confirm.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            assert order.purchase_date_l1.date() == future
            moves = _moves_for(db, "purchase_order", order_id)
            assert len(moves) == 1
            assert moves[0].move_date_l1.date() == future
            assert moves[0].quantity_l1 == 2 and moves[0].total_cost_l2 == Decimal("226.00")
            stock = _inventory(db, aid, pid)
            assert stock.quantity_l4 == 2 and stock.total_value_l4 == Decimal("226.00")
            vouchers = _vouchers(db, "purchase_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future
            after = sum(Decimal(str(o.total_price_l1)) for o in get_purchase_report(db, aid))
            assert after - before == Decimal("226.00")
            assert order_id in {o.id for o in get_purchase_report(db, aid)}
        finally:
            db.close()
        assert f"suspended:purchase_order:{order_id}" not in _todos(client, future + timedelta(days=1))
        posted = _snapshot()
        again = client.post(f"/api/purchases/{order_id}/confirm-suspension", headers=headers())
        assert again.status_code == 409, again.text
        assert again.json()["error"]["code"] == "ORDER_INVALID_STATE"
        assert again.json()["error"]["data"]["status"] == OrderStatus.COMPLETED
        assert _snapshot() == posted

    def test_future_private_advance_purchase_rejected_explicitly(self, client):
        """未来日期的个人垫付采购明确拒绝，不留下无凭证的垫付记录。"""
        aid = get_account_id()
        future = _future_date(60)
        payload = _purchase_payload(
            client, future,
            payment_method="private_advance",
            advance_date=(future + timedelta(days=5)).isoformat(),
            advancer_name="虚构垫付人",
        )
        before = _snapshot()
        resp = _post_invoice(client, payload)
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "未来日期" in error["data"]["details"]
        assert _snapshot() == before

        db = SessionLocal()
        try:
            assert db.query(models.PurchaseOrder).filter(
                models.PurchaseOrder.auto_generated_from == normalize_invoice_no(payload["invoice_no"])).first() is None
            assert db.query(models.PersonalAdvance).filter(
                models.PersonalAdvance.advancer_name == "虚构垫付人").first() is None
        finally:
            db.close()


    @pytest.mark.parametrize("payload_builder", [_sale_payload, _purchase_payload], ids=["sale", "purchase"])
    def test_future_actual_invoice_issue_date_is_rejected_without_writing(self, client, payload_builder):
        future = _future_date(40)
        payload = payload_builder(client, future)
        # The exact same otherwise legitimate order intent claims that the
        # invoice itself has not actually been issued yet.
        assert payload["issue_date"] == business_date_policy._today().isoformat()
        payload["issue_date"] = future.isoformat()
        before = _snapshot()
        response = _post_invoice(client, payload)
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert error["data"]["business_date"] == future.isoformat()
        assert error["data"]["today"] == business_date_policy._today().isoformat()
        assert _snapshot() == before


    @pytest.mark.parametrize("kind,payload_builder,model,source_kind", [
        ("sales", _sale_payload, models.SaleOrder, "sale_order"),
        ("purchases", _purchase_payload, models.PurchaseOrder, "purchase_order"),
    ], ids=["sale", "purchase"])
    def test_confirm_rejects_foreign_order_and_historical_posted_suspension(
        self, client, db, kind, payload_builder, model, source_kind,
    ):
        # Build a real, fully posted original on the current account. A
        # separate history copy can represent a legacy corrupted status; no
        # current app path may invent a posted suspended order.
        past = _future_date(-5)
        payload = payload_builder(client, past)
        order_id = _post_linked_invoice(client, payload)
        url = f"/api/{kind}/{order_id}/confirm-suspension"
        aid = get_account_id()
        db.expire_all()
        order = db.query(model).filter_by(account_id=aid, id=order_id).one()
        assert order.status == OrderStatus.COMPLETED
        assert len(_vouchers(db, source_kind, order_id)) == 1
        assert _moves_count(db, source_kind, order_id) == 1
        other = client.post("/api/accounts", headers=headers(), json={
            "type": "company", "name": "合成未来业务外账", "code": _inv_no("FOREIGN"),
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
            "initial_effective_date": "2020-01-01",
        })
        assert other.status_code == 200, other.text
        other_headers = make_headers(account_id=other.json()["id"])
        before = _snapshot()
        cross = client.post(url, headers=other_headers)
        assert cross.status_code == 404, cross.text
        assert cross.json()["error"]["code"] == "ORDER_NOT_FOUND"
        assert payload["invoice_no"] not in cross.text
        assert _snapshot() == before

        db.expire_all()
        order = db.query(model).filter_by(account_id=aid, id=order_id).one()
        original = db.get_bind()
        original_rows = _physical(original)
        db.load_history((order, {"status": OrderStatus.SUSPENDED}))
        assert db.get_bind() is not original
        # Real authenticated read establishes this separate test database's
        # session before its exact financial/authority snapshot.
        pid = payload["items"][0]["product_id"]
        product = client.get(f"/api/products/{pid}", headers=headers())
        assert product.status_code == 200 and product.json()["id"] == pid
        db.expire_all()
        historical = db.query(model).filter_by(account_id=aid, id=order_id).one()
        assert historical.status == OrderStatus.SUSPENDED
        assert len(_vouchers(db, source_kind, order_id)) == 1
        assert _moves_count(db, source_kind, order_id) == 1
        corrupted = _snapshot()
        blocked = client.post(url, headers=headers())
        assert blocked.status_code == 409, blocked.text
        error = blocked.json()["error"]
        assert error["code"] == "DATA_INTEGRITY_ERROR"
        assert error["data"]["details"] == "待处理/挂起原单已存在财务凭证，不重复入账"
        assert _snapshot() == corrupted
        assert _physical(original) == original_rows


class TestTaxpayerContextSingleSource:
    """身份段→税率/抵扣口径来自同一映射（policy.taxpayer_context）。"""

    def test_general_vs_small_scale_numbers(self):
        general = context_for_taxpayer_type(TaxpayerType.GENERAL)
        small = context_for_taxpayer_type(TaxpayerType.SMALL_SCALE)
        small_micro = context_for_taxpayer_type(TaxpayerType.SMALL_MICRO)

        assert general.enable_vat_deduction is True
        assert general.default_vat_rate == Decimal("0.13")
        assert tax_from_rate(Decimal("100.00"), general.default_vat_rate) == Decimal("13.00")

        assert small.enable_vat_deduction is False
        assert small.default_vat_rate == Decimal("0.03")
        assert tax_from_rate(Decimal("100.00"), small.default_vat_rate) == Decimal("3.00")

        # 小型微利是所得税优惠资格，增值税口径与小规模一致，显式登记而非隐式回落
        assert small_micro.enable_vat_deduction is False
        assert small_micro.default_vat_rate == Decimal("0.03")

    def test_unknown_taxpayer_type_is_explicit_error(self):
        with pytest.raises(BusinessError) as exc:
            context_for_taxpayer_type("unknown_identity")
        assert exc.value.code.value == "VALIDATION_ERROR"
