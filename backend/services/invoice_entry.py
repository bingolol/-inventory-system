"""发票驱动采购/销售入口共用的订单事实校验。"""
from typing import Any

from enums import PAYMENT_METHOD_VALUES
from errors import BusinessError, ErrorCode, legal_values_text

_FIELD_LABELS = {
    "business_date": "业务日期",
    "payment_method": "付款方式",
}


def validate_invoice_order_entry(business_date: Any, payment_method: Any,
                                 *, require_payment_method: bool) -> None:
    """自动生成采购/销售单前，两个入口先校验同一组订单事实。"""
    for field, value in (("business_date", business_date), ("payment_method", payment_method)):
        if value is None or value == "":
            if field == "payment_method" and not require_payment_method:
                continue
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": field, "field_label": _FIELD_LABELS[field]},
            )
    if require_payment_method and payment_method not in PAYMENT_METHOD_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款方式不合法，合法值：{legal_values_text(PAYMENT_METHOD_VALUES)}，收到：{payment_method}",
                  "payment_method": payment_method,
                  "valid_values": list(PAYMENT_METHOD_VALUES)},
            ai_instruction="STOP_RETRYING. 付款方式决定贷方科目，不能猜；请确认是公司付款还是个人垫付。",
        )
