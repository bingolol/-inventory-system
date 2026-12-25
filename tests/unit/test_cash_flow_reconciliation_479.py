"""#479 现金流核对：纯函数口径单元测试。"""
from decimal import Decimal

from services.independent_reconciliation import (
    _diff_breakdown,
    _flow_voucher_expectation,
    _parse_reversal_doc_id,
    _signed_flow_amount,
)


def test_流水带方向金额():
    assert _signed_flow_amount("inflow", Decimal("100")) == Decimal("100")
    assert _signed_flow_amount("outflow", Decimal("100")) == Decimal("-100")


def test_冲销单据编号解析():
    assert _parse_reversal_doc_id("冲销收款 #12", "冲销收款 #") == 12
    assert _parse_reversal_doc_id("冲销付款 #7", "冲销付款 #") == 7
    assert _parse_reversal_doc_id("冲销收款 #abc", "冲销收款 #") is None
    assert _parse_reversal_doc_id("普通描述", "冲销收款 #") is None
    assert _parse_reversal_doc_id(None, "冲销收款 #") is None


def test_凭证应有金额_现金流水冲红后应为零():
    assert _flow_voucher_expectation(
        kind="cash_flow", signed_amount=Decimal("100"), is_reversed=False) == Decimal("100")
    assert _flow_voucher_expectation(
        kind="cash_flow", signed_amount=Decimal("100"), is_reversed=True) == Decimal("0")
    # 银行流水冲销是独立镜像行，每行各自对应正向/冲红凭证
    assert _flow_voucher_expectation(
        kind="bank_entry", signed_amount=Decimal("-100"), is_reversed=True) == Decimal("-100")


def test_差额解释拆分():
    components = [
        {"code": "cash_on_hand", "amount": "-100.00"},
        {"code": "flow_voucher_differences", "amount": "-202.00"},
        {"code": "unclassified_flows", "amount": "0.00"},
    ]
    explained, residual, ok = _diff_breakdown(Decimal("-302.00"), components)
    assert explained == Decimal("-302.00")
    assert residual == Decimal("0.00")
    assert ok is True

    explained, residual, ok = _diff_breakdown(Decimal("-202.00"), components)
    assert explained == Decimal("-302.00")
    assert residual == Decimal("100.00")
    assert ok is False
