"""行税额缺失护栏：多行含税不得猜测成本或税额。"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from engine_finance import FinanceEngine
from errors import ERROR_REGISTRY, BusinessError, ErrorCode


def _item(rate, net='0.00', tax=None, gross=None):
    return SimpleNamespace(
        tax_rate_l1=Decimal(str(rate)),
        total_price_l1=Decimal(str(net)),
        tax_amount_l1=None if tax is None else Decimal(str(tax)),
        amount_with_tax_l1=None if gross is None else Decimal(str(gross)),
    )


def _order(items, tax_amount, total='0.00'):
    return SimpleNamespace(
        items=items,
        tax_amount_l1=None if tax_amount is None else Decimal(str(tax_amount)),
        total_price_l1=Decimal(str(total)),
    )


def test_purchase_line_tax_error_code_is_purchase_specific():
    """#105：码名与采购专属文案一致，不再复用通用 ORDER_ 前缀。"""
    status, action, message, _ = ERROR_REGISTRY[ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED]
    assert status == 422
    assert action.value == 'user_input'
    assert '采购单' in message
    assert not hasattr(ErrorCode, 'ORDER_LINE_TAX_DETAIL_REQUIRED')


@pytest.mark.parametrize(
    "rates,header_tax",
    [
        (['0.13', '0.01'], '14.00'),
        (['0.13', '0.13'], '26.00'),
        (['0.13', '0.13'], None),
    ],
    ids=["无行税明细", "同税率多行", "表头税额未知"],
)
def test_multi_line_taxed_without_line_tax_is_rejected(rates, header_tax):
    order = _order([_item(r) for r in rates], header_tax)
    with pytest.raises(BusinessError) as exc:
        FinanceEngine.require_known_line_tax_allocation(order)
    assert exc.value.code == ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED


def test_single_line_taxed_is_allowed():
    """单行含税采购不需要票面逐行税额（业务判断）。

    只断「返回 None」时，整段 guard 被删也会绿（反正没抛异常）。
    这里用同一份行数据做对照：单行放行、两行同数据被拒——
    差异只来自行数，才证明「单行豁免」这条判断真的生效。
    """
    assert FinanceEngine.require_known_line_tax_allocation(
        _order([_item('0.13')], '13.00')) is None

    # 对照：同样的行数据复制成两行，就必须被拒（差异只在行数）
    with pytest.raises(BusinessError) as exc:
        FinanceEngine.require_known_line_tax_allocation(
            _order([_item('0.13'), _item('0.13')], '13.00'))
    assert exc.value.code == ErrorCode.PURCHASE_LINE_TAX_DETAIL_REQUIRED


@pytest.mark.parametrize("rates", [
    pytest.param(("0.00", "0.00"), id="同为零税率"),
    pytest.param(("0.13", "0.01"), id="多档税率但整票税额为0"),
])
def test_zero_header_tax_multi_line_is_allowed(rates):
    """整票税额为 0 的多行票允许不填行税额。

    第二档是判别输入：税率非零但整票税额为 0 时，不得按税率反推税额再拒绝。
    """
    assert FinanceEngine.require_known_line_tax_allocation(
        _order([_item(rates[0]), _item(rates[1])], '0.00')) is None


def test_multi_line_with_line_tax_is_allowed():
    items = [
        _item('0.13', '100.00', '13.00', '113.00'),
        _item('0.06', '100.00', '6.00', '106.00'),
    ]
    assert FinanceEngine.require_known_line_tax_allocation(
        _order(items, '19.00', '219.00')) is None


def test_multi_line_line_tax_mismatch_is_rejected():
    items = [
        _item('0.13', '100.00', '13.00', '113.00'),
        _item('0.06', '100.00', '6.00', '106.00'),
    ]
    with pytest.raises(BusinessError) as exc:
        FinanceEngine.require_known_line_tax_allocation(_order(items, '18.00', '218.00'))
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
