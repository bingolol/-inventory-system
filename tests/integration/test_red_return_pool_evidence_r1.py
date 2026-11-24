"""R1 取证钉子升级（R2b/B-2）：采购退货路线的库存价值穿底守卫。

R1 现状取证（2026-11-11，worktree fix/r1-func-report）：红字采购退货在池不足
时仍 200 成功，退货后池 qty=0、total_value_l4=-20.00——与整单取消同型的价值
穿底在退货路线可复现，当时按「只取证不修」钉住。

R2b 决策（bigboss 定稿）：退货路线加同款池吸收守卫，口径与整单取消一致——
显式拦截，不做均价冲销+差额科目；守卫只在冲回 > 剩余价值时拦，未售出、
池充足的部分退货照常成功。本文件相应升级：
- 池不足退货 → 409 PURCHASE_RETURN_COST_POOL_INSUFFICIENT，整体回滚；
- 池充足的部分退货 → 照常 200（反向用例）。
"""
import uuid
from decimal import Decimal

from helpers import get_account_id, make_headers, extract_data
from factories import api_create_product, api_create_supplier

HEADERS = make_headers(operator="user", account_id=get_account_id())


def _purchase(client, supplier_name, product_id, qty, unit_price):
    amount = (Decimal(str(unit_price)) * qty).quantize(Decimal("0.01"))
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-RED-{uuid.uuid4().hex[:8]}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": str(amount), "tax_amount": "0.00", "tax_rate": "0.00",
        "counterparty_name": supplier_name, "seller_name": supplier_name,
        "buyer_name": "本公司", "issue_date": "2026-06-01",
        "business_date": "2026-06-01",
        "purchase_order_action": "auto_create",
        "payment_method": "company",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price), "tax_rate": "0.00"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return extract_data(resp.json())["related_order_id"]


def _sale(client, product_id, qty, unit_price):
    amount = (Decimal(str(unit_price)) * qty).quantize(Decimal("0.01"))
    resp = client.post("/api/invoices/quick", json={
        "certification_status": "n_a",
        "is_red_invoice": False,
        "invoice_no": f"INV-RED-OUT-{uuid.uuid4().hex[:8]}",
        "direction": "out", "invoice_type": "ordinary",
        "amount_with_tax": str(amount), "tax_amount": "0.00", "tax_rate": "0.00",
        "counterparty_name": "测试客户", "seller_name": "本公司",
        "buyer_name": "测试客户", "issue_date": "2026-06-15",
        "business_date": "2026-06-15",
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price), "tax_rate": "0.00"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return extract_data(resp.json())["related_order_id"]


def _pool(db, product_id):
    from models import Inventory
    return db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == product_id,
    ).first()


def _error_body(resp):
    payload = resp.json()
    body = payload.get("entity") if isinstance(payload.get("entity"), dict) else payload
    if "error" in body:
        return body["error"]
    raise AssertionError(f"错误响应结构变化：{payload}")


def test_return_rejected_when_pool_insufficient_and_rolls_back(client, db):
    """池不足时退货被拒且回滚（R1 钉子升级：原行为 200 且池冲成 -20.00）"""
    from models import StockMove

    _, sjson = api_create_supplier(client, HEADERS)
    supplier_name = extract_data(sjson)["name"]
    pid, _ = api_create_product(client, HEADERS)

    purchase_a = _purchase(client, supplier_name, pid, 5, "10.00")
    _purchase(client, supplier_name, pid, 5, "2.00")
    _sale(client, pid, 5, "6.00")

    db.expire_all()
    pool = _pool(db, pid)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, Decimal("30.00")), \
        f"退货前池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    resp = client.post(f"/api/purchases/{purchase_a}/return", json={
        "return_date": "2026-06-20", "reason": "R2B 守卫：池不足退货",
        "items": [{"product_id": pid, "quantity": 5}],
    }, headers=HEADERS)
    assert resp.status_code == 409, resp.text
    err = _error_body(resp)
    assert err["code"] == "PURCHASE_RETURN_COST_POOL_INSUFFICIENT", err
    assert "30.00" in err["message"] and "50.00" in err["message"], err["message"]

    # 回滚钉子：该单无退货冲红流水、池未被改写、原单状态不变
    db.expire_all()
    assert db.query(StockMove).filter(
        StockMove.source_type == "purchase_order_reversal",
        StockMove.source_id == purchase_a,
    ).count() == 0
    assert client.get(f"/api/purchases/{purchase_a}", headers=HEADERS).json()[
        "status"] == "completed"
    pool = _pool(db, pid)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (5, Decimal("30.00"))


def test_return_succeeds_when_pool_sufficient(client, db):
    """反向用例：池充足的部分退货照常成功（守卫只拦穿底，不堵合法退货）"""
    _, sjson = api_create_supplier(client, HEADERS)
    supplier_name = extract_data(sjson)["name"]
    pid, _ = api_create_product(client, HEADERS)

    purchase_a = _purchase(client, supplier_name, pid, 5, "10.00")
    _purchase(client, supplier_name, pid, 5, "2.00")

    db.expire_all()
    pool = _pool(db, pid)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (10, Decimal("60.00")), \
        f"退货前池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    resp = client.post(f"/api/purchases/{purchase_a}/return", json={
        "return_date": "2026-06-20", "reason": "R2B 反向：池充足部分退货",
        "items": [{"product_id": pid, "quantity": 2}],
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text

    # 冲回 2 件按原成本 10 → 池 qty 8 / value 40，无穿底
    db.expire_all()
    pool = _pool(db, pid)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (8, Decimal("40.00")), \
        f"池终值变化了，请更新本用例: qty={pool.quantity_l4} value={pool.total_value_l4}"
