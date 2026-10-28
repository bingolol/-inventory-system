"""业务事实查询与人工记录的公开输入，网页和助手共用。"""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field

# 状态值唯一来源：事实类型 → 允许的人工记录值。
FACT_VALUES = {
    'usage': ('在库', '已领用', '备用'),
    'reimbursement': ('未报销', '已报销'),
}


class FactQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    as_of: date


class FactRecordInput(FactQuery):
    """人工记录一条领用或报销状态；来源和依据必填，具体校验在命令层统一报错。"""
    subject_type: Literal['product', 'personal_advance']
    subject_id: int = Field(gt=0)
    fact_kind: Literal['usage', 'reimbursement']
    value: str = Field(default='', max_length=20)
    source_type: Literal['user_statement', 'screenshot', 'system_query', 'file_recognition']
    source_detail: str = Field(default='', max_length=2000)
    confirmed: bool = True
