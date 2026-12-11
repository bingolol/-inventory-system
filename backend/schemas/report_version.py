"""报表版本保存的明确期间与口径。"""
from __future__ import annotations

from pydantic import Field, BaseModel, ConfigDict, ValidationError
from schemas.financial_report import FinancialReportSelection
from errors import BusinessError, ErrorCode


class ReportVersionCreate(FinancialReportSelection):
    basis_note: str = Field(..., min_length=1, max_length=2000, pattern=r'\S',
        description='用户明确说明的报表口径（期间与数据来源），不能由系统代填。')
    expected_fingerprint: str = Field(..., pattern=r'^[0-9a-f]{64}$',
        description='报表预检指纹，取自 get_financial_report 返回的 prepared_fingerprint；'
                    '过期后必须重新读取核对，不得直接换指纹重试。')


class ReportVersionRef(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version_id: int = Field(..., gt=0,
        description='报表版本编号，取自 save_report_version 或版本查询返回的 id。')


def parse_version_input(schema: type[BaseModel], arguments: dict) -> BaseModel:
    """助手输入严格按网页同一模型解析，未知账本覆盖字段也拒绝。"""
    try:
        return schema.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.REPORT_VERSION_INPUT_INVALID)
