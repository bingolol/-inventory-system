"""往来对账的排他截止与历史状态：账本和业务日完全使用合成数据。"""
from datetime import datetime
from decimal import Decimal

import pytest

import database
import models
from enums import OrderStatus, OrderType, PaymentMethod, PaymentStatus
from helpers import get_account_id, make_headers
from operation_result import EntityType


@pytest.mark.parametrize("party_type", ["customer", "supplier"])
def test_period_opening_and_closing_follow_business_day_not_current_status(client, party_type):
    """期首当日归本期、含期末亚秒、次日全天不回灌，汇总与明细同口径。"""
    account_id = get_account_id()
    supplier = party_type == "supplier"
    order_model = models.PurchaseOrder if supplier else models.SaleOrder
    partner_model = models.Supplier if supplier else models.Customer
    partner_field = "supplier_id" if supplier else "customer_id"
    order_date = "purchase_date_l1" if supplier else "sale_date_l1"
    link_type = (EntityType.PURCHASE_ORDER if supplier else EntityType.SALE_ORDER).value
    first = datetime(2026, 9, 1)
    last = datetime(2026, 9, 30, 23, 59, 59, 900000)
    next_day = datetime(2026, 10, 1)

    with database.SessionLocal() as db:
        partner = partner_model(account_id=account_id, name="虚构边界往来")
        other = partner_model(account_id=account_id, name="虚构其他往来")
        ledger = models.Account(name="虚构隔离账本", code="CUT-OFF-OTHER", type="company",
                                taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="city")
        db.add_all([partner, other, ledger])
        db.flush()
        foreign = partner_model(account_id=ledger.id, name=partner.name)
        db.add(foreign)
        db.flush()

        def order(no, day, amount, status, *, owner=partner):
            attrs = {partner_field: owner.id, order_date: day}
            if supplier:
                attrs["payment_method"] = PaymentMethod.COMPANY
            row = order_model(account_id=owner.account_id, order_no=no, order_type=OrderType.RETAIL,
                              status=OrderStatus.COMPLETED, total_price_l1=Decimal(amount),
                              payment_status=status, **attrs)
            db.add(row)
            db.flush()
            return row.id

        def settle(order_id, day, amount, *, owner=partner):
            fields = dict(account_id=owner.account_id, settled_entity_type=link_type,
                          settled_entity_id=order_id, amount_l1=Decimal(amount))
            if supplier:
                row = models.Payment(payment_type="purchase", payment_date_l1=day,
                                     payment_method=PaymentMethod.COMPANY,
                                     withholding_tax_amount_l1=Decimal("0"), **fields)
            else:
                row = models.Receipt(receipt_type="sale", receipt_date_l1=day,
                                     receipt_method=PaymentMethod.COMPANY, **fields)
            db.add(row)

        old = order("CUT-OLD", datetime(2026, 8, 20), "113", PaymentStatus.PAID)
        now = order("CUT-FIRST", first, "100", PaymentStatus.PAID)
        micro = order("CUT-LAST", last, "20", PaymentStatus.PAID)
        later = order("CUT-NEXT", next_day, "30", PaymentStatus.PARTIAL)
        settle(old, datetime(2026, 8, 31, 23, 59, 59, 900000), "13")
        settle(old, first, "40")
        settle(old, last, "10")
        settle(now, last, "20")
        settle(old, next_day, "50")
        settle(now, datetime(2026, 10, 1, 9), "80")
        settle(micro, datetime(2026, 10, 1, 9), "20")
        settle(later, datetime(2026, 10, 1, 9), "10")
        settle(order("CUT-OTHER", first, "500", PaymentStatus.PAID, owner=other), first, "500", owner=other)
        settle(order("CUT-FOREIGN", first, "600", PaymentStatus.PAID, owner=foreign), first, "600", owner=foreign)
        partner_id, foreign_id = partner.id, foreign.id
        db.commit()

    headers = make_headers(operator="user", account_id=account_id)
    amounts = ("opening_balance", "current_amount", "paid_amount", "closing_balance")

    def report(start, end):
        params = dict(party_type=party_type, start_date=start, end_date=end)
        summary = client.get("/api/reconciliations", headers=headers, params=params)
        detail = client.get("/api/reconciliations/detail", headers=headers,
                            params={**params, "partner_id": partner_id})
        outside = client.get("/api/reconciliations/detail", headers=headers,
                             params={**params, "partner_id": foreign_id})
        assert summary.status_code == detail.status_code == 200, (summary.text, detail.text)
        assert outside.status_code == 404, outside.text
        row = next(item for item in summary.json()["items"] if item["partner_id"] == partner_id)
        detail = detail.json()
        assert tuple(Decimal(str(row[key])) for key in amounts) == tuple(
            Decimal(str(detail[key])) for key in amounts)
        return tuple(Decimal(str(row[key])) for key in amounts), row, detail

    values, row, detail = report("2026-09-01", "2026-09-30")
    assert values == (Decimal("100"), Decimal("120"), Decimal("70"), Decimal("150"))
    assert (row["order_count"], row["unpaid_orders"]) == (2, 3)
    assert {item["description"].split()[-1]: item["payment_status"] for item in detail["items"]} == {
        "CUT-FIRST": PaymentStatus.PARTIAL, "CUT-LAST": PaymentStatus.UNPAID,
    }
    values, row, detail = report("2026-10-01", "2026-10-01")
    assert values == (Decimal("150"), Decimal("30"), Decimal("160"), Decimal("20"))
    assert (row["order_count"], row["unpaid_orders"]) == (1, 1)
    params = dict(party_type=party_type, start_date="2026-07-01", end_date="2026-07-31")
    empty_summary = client.get("/api/reconciliations", headers=headers, params=params)
    empty_detail = client.get("/api/reconciliations/detail", headers=headers,
                              params={**params, "partner_id": partner_id})
    assert empty_summary.status_code == empty_detail.status_code == 200
    assert empty_summary.json()["items"] == []
    assert all(Decimal(str(empty_detail.json()[key])) == 0 for key in amounts)
    assert empty_detail.json()["items"] == []
