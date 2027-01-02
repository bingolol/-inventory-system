"""已过账采购锁定供应商（#470 缺陷 8）：拒绝换供应商且订单、明细、总账、对账单均不变。"""
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

from account_codes import ACCOUNTS_PAYABLE
from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import OperationLog, PurchaseOrder, StockMove
from models_finance import AccountMove, AccountMoveLine, AccountPeriod, LedgerAccount
from services.accounting_periods import get_ledger


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _create_purchase(client, supplier_id, product_id, *, business_date="2026-06-01"):
    response = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id, "business_date": business_date,
        "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1, "unit_price": "100.00"}],
        "idempotency_key": f"lock470-{uuid.uuid4().hex[:10]}",
        "evidence": "虚构签收单 2026-06-01",
    }, headers=_h())
    assert response.status_code == 200, response.text
    return response.json()["data"]["purchase_id"]


def _purchase(client, order_id):
    response = client.get(f"/api/purchases/{order_id}", headers=_h())
    assert response.status_code == 200, response.text
    return response.json()


def _ap_lines(db, order_id):
    db.expire_all()
    return [
        (line.partner_type, line.partner_id, Decimal(str(line.credit_l2)))
        for line in db.query(AccountMoveLine)
        .join(AccountMove, AccountMove.id == AccountMoveLine.move_id)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(AccountMove.source_type == "purchase_order",
                AccountMove.source_id == order_id,
                LedgerAccount.code == ACCOUNTS_PAYABLE)
        .order_by(AccountMoveLine.id)
        .all()
    ]


def _moves_count(db, order_id):
    db.expire_all()
    return db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
    ).count()


def _supplier_statement(client, partner_id, start="2026-06-01", end="2026-06-30"):
    response = client.get("/api/reconciliations/detail", headers=_h(), params={
        "party_type": "supplier", "partner_id": partner_id,
        "start_date": start, "end_date": end,
    })
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["closing_balance"]))


def test_posted_purchase_supplier_change_rejected_and_books_unchanged(client, db):
    """缺陷 8 复现：已过账采购单换供应商被拒，逐户余额与历史凭证往来对象保持一致。"""
    s1, _ = api_create_supplier(client, _h(), name="虚构锁定供应商甲")
    s2, _ = api_create_supplier(client, _h(), name="虚构锁定供应商乙")
    product_id, _ = api_create_product(client, _h())
    order_id = _create_purchase(client, s1, product_id)

    before = _purchase(client, order_id)
    moves_before = _moves_count(db, order_id)
    ap_before = _ap_lines(db, order_id)
    assert ap_before == [("supplier", s1, Decimal("100.00"))]
    assert _supplier_statement(client, s1) == Decimal("100.00")
    assert _supplier_statement(client, s2) == Decimal("0.00")

    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": s2}, headers=_h())
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "PURCHASE_SUPPLIER_LOCKED", error
    assert "不能直接更换供应商" in error["message"], error

    after = _purchase(client, order_id)
    assert after["supplier_id"] == s1
    assert after["total_price"] == before["total_price"]
    assert after["items"] == before["items"]
    assert _moves_count(db, order_id) == moves_before
    assert _ap_lines(db, order_id) == ap_before
    # 供应商 1/2 不出现一个 0 一个 100：对账单与总账应付往来对象一致
    assert _supplier_statement(client, s1) == Decimal("100.00")
    assert _supplier_statement(client, s2) == Decimal("0.00")
    db.expire_all()
    assert db.get(PurchaseOrder, order_id).supplier_id == s1


def test_items_put_with_supplier_change_rejected_without_repost(client, db):
    """明细入口同时换供应商同样被拒，不冲红重建、明细与凭证保持原样。"""
    s1, _ = api_create_supplier(client, _h(), name="虚构锁定供应商甲")
    s2, _ = api_create_supplier(client, _h(), name="虚构锁定供应商乙")
    product_id, _ = api_create_product(client, _h())
    order_id = _create_purchase(client, s1, product_id)
    moves_before = _moves_count(db, order_id)
    ap_before = _ap_lines(db, order_id)

    response = client.put(f"/api/purchases/{order_id}", json={
        "supplier_id": s2,
        "items": [{"product_id": product_id, "quantity": 2,
                   "unit_price": "100.00", "tax_rate": "0"}],
    }, headers=_h())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "PURCHASE_SUPPLIER_LOCKED", response.text

    after = _purchase(client, order_id)
    assert after["supplier_id"] == s1
    assert after["total_price"] == "100.00"
    assert len(after["items"]) == 1 and after["items"][0]["quantity"] == 1
    assert _moves_count(db, order_id) == moves_before
    assert _ap_lines(db, order_id) == ap_before


def test_notes_only_edit_forbidden(client, db):
    """已确认单据的备注不可变更。"""
    s1, _ = api_create_supplier(client, _h(), name="虚构锁定供应商甲")
    product_id, _ = api_create_product(client, _h())
    order_id = _create_purchase(client, s1, product_id)
    moves_before = _moves_count(db, order_id)

    response = client.put(f"/api/purchases/{order_id}", json={
        "notes": "补充备注", "supplier_id": s1,
    }, headers=_h())
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "ORDER_NOT_EDITABLE"
    after = _purchase(client, order_id)
    assert after["notes"] != "补充备注"
    assert after["supplier_id"] == s1
    assert _moves_count(db, order_id) == moves_before


def test_suspended_invoice_purchase_supplier_locked(client, db):
    """挂起但已关联进项发票的采购单同样锁定供应商（发票对方名称是事实来源）。"""
    future = (date.today() + timedelta(days=40)).isoformat()
    product_id, _ = api_create_product(client, _h())
    supplier_id, _ = api_create_supplier(client, _h(), name="虚构锁定供应商丙")
    created = client.post("/api/invoices/quick", json={
        "certification_status": "n_a", "is_red_invoice": False,
        "invoice_no": f"LOCK470-{uuid.uuid4().hex[:8]}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "113.00", "tax_rate": "0.13", "tax_amount": "13.00",
        "counterparty_name": "虚构锁定供应商丙", "seller_name": "虚构锁定供应商丙",
        "buyer_name": "虚构公司", "issue_date": date.today().isoformat(), "business_date": future,
        "partner_id": supplier_id, "purchase_order_action": "auto_create",
        "payment_method": "company", "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0.13"}],
    }, headers=_h())
    assert created.status_code == 200, created.text
    order_id = created.json()["data"]["related_order_id"]
    before = _purchase(client, order_id)
    assert before["status"] == "suspended" and before["supplier_id"] == supplier_id
    other, _ = api_create_supplier(client, _h(), name="虚构锁定供应商丁")

    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": other}, headers=_h())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "PURCHASE_SUPPLIER_LOCKED", response.text
    assert _purchase(client, order_id)["supplier_id"] == before["supplier_id"]


def test_suspended_no_invoice_purchase_locks_supplier(client, db):
    """未来业务日期的挂起单据不能改写供应商。"""
    future = (date.today() + timedelta(days=40)).isoformat()
    s1, _ = api_create_supplier(client, _h(), name="虚构锁定供应商甲")
    s2, _ = api_create_supplier(client, _h(), name="虚构锁定供应商乙")
    product_id, _ = api_create_product(client, _h())
    order_id = _create_purchase(client, s1, product_id, business_date=future)
    assert _purchase(client, order_id)["status"] == "suspended"

    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": s2}, headers=_h())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "PURCHASE_SUPPLIER_LOCKED"
    assert _purchase(client, order_id)["supplier_id"] == s1


def _historical_unposted_draft(db, supplier_id):
    """合成既有未入账草稿；正式新采购入口不会再创建无业务关联的草稿。"""
    account_id = get_account_id()
    order = PurchaseOrder(
        account_id=account_id, order_no=f"DRAFT470-{uuid.uuid4().hex[:8]}",
        supplier_id=supplier_id, inventory_account_code_l3="1405", order_type="retail",
        source_type="no_invoice", status="pending", payment_method="company",
        payment_status="unpaid", purchase_date_l1=datetime(2026, 6, 1),
        total_price_l1=Decimal("0"), tax_amount_l1=Decimal("0"), notes="",
    )
    db.add(order)
    db.commit()
    return order.id


def _draft_effect_counts(db, order_id):
    db.expire_all()
    account_id = get_account_id()
    ledger_id = get_ledger(db, account_id).id
    return (
        db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="purchase_order", source_id=order_id).count(),
        db.query(StockMove).filter_by(account_id=account_id, source_type="purchase_order", source_id=order_id).count(),
        db.query(OperationLog).filter_by(account_id=account_id, entity_type="purchase_order", entity_id=order_id).count(),
    )


def test_pending_unposted_purchase_can_change_supplier_without_posting(client, db):
    """原合法未入账草稿仍可改同账供应商，只写明确原单编辑审计。"""
    s1, _ = api_create_supplier(client, _h())
    s2, _ = api_create_supplier(client, _h())
    order_id = _historical_unposted_draft(db, s1)
    before = _purchase(client, order_id)
    assert before["can_edit"] is True and before["supplier_id"] == s1
    assert _draft_effect_counts(db, order_id) == (0, 0, 0)
    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": s2}, headers=_h())
    assert response.status_code == 200, response.text
    after = _purchase(client, order_id)
    assert after["supplier_id"] == s2 and after["status"] == "pending"
    assert after["items"] == before["items"] and after["total_price"] == before["total_price"]
    assert _draft_effect_counts(db, order_id) == (0, 0, 1)


def test_closed_unposted_draft_keeps_period_error_and_has_no_writes(client, db):
    """只有关期阻断的未入账草稿必须保留关期专码，不被供应商锁遮盖。"""
    s1, _ = api_create_supplier(client, _h())
    s2, _ = api_create_supplier(client, _h())
    order_id = _historical_unposted_draft(db, s1)
    # 既有关闭期间作为独立合成历史事实；实际写规则仍通过正式 HTTP 验证。
    db.add(AccountPeriod(ledger_id=get_ledger(db, get_account_id()).id, name="2026-06",
                         state="closed", profit_closed=True,
                         date_start=date(2026, 6, 1), date_end=date(2026, 6, 30)))
    db.commit()
    before = _purchase(client, order_id)
    assert before["can_edit"] is False and before["supplier_id"] == s1
    before_effects = _draft_effect_counts(db, order_id)
    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": s2}, headers=_h())
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "PERIOD_CLOSED", response.text
    assert _purchase(client, order_id) == before
    assert _draft_effect_counts(db, order_id) == before_effects == (0, 0, 0)


def test_other_ledger_supplier_still_rejected_on_editable_draft(client, db):
    """可编辑不等于可引用其他账本供应商，拒绝不得留下原单、库存或凭证变化。"""
    s1, _ = api_create_supplier(client, _h())
    account_response = client.post("/api/accounts", headers=_h(), json={
        "name": "#470独立合成外账", "code": f"other470-{uuid.uuid4().hex[:8]}",
        "type": "company", "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert account_response.status_code == 200, account_response.text
    other_id = account_response.json()["id"]
    assert other_id != get_account_id()
    foreign, _ = api_create_supplier(client, make_headers(operator="user", account_id=other_id))
    order_id = _historical_unposted_draft(db, s1)
    before = _purchase(client, order_id)
    assert before["can_edit"] is True and before["supplier_id"] == s1
    response = client.put(f"/api/purchases/{order_id}", json={"supplier_id": foreign}, headers=_h())
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR", response.text
    assert _purchase(client, order_id) == before
    assert _draft_effect_counts(db, order_id) == (0, 0, 0)
