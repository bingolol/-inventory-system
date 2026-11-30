"""历史税务事实输入：日期及金额可待核，不推断缺失值。"""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import json
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class HistoricalTaxEvidenceInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    record_type: Literal['declaration', 'payment']
    tax_name: str = Field(min_length=1, max_length=100)
    payment_nature: Literal['tax', 'late_fee', 'other', 'unknown'] = 'unknown'
    period_start: date | None = None
    period_end: date | None = None
    amount: Decimal | None = Field(default=None, max_digits=12, decimal_places=2, allow_inf_nan=False)
    reported_date: date | None = None
    payer_date: date | None = None
    payer_name: str | None = Field(default=None, max_length=100)
    payer_basis: str = Field(default='', max_length=2000)
    source_key: str | None = Field(default=None, min_length=1, max_length=200)
    source_reference: str = Field(min_length=1, max_length=2000)
    source_position: str = Field(default='', max_length=500)
    verification_status: Literal['pending', 'verified'] = 'pending'
    notes: str = Field(default='', max_length=2000)
    supersedes_id: int | None = Field(default=None, gt=0)

    @model_validator(mode='after')
    def validate_period(self):
        """校验来源、更正、付款依据和所属期，缺失值保持为空。"""
        if not self.source_key:
            if not self.source_position:
                raise ValueError('未提供来源标识时，请填写资料中的位置')
            identity = json.dumps([self.source_reference, self.source_position, self.supersedes_id], ensure_ascii=False)
            self.source_key = 'source:' + hashlib.sha256(identity.encode('utf-8')).hexdigest()
        if self.supersedes_id and not self.notes:
            raise ValueError('更正历史证据时请填写更正原因')
        if self.payer_name and not self.payer_basis:
            raise ValueError('填写垫付人时应说明依据，未知时留空')
        if (self.period_start is None) != (self.period_end is None):
            raise ValueError('税款所属期起止日期应同时填写，未知时均留空')
        if self.period_start and self.period_end < self.period_start:
            raise ValueError('税款所属期结束日期不得早于开始日期')
        return self


class HistoricalTaxEvidenceOut(HistoricalTaxEvidenceInput):
    model_config = ConfigDict(from_attributes=True)
    id: int
    account_id: int
    operator: str
    created_at: datetime
