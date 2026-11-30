"""报表版本保存的明确期间与口径。"""
from __future__ import annotations

from pydantic import Field, BaseModel, ConfigDict, ValidationError
from schemas.financial_report import FinancialReportSelection
from errors import BusinessError, ErrorCode


class ReportVersionCreate(FinancialReportSelection):
    basis_note: str = Field(..., min_length=1, max_length=2000, pattern=r'\S')
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$')


class ReportVersionRef(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: int = Field(..., gt=0)


def parse_version_input(schema: type[BaseModel], arguments: dict) -> BaseModel:
    """助手输入严格按网页同一模型解析，未知账本覆盖字段也拒绝。"""
    try:
        return schema.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.REPORT_VERSION_INPUT_INVALID)
