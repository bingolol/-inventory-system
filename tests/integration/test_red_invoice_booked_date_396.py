"""#396 红字发票记账日口径：booked_date_l1 取红票自身开票日期，月结闸门拦同一日期。

红冲凭证与库存流水一律落 booked_date_l1，所以派发闸门的月结拦截必须与入账日期
同源；只拦原票业务日/变更日会让凭证落进已月结月份而不被拦。
"""
import calendar
from datetime import date
from decimal import Decimal

from factories import api_create_product
from models import Invoice
from models_finance import AccountPeriod, Ledger
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_purchase_red_cascade_partial_return import (
    _no_line_red_correction, _partial_return, _purchase_with_certified_special,
    _red_purchase_return_move, _reverse,
)

RED_ISSUE_DATE = "2026-08-10"
RED_NET = Decimal("200.00")
RED_TAX = Decimal("26.00")
RED_GROSS = Decimal("226.00")


def _prepare_partial_return_with_red(client, db):
    """原票 2026-06-15 开具、部分退货后录一张 2026-08-10 开具的无行红字更正票。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _purchase_with_certified_special(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date="2026-06-18", quantity=1)
    red = _no_line_red_correction(
        client, db, blue, net=RED_NET, tax=RED_TAX, gross=RED_GROSS,
        issue_date=RED_ISSUE_DATE)
    return blue, red


def _close_month(db, year, month):
    ledger = db.query(Ledger).first()
    period = AccountPeriod(
        ledger_id=ledger.id, name=f"{year}-{month:02d}",
        date_start=date(year, month, 1),
        date_end=date(year, month, calendar.monthrange(year, month)[1]),
        state="closed")
    db.add(period)
    db.commit()
    return period


def test_red_issue_month_closed_blocks_reverse(client, db):
    """红票开票日落已月结月份 → 冲红被 PERIOD_CLOSED 拦，红票不入账。"""
    blue, red = _prepare_partial_return_with_red(client, db)
    period = _close_month(db, 2026, 8)
    try:
        response = _reverse(client, blue.id, red.id)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "PERIOD_CLOSED", response.text
        db.expire_all()
        assert db.get(Invoice, red.id).booked_date_l1 is None
    finally:
        db.delete(period)
        db.commit()


def test_red_issue_month_open_allows_reverse(client, db):
    """同构造、红票开票月未月结 → 可入账，凭证落红票开票日。"""
    blue, red = _prepare_partial_return_with_red(client, db)
    response = _reverse(client, blue.id, red.id)
    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(Invoice, red.id).booked_date_l1 == date(2026, 8, 10)
    assert _red_purchase_return_move(db, red.id).date_l1 == date(2026, 8, 10)
