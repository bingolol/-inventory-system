"""R1 同类排查取证：红字采购退货路径的库存价值穿底（只取证，不修口径）。

场景：A 单 5@10 + B 单 5@2 → 池 60 → 销售 5 件按均价 6 出库 → 池 30 →
红字退货 A 单余量 5 件（allocate_return 累计应冲回−以前已冲回，冲回 50）。

实测（2026-11-11，worktree fix/r1-func-report）：红字退货 200 成功，
退货后池 qty=0、total_value_l4=-20.00 —— 与整单取消守卫（本票已修）同型的
价值穿底在红字退货路线仍可复现。该路线是设计内的售后退货入口（#104/#162），
引擎级拦截会把它堵死；是否在 return_purchase_order 加同款守卫属口径决策，
本票不改，本用例只钉住当前行为作跟进证据。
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
        "purchase_order_action": "auto_create",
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
        "sale_order_action": "auto_create",
        "items": [{"product_id": product_id, "quantity": qty,
                   "unit_price": str(unit_price), "tax_rate": "0.00"}],
    }, headers=HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return extract_data(resp.json())["related_order_id"]


def test_red_return_can_drive_pool_negative(client, db):
    """取证钉子：红字退货余量把库存价值冲成负数是当前的实际行为，不改口径。"""
    from models import Inventory

    _, sjson = api_create_supplier(client, HEADERS)
    supplier_name = extract_data(sjson)["name"]
    pid, _ = api_create_product(client, HEADERS)

    purchase_a = _purchase(client, supplier_name, pid, 5, "10.00")
    _purchase(client, supplier_name, pid, 5, "2.00")
    _sale(client, pid, 5, "6.00")

    db.expire_all()
    pool = db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == pid,
    ).first()
    assert (pool.quantity_l4, float(pool.total_value_l4)) == (5, 30.00), \
        f"退货前池异常: qty={pool.quantity_l4} value={pool.total_value_l4}"

    resp = client.post(f"/api/purchases/{purchase_a}/return", json={
        "return_date": "2026-06-20", "reason": "R1 取证：红字退货余量",
        "items": [{"product_id": pid, "quantity": 5}],
    }, headers=HEADERS)
    assert resp.status_code == 200, resp.text

    db.expire_all()
    pool = db.query(Inventory).filter(
        Inventory.account_id == get_account_id(),
        Inventory.product_id == pid,
    ).first()
    # 钉住当前行为（不是期望口径）：冲回 50 > 池 30，价值被冲成 -20.00
    assert (pool.quantity_l4, float(pool.total_value_l4)) == (0, -20.00), \
        f"红字退货后的池终值变化了，请更新本取证钉子: qty={pool.quantity_l4} value={pool.total_value_l4}"
