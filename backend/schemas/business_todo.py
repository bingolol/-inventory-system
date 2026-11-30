"""待办查询与决定的公开输入，同用于网页和助手。"""
from __future__ import annotations

from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator, ValidationError
from errors import BusinessError, ErrorCode


class TodoQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    as_of: date


class TodoDeadline(BaseModel):
    model_config = ConfigDict(extra='forbid')
    due_on: date
    source: str = Field(min_length=1, max_length=2000, pattern=r'\S')
    confirmed: Literal[True]
    tax_kind: Literal['none', 'vat', 'income_tax']
    period_start: date
    period_end: date
    taxpayer_type: Literal['general', 'small_scale', 'unverified']

    @model_validator(mode='after')
    def valid_period(self):
        if self.period_start > self.period_end or self.due_on < self.period_end:
            raise ValueError('期限或所属期顺序不正确，请核对原始凭证')
        return self


class TodoDecisionInput(TodoQuery):
    key: str = Field(min_length=1, max_length=160)
    expected_fingerprint: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_revision: int = Field(ge=0)
    action: Literal['defer', 'resume', 'set_deadline', 'resolve_invoice_discrepancy']
    reason: str = Field(min_length=1, max_length=2000, pattern=r'\S')
    deadline: TodoDeadline | None = None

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
