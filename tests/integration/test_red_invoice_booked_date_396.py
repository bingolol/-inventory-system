"""红字发票记账日口径：booked_date_l1 取红票自身开票日期，月结闸门拦同一日期。

红冲凭证与库存流水一律落 booked_date_l1，所以派发闸门的月结拦截必须与入账日期
同源；只拦原票业务日/变更日会让凭证落进已月结月份而不被拦。
"""
import calendar
from datetime import date
from decimal import Decimal

from factories import api_create_product
from models import Invoice
from models_finance import AccountPeriod
from helpers import get_account_id
from services.general_ledger_identity import get_existing_ledger_id
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_purchase_invoice_vat import _headers, _switch_to_general
from tests.integration.test_purchase_red_cascade_partial_return import (
    _line_red_correction, _partial_return, _purchase_with_certified_special,
    _red_purchase_return_move, _reverse,
)

RED_ISSUE_DATE = "2026-08-10"
RED_NET = Decimal("200.00")
RED_TAX = Decimal("26.00")
RED_GROSS = Decimal("226.00")


def _prepare_partial_return_with_red(client, db):
    """原采购06-15、06-18退货、06-20实际更正、08-10开具明确原行的红票并正式复核。"""
    _switch_to_general(client)
    product_id, _ = api_create_product(client, _headers())
    blue, order_id = _purchase_with_certified_special(client, db, product_id)
    _partial_return(client, order_id, product_id, return_date="2026-06-18", quantity=1)
    red = _line_red_correction(
        client, db, blue, quantity=2, net=RED_NET, tax=RED_TAX, gross=RED_GROSS,
        issue_date=RED_ISSUE_DATE, change_date="2026-06-20")
    assert red.original_business_date_l1 == date(2026, 6, 15)
    assert red.change_date_l1 == date(2026, 6, 20)
    assert red.issue_date_l1.date() == date(2026, 8, 10)
    return blue, red


def _close_month(db, year, month):
    # Isolated closed-period setup; select the actual account's permanent GL.
    ledger_id = get_existing_ledger_id(db, get_account_id())
    assert ledger_id is not None
    period = AccountPeriod(
        ledger_id=ledger_id, name=f"{year}-{month:02d}",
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
        db.rollback()
        before = _physical_snapshot(db.get_bind())
        response = _reverse(client, blue.id, red.id)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "PERIOD_CLOSED", response.text
        db.expire_all()
        assert db.get(Invoice, red.id).booked_date_l1 is None
        db.rollback()
        assert _physical_snapshot(db.get_bind()) == before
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
    move = _red_purchase_return_move(db, red.id)
    assert move.date_l1 == date(2026, 8, 10)
    assert move.amount_total_l2 == RED_GROSS
