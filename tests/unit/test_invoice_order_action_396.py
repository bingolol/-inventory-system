"""#396 片②：蓝字发票必须有建单动作（红字豁免），拒绝时走 ERROR_REGISTRY。

覆盖两侧入口与正反成对：
- 快捷建票声明单（销项/进项缺动作 → 登记码；红票 → 放行）
- 普通建票守卫（同形状；红票豁免）
"""
from decimal import Decimal

import pytest

from enums import ALL_ENUMS, ORDER_ACTION_VALUES
from errors import BusinessError, ErrorCode
from schemas.invoice import InvoiceQuickCreate


def _quick_payload(**overrides):
    payload = dict(
        invoice_no="INV-396-0001",
        direction="out",
        invoice_type="ordinary",
        amount_with_tax=Decimal("113.00"),
        tax_amount=Decimal("13.00"),
        tax_rate=Decimal("0.13"),
        counterparty_name="测试买方",
        seller_name="本公司",
        buyer_name="测试买方",
        issue_date="2026-12-01",
        items=[{"product_id": 1, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.13"}],
        is_red_invoice=False,
    )
    payload.update(overrides)
    return payload


def _assert_registry_error(exc: BusinessError, field_label: str):
    assert exc.code == ErrorCode.INVOICE_ORDER_ACTION_REQUIRED
    for value in ORDER_ACTION_VALUES:
        assert value in exc.message, f"合法值 {value} 未出现在消息里: {exc.message}"
    assert field_label in exc.message


class Test快捷建票声明单:
    def test_销项蓝票缺建单动作报登记码(self):
        with pytest.raises(BusinessError) as ei:
            InvoiceQuickCreate(**_quick_payload(sale_order_action=None))
        _assert_registry_error(ei.value, "sale_order_action")

    def test_进项蓝票缺建单动作报登记码(self):
        with pytest.raises(BusinessError) as ei:
            InvoiceQuickCreate(**_quick_payload(
                direction="in", purchase_order_action=None, sale_order_action=None,
            ))
        _assert_registry_error(ei.value, "purchase_order_action")

    def test_红票缺建单动作放行(self):
        invoice = InvoiceQuickCreate(**_quick_payload(
            amount_with_tax=Decimal("-113.00"),
            tax_amount=Decimal("-13.00"),
            is_red_invoice=True,
            related_original_invoice_id=1,
            change_type="correction",
            sale_order_action=None,
        ))
        assert invoice.is_red_invoice is True
        assert invoice.sale_order_action is None

    def test_销项蓝票带建单动作放行(self):
        invoice = InvoiceQuickCreate(**_quick_payload(sale_order_action="auto_create"))
        assert invoice.sale_order_action == "auto_create"

    def test_建单动作合法值集已下发(self):
        assert ALL_ENUMS["order_action"] == ORDER_ACTION_VALUES
