"""Real purchasing, sale and return remain usable without a report-layer stock dependency."""
import builtins
from decimal import Decimal

from account_codes import INVENTORY_GOODS, MAIN_BUSINESS_COST
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Inventory, OperationLog, StockMove
from test_support.auth import TEST_ADMIN_USERNAME
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_outbound_tail_rounding_471 import _buy, _sell, _net, _bs


def test_inventory_transactions_and_rejection_do_not_import_report_valuation(client, db, fresh_tables, monkeypatch):
    aid = get_account_id()
    headers = make_headers(account_id=aid)
    supplier, _ = api_create_supplier(client, headers)
    customer, _ = api_create_customer(client, headers)
    product, _ = api_create_product(client, headers)

    import_original = builtins.__import__
    blocked_callers = {"engine_inventory", "rules.runtime_checks", "services.return_allocation",
                       "services.opening_balance_rebuild", "services.business_readiness"}

    def prohibit_reverse_dependency(name, globals=None, locals=None, fromlist=(), level=0):
        caller = (globals or {}).get("__name__")
        if name == "reports.inventory" and caller in blocked_callers:
            raise AssertionError(f"{caller} imported the reporting layer for stock valuation")
        return import_original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", prohibit_reverse_dependency)
    _buy(client, supplier, product, [(5, "10.25")])
    sale = _sell(client, customer, product, [(2, "30.00")])
    returned = client.post(f"/api/sales/{sale}/return", headers=headers, json={
        "return_date": "2026-06-25", "reason": "合成库存退货",
        "idempotency_key": "boundary-return-1",
        "items": [{"product_id": product, "quantity": 1}],
    })
    assert returned.status_code == 200, returned.text

    db.expire_all()
    pool = db.query(Inventory).filter_by(account_id=aid, product_id=product).one()
    assert (pool.quantity_l4, pool.total_value_l4, pool.average_cost_l4) == (
        4, Decimal("41.00"), Decimal("10.250000"))
    moves = db.query(StockMove).filter_by(account_id=aid, product_id=product).order_by(StockMove.id).all()
    assert [(m.quantity_l1, m.total_cost_l2) for m in moves] == [
        (Decimal("5"), Decimal("51.25")), (Decimal("-2"), Decimal("20.50")),
        (Decimal("1"), Decimal("10.25"))]
    assert _net(db, INVENTORY_GOODS) == Decimal("41.00")
    assert _net(db, MAIN_BUSINESS_COST) == Decimal("10.25")

    overview = client.get("/api/reports/overview", headers=headers)
    assert overview.status_code == 200, overview.text
    assert Decimal(str(overview.json()["total_stock_value"])) == Decimal("41.00")
    report = _bs(client)
    assert report["balanced"] is True
    assert Decimal(str(report["inventory"])) == Decimal("41.00")

    # No business or original audit changes when actual available inventory is insufficient.
    db.rollback()
    before = dict(_physical_snapshot(db.get_bind()))
    rejected = client.post("/api/sales/no-invoice", headers=headers, json={
        "customer_id": customer, "business_date": "2026-06-26",
        "payment_status": "unpaid", "idempotency_key": "boundary-oversell-1",
        "items": [{"product_id": product, "quantity": 5, "gross_unit_price": "30.00"}],
    })
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "库存不足" in rejected.json()["error"]["message"]
    db.rollback()
    after = dict(_physical_snapshot(db.get_bind()))
    original_log_rows = before.pop("operation_logs")
    actual_log_rows = after.pop("operation_logs")
    # The API deliberately records a rejected no-invoice attempt outside the
    # rolled-back business transaction. Every preexisting row remains intact;
    # no other table (including audit/auth records) may change.
    assert after == before
    assert len(actual_log_rows) == len(original_log_rows) + 1
    assert actual_log_rows[:-1] == original_log_rows
    failure = db.query(OperationLog).filter_by(id=actual_log_rows[-1][0]).one()
    assert (failure.account_id, failure.operator, failure.operation,
            failure.entity_type, failure.entity_id, failure.business_source) == (
        aid, TEST_ADMIN_USERNAME, "failed", "sale_order", 0, None)
    assert failure.detail == (
        f"无票销售被拒绝：VALIDATION_ERROR；{rejected.json()['error']['message']}；"
        f"幂等键 boundary-oversell-1，客户 #{customer}，1 行")
