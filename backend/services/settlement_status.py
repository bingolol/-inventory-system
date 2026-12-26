"""结算状态与剩余金额的统一派生（#381 共享纯函数，#477 接入退货净额与待核）。

应收、应付、个人垫付只提供各自的事实（应结总额、已结金额、是否需要人工核对），
未结/部分结清/已结清/待核与剩余金额的判定只在这里保留一份实现。
待核时不猜总额与余额，避免按原单总额继续付款或催款。
"""
from decimal import Decimal

from enums import PaymentStatus
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP


def _q(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def derive_settlement(total, settled, *, needs_review: bool = False) -> dict:
    """按应结总额与已结金额派生状态与剩余金额。

    needs_review=True 表示存在无法核对的退货证据：总额与剩余金额都不可知，
    状态为 needs_review（待核），不用原单总额兜底。
    """
    if needs_review:
        return {
            "total": None,
            "settled": _q(settled),
            "remaining": None,
            "status": PaymentStatus.NEEDS_REVIEW,
        }
    total = _q(total)
    settled = _q(settled)
    remaining = max(total - settled, Decimal("0.00")).quantize(Q2, rounding=ROUND_HALF_UP)
    if settled <= 0:
        status = PaymentStatus.UNPAID
    elif settled < total:
        status = PaymentStatus.PARTIAL
    else:
        status = PaymentStatus.PAID
    return {
        "total": total,
        "settled": settled,
        "remaining": remaining,
        "status": status,
    }
