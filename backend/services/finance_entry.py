"""月结与税务申报输入契约：HTTP 与 MCP 共用的模型转换入口。"""
from errors import BusinessError, ErrorCode
from schemas.finance import (
    IncomeTaxDeclarationCreate,
    MonthEndCloseRequest,
    SurchargeDeclarationCreate,
    VATDeclarationCreate,
)

_LABELS = {
    "period": "申报属期",
    "urban_construction_tax_l1": "城建税应纳税额",
    "education_surcharge_l1": "教育费附加应纳税额",
    "local_education_surcharge_l1": "地方教育附加应纳税额",
    "special_business_prepaid": "特定业务预缴所得税额",
}

_REQUIRED = {
    MonthEndCloseRequest: ("period",),
    VATDeclarationCreate: ("period",),
    SurchargeDeclarationCreate: (
        "period", "urban_construction_tax_l1", "education_surcharge_l1",
        "local_education_surcharge_l1",
    ),
    IncomeTaxDeclarationCreate: ("period", "special_business_prepaid"),
}


def _build(model, payload: dict):
    for field in _REQUIRED[model]:
        value = payload.get(field)
        if value is None or value == "":
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": field, "field_label": _LABELS[field]},
            )
    try:
        return model(**payload)
    except ValueError as exc:
        raise _translate_error(exc) from None


def _translate_error(exc: ValueError) -> BusinessError:
    errors = getattr(exc, "errors", None)
    if not callable(errors):
        return BusinessError(code=ErrorCode.VALIDATION_ERROR,
                             data={"details": "字段校验未通过，请核对输入类型与格式"})
    items = errors()
    for item in items:
        loc = item.get("loc") or ()
        field = next((str(part) for part in loc if str(part)), "")
        if field == "period":
            detail = "申报属期格式不合法；月结为 YYYY-MM，所得税为 YYYY-Qn 或 YYYY，增值税/附加税为 YYYY-Qn 或 YYYY-MM"
            return BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                 data={"details": detail, "field": "period"})
        if item.get("type") == "extra_forbidden":
            return BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"不支持的字段：{field or '未知字段'}"},
            )
        if field:
            label = _LABELS.get(field, field)
            return BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"{label}格式不正确：{payload_value(item, loc)}",
                      "field": field},
            )
    return BusinessError(code=ErrorCode.VALIDATION_ERROR,
                         data={"details": "字段校验未通过，请核对输入类型与格式"})


def payload_value(item, loc):
    return item.get("input", loc[-1] if loc else "")


def build_month_end(payload: dict) -> MonthEndCloseRequest:
    return _build(MonthEndCloseRequest, payload)


def build_vat_declaration(payload: dict) -> VATDeclarationCreate:
    return _build(VATDeclarationCreate, payload)


def build_surcharge_declaration(payload: dict) -> SurchargeDeclarationCreate:
    return _build(SurchargeDeclarationCreate, payload)


def build_income_tax_declaration(payload: dict) -> IncomeTaxDeclarationCreate:
    return _build(IncomeTaxDeclarationCreate, payload)
