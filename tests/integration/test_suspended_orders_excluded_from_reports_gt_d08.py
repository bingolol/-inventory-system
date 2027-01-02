"""GT-D08：挂起（未来属期）单据不入账，也不得进入报表。

账务层已经排除（_event_handlers 对 SUSPENDED 直接 return，无凭证/无 stock_moves），
但 crud.finance.tax_declarations 的无票销售取数只排除了 CANCELLED，把挂起单的
销项计入了月度报表——同一事实两套口径。

判据：挂起期间 12 月报表销项 0；属期到达确认后只出现一套数，重复确认不重复计入。
"""
import uuid
from datetime import date

from factories import api_create_customer, api_create_opening_stock, api_create_product
from helpers import make_headers
from models import SaleOrder, StockMove
from models_finance import AccountMove


def _headers():
    return make_headers(operator="user", account_id=1)


def _report(client, year, month):
    response = client.get("/api/tax-report/monthly",
                          params={"year": year, "month": month}, headers=_headers())
    assert response.status_code == 200, response.text
    body = response.json()
    return body.get("data") or body


def _create_suspended_sale(client, product_id, customer_id):
    """业务日期已到但被强制判为未来日期，制造一张可确认的挂起单。"""
    response = client.post("/api/sales/no-invoice", json={
        "business_date": "2026-03-05",
        "customer_id": customer_id,
        "payment_status": "unpaid",
        "items": [{"product_id": product_id, "quantity": 2,
                   "gross_unit_price": "23400.00"}],
        "idempotency_key": f"gt08-{uuid.uuid4().hex[:12]}",
    }, headers=_headers())
    assert response.status_code == 200, response.text


def test_suspended_sale_excluded_then_confirmed_counts_once(client, db, monkeypatch):
    product_id, _ = api_create_product(client, _headers())
    customer_id, _ = api_create_customer(client, _headers())
    api_create_opening_stock(client, _headers(), [(product_id, 1000, "10.00")])
    moves_before = db.query(StockMove).count()

    # Advance the shared business clock, so the planner and writer agree.
    monkeypatch.setattr("policy.business_date._today", lambda: date(2026, 3, 4))
    _create_suspended_sale(client, product_id, customer_id)
    monkeypatch.setattr("policy.business_date._today", lambda: date(2026, 3, 6))
    db.expire_all()
    order = db.query(SaleOrder).order_by(SaleOrder.id.desc()).first()
    assert order.status == "suspended"
    assert db.query(StockMove).count() == moves_before, "挂起单不得产生库存流水"
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "sale_order",
        AccountMove.source_id == order.id).count() == 0, "挂起单不得生成凭证"

    body = _report(client, 2026, 3)
    assert body["output_tax_l1"] == "0.00", "挂起单的销项不得进入月度报表"
    assert body["output_total"] == "0.00"

    # 属期已到：确认后补记库存/凭证，报表只出现一套数
    confirm = client.post(f"/api/sales/{order.id}/confirm-suspension", headers=_headers())
    assert confirm.status_code == 200, confirm.text
    db.expire_all()
    order = db.query(SaleOrder).filter(SaleOrder.id == order.id).one()
    assert order.status == "completed"
    assert db.query(StockMove).count() == moves_before + 1, "确认后只出库一次"
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "sale_order",
        AccountMove.source_id == order.id).count() == 1, "确认后只过账一次"

    counted = _report(client, 2026, 3)
    assert counted["output_tax_l1"] == str(order.tax_amount_l1)
    assert counted["output_total"] == str(
        order.total_price_l1 - order.tax_amount_l1)

    # 重复确认被状态机拒绝，报表不得翻倍
    again = client.post(f"/api/sales/{order.id}/confirm-suspension", headers=_headers())
    assert again.status_code == 409, again.text
    assert _report(client, 2026, 3)["output_tax_l1"] == str(order.tax_amount_l1)
