"""收付款输入契约：HTTP 与 MCP 共用同一组必填、合法值和模型转换判据。"""
from __future__ import annotations

from enums import PAYMENT_METHOD_VALUES, PAYMENT_TAX_TYPE_VALUES
from errors import BusinessError, ErrorCode, legal_values_text
from schemas.payment import PaymentCreate
from schemas.receipt import ReceiptCreate

_FIELD_LABELS = {
    "payment_type": "付款类型",
    "related_entity_type": "关联实体类型",
    "related_entity_id": "关联实体ID",
    "amount": "金额",
    "withholding_tax_amount": "代扣个人所得税",
    "payment_method": "付款方式",
    "payment_date": "付款日期",
    "receipt_type": "收款类型",
    "receipt_method": "收款方式",
    "receipt_date": "收款日期",
    "sale_order_id": "销售单ID",
}

_REQUIRED_PAYMENT_FIELDS = (
    "payment_type", "related_entity_type", "related_entity_id", "amount",
    "withholding_tax_amount", "payment_method", "payment_date",
)
_REQUIRED_RECEIPT_FIELDS = ("amount", "receipt_method", "receipt_date")


def missing_field(field: str) -> BusinessError:
    return BusinessError(
        code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
        data={"field": field, "field_label": _FIELD_LABELS[field]},
    )


def build_payment(payload: dict) -> PaymentCreate:
    """外部付款参数 → 后端输入模型；缺值不补 0，也不代选付款方式。"""
    for field in _REQUIRED_PAYMENT_FIELDS:
        value = payload.get(field)
        if value is None or value == "":
            raise missing_field(field)
    if isinstance(payload.get("amount"), bool):
        raise missing_field("amount")

    from finance_integration import PAYMENT_TYPE_VALUES

    payment_type = payload.get("payment_type")
    if payment_type not in PAYMENT_TYPE_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"付款类型不合法，合法值：{legal_values_text(PAYMENT_TYPE_VALUES)}，收到：{payment_type}",
                  "payment_type": payment_type,
                  "valid_values": list(PAYMENT_TYPE_VALUES)},
        )
    _reject_illegal_values(payload)
    try:
        return PaymentCreate(**payload)
    except BusinessError as exc:
        raise _translate_business_date_error(exc, payload, "payment_date", "付款日期") from None
    except ValueError as exc:
        raise _translate_model_error(exc, payload) from None


def build_receipt(payload: dict) -> ReceiptCreate:
    """外部收款参数 → 后端输入模型；销售单捷径与完整关联字段二选一。"""
    for field in _REQUIRED_RECEIPT_FIELDS:
        value = payload.get(field)
        if value is None or value == "":
            raise missing_field(field)
    if isinstance(payload.get("amount"), bool):
        raise missing_field("amount")
    if payload.get("sale_order_id") is None:
        for field in ("receipt_type", "related_entity_type", "related_entity_id"):
            if payload.get(field) is None or payload.get(field) == "":
                raise missing_field(field)
    _reject_illegal_values(payload)
    try:
        return ReceiptCreate(**payload)
    except BusinessError as exc:
        raise _translate_business_date_error(exc, payload, "receipt_date", "收款日期") from None
    except ValueError as exc:
        raise _translate_model_error(exc, payload) from None


def _reject_illegal_values(payload: dict) -> None:
    method_field = "payment_method" if "payment_method" in payload else "receipt_method"
    method_label = "付款方式" if method_field == "payment_method" else "收款方式"
    method = payload.get(method_field)
    if method is not None and method not in PAYMENT_METHOD_VALUES:
        hint = ("STOP_RETRYING. 微信是渠道，不是收款方式值。已核实资金进本账本公司账户时，"
                "使用 company 并传已核实的 bank_account_id；归属未明确时先核对。"
                "事实已核实就不重复追问。"
                if method_field == "receipt_method"
                else "STOP_RETRYING. 付款方式决定贷方科目，不能猜；请确认是公司付款还是个人垫付。")
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{method_label}不合法，合法值：{legal_values_text(PAYMENT_METHOD_VALUES)}，收到：{method}",
                  method_field: method,
                  "valid_values": list(PAYMENT_METHOD_VALUES)},
            ai_instruction=hint,
        )
    tax_type = payload.get("tax_type")
    if tax_type is not None and tax_type not in PAYMENT_TAX_TYPE_VALUES:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"缴款税种不合法，合法值：{legal_values_text(PAYMENT_TAX_TYPE_VALUES)}，收到：{tax_type}",
                  "tax_type": tax_type,
                  "valid_values": list(PAYMENT_TAX_TYPE_VALUES)},
        )


def _translate_model_error(exc: ValueError, payload: dict) -> BusinessError:
    problems: dict[str, set[str]] = {}
    errors = getattr(exc, "errors", None)
    if callable(errors):
        for item in errors():
            loc = item.get("loc") or ()
            name = next((str(part) for part in loc if not str(part).isdigit()), "")
            if name:
                problems.setdefault(name, set()).add(str(item.get("type", "")))
    for field in ("amount", "withholding_tax_amount"):
        if field not in problems:
            continue
        kinds = problems[field]
        if kinds & {"decimal_max_places", "decimal_max_digits"}:
            detail = f"金额最多两位小数，收到：{payload.get(field)}"
        elif kinds & {"decimal_parsing", "decimal_type", "int_parsing", "float_parsing",
                      "int_type", "float_type"}:
            detail = f"金额不是有效数字：{payload.get(field)}"
        elif field == "amount":
            detail = f"金额必须大于 0，收到：{payload.get(field)}"
        else:
            detail = f"代扣个人所得税不能为负数，收到：{payload.get(field)}"
        return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": detail})
    for field, label in (("payment_date", "付款日期"), ("receipt_date", "收款日期")):
        if field in problems:
            return BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"field": field,
                      "details": f"{label}无法解析，需要 YYYY-MM-DD：{payload.get(field)}"},
                ai_instruction=("STOP_RETRYING. 请按原凭据核对日期，用 YYYY-MM-DD 公历日期；"
                                "不要把数字当时间戳，也不要猜成今天。"),
            )
    fields = sorted(problems)
    return BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"字段校验未通过：{'、'.join(_FIELD_LABELS.get(name, name) for name in fields)}",
              "fields": fields},
        ai_instruction="STOP_RETRYING. 按字段名核对输入类型与格式后重新提交。",
    )


def _translate_business_date_error(exc: BusinessError, payload: dict, field: str, label: str) -> BusinessError:
    """业务日期校验抛出的 BusinessError 补上字段名与可执行提示。"""
    details = exc.data.get("details", "") if isinstance(exc.data, dict) else ""
    if exc.code == ErrorCode.VALIDATION_ERROR and "业务日期" in details:
        return BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": field,
                  "details": f"{label}无法解析，需要 YYYY-MM-DD：{payload.get(field)}"},
            ai_instruction=("STOP_RETRYING. 请按原凭据核对日期，用 YYYY-MM-DD 公历日期；"
                            "不要把数字当时间戳，也不要猜成今天。"),
        )
    return exc
