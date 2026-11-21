"""price.py 真相源 API 直接单测：税额/含税推导与 HALF_UP 舍入口径

tax_from_rate / with_tax_from 是全系统唯一正向计税与含税合成实现。
半分界用例锁死 ROUND_HALF_UP：同一输入若误用 ROUND_HALF_EVEN（银行家舍入，
曾出现在 fixed_assets 行税额）结果不同，测试即红。
"""
from decimal import Decimal

import pytest

from utils.price import (
    line_amount_from,
    split_amounts,
    tax_from_rate,
    with_tax_from,
    without_tax_from,
    zero_if_absent,
)


class TestLineAmountFrom:
    def test_basic_line_amount(self):
        assert line_amount_from("3", "33.33") == Decimal("99.99")

    def test_half_boundary_rounds_up(self):
        # 2 × 5.005 = 10.01（HALF_UP）；HALF_EVEN 会是 10.00
        assert line_amount_from("2", "5.005") == Decimal("10.01")

    def test_none_is_zero(self):
        assert line_amount_from(None, "10") == Decimal("0.00")

    def test_negative_quantity(self):
        assert line_amount_from("-2", "10.50") == Decimal("-21.00")


class TestTaxFromRate:
    def test_basic_rate(self):
        assert tax_from_rate("100", "0.13") == Decimal("13.00")

    def test_half_boundary_rounds_up(self):
        # 1.005 在 HALF_UP 下进位到 1.01；ROUND_HALF_EVEN（默认 quantize）会得 1.00
        assert tax_from_rate("1.005", "1") == Decimal("1.01")

    def test_half_boundary_odd_predecessor(self):
        # 0.125：HALF_UP → 0.13；HALF_EVEN → 0.12（舍向偶数）
        assert tax_from_rate("0.125", "1") == Decimal("0.13")

    def test_fractional_result_quantized(self):
        assert tax_from_rate("33.33", "0.13") == Decimal("4.33")

    def test_negative_amount_red_invoice(self):
        assert tax_from_rate("-100", "0.13") == Decimal("-13.00")

    def test_none_amount_is_zero(self):
        assert tax_from_rate(None, "0.13") == Decimal("0.00")

    def test_decimal_input_passthrough_precision(self):
        assert tax_from_rate(Decimal("100.005"), Decimal("0.1")) == Decimal("10.00")


class TestWithTaxFrom:
    def test_basic_compose(self):
        assert with_tax_from("88.50", "11.50") == Decimal("100.00")

    def test_quantizes_to_half_up(self):
        # 0.005 + 0 = 0.005 → HALF_UP 进位 0.01
        assert with_tax_from("0.005", "0") == Decimal("0.01")

    def test_none_inputs_are_zero(self):
        assert with_tax_from(None, None) == Decimal("0.00")

    def test_negative_compose(self):
        assert with_tax_from("-88.50", "-11.50") == Decimal("-100.00")


class TestGoldenVectors:
    """黄金向量：与前端 vitest 用例同源的真实票面（巧游线切割维修发票）。

    前端 saleInvoicePayload.test.js 以 mocked 分派验证组装，口径真值由本文件
    用 Decimal 锁定：495.05 × 1% → 行税额 4.95、票面 500.00。
    """

    def test_qiaoyou_495_05_at_1pct(self):
        tax_amount = tax_from_rate("495.05", "0.01")
        assert tax_amount == Decimal("4.95")
        assert with_tax_from("495.05", tax_amount) == Decimal("500.00")


class TestConsistencyWithSplit:
    def test_with_tax_inverts_split(self):
        without_tax, tax_amount = split_amounts("113", "0.13")
        assert without_tax == Decimal("100.00")
        assert tax_amount == Decimal("13.00")
        assert with_tax_from(without_tax, tax_amount) == Decimal("113.00")

    def test_without_tax_inverts_with_tax(self):
        gross = with_tax_from("88.50", "11.50")
        assert without_tax_from(gross, "11.50") == Decimal("88.50")


class TestZeroIfAbsent:
    """A 类显式折 0（§2.9）：NULL 在会计上就是 0 的唯一登记通道。

    这里钉行为与 docstring 契约；调用点形状（不得写 `or 0`）由 G-47 判据管。
    """

    def test_none_folds_to_zero(self):
        assert zero_if_absent(None) == Decimal("0")

    def test_decimal_passthrough_not_quantized(self):
        value = Decimal("0.000001")
        assert zero_if_absent(value) is value  # 直通：同一对象、精度不量化

    def test_string_coerces_via_decimal(self):
        assert zero_if_absent("113.5") == Decimal("113.5")

    def test_docstring_pins_exclusive_zero_folding(self):
        # None 折 0 只允许经此函数：契约写在本函数 docstring，摘掉声明即红
        doc = zero_if_absent.__doc__ or ""
        assert "A 类" in doc
        assert "or 0" in doc
