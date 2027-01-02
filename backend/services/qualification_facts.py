"""资格事实的录入规则，供写入与实际效果校验共用。"""
from errors import BusinessError, ErrorCode


def qualification_payload(changes, *, create: bool):
    """命令 → 录入模型：取值域、值/单位成对、口径与季度匹配都由 schema 一处裁定。

    schema 里的业务规则（BusinessError）原样穿透；pydantic 自身的格式/类型错误
    统一翻译成 VALIDATION_ERROR，并把出错字段列出来，不让调用方猜。
    """
    from pydantic import ValidationError
    from schemas.qualification import QualificationFactCreate, QualificationFactUpdate

    model = (QualificationFactCreate if create
             else QualificationFactUpdate)
    try:
        return model(**dict(changes or {}))
    except ValidationError as error:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={
                "details": "资格事实行参数不完整或格式有误，请按字段说明补齐",
                "fields": [{"field": ".".join(str(part) for part in item["loc"]),
                            "type": item["type"]} for item in error.errors()],
            },
            ai_instruction=(
                "STOP_RETRYING. 按 fields 指出的字段补齐或改正；"
                "资产金额与单位（元/万元）必须成对传入，年度口径不带季度。"),
        ) from None
