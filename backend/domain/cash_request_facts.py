"""Pure normalization for payment and receipt request fingerprints."""
from decimal import Decimal
from typing import Any

from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP


def money(value: Any) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def business_date(value: Any):
    return value.date() if hasattr(value, "date") else value
