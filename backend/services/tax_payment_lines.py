"""缴款借方行派生：缴款校验与申报状态展示共用同一套口径。"""
from __future__ import annotations

from decimal import Decimal

from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from account_codes import INCOME_TAX_PAYABLE, VAT_SMALL_SCALE, VAT_UNPAID

_ACCOUNT_NAMES = None


def _account_name(code: str) -> str:
    global _ACCOUNT_NAMES
    if _ACCOUNT_NAMES is None:
        from finance_integration import CHART_OF_ACCOUNTS
        _ACCOUNT_NAMES = {item_code: name for item_code, name, _ in CHART_OF_ACCOUNTS}
    return _ACCOUNT_NAMES.get(code, code)


def _line(code: str, amount) -> dict:
    return {
        "account_code": code,
        "account_name": _account_name(code),
        "amount": _d(amount).quantize(Q2, rounding=ROUND_HALF_UP),
    }


def derive_tax_debit_lines(tax_type: str, declared, *, vat_type: str | None = None,
                           surcharge_components=()) -> list[dict]:
    """按申报快照派生借方行；不在此处做可缴性校验。"""
    declared = _d(declared).quantize(Q2, rounding=ROUND_HALF_UP)
    if tax_type == "vat":
        code = VAT_UNPAID if vat_type == "general" else VAT_SMALL_SCALE
        return [_line(code, declared)]
    if tax_type == "surcharge":
        lines = []
        for code, amount in surcharge_components:
            value = _d(amount).quantize(Q2, rounding=ROUND_HALF_UP)
            if value > 0:
                lines.append(_line(code, value))
        return lines
    if tax_type == "income_tax":
        return [_line(INCOME_TAX_PAYABLE, declared)]
    return []
