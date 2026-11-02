"""业务事实查询与人工记录的公开输入，网页和助手共用。"""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

from enums import LABOR_ENGAGEMENT_VALUES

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
    subject_type: Literal['product', 'personal_advance', 'project_cost_entry']
    subject_id: int = Field(gt=0)
    fact_kind: Literal['usage', 'reimbursement', 'labor_engagement']
    value: str = Field(default='', max_length=20)
    source_type: Literal['user_statement', 'screenshot', 'system_query', 'file_recognition']
    source_detail: str = Field(default='', max_length=2000)
    confirmed: bool = True
