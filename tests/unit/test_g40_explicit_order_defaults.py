"""Explicit source facts and fixed non-business roles; no invented defaults."""
from datetime import datetime
from decimal import Decimal
from inspect import signature

import pytest

from account_codes import INVENTORY_GOODS, RAW_MATERIALS
from services.order_intake import PurchaseIntakeAdapter, SaleIntakeAdapter
from commands.orders._lifecycle import OrderLifecycle
from commands.product_commands import _post_approval_voucher
from enums import PaymentMethod, PaymentStatus
from errors import BusinessError, ErrorCode
from services.correction_flow import _unavailable
from tests.factories import ensure_default_account, make_product


@pytest.mark.parametrize(("adapter", "field"), [
    (SaleIntakeAdapter(), "payment_status"),
    (PurchaseIntakeAdapter(), "payment_method"),
    (PurchaseIntakeAdapter(), "payment_status"),
])
def test_order_adapter_does_not_invent_missing_or_invalid_settlement(adapter, field):
    facts = {"has_invoice": True, "payment_status": PaymentStatus.UNPAID,
             "payment_method": PaymentMethod.PRIVATE_ADVANCE,
             "inventory_account_code": RAW_MATERIALS}
    facts.pop(field)
    base = {"partner_id": 1, "date_value": datetime(2026, 6, 1),
            "notes": "", "image_url": ""}
    for extra, code in (({}, ErrorCode.TRUTH_SOURCE_FIELD_MISSING),
                        ({field: None}, ErrorCode.TRUTH_SOURCE_FIELD_MISSING),
                        ({field: ""}, ErrorCode.VALIDATION_ERROR),
                        ({field: "unknown"}, ErrorCode.VALIDATION_ERROR)):
        with pytest.raises(BusinessError) as exc:
            adapter.build_order_kwargs(**base, **facts, **extra)
        assert exc.value.code == code
        assert exc.value.data["field"] == field


def test_order_adapter_keeps_explicit_unpaid_pending_and_private_advance():
    base = {"partner_id": 1, "date_value": datetime(2026, 6, 1),
            "notes": "", "image_url": ""}
    sale = SaleIntakeAdapter().build_order_kwargs(
        **base, has_invoice=False, payment_status=PaymentStatus.PENDING)
    assert sale["payment_status"] == PaymentStatus.PENDING
    purchase = PurchaseIntakeAdapter().build_order_kwargs(
        **base, payment_method=PaymentMethod.PRIVATE_ADVANCE,
        payment_status=PaymentStatus.UNPAID, inventory_account_code=RAW_MATERIALS)
    assert purchase["payment_method"] == PaymentMethod.PRIVATE_ADVANCE
    assert purchase["payment_status"] == PaymentStatus.UNPAID
    assert purchase["inventory_account_code_l3"] == RAW_MATERIALS


@pytest.fixture
def valid_line(db):
    ensure_default_account(db, account_id=1)
    product = make_product(db, account_id=1, name="合成未分类新货")
    return [{"product_id": product.id, "quantity_l1": 1,
             "unit_price_l1": Decimal("10.00"), "tax_rate_l1": Decimal("0")}]


def test_purchase_classification_missing_does_not_assume_goods_or_query_business_rows(db, valid_line):
    # Real, otherwise valid new product and line: an absent purpose is not a
    # permissible empty inventory classification.
    with pytest.raises(BusinessError) as exc:
        OrderLifecycle._purchase_intake.validate_lines(db, 1, valid_line, None)
    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert exc.value.data["field"] == "inventory_account_code"
    with pytest.raises(BusinessError) as exc:
        OrderLifecycle._purchase_intake.validate_lines(db, 1, valid_line, "unknown")
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    for code in (INVENTORY_GOODS, RAW_MATERIALS):
        assert OrderLifecycle._purchase_intake.validate_lines(db, 1, valid_line, code) is None


def test_sale_classification_never_accepts_materials_as_goods(db, valid_line):
    with pytest.raises(BusinessError) as exc:
        OrderLifecycle._sale_intake.validate_lines(db, 1, valid_line, RAW_MATERIALS)
    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    # A legitimate sale has no purchase-purpose field; the known sale
    # policy still applies independently of that field.
    assert OrderLifecycle._sale_intake.validate_lines(db, 1, valid_line) is None
    with pytest.raises(BusinessError) as exc:
        OrderLifecycle._sale_intake.validate_lines(None, 1, [], INVENTORY_GOODS)
    assert exc.value.code == ErrorCode.ORDER_EMPTY_ITEMS


def test_low_level_order_and_gain_contracts_require_explicit_arguments():
    for fn, names in (
        (OrderLifecycle.create_sale_order, ("payment_status",)),
        (OrderLifecycle.create_purchase_order, ("payment_status", "payment_method")),
        (_post_approval_voucher, ("gain_account_code",)),
    ):
        for name in names:
            assert signature(fn).parameters[name].default is signature(fn).parameters[name].empty


def test_unavailable_correction_is_intrinsic_not_caller_selected():
    item = _unavailable("synthetic missing original")
    assert item["kind"] == "unavailable" and item["available"] is False
    assert item["reason"] == "synthetic missing original"
    assert all(item[key] is None for key in ("method", "path", "target"))
    with pytest.raises(TypeError):
        _unavailable("synthetic missing original", kind="payment_reverse")
