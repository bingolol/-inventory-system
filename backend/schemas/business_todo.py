"""待办查询与决定的公开输入，同用于网页和助手。"""
from __future__ import annotations

from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator, ValidationError
from errors import BusinessError, ErrorCode


class TodoQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    as_of: date = Field(description='核对日期（YYYY-MM-DD）；待办按该日期判定期限与状态。')


class TodoDeadline(BaseModel):
    model_config = ConfigDict(extra='forbid')
    due_on: date = Field(description='法定或原始凭证载明的到期日。')
    source: str = Field(min_length=1, max_length=2000, pattern=r'\S',
        description='期限依据：原始凭证或申报表的文号、位置等可回查信息。')
    confirmed: Literal[True] = Field(description='固定为 true，表示期限已按原始凭证核对，不是猜测。')
    tax_kind: Literal['none', 'vat', 'income_tax'] = Field(
        description='税种：none=非税事项 / vat=增值税 / income_tax=企业所得税。')
    period_start: date = Field(description='所属期起始日。')
    period_end: date = Field(description='所属期截止日。')
    taxpayer_type: Literal['general', 'small_scale', 'unverified'] = Field(
        description='纳税人类型：general=一般纳税人 / small_scale=小规模纳税人 / unverified=未核实。')

    @model_validator(mode='after')
    def valid_period(self):
        if self.period_start > self.period_end or self.due_on < self.period_end:
            raise ValueError('期限或所属期顺序不正确，请核对原始凭证')
        return self


class TodoDecisionInput(TodoQuery):
    key: str = Field(min_length=1, max_length=160,
        description='待办键，取自 get_business_todos 返回的 key。')
    expected_fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$',
        description='待办事实指纹，取自 get_business_todos 返回的 fingerprint；不一致表示待办已变化。')
    expected_revision: int = Field(ge=0,
        description='待办决定版本，取自 get_business_todos 返回的 decision_revision；首次决定传 0。')
    action: Literal['defer', 'resume', 'set_deadline', 'resolve_invoice_discrepancy'] = Field(
        description='决定类型：defer=暂缓 / resume=恢复 / set_deadline=保存已核对的期限 / '
                    'resolve_invoice_discrepancy=发票差异已处理。')
    reason: str = Field(min_length=1, max_length=2000, pattern=r'\S',
        description='用户明确说明的原因，不能代填。')
    deadline: TodoDeadline | None = Field(None,
        description='仅 action=set_deadline 时提供；其他动作必须省略。')

    @model_validator(mode='after')
    def require_deadline(self):
        if (self.action == 'set_deadline') != (self.deadline is not None):
            raise ValueError('设置期限时必须提供已确认凭证依据，其他动作不携带期限')
        return self


def parse_todo_input(schema, arguments):
    try:
        return schema.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.TODO_INPUT_INVALID)
