"""Actual business date/payment facts for invoice entry and reversal."""
from datetime import date, datetime
from typing import Any, Optional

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


def normalize_invoice_fact_date(value) -> Optional[date]:
    """垫付/业务日期归一化为 date；无法解析时报错而不是猜测。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if hasattr(value, "year"):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"日期格式无效: {value}，应为 YYYY-MM-DD"})
