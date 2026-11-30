"""已确认业务事实与预演/执行的外部输入。未知字段保持缺失。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator
from errors import BusinessError, ErrorCode, legal_values_text
from operation_result import EntityType
from enums import (EXPENSE_FUNCTIONAL_CATEGORIES, INTAKE_BUSINESS_KIND_LABELS,
                   INTAKE_BUSINESS_KIND_PATTERN, INTAKE_BUSINESS_PURPOSE_VALUES,
                   INTAKE_SETTLEMENT_BY_BUSINESS_KIND, INTAKE_SETTLEMENT_LABELS)

FACT_LABELS = {
    'business_kind': '业务类型', 'purpose': '用途', 'actual_date': '实际交付或服务日期',
    'delivery_completed': '交付或服务是否完成', 'partner_id': '交易方',
    'amount_with_tax': '确认的含税金额', 'tax_amount': '确认的税额',
    'input_tax_deducted': '进项税是否已经抵扣', 'input_tax_deduction_date': '实际抵扣日期',
    'has_invoice': '是否取得发票', 'items': '产品明细', 'settlement': '收付款方式',
    'settlement_date': '实际收付款日期', 'settlement_amount': '实际收付款金额',
    'bank_account_id': '公司银行账户', 'advancer_name': '垫付人姓名',
    'asset_code': '资产编号', 'asset_name': '资产名称', 'asset_start_date': '开始使用日期',
    'useful_life': '使用年限（月）', 'salvage_rate': '预计净残值率',
    'expense_category': '费用类别', 'functional_category': '费用归属', 'description': '业务说明',
}


class BusinessItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product_id: int = Field(gt=0)
    quantity: int = Field(gt=0)
    unit_price: Decimal = Field(gt=0, max_digits=12, decimal_places=6,
        description='含税单价。行含税金额 = quantity × unit_price，各行含税合计须等于价税合计。')
    tax_rate: Decimal = Field(ge=0, le=1, max_digits=5, decimal_places=3)
    tax_amount: Optional[Decimal] = Field(None, ge=0, max_digits=12, decimal_places=2,
        description='票面行税额。多行含税票必填；单行可留空用整票税额兜底；各行为 0 合法。')


class BusinessFacts(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    # 业务类型成员由 enums 的收件标签表派生（#210 收紧接口手抄）；派生取值走 pattern，
    # 不用 `Literal[*元组]`（星号下标是 3.11 语法，打包目标 Python 3.10+）。
    # 同层的 purpose 是用途分类，与实体类型无关，不引用这里。
    business_kind: Optional[str] = Field(None, pattern=INTAKE_BUSINESS_KIND_PATTERN)
    # purpose 的合法值唯一出处是 enums.INTAKE_BUSINESS_PURPOSE_VALUES（四分支子集的并集）；
    # 校验走 validator 派生（Literal 手抄并集是抄本，G-33 的 Literal 判据会拦回流）。
    purpose: Optional[str] = None
    actual_date: Optional[date] = None
    delivery_completed: Optional[bool] = None
    partner_id: Optional[int] = Field(None, gt=0)
    amount_with_tax: Optional[Decimal] = Field(None, gt=0, max_digits=12, decimal_places=2)
    tax_amount: Optional[Decimal] = Field(None, ge=0, max_digits=12, decimal_places=2)
    input_tax_deducted: Optional[bool] = None
    input_tax_deduction_date: Optional[date] = None
    has_invoice: Optional[bool] = None
    items: Optional[list[BusinessItem]] = None
    settlement: Optional[Literal['unpaid', 'company', 'personal']] = None
    settlement_date: Optional[date] = None
    settlement_amount: Optional[Decimal] = Field(None, gt=0, max_digits=12, decimal_places=2)
    bank_account_id: Optional[int] = Field(None, gt=0)
    advancer_name: Optional[str] = Field(None, min_length=1, max_length=100)
    asset_code: Optional[str] = Field(None, min_length=1, max_length=50)
    asset_name: Optional[str] = Field(None, min_length=1, max_length=100)
    asset_start_date: Optional[date] = None
    useful_life: Optional[int] = Field(None, gt=0)
    salvage_rate: Optional[Decimal] = Field(None, ge=0, le=1)
    expense_category: Optional[str] = Field(None, min_length=1)
    functional_category: Optional[str] = Field(None, min_length=1)
    description: Optional[str] = Field(None, max_length=500)

    @field_validator("functional_category")
    @classmethod
    def _functional_category_from_enum(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in EXPENSE_FUNCTIONAL_CATEGORIES:
            raise ValueError(
                f"费用功能分类“{value}”不合法，合法值：{legal_values_text(EXPENSE_FUNCTIONAL_CATEGORIES)}")
        return value

    @field_validator("purpose")
    @classmethod
    def _purpose_from_enum(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and value not in INTAKE_BUSINESS_PURPOSE_VALUES:
            raise ValueError(
                f"用途“{value}”不合法，合法值：{legal_values_text(INTAKE_BUSINESS_PURPOSE_VALUES)}")
        return value


def missing_fact_fields(facts):
    required = ['business_kind', 'purpose', 'actual_date', 'delivery_completed', 'amount_with_tax', 'tax_amount', 'settlement']
    if facts.get('business_kind') in ('purchase', 'sale'):
        required += ['partner_id', 'items']
    if facts.get('business_kind') in ('purchase', EntityType.FIXED_ASSET.value):
        required += ['input_tax_deducted']
    if facts.get('business_kind') == EntityType.FIXED_ASSET.value:
        required += ['partner_id', 'asset_code', 'asset_name', 'asset_start_date', 'useful_life', 'salvage_rate']
    if facts.get('business_kind') == EntityType.EXPENSE.value:
        required += ['has_invoice', 'expense_category', 'functional_category']
        if facts.get('has_invoice'):
            required += ['input_tax_deducted']
    if facts.get('input_tax_deducted') and (facts.get('business_kind') in ('purchase', EntityType.FIXED_ASSET.value) or
                                           (facts.get('business_kind') == EntityType.EXPENSE.value and facts.get('has_invoice'))):
        required += ['input_tax_deduction_date']
    if facts.get('settlement') in ('company', 'personal'):
        required += ['settlement_date', 'settlement_amount']
        required += ['bank_account_id'] if facts['settlement'] == 'company' else ['advancer_name']
    return [key for key in required if facts.get(key) is None or facts.get(key) == '' or facts.get(key) == []]


def assert_settlement_matches_kind(facts):
    """收付款方式与业务类型的组合判据：保存事实与预演共用一条规则（#184）。

    业务类型或收付款方式还没确认时不参与判定——两个字段都齐了才谈组合，
    缺值由 missing_fact_fields 单独报，这里不替它兜底。
    """
    kind = facts.get('business_kind')
    settlement = facts.get('settlement')
    if kind is None or settlement is None:
        return
    allowed = INTAKE_SETTLEMENT_BY_BUSINESS_KIND[kind]
    if settlement in allowed:
        return
    raise BusinessError(code=ErrorCode.INTAKE_SETTLEMENT_INVALID, data={'reason':
        f'“{INTAKE_BUSINESS_KIND_LABELS[kind]}”不支持“{INTAKE_SETTLEMENT_LABELS[settlement]}”结算：'
        f'个人垫付只用于代付公司应付的款项，销售回款必须留下收款事实。'
        f'该业务类型的收付款方式合法值：{legal_values_text(INTAKE_SETTLEMENT_LABELS[value] for value in allowed)}'})


class SaveFactsInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=0)
    changes: BusinessFacts


class ExecuteBusinessInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preview_token: str = Field(min_length=1)


class BusinessOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    intake_id: int
    revision: int = 0
    facts: dict = Field(default_factory=dict)
    history: list = Field(default_factory=list)
    status: str = 'draft'
    preview_token: Optional[str] = None
    preview: Optional[dict] = None
    result: Optional[dict] = None
    last_error: Optional[dict] = None

    @computed_field
    @property
    def missing_fields(self) -> list[str]:
        return missing_fact_fields(self.facts)

    @computed_field
    @property
    def field_labels(self) -> dict:
        return FACT_LABELS
