"""Regression coverage for the legacy MCP sales-order list."""
import asyncio
import json
from datetime import datetime
from decimal import Decimal

from factories import make_customer
from mcp_server import account_context, server
from models import Account, SaleOrder


def test_list_sale_orders_returns_customers_without_crossing_accounts(db, monkeypatch):
    first = db.query(Account).filter_by(code="test").one()
    other = Account(
        name="其他测试账本", type="company", code="other-test-sales",
        taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city",
    )
    empty = Account(
        name="空测试账本", type="company", code="empty-test-sales",
        taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city",
    )
    db.add_all([other, empty])
    db.flush()
    customer = make_customer(db, first.id)
    customer_id, first_id, other_id, empty_id = customer.id, first.id, other.id, empty.id

    def add_order(account_id, order_no, sale_date, buyer_id):
        row = SaleOrder(
            account_id=account_id, order_no=order_no, customer_id=buyer_id,
            order_type="retail", payment_status="paid", status="completed",
            sale_date_l1=sale_date, total_price_l1=Decimal("12.34"),
        )
        db.add(row)
        db.flush()
        return {
            "id": row.id, "order_no": order_no, "customer_id": buyer_id,
            "sale_date": sale_date.isoformat(), "total_price": 12.34,
            "payment_status": "paid", "status": "completed",
        }

    named = add_order(first_id, "SO-TEST-1", datetime(2026, 1, 2), customer_id)
    other_order = add_order(other_id, "SO-TEST-OTHER", datetime(2026, 1, 3), None)
    walk_in = add_order(first_id, "SO-TEST-2", datetime(2026, 1, 1), None)
    db.commit()

    def listed(account_id):
        monkeypatch.setattr(account_context, "_current_account_id", account_id)
        response = asyncio.run(server.call_tool("list_sale_orders", {}))
        assert isinstance(response, list), response
        return json.loads(response[0].text)

    assert listed(empty_id) == {"ok": True, "sale_orders": []}
    assert listed(first_id) == {"ok": True, "sale_orders": [named, walk_in]}
    assert listed(other_id) == {"ok": True, "sale_orders": [other_order]}
