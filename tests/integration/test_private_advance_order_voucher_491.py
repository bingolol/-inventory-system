"""#491 个人垫付采购核对：按原单付款性质选择应核科目与往来对象（private_advance → 2241）。

复验报告规格轴 3：
- 个人垫付采购记入 2241 其他应付款，核对只读 2202 应付账款，错误算成 0，月结被拒；
- 口径：按原单付款性质选择应核科目和往来对象（垫付人 advancer）。
"""
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text

from factories import api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _purchase(client, supplier_id, product_id, payment_method="company"):
    resp = client.post("/api/purchases/no-invoice", json={
        "supplier_id": supplier_id,
        "business_date": "2026-06-01",
        "payment_method": payment_method,
        "payment_status": "unpaid",
        "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 2, "unit_price": "50.00"}],
        "idempotency_key": f"pa491-{uuid.uuid4().hex[:10]}",
        "evidence": "手写收据 2026-06-01，供货人签字",
    }, headers=H)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["purchase_id"]


def _reconcile(client):
    resp = client.get("/api/accounting/independent-reconciliation", headers=H)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body.get("data", body)


def _voucher_items(data):
    return [
        row for row in data["items"]
        if row["category"] == "order_voucher_amount"
        and row["source_document"]["kind"] == "purchase_order"
    ]


def _set_payment_method(db, order_id, method):
    db.expire_all()
    order = db.get(PurchaseOrder, order_id)
    order.payment_method = method
    db.commit()


def _set_2241_partner(db, order_id, partner_type, partner_id=None):
    """模拟历史脏数据：临时摘掉分录行不可变触发器，直接改 2241 贷方行的往来对象。"""
    import database
    from migrations import immutable_triggers

    move = db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
        AccountMove.is_reversal == False,  # noqa: E712
    ).one()
    line = db.query(AccountMoveLine).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMoveLine.move_id == move.id,
        LedgerAccount.code == "2241",
        AccountMoveLine.credit_l2 > 0,
    ).one()
    try:
        db.execute(text("DROP TRIGGER IF EXISTS trg_immutable_account_move_lines"))
        db.execute(
            text("UPDATE account_move_lines SET partner_type = :partner_type, "
                 "partner_id = :partner_id WHERE id = :line_id"),
            {"partner_type": partner_type, "partner_id": partner_id, "line_id": line.id},
        )
        db.commit()
    finally:
        immutable_triggers.run(database._engine)
    db.expire_all()


def _partner_items(data):
    return [
        row for row in data["items"]
        if row["category"] == "order_voucher_partner"
    ]


class TestPrivateAdvanceOrderVoucher:
    def test_个人垫付采购记2241核对通过(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商垫付")
        _purchase(client, supplier_id, product_id, payment_method="private_advance")
        data = _reconcile(client)
        assert _voucher_items(data) == [], _voucher_items(data)
        assert data["status"] == "passed", data["summary"]

    def test_个人垫付错记2202被检出(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商错记")
        order_id = _purchase(client, supplier_id, product_id, payment_method="company")
        # 原单是个人垫付，凭证却记在 2202：核对应改看 2241，报 100 元差异
        _set_payment_method(db, order_id, "private_advance")
        data = _reconcile(client)
        voucher = _voucher_items(data)
        assert len(voucher) == 1, voucher
        assert Decimal(voucher[0]["expected_value"]) == Decimal("100.00")
        assert voucher[0]["actual_value"] == "0.00", voucher[0]["actual_value"]
        assert Decimal(voucher[0]["difference_amount"]) == Decimal("100.00")
        assert "2241" in voucher[0]["basis"], voucher[0]["basis"]
        assert data["status"] == "differences_found"

    def test_公司付款错记2241被检出(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商反向")
        order_id = _purchase(client, supplier_id, product_id, payment_method="private_advance")
        _set_payment_method(db, order_id, "company")
        data = _reconcile(client)
        voucher = _voucher_items(data)
        assert len(voucher) == 1, voucher
        assert Decimal(voucher[0]["expected_value"]) == Decimal("100.00")
        assert voucher[0]["actual_value"] == "0.00", voucher[0]["actual_value"]
        assert "2202" in voucher[0]["basis"], voucher[0]["basis"]

    def test_公司付款采购回归正常(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商公司")
        _purchase(client, supplier_id, product_id, payment_method="company")
        data = _reconcile(client)
        assert _voucher_items(data) == [], _voucher_items(data)
        assert data["status"] == "passed", data["summary"]

    def test_个人垫付2241往来对象错挂供应商被检出(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商往来对象")
        order_id = _purchase(client, supplier_id, product_id, payment_method="private_advance")
        _set_2241_partner(db, order_id, "supplier", supplier_id)
        data = _reconcile(client)
        # 金额仍对上 2241 贷方，只有往来对象错挂供应商：金额核对不报，往来对象核对必须报出
        assert _voucher_items(data) == [], _voucher_items(data)
        items = _partner_items(data)
        assert len(items) == 1, items
        assert items[0]["expected_value"] == "垫付人"
        assert items[0]["actual_value"] == f"供应商 #{supplier_id}"
        assert items[0]["source_document"]["kind"] == "purchase_order"
        assert "2241" in items[0]["basis"], items[0]["basis"]
        assert data["status"] == "differences_found"

    def test_个人垫付2241未挂往来对象被检出(self, client, db):
        product_id, _ = api_create_product(client, H)
        supplier_id, _ = api_create_supplier(client, H, name="虚构供应商未挂往来")
        order_id = _purchase(client, supplier_id, product_id, payment_method="private_advance")
        _set_2241_partner(db, order_id, None, None)
        data = _reconcile(client)
        items = _partner_items(data)
        assert len(items) == 1, items
        assert items[0]["expected_value"] == "垫付人"
        assert items[0]["actual_value"] == "未挂往来对象"
        assert data["status"] == "differences_found"
