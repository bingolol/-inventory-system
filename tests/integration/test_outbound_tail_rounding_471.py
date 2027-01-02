"""#471 出库尾差（HTTP 层）：分批出库清空库存后余值归零，总账与库存明细一致。"""
import uuid
from decimal import Decimal

from account_codes import INVENTORY_GOODS, MAIN_BUSINESS_COST
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, Invoice, OperationLog, ReturnAllocation, StockMove
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from test_support.reconciliation_fixtures import business_snapshot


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

    path = f"/api/sales/{tail_order_id}/return"
    facts = {"return_date": "2026-06-25", "reason": "部分退货",
             "items": [{"product_id": product_id, "quantity": 1}]}
    # Existing new architecture requires one stable actual-intent key. Preserve
    # a negative check that the old unkeyed route cannot insert a return.
    refused = client.post(path, headers=_h(), json=facts)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["data"]["field"] == "idempotency_key"
    assert db.query(ReturnAllocation).filter_by(order_id=tail_order_id,product_id=product_id).count() == 0
    body = {**facts, "idempotency_key": "tail-partial-" + uuid.uuid4().hex}
    response = client.post(path, headers=_h(), json=body)
    assert response.status_code == 200, response.text

    db.expire_all()
    allocation = db.query(ReturnAllocation).filter_by(
        order_id=tail_order_id, product_id=product_id).one()
    assert Decimal(str(allocation.original_cost)) == Decimal("29.93")
    assert Decimal(str(allocation.current_cost)) == Decimal("9.98")
    pool = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (1, Decimal("9.98"))
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("190.12")

    # The returned unit exists only from 6/25 onward. 6/05 cannot borrow it
    # from the future; keep this actual old-fixture request as a zero-write control.
    from tests.integration.test_ledger_identity import _physical_snapshot
    db.rollback()
    before_resale = dict(_physical_snapshot(db.get_bind()))
    rejected_attempt = uuid.uuid4().hex
    refused_resale = client.post("/api/sales/no-invoice", headers=_h(), json={
        "customer_id": customer_id, "business_date": "2026-06-05",
        "payment_status": "unpaid", "idempotency_key": rejected_attempt,
        "items": [{"product_id": product_id, "quantity": 1, "gross_unit_price": "101.00"}],
    })
    assert refused_resale.status_code == 422, refused_resale.text
    assert refused_resale.json()["error"]["code"] == "INVENTORY_COST_BASIS_INVALID"
    db.rollback()
    after_resale = dict(_physical_snapshot(db.get_bind()))
    # No business table changed. The sanctioned, independently committed
    # rejection audit must be the single append, not discarded from comparison.
    before_logs, after_logs = before_resale.pop("operation_logs"), after_resale.pop("operation_logs")
    assert after_resale == before_resale
    assert after_logs[:-1] == before_logs and len(after_logs) == len(before_logs) + 1
    log = db.get(OperationLog, after_logs[-1][0])
    from test_support.auth import TEST_ADMIN_USERNAME
    assert (log.account_id, log.operation, log.entity_type, log.entity_id, log.operator) == (
        get_account_id(), "failed", "sale_order", 0, TEST_ADMIN_USERNAME)
    assert log.business_source is None and log.created_at is not None
    assert "INVENTORY_COST_BASIS_INVALID" in log.detail and "2026-06-05" in log.detail
    assert rejected_attempt in log.detail and f"客户 #{customer_id}" in log.detail

    _sell(client, customer_id, product_id, [(1, "101.00")], date="2026-06-26")
    db.expire_all()
    pool = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("200.10")
    assert _net(db, INVENTORY_GOODS) == Decimal("0.00")
    body = _bs(client)
    assert Decimal(str(body["inventory"])) == Decimal("0")
    assert body["balanced"] is True


def test_full_cancellation_restores_exact_total_with_rounded_unit_cost(client, db):
    """两批进货合计 20000.01，清空后取消必须恢复原流水金额，不能拿舍入单价反算。"""
    supplier_id, _ = api_create_supplier(client, _h())
    customer_id, _ = api_create_customer(client, _h())
    product_id, _ = api_create_product(client, _h())
    _buy(client, supplier_id, product_id, [(19999, "1.00"), (1, "1.01")])
    sale_id = _sell(client, customer_id, product_id, [(20000, "2.02")])
    original = db.query(StockMove).filter_by(
        product_id=product_id, source_type="sale_order", source_id=sale_id).one()
    assert original.total_cost_l2 == Decimal("20000.01")
    booked_cost = _net(db, MAIN_BUSINESS_COST)
    response = client.post(f"/api/sales/{sale_id}/cancel", headers=_h())
    assert response.status_code == 200, response.text

    db.expire_all()
    restored = db.query(StockMove).filter_by(
        product_id=product_id, source_type="sale_order_reversal", source_id=sale_id).one()
    pool = db.query(Inventory).filter_by(product_id=product_id).one()
    assert restored.quantity_l1 == -original.quantity_l1 == pool.quantity_l4 == 20000
    assert (booked_cost, restored.total_cost_l2, pool.total_value_l4) == (original.total_cost_l2,) * 3
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("0")
    assert _net(db, INVENTORY_GOODS) == pool.total_value_l4
    assert Decimal(str(_bs(client)["inventory"])) == pool.total_value_l4
    moves = db.query(AccountMove).filter_by(source_type="sale_order", source_id=sale_id, state="posted").all()
    assert len(moves) == 2
    original_move = next(move for move in moves if not move.is_reversal)
    reversal = next(move for move in moves if move.is_reversal)
    assert reversal.reversed_entry_id == original_move.id
    assert _net(db, "1122") == Decimal("0")
    before_repeat = business_snapshot(db)
    repeat = client.post(f"/api/sales/{sale_id}/cancel", headers=_h())
    assert repeat.status_code == 409, repeat.text
    assert repeat.json()["error"]["code"] == "ORDER_INVALID_STATE"
    assert business_snapshot(db) == before_repeat


def _final_red_after_partial_return_setup(client, db):
    from tests.integration.test_sale_red_cascade_partial_return import (
        _partial_return, _quick_sale_multi_line, _switch_to_general,
    )

    _switch_to_general(client)
    supplier, _ = api_create_supplier(client, _h())
    product, _ = api_create_product(client, _h())
    _buy(client, supplier, product, [(19999, "1.00"), (1, "1.01")])
    blue, order = _quick_sale_multi_line(client, db, [(product, 20000, "2.00", "0.13")])
    _partial_return(client, order, [(product, 1)])
    return product, blue, order


def test_no_line_final_red_after_partial_return_is_refused(client, db):
    from tests.integration.test_sale_red_cascade_partial_return import (
        _no_line_red_correction, _reverse,
    )

    _, blue, _ = _final_red_after_partial_return_setup(client, db)
    red = _no_line_red_correction(
        client, db, blue, net=Decimal("39998.00"), tax=Decimal("5199.74"), gross=Decimal("45197.74"))
    from tests.integration.test_ledger_identity import _physical_snapshot
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    refused = _reverse(client, blue.id, red.id)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "不能猜原商品/剩余数量或重复冲回" in refused.json()["error"]["data"]["details"], refused.text
    db.rollback()
    assert _physical_snapshot(db.get_bind()) == before
    assert db.get(Invoice, red.id).booked_date_l1 is None


def test_final_red_after_partial_return_restores_locked_total(client, db):
    from tests.integration.test_sale_red_cascade_partial_return import (
        _multi_line_red_with_lines, _reverse,
    )

    product, blue, order = _final_red_after_partial_return_setup(client, db)
    red = _multi_line_red_with_lines(client, db, blue, [
        (0, 19999, "-39998.00", "-5199.74", "-45197.74"),
    ], change_type="correction")
    red_line, = red.items
    assert red_line.original_invoice_item_id == blue.items[0].id
    assert abs(red_line.quantity_l1) == 19999
    assert red.review_status_l1 == "confirmed"
    assert red.amount_with_tax_l1 == Decimal("-45197.74")
    result = _reverse(client, blue.id, red.id)
    assert result.status_code == 200, result.text
    db.expire_all()
    pool = db.query(Inventory).filter_by(product_id=product).one()
    assert pool.quantity_l4 == 20000
    assert pool.total_value_l4 == Decimal("20000.01")
    assert _net(db, INVENTORY_GOODS) == pool.total_value_l4
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("0")
    allocations = db.query(ReturnAllocation).filter_by(order_type="sale_order", order_id=order).all()
    assert sum(row.quantity for row in allocations) == 20000
    assert sum(row.current_cost for row in allocations) == pool.total_value_l4
