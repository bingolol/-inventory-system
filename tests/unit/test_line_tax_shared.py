"""行税额共享规则：兜底、单行平衡、整票合计的唯一实现。"""
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode


def _line(net, tax, gross):
    from domain.line_tax import LineTax
    return LineTax(
        net=Decimal(str(net)), tax=Decimal(str(tax)), gross=Decimal(str(gross)))


def test_resolve_returns_provided_line_tax():
    from domain.line_tax import resolve_line_tax
    assert resolve_line_tax(
        '13.00', line_count=2, header_tax=Decimal('19.00'), line_index=1
    ) == Decimal('13.00')


def test_resolve_single_line_falls_back_to_header_tax():
    from domain.line_tax import resolve_line_tax
    assert resolve_line_tax(
        None, line_count=1, header_tax=Decimal('13.00'), line_index=1
    ) == Decimal('13.00')


def test_resolve_zero_tax_multi_line_returns_zero():
    from domain.line_tax import resolve_line_tax
    assert resolve_line_tax(
        None, line_count=2, header_tax=Decimal('0.00'), line_index=2
    ) == Decimal('0.00')


@pytest.mark.parametrize("header_tax, line_index, label", [
    pytest.param(Decimal('19.00'), 2, "表头税额已知但仍缺行税", id="known_header"),
    pytest.param(None, 1, "表头税额未知", id="unknown_header"),
])
def test_resolve_multi_line_missing_tax_rejected(header_tax, line_index, label):
    """多行票缺行税必须拒，并点名是哪一行。

    两个输入走同一条 raise 语句（`header_tax is None or not fallback_allowed`），
    所以两档共用同一组断言；`data['line']` 两档都断，比原来只断一档更完整。
    """
    from domain.line_tax import resolve_line_tax
    with pytest.raises(BusinessError) as exc:
        resolve_line_tax(
            None, line_count=2, header_tax=header_tax, line_index=line_index)
    assert exc.value.code is ErrorCode.INVOICE_LINE_TAX_DETAIL_REQUIRED, label
    assert exc.value.data['line'] == line_index, label


def test_resolve_uses_custom_missing_code():
    from domain.line_tax import resolve_line_tax
    with pytest.raises(BusinessError) as exc:
        resolve_line_tax(
            None, line_count=2, header_tax=Decimal('19.00'),
            missing_code=ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED,
            missing_data={},
        )
    assert exc.value.code is ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED
    assert exc.value.data == {}


def test_build_line_computes_net_and_uses_provided_gross():
    from domain.line_tax import build_line
    line = build_line(
        Decimal('2'), Decimal('50.00'), '6.00', '106.00',
        line_count=2, header_tax=Decimal('19.00'), line_index=2,
    )
    assert (line.net, line.tax, line.gross) == (
        Decimal('100.00'), Decimal('6.00'), Decimal('106.00'))
    assert line.is_balanced()


def test_build_line_derives_gross_when_missing():
    from domain.line_tax import build_line
    line = build_line(
        Decimal('1'), Decimal('100.00'), '13.00', None,
        line_count=2, header_tax=Decimal('19.00'), line_index=1,
    )
    assert line.gross == Decimal('113.00')


def test_require_balanced_reports_mismatch():
    from domain.line_tax import require_balanced
    seen = []
    require_balanced(_line('100.00', '13.00', '114.00'), on_mismatch=seen.append)
    assert len(seen) == 1
    require_balanced(_line('100.00', '13.00', '113.00'), on_mismatch=seen.append)
    assert len(seen) == 1


def test_summarize_and_header_match():
    from domain.line_tax import require_header_totals, summarize_lines
    lines = [_line('100.00', '13.00', '113.00'), _line('100.00', '6.00', '106.00')]
    assert summarize_lines(lines) == (
        Decimal('200.00'), Decimal('19.00'), Decimal('219.00'))
    seen = []
    require_header_totals(
        lines,
        header_net=Decimal('200.00'),
        header_tax=Decimal('19.00'),
        header_gross=Decimal('219.00'),
        on_mismatch=seen.append,
    )
    assert seen == []
    require_header_totals(
        lines,
        header_net=Decimal('200.00'),
        header_tax=Decimal('18.00'),
        header_gross=Decimal('219.00'),
        on_mismatch=seen.append,
    )
    assert len(seen) == 1
