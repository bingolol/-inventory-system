"""derive-amounts 推导端点单测：三种模式的真相源出口（T2/#114）

端点是 utils/price.py 的 HTTP 出口，自身不做算术。直接调 router 函数
（纯计算，无 DB 依赖），验证模式分派、批量、半分界口径与校验错误。
"""
from decimal import Decimal

import pytest

from errors import BusinessError
from routers.invoices import _derive_line, derive_amounts
from schemas.invoice import DeriveAmountsLineInput, DeriveAmountsRequest


class TestModeWithTaxTotal:
    def test_split_via_price(self):
        result = _derive_line(DeriveAmountsLineInput(mode="价税合计", amount_with_tax=Decimal("113"), tax_rate=Decimal("0.13")))
        assert result.amount_without_tax == Decimal("100.00")
        assert result.tax_amount == Decimal("13.00")
        assert result.amount_with_tax == Decimal("113.00")

    def test_zero_rate_allowed(self):
        result = _derive_line(DeriveAmountsLineInput(mode="价税合计", amount_with_tax=Decimal("100"), tax_rate=Decimal("0")))
        assert result.tax_amount == Decimal("0.00")
        assert result.amount_without_tax == Decimal("100.00")


class TestModeWithoutTaxAmount:
    def test_forward_tax_via_price(self):
        result = _derive_line(DeriveAmountsLineInput(mode="不含税金额", amount_without_tax=Decimal("100"), tax_rate=Decimal("0.13")))
        assert result.tax_amount == Decimal("13.00")
        assert result.amount_with_tax == Decimal("113.00")

    def test_half_boundary_uses_half_up(self):
        # 税率 1、不含税 1.005 → 税额 HALF_UP 1.01（HALF_EVEN 会是 1.00）
        result = _derive_line(DeriveAmountsLineInput(mode="不含税金额", amount_without_tax=Decimal("1.005"), tax_rate=Decimal("1")))
        assert result.tax_amount == Decimal("1.01")


class TestModeFaceTax:
    def test_face_tax_priority(self):
        result = _derive_line(DeriveAmountsLineInput(mode="票面税额", amount_with_tax=Decimal("100"), tax_amount=Decimal("11.50")))
        assert result.amount_without_tax == Decimal("88.50")
        assert result.amount_with_tax == Decimal("100.00")

    def test_tax_larger_than_gross_rejected(self):
        with pytest.raises(BusinessError):
            _derive_line(DeriveAmountsLineInput(mode="票面税额", amount_with_tax=Decimal("100"), tax_amount=Decimal("101")))

    def test_red_invoice_negative_consistent(self):
        result = _derive_line(DeriveAmountsLineInput(mode="票面税额", amount_with_tax=Decimal("-100"), tax_amount=Decimal("-11.50")))
        assert result.amount_without_tax == Decimal("-88.50")


class TestModeCompose:
    def test_compose_via_price(self):
        result = _derive_line(DeriveAmountsLineInput(mode="含税合成", amount_without_tax=Decimal("495.05"), tax_amount=Decimal("4.95")))
        assert result.amount_with_tax == Decimal("500.00")


class TestMissingParams:
    """四种模式的必填缺项都要拒——每个 mode 缺自己的关键字段。

    四条原来分散在四个类里且同名，读起来像同一个用例出现四次；
    合并后四个 mode 仍各跑一次，断言强度不变（仍只判 BusinessError）。
    """

    @pytest.mark.parametrize("line_input", [
        pytest.param(DeriveAmountsLineInput(mode="价税合计",
                                           amount_with_tax=Decimal("113")),
                     id="价税合计-缺税率"),
        pytest.param(DeriveAmountsLineInput(mode="不含税金额",
                                           tax_rate=Decimal("0.13")),
                     id="不含税金额-缺金额"),
        pytest.param(DeriveAmountsLineInput(mode="票面税额",
                                           tax_amount=Decimal("11.50")),
                     id="票面税额-缺含税"),
        pytest.param(DeriveAmountsLineInput(mode="含税合成",
                                           amount_without_tax=Decimal("100")),
                     id="含税合成-缺税额"),
    ])
    def test_missing_params_rejected(self, line_input):
        with pytest.raises(BusinessError):
            _derive_line(line_input)


class TestBatch:
    def test_batch_mixed_modes(self):
        request = DeriveAmountsRequest(lines=[
            DeriveAmountsLineInput(mode="价税合计", amount_with_tax=Decimal("113"), tax_rate=Decimal("0.13")),
            DeriveAmountsLineInput(mode="票面税额", amount_with_tax=Decimal("200"), tax_amount=Decimal("6")),
        ])
        response = derive_amounts(request, account_id=1)
        assert len(response.results) == 2
        assert response.results[0].tax_amount == Decimal("13.00")
        assert response.results[1].amount_without_tax == Decimal("194.00")
