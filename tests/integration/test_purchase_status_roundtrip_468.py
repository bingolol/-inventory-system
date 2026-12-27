"""集成测试：#468 采购单状态往返（缺陷 5）。

已完成采购单通过 PUT /api/purchases/{id} 改回待处理、再改回已完成，
修复前会重复入库并重复确认应付（2 件 100 元变 4 件 200 元）。
"""
import uuid
from decimal import Decimal

from helpers import extract_data, get_account_id, make_headers
from factories import api_create_product, api_create_supplier

HEADERS = make_headers()

_PUR_INV_COUNTER = 0


def _next_purchase_inv_no():
    global _PUR_INV_COUNTER
    _PUR_INV_COUNTER += 1
    return f"INV-468-{uuid.uuid4().hex[:8]}-{_PUR_INV_COUNTER}"


def _create_purchase_via_invoice(client, supplier_name, product_id, qty=2, unit_price=50):
    """通过进项发票自动生成已完成采购单（普票、税额 0，价税合计 = qty × unit_price）。"""
    unit_price_d = Decimal(str(unit_price))
    amount = (unit_price_d * qty).quantize(Decimal("0.01"))
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": _next_purchase_inv_no(),
        "direction": "in",
        "invoice_type": "ordinary",
        "amount_with_tax": str(amount),
        "tax_amount": "0.00",
        "tax_rate": "0",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name,
        "buyer_name": "本公司",
        "issue_date": "2026-06-01",
        "business_date": "2026-06-01",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price_d), "tax_rate": "0"}],
        "purchase_order_action": "auto_create",
        "payment_method": "company",
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), f"通过发票创建采购单失败: {resp.text}"
    purchase_id = extract_data(resp.json()).get("related_order_id")
    assert purchase_id is not None, f"发票未生成采购单: {resp.text}"
    return purchase_id


def _error_body(resp):
    payload = resp.json()
    if "error" in payload:
        return payload["error"]
    entity = payload.get("entity") or {}
    assert "error" in entity, f"错误响应结构变化：{payload}"
    return entity["error"]


def _pool(db, product_id):
    from models import Inventory
    return db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == product_id,
    ).one()


def _journal_counts(db, order_id):
    from models import AccountMove
    rows = db.query(AccountMove.is_reversal).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
    ).all()
    return (sum(1 for (rev,) in rows if not rev), sum(1 for (rev,) in rows if rev))


def _payable_credit(db, order_id):
    from models_finance import AccountMove, AccountMoveLine, LedgerAccount
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
        LedgerAccount.code == "2202",
    ).all()
    return sum(
        (Decimal(str(credit)) - Decimal(str(debit)) for debit, credit in rows),
        Decimal("0.00"),
    )


def _seed_completed_purchase(client, db):
    sid, sjson = api_create_supplier(client, HEADERS)
    pid, _ = api_create_product(client, HEADERS)
    supplier_name = extract_data(sjson).get("name")
    order_id = _create_purchase_via_invoice(client, supplier_name, pid)
    db.expire_all()
    pool = _pool(db, pid)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (2, Decimal("100.00")), \
        f"造数后库存异常: {pool.quantity_l4}/{pool.total_value_l4}"
    assert _journal_counts(db, order_id) == (1, 0)
    assert _payable_credit(db, order_id) == Decimal("100.00")
    return order_id, pid


class TestPurchaseStatusRoundTripHttp:
    def test_put_pending_rejected_then_completed_does_not_duplicate(self, client, db):
        order_id, pid = _seed_completed_purchase(client, db)

        resp = client.put(f"/api/purchases/{order_id}", json={"status": "pending"}, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        error = _error_body(resp)
        assert error["code"] == "ORDER_INVALID_STATE", error

        # 拒绝不留半笔记录
        db.expire_all()
        assert client.get(f"/api/purchases/{order_id}", headers=HEADERS).json()["status"] == "completed"
        pool = _pool(db, pid)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (2, Decimal("100.00"))
        assert _journal_counts(db, order_id) == (1, 0)
        assert _payable_credit(db, order_id) == Decimal("100.00")

        # 重复确认被拒绝，不能二次入库或确认应付
        resp2 = client.put(f"/api/purchases/{order_id}", json={"status": "completed"}, headers=HEADERS)
        assert resp2.status_code == 409 and "ORDER_NOT_EDITABLE" in resp2.text, resp2.text
        db.expire_all()
        assert client.get(f"/api/purchases/{order_id}", headers=HEADERS).json()["status"] == "completed"
        pool = _pool(db, pid)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (2, Decimal("100.00"))
        assert _journal_counts(db, order_id) == (1, 0)
        assert _payable_credit(db, order_id) == Decimal("100.00")

    def test_put_items_with_pending_rejected_without_reversal(self, client, db):
        order_id, pid = _seed_completed_purchase(client, db)

        resp = client.put(f"/api/purchases/{order_id}", json={
            "status": "pending",
            "items": [{"product_id": pid, "quantity": 2, "unit_price": 50, "tax_rate": 0}],
        }, headers=HEADERS)
        assert resp.status_code == 409, resp.text
        assert _error_body(resp)["code"] == "ORDER_INVALID_STATE"

        db.expire_all()
        assert client.get(f"/api/purchases/{order_id}", headers=HEADERS).json()["status"] == "completed"
        pool = _pool(db, pid)
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (2, Decimal("100.00"))
        assert _journal_counts(db, order_id) == (1, 0)
        assert _payable_credit(db, order_id) == Decimal("100.00")

    def test_cancelled_cannot_revert_to_pending(self, client, db):
        order_id, pid = _seed_completed_purchase(client, db)

        resp = client.post(f"/api/purchases/{order_id}/cancel", headers=HEADERS)
        assert resp.status_code == 200, resp.text

        resp2 = client.put(f"/api/purchases/{order_id}", json={"status": "pending"}, headers=HEADERS)
        assert resp2.status_code == 409, resp2.text
        assert _error_body(resp2)["code"] == "ORDER_INVALID_STATE"

        db.expire_all()
        assert client.get(f"/api/purchases/{order_id}", headers=HEADERS).json()["status"] == "cancelled"
        assert _journal_counts(db, order_id) == (1, 1)
        assert _payable_credit(db, order_id) == Decimal("0.00")
