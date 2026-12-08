"""#83 未来业务日期挂起与到期确认（白盒集成测试）

验证：
  1. 未来日期销项发票 → 销售单挂起；不进库存、不出凭证、不进本期报表；
     待办清单能发现该挂起单。
  2. 业务日期未到时确认被拒绝，且业务日期不被改到今天。
  3. 业务日期到期后确认 → 转完成并按原业务日期补记库存与凭证；报表含入；
     重复确认被拒绝且不会二次入账。
  4. 进项发票对称验证（采购单挂起 → 到期确认入库/入账）。
  5. 身份段计算口径集中映射的数值对比（一般纳税人 13% / 小规模 3%）。
  6. 未来日期的个人垫付采购被明确拒绝（没有采购凭证无法生成垫付明细）。
"""

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

import models
from crud.reports import get_purchase_report, get_sale_report
from database import SessionLocal
from enums import OrderStatus, TaxpayerType
from errors import BusinessError
from factories import ensure_test_product
from helpers import get_account_id, headers
from models_finance import AccountMove
from policy import business_date as business_date_policy
from policy.taxpayer_context import context_for_taxpayer_type
from services.business_todos import list_business_todos
from utils.price import tax_from_rate


def _future_date(days: int) -> date:
    return date.today() + timedelta(days=days)


def _inv_no(prefix: str) -> str:
    return f"INV-{prefix}-{uuid.uuid4().hex[:8]}"


def _sale_payload(product_id: int, issue_date: date) -> dict:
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
        "issue_date": issue_date.isoformat(),
        "business_date": issue_date.isoformat(),
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.03"}],
    }


def _purchase_payload(product_id: int, issue_date: date, **overrides) -> dict:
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
        "issue_date": issue_date.isoformat(),
        "business_date": issue_date.isoformat(),
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": 2,
                   "unit_price": "100.00", "tax_rate": "0.13"}],
    }
    payload.update(overrides)
    return payload


def _post_invoice(client, payload: dict):
    return client.post("/api/invoices/quick", json=payload, headers=headers())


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


class TestFutureBusinessDateSuspension:
    """未来业务日期挂起、排除本期出数、到期确认入账。"""

    def test_future_sale_invoice_suspends_and_excluded_from_current_report(self, client):
        """未来日期销项发票：单据可录入但挂起，不进库存/凭证/本期报表，待办可见。"""
        aid = get_account_id()
        future = _future_date(40)
        pid = ensure_test_product(aid)
        payload = _sale_payload(pid, future)
        resp = _post_invoice(client, payload)
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order is not None
            assert order.status == OrderStatus.SUSPENDED
            # 业务日期保持用户填写值，没有被悄悄改成今天
            assert order.sale_date_l1.date() == future
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
            assert order_id not in {o.id for o in get_sale_report(db, aid)}

            todos = list_business_todos(db, aid, date.today())
            keys = {item["key"] for item in todos["items"]}
            assert f"suspended:sale_order:{order_id}" in keys
            task = next(item for item in todos["items"]
                        if item["key"] == f"suspended:sale_order:{order_id}")
            assert task["status"] == "pending_confirmation"
            assert task["source"]["due"] is False
        finally:
            db.close()

    def test_confirm_before_due_is_rejected_and_date_unchanged(self, client):
        """业务日期未到时确认被拒绝；不改日期、不入账。"""
        aid = get_account_id()
        future = _future_date(45)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _sale_payload(pid, future))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        confirm = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        # 钉单一码：原来只断 >= 400，500 也算过，分不出业务拒绝与服务器炸了
        assert confirm.status_code == 422, confirm.text
        assert confirm.json()["error"]["code"] == "VALIDATION_ERROR", confirm.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.SUSPENDED
            assert order.sale_date_l1.date() == future
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
        finally:
            db.close()

    def test_confirm_after_due_posts_original_date_and_enters_report(self, client, monkeypatch):
        """到期确认：按原业务日期补记库存与凭证，报表含入，重复确认不二次入账。"""
        aid = get_account_id()
        future = _future_date(50)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _sale_payload(pid, future))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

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

            vouchers = _vouchers(db, "sale_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future

            after = sum(Decimal(str(o.total_price_l1)) for o in get_sale_report(db, aid))
            assert after - before == Decimal("1030.00")
            assert order_id in {o.id for o in get_sale_report(db, aid)}
        finally:
            db.close()

        again = client.post(f"/api/sales/{order_id}/confirm-suspension", headers=headers())
        assert again.status_code == 409, again.text

        db = SessionLocal()
        try:
            assert len(_vouchers(db, "sale_order", order_id)) == 1
            assert len(_moves_for(db, "sale_order", order_id)) == 1
        finally:
            db.close()

    def test_cancelled_future_sale_restore_requires_business_date(self, client, monkeypatch):
        """取消未来日期销售单后恢复：到期前拒绝，到期后按原日期补记库存与凭证。"""
        aid = get_account_id()
        future = _future_date(70)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _sale_payload(pid, future))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        cancel = client.post(f"/api/sales/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        restore = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 422, restore.text
        assert "尚未到期" in restore.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "sale_order", order_id) == 0
            assert _vouchers(db, "sale_order", order_id) == []
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        restore = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 200, restore.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            moves = _moves_for(db, "sale_order", order_id)
            assert len(moves) == 1
            assert moves[0].move_date_l1.date() == future
            vouchers = _vouchers(db, "sale_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future
        finally:
            db.close()

    def test_cancelled_future_sale_cannot_mark_completed(self, client):
        """取消的未来日期销售单：status=completed 不得绕过到期门禁。

        发票驱动销售单的 items 通道已关闭（ORDER_ITEMS_FOLLOW_INVOICE），
        旧用例里那条「items+status」绕行路径已不存在，这里把两者都钉上。
        """
        aid = get_account_id()
        future = _future_date(80)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _sale_payload(pid, future))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        cancel = client.post(f"/api/sales/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        db = SessionLocal()
        try:
            moves_before = _moves_count(db, "sale_order", order_id)
            vouchers_before = len(_vouchers(db, "sale_order", order_id))
        finally:
            db.close()

        items_put = client.put(f"/api/sales/{order_id}", json={
            "status": "completed",
            "items": [{"product_id": pid, "quantity": 10,
                       "unit_price": "100.00", "tax_rate": "0.03"}],
        }, headers=headers())
        assert items_put.status_code == 409, items_put.text
        assert items_put.json()["error"]["code"] == "ORDER_ITEMS_FOLLOW_INVOICE"

        put = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                         headers=headers())
        assert put.status_code == 422, put.text
        assert "尚未到期" in put.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.SaleOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "sale_order", order_id) == moves_before
            assert len(_vouchers(db, "sale_order", order_id)) == vouchers_before
        finally:
            db.close()

    def test_past_date_sale_field_update_not_blocked(self, client):
        """对照：过去日期销售单改 status=completed 正常更新，不触发到期门禁。"""
        aid = get_account_id()
        past = _future_date(-5)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _sale_payload(pid, past))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        put = client.put(f"/api/sales/{order_id}", json={"status": "completed"},
                         headers=headers())
        assert put.status_code == 200, put.text
        assert "尚未到期" not in put.text

    def test_cancelled_future_purchase_restore_requires_business_date(self, client, monkeypatch):
        """取消未来日期采购单后恢复：到期前拒绝，到期后按原日期补记入库与凭证。"""
        aid = get_account_id()
        future = _future_date(75)
        pid = ensure_test_product(aid)
        resp = _post_invoice(client, _purchase_payload(pid, future))
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        cancel = client.post(f"/api/purchases/{order_id}/cancel", headers=headers())
        assert cancel.status_code == 200, cancel.text

        restore = client.put(f"/api/purchases/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 422, restore.text
        assert "尚未到期" in restore.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.CANCELLED
            assert _moves_count(db, "purchase_order", order_id) == 0
            assert _vouchers(db, "purchase_order", order_id) == []
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        restore = client.put(f"/api/purchases/{order_id}", json={"status": "completed"},
                             headers=headers())
        assert restore.status_code == 200, restore.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            moves = _moves_for(db, "purchase_order", order_id)
            assert len(moves) == 1
            assert moves[0].move_date_l1.date() == future
            vouchers = _vouchers(db, "purchase_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future
        finally:
            db.close()

    def test_future_purchase_invoice_suspends_and_confirm_posts(self, client, monkeypatch):
        """进项对称验证：采购单挂起→到期确认入库/入账，报表差额等于价税合计。"""
        aid = get_account_id()
        future = _future_date(55)
        pid = ensure_test_product(aid)
        payload = _purchase_payload(pid, future)
        resp = _post_invoice(client, payload)
        assert resp.status_code == 200, resp.text
        order_id = resp.json()["data"]["related_order_id"]

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.SUSPENDED
            assert order.purchase_date_l1.date() == future
            assert _moves_count(db, "purchase_order", order_id) == 0
            assert _vouchers(db, "purchase_order", order_id) == []
            assert order_id not in {o.id for o in get_purchase_report(db, aid)}
            todos = list_business_todos(db, aid, date.today())
            assert f"suspended:purchase_order:{order_id}" in {i["key"] for i in todos["items"]}
            before = sum(Decimal(str(o.total_price_l1)) for o in get_purchase_report(db, aid))
        finally:
            db.close()

        monkeypatch.setattr(business_date_policy, "_today", lambda: future + timedelta(days=1))
        confirm = client.post(f"/api/purchases/{order_id}/confirm-suspension", headers=headers())
        assert confirm.status_code == 200, confirm.text

        db = SessionLocal()
        try:
            order = _order_by_id(db, models.PurchaseOrder, order_id)
            assert order.status == OrderStatus.COMPLETED
            moves = _moves_for(db, "purchase_order", order_id)
            assert len(moves) == 1
            assert moves[0].move_date_l1.date() == future
            vouchers = _vouchers(db, "purchase_order", order_id)
            assert len(vouchers) == 1
            assert vouchers[0].date_l1 == future
            after = sum(Decimal(str(o.total_price_l1)) for o in get_purchase_report(db, aid))
            assert after - before == Decimal("226.00")
        finally:
            db.close()

    def test_future_private_advance_purchase_rejected_explicitly(self, client):
        """未来日期的个人垫付采购明确拒绝，不留下无凭证的垫付记录。"""
        aid = get_account_id()
        future = _future_date(60)
        pid = ensure_test_product(aid)
        payload = _purchase_payload(
            pid, future,
            payment_method="private_advance",
            business_date=future.isoformat(),
            advance_date=(future + timedelta(days=5)).isoformat(),
            advancer_name="虚构垫付人",
        )
        resp = _post_invoice(client, payload)
        assert resp.status_code == 422, resp.text
        assert "未来日期" in resp.text

        db = SessionLocal()
        try:
            assert db.query(models.PurchaseOrder).filter(
                models.PurchaseOrder.auto_generated_from == payload["invoice_no"]).first() is None
            assert db.query(models.PersonalAdvance).filter(
                models.PersonalAdvance.advancer_name == "虚构垫付人").first() is None
        finally:
            db.close()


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
