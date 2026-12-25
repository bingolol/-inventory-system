"""#471 出库尾差（HTTP 层）：分批出库清空库存后余值归零，总账与库存明细一致。"""
import uuid
from decimal import Decimal

from account_codes import INVENTORY_GOODS, MAIN_BUSINESS_COST
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, ReturnAllocation, StockMove
from models_finance import AccountMoveLine, LedgerAccount


def _h():
    return make_headers(operator="user", account_id=get_account_id())


def _buy(client, supplier_id, product_id, lines, date="2026-06-01"):
    # 同一张单禁止同商品多行，按批价拆成多张采购单
    for q, p in lines:
        response = client.post("/api/purchases/no-invoice", json={
            "supplier_id": supplier_id, "business_date": date,
            "payment_method": "company", "payment_status": "unpaid", "purpose": "resale",
            "items": [{"product_id": product_id, "quantity": q, "unit_price": p}],
            "idempotency_key": f"buy-{uuid.uuid4().hex[:12]}",
            "evidence": "虚构签收单 2026-06-01",
        }, headers=_h())
        assert response.status_code == 200, response.text


def _sell(client, customer_id, product_id, lines, date="2026-06-05"):
    response = client.post("/api/sales/no-invoice", json={
        "customer_id": customer_id, "business_date": date,
        "payment_status": "unpaid",
        "idempotency_key": uuid.uuid4().hex,
        "items": [{"product_id": product_id, "quantity": q, "gross_unit_price": p} for q, p in lines],
    }, headers=_h())
    assert response.status_code == 200, response.text
    return response.json()["data"]["sale_id"]


def _net(db, code):
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code == code).all()
    return sum((Decimal(str(d or 0)) - Decimal(str(c or 0)) for d, c in rows), Decimal("0"))


def _bs(client):
    response = client.get("/api/financial-reports/balance-sheet",
                          params={"date": "2026-12-31"}, headers=_h())
    assert response.status_code == 200, response.text
    return response.json()


def test_twenty_split_sales_close_inventory_and_balance_sheet(client, db):
    supplier_id, _ = api_create_supplier(client, _h())
    customer_id, _ = api_create_customer(client, _h())
    product_id, _ = api_create_product(client, _h())
    _buy(client, supplier_id, product_id, [(10, "10.00"), (10, "10.01")])
    for _ in range(20):
        _sell(client, customer_id, product_id, [(1, "101.00")])

    db.expire_all()
    pool = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))

    moves = db.query(StockMove).filter_by(
        account_id=1, product_id=product_id, source_type="sale_order",
    ).order_by(StockMove.id).all()
    assert len(moves) == 20
    assert sum(Decimal(str(m.total_cost_l2)) for m in moves) == Decimal("200.10")
    last = moves[-1]
    assert (Decimal(str(last.unit_cost_l2)), Decimal(str(last.total_cost_l2))) == (
        Decimal("9.91"), Decimal("9.91"))
    assert last.cost_basis_json["rule"] == "last_outbound_remaining_value"
    assert last.cost_basis_json["rounding_tail"] == "-0.10"

    assert _net(db, MAIN_BUSINESS_COST) == Decimal("200.10")
    assert _net(db, INVENTORY_GOODS) == Decimal("0.00")
    body = _bs(client)
    assert Decimal(str(body["inventory"])) == Decimal("0")
    assert body["balanced"] is True


def test_tail_sale_partial_return_then_resell_keeps_total_cost(client, db):
    supplier_id, _ = api_create_supplier(client, _h())
    customer_id, _ = api_create_customer(client, _h())
    product_id, _ = api_create_product(client, _h())
    _buy(client, supplier_id, product_id, [(10, "10.00"), (10, "10.01")])
    for _ in range(17):
        _sell(client, customer_id, product_id, [(1, "101.00")])
    tail_order_id = _sell(client, customer_id, product_id, [(3, "101.00")])

    response = client.post(f"/api/sales/{tail_order_id}/return", headers=_h(), json={
        "return_date": "2026-06-25", "reason": "部分退货",
        "items": [{"product_id": product_id, "quantity": 1}],
    })
    assert response.status_code == 200, response.text

    db.expire_all()
    allocation = db.query(ReturnAllocation).filter_by(
        order_id=tail_order_id, product_id=product_id).one()
    assert Decimal(str(allocation.original_cost)) == Decimal("29.93")
    assert Decimal(str(allocation.current_cost)) == Decimal("9.98")
    pool = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (1, Decimal("9.98"))
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("190.12")

    _sell(client, customer_id, product_id, [(1, "101.00")])
    db.expire_all()
    pool = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("200.10")
    assert _net(db, INVENTORY_GOODS) == Decimal("0.00")
    body = _bs(client)
    assert Decimal(str(body["inventory"])) == Decimal("0")
    assert body["balanced"] is True
