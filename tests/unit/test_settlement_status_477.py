"""#477 结算状态共享纯函数：未结/部分/已结/超额/零额/待核边界（#381 共用）。"""
from decimal import Decimal

import pytest

from enums import ENUM_LABELS, PENDING_RECEIPT_PAYMENT_STATUSES, PaymentStatus
from services.settlement_status import derive_settlement


@pytest.mark.parametrize("total,settled,status,remaining", [
    ("100.00", "0.00", PaymentStatus.UNPAID, "100.00"),
    ("100.00", "40.00", PaymentStatus.PARTIAL, "60.00"),
    ("100.00", "100.00", PaymentStatus.PAID, "0.00"),
    ("100.00", "150.00", PaymentStatus.PAID, "0.00"),
    ("0.00", "0.00", PaymentStatus.UNPAID, "0.00"),
    ("50.00", "0.01", PaymentStatus.PARTIAL, "49.99"),
])
def test_derive_settlement_boundaries(total, settled, status, remaining):
    out = derive_settlement(Decimal(total), Decimal(settled))
    assert out["status"] == status
    assert out["total"] == Decimal(total)
    assert out["settled"] == Decimal(settled)
    assert out["remaining"] == Decimal(remaining)


def test_derive_settlement_needs_review_does_not_guess_total_or_remaining():
    out = derive_settlement(Decimal("100.00"), Decimal("40.00"), needs_review=True)
    assert out["status"] == PaymentStatus.NEEDS_REVIEW
    assert out["total"] is None
    assert out["remaining"] is None
    assert out["settled"] == Decimal("40.00")


def test_needs_review_status_has_label_and_is_not_pending_receipt_subset():
    assert ENUM_LABELS["payment_status"][PaymentStatus.NEEDS_REVIEW] == "待核"
    assert PaymentStatus.NEEDS_REVIEW not in PENDING_RECEIPT_PAYMENT_STATUSES
