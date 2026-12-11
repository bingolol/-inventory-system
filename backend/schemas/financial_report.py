"""软件与助手共用报表选择参数，不推定期间或账本。"""
from datetime import date as ReportDate
from typing import Literal

import re
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from errors import BusinessError, ErrorCode


class FinancialReportSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    report_type: Literal['monthly', 'quarterly', 'annual'] = Field(
        description='报表类型：monthly=月报 / quarterly=季报 / annual=年报。')
    date: ReportDate = Field(
        description='报表所属期间的日历日期 YYYY-MM-DD；系统按该日期归集所属月份、季度或年度。')

    @field_validator('date', mode='before')
    @classmethod
    def validate_calendar_date(cls, value):
        """只接受明确的日历日期，不把数字猜成时间戳。"""
        if isinstance(value, str) and not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('日期须为YYYY-MM-DD')
        if not isinstance(value, (str, ReportDate)):
            raise ValueError('日期须为日历日期')
        return value

    @field_validator('date')
    @classmethod
    def validate_year(cls, value):
        """预留上年比较及下年边界，避免不可表示的期间。"""
        if not 2 <= value.year <= 9998:
            raise ValueError('报表年份须在0002—9998之间')
        return value


def parse_report_selection(arguments: dict) -> FinancialReportSelection:
    """解析软件或助手选择；非法期间返回统一报表参数错误。"""
    try:
        return FinancialReportSelection.model_validate(arguments)
    except ValidationError:
        raise BusinessError(code=ErrorCode.REPORT_SELECTION_INVALID)
