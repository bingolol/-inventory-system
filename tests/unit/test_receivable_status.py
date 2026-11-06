"""#179 收款状态派生单元回归：净收款 vs 价税合计（services/receivable_status.py）。

判据必须是「该单累计净收款」而不是本次收款金额，分期收款要能累加、
红冲要能回退，缺真相源金额时拒绝而不是按 0 兜底（G-40）。
"""
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

import models
from enums import PaymentStatus
from errors import BusinessError
from services.receivable_status import (
    received_amount, recalculate_sale_order_status, snapshot, total_amount,
)

SALE_ORDER_ID = 100
RECEIVABLE = Decimal("2345.67")


@pytest.fixture
def order(db):
    db.add(models.Account(id=1, name="测试账本", type="company", code="t179",
                          taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
    sale = models.SaleOrder(
        id=SALE_ORDER_ID, account_id=1, order_no="XS179",
        total_price_l1=RECEIVABLE, payment_status=PaymentStatus.UNPAID,
        status="completed", sale_date_l1=datetime(2026, 7, 10),
    order_type='retail',
    )
    db.add(sale)
    db.flush()
    return sale


def _receipt(db, amount, *, reversal_of=None, related_type="sale_order", related_id=SALE_ORDER_ID):
    description = f"冲销收款 #{reversal_of}" if reversal_of else "虚构三态收款"
    receipt = models.Receipt(
        account_id=1, receipt_type="sale",
        settled_entity_type=related_type, settled_entity_id=related_id,
        amount_l1=Decimal(str(amount)), receipt_method="company",
        receipt_date_l1=datetime(2026, 7, 20), description=description,
    )
    db.add(receipt)
    db.flush()
    return receipt


def _status(db):
    snap = recalculate_sale_order_status(db, 1, SALE_ORDER_ID)
    return snap["status"], db.get(models.SaleOrder, SALE_ORDER_ID).payment_status


def test_no_receipt_is_unpaid(db, order):
    derived, written = _status(db)
    assert (derived, written) == (PaymentStatus.UNPAID, PaymentStatus.UNPAID)


def test_partial_receipt_is_partial(db, order):
    """应收 2,345.67 只收 1,000.00 —— 缺陷本体的原场景，必须停在 partial"""
    _receipt(db, "1000.00")
    snap = snapshot(db, 1, SALE_ORDER_ID)
    assert snap["status"] == PaymentStatus.PARTIAL
    assert snap["total"] == RECEIVABLE
    assert snap["received"] == Decimal("1000.00")
    assert snap["remaining"] == Decimal("1345.67")
    assert order.payment_status == PaymentStatus.UNPAID  # 未调 recalculate 前不改写
    derived, written = _status(db)
    assert (derived, written) == (PaymentStatus.PARTIAL, PaymentStatus.PARTIAL)


def test_installments_accumulate_before_paid(db, order):
    _receipt(db, "1000.00")
    assert _status(db)[0] == PaymentStatus.PARTIAL
    _receipt(db, "1345.67")
    assert _status(db) == (PaymentStatus.PAID, PaymentStatus.PAID)
    assert snapshot(db, 1, SALE_ORDER_ID)["remaining"] == Decimal("0.00")


def test_over_receipt_is_paid_with_zero_remaining(db, order):
    """超额收款按既有口径留作未核销预收：状态是 paid，剩余不得写成负数"""
    _receipt(db, "1500.00")
    _receipt(db, "1200.00")
    snap = snapshot(db, 1, SALE_ORDER_ID)
    assert snap["received"] == Decimal("2700.00")
    assert snap["remaining"] == Decimal("0.00")
    assert _status(db)[0] == PaymentStatus.PAID


def test_reversal_row_nets_off_and_rolls_status_back(db, order):
    first = _receipt(db, "1000.00")
    _receipt(db, "1345.67")
    assert _status(db)[0] == PaymentStatus.PAID

    _receipt(db, "-1345.67", reversal_of=first.id)
    assert received_amount(db, 1, SALE_ORDER_ID) == Decimal("1000.00")
    assert _status(db) == (PaymentStatus.PARTIAL, PaymentStatus.PARTIAL)


def test_receipts_of_other_orders_do_not_leak(db, order):
    _receipt(db, "999.00", related_type="sale_order", related_id=999)
    assert received_amount(db, 1, SALE_ORDER_ID) == Decimal("0.00")
    assert _status(db)[0] == PaymentStatus.UNPAID


def test_snapshot_returns_none_for_other_ledger_order(db, order):
    assert snapshot(db, 2, SALE_ORDER_ID) is None
    assert recalculate_sale_order_status(db, 2, SALE_ORDER_ID) is None


def test_missing_total_price_is_rejected_not_defaulted():
    """价税合计缺值不按 0 兜底，也不换用别的金额字段（G-40）"""
    blank = SimpleNamespace(id=SALE_ORDER_ID, order_no="XS179", total_price_l1=None)
    with pytest.raises(BusinessError) as excinfo:
        total_amount(blank)
    assert excinfo.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"
    assert excinfo.value.data["field"] == "SaleOrder.total_price_l1"
