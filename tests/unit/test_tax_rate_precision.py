"""税率三位小数与 BusinessError 错误码必填回归

1.5% 征收率（0.015，如个人出租住房减按 1.5%）必须能通过收件、
业务事实和正式发票/订单输入；BusinessError 必须在构造时拿到明确 ErrorCode，
不允许 code=None 静默降级。
"""
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from schemas.intake import IntakeDraftUpdate
from schemas.intake_business import BusinessItem
from schemas.invoice import InvoiceCreate


class TestTaxRateThreeDecimals:
    def test_intake_draft_accepts_levy_rate(self):
        data = IntakeDraftUpdate(tax_rate=Decimal("0.015"))
        assert data.tax_rate == Decimal("0.015")

    def test_business_item_accepts_levy_rate(self):
        item = BusinessItem(product_id=1, quantity=2, unit_price=Decimal("50"), tax_rate=Decimal("0.015"))
        assert item.tax_rate == Decimal("0.015")

    def test_invoice_create_accepts_levy_rate(self):
        payload = InvoiceCreate(
            invoice_no="LEVY-2026-001",
            direction="in",
            invoice_type="special",
            tax_rate=Decimal("0.015"),
            amount_without_tax=Decimal("100.00"),
            tax_amount=Decimal("1.50"),
            amount_with_tax=Decimal("101.50"),
            counterparty_name="虚构征收率测试方",
            issue_date="2026-10-01T00:00:00",
            certification_status="n_a", is_red_invoice=False,
            purchase_order_action="auto_create",
        )
        assert payload.tax_rate == Decimal("0.015")

    def test_common_rates_still_valid(self):
        for rate in ("0.13", "0.09", "0.06", "0.03", "0.05", "0.01", "0"):
            draft = IntakeDraftUpdate(tax_rate=Decimal(rate))
            assert draft.tax_rate == Decimal(rate)


class TestBusinessErrorCodeRequired:
    def test_none_code_is_rejected(self):
        with pytest.raises(TypeError):
            BusinessError(code=None, message="未传明确错误码")

    def test_explicit_code_preserved(self):
        error = BusinessError(code=ErrorCode.INTAKE_NOT_FOUND, data={"intake_id": 3})
        assert error.code is ErrorCode.INTAKE_NOT_FOUND
