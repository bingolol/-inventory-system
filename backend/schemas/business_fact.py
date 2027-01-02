"""业务事实查询与人工记录的公开输入，网页和助手共用。"""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from enums import BUSINESS_FACT_SUBJECT_PATTERN, EVIDENCE_SOURCE_TYPE_PATTERN, LABOR_ENGAGEMENT_VALUES

# 状态值唯一来源：事实类型 → 允许的人工记录值。
# 用工性质（labor_engagement）取值引用 enums.LABOR_ENGAGEMENT_VALUES（#165），
# 不在这里再抄一份，避免人工归集命令与事实口径漂移（护栏 G-33）。
FACT_VALUES = {
    'usage': ('在库', '已领用', '备用'),
    'reimbursement': ('未报销', '已报销'),
    'labor_engagement': LABOR_ENGAGEMENT_VALUES,
}


class FactQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    as_of: date


class FactRecordInput(FactQuery):
    """人工记录一条领用、报销或用工性质状态；来源和依据必填，具体校验在命令层统一报错。"""
    # 对象类型：EntityType 成员子集，校验 pattern 由 enums 派生（#210 收紧接口手抄）。
    # 打包目标 Python 3.10+，派生取值走 pattern，不用 `Literal[*元组]`（3.11 语法）。
    subject_type: str = Field(..., pattern=BUSINESS_FACT_SUBJECT_PATTERN)
    subject_id: int = Field(gt=0)
    fact_kind: Literal['usage', 'reimbursement', 'labor_engagement']
    value: str = Field(default='', max_length=20)
    # 下面的 source_type 是「这条人工记录凭什么录入」（录入方式），
    # 不是「来自哪张单」；与 enums.ReportSourceKind 无关，不进来源引用词汇表（#203 第 12 条）。
    # 取值唯一入口 enums.EvidenceSourceType，校验 pattern 由它派生，不在这里抄值集。
    source_type: str = Field(..., pattern=EVIDENCE_SOURCE_TYPE_PATTERN)
    source_detail: str = Field(default='', max_length=2000)
    confirmed: bool = Field(..., strict=True, description='是否已经核对确认；必须显式提供，未核对为 false')
