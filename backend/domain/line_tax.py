"""行税额共享规则：兜底、单行三项平衡、整票行合计校验的唯一实现。

调用方只决定错误类型与文案，规则本身不再各自复制。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Optional, Sequence

from errors import BusinessError, ErrorCode
from utils import Q2
from utils.price import line_amount_from, line_tax_fallback_allowed, ROUND_HALF_UP


def _d(value) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _q(value) -> Decimal:
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class LineTax:
    net: Decimal
    tax: Decimal
    gross: Decimal

    def is_balanced(self) -> bool:
        return (_q(self.net) + _q(self.tax)) == _q(self.gross)


def resolve_line_tax(
    line_tax,
    *,
    line_count: int,
    header_tax,
    line_index: int = 1,
    missing_code: ErrorCode = ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED,
    missing_data: Optional[dict] = None,
) -> Decimal:
    """Return the usable line tax; missing value only falls back per 口径11."""
    if line_tax is not None:
        return _q(line_tax)
    if header_tax is None or not line_tax_fallback_allowed(line_count, header_tax):
        data = {"line": line_index} if missing_data is None else missing_data
        raise BusinessError(code=missing_code, data=data)
    return _q(header_tax)


def build_line(
    quantity,
    unit_price,
    tax_amount,
    amount_with_tax,
    *,
    line_count: int,
    header_tax,
    line_index: int = 1,
    missing_code: ErrorCode = ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED,
    missing_data: Optional[dict] = None,
) -> LineTax:
    net = line_amount_from(quantity, unit_price)
    tax = resolve_line_tax(
        tax_amount,
        line_count=line_count,
        header_tax=header_tax,
        line_index=line_index,
        missing_code=missing_code,
        missing_data=missing_data,
    )
    gross = (net + tax).quantize(Q2, rounding=ROUND_HALF_UP) if amount_with_tax is None else _q(amount_with_tax)
    return LineTax(net=net, tax=tax, gross=gross)


def require_balanced(line: LineTax, *, on_mismatch: Callable[[LineTax], None]) -> None:
    if not line.is_balanced():
        on_mismatch(line)


def summarize_lines(lines: Sequence[LineTax]) -> tuple[Decimal, Decimal, Decimal]:
    return (
        sum((_q(line.net) for line in lines), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
        sum((_q(line.tax) for line in lines), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
        sum((_q(line.gross) for line in lines), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP),
    )


def summary_tax_rate(rates: Sequence) -> Optional[Decimal]:
    """整票税率（单税率摘要）：各行税率相同取该税率，混合税率或没有行时为空。

    混合税率的票没有单一的整票税率，不能拿其中一行顶替——那会把一张多税率票
    记成单税率票，发票列表与票面追溯都会显示错误的税率。
    """
    values = [_d(rate) for rate in rates if rate is not None]
    if not values or any(value != values[0] for value in values):
        return None
    return values[0]


def require_header_totals(
    lines: Sequence[LineTax],
    *,
    header_net,
    header_tax,
    header_gross,
    on_mismatch: Callable[[tuple[Decimal, Decimal, Decimal]], None],
) -> None:
    totals = summarize_lines(lines)
    if totals != (_q(header_net), _q(header_tax), _q(header_gross)):
        on_mismatch(totals)
