"""付款/收款 Schema"""

from __future__ import annotations

from pydantic import BaseModel, Field, ConfigDict, model_validator
from typing import Optional
from datetime import datetime
from decimal import Decimal

from enums import PAYMENT_METHOD_PATTERN, PAYMENT_TAX_TYPE_PATTERN
from .common import BusinessDate


class ExpenseAllocationIn(BaseModel):
    """一笔付款分摊到单张费用单的金额（外部输入）。"""
    expense_id: int = Field(..., gt=0, description="费用ID")
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2,
                            description="分摊到该费用的付款金额")


class ExpenseAllocationOut(BaseModel):
    expense_id: int
    amount: Decimal = Field(..., validation_alias="amount_l1")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PaymentBase(BaseModel):
    payment_type: str = Field(..., pattern="^(expense|purchase|salary|tax)$", description="付款类型: expense/purchase/salary/tax(缴税清负债)")
    related_entity_type: str = Field(
        ..., description="关联实体类型: expense/purchase_order/fixed_asset/tax_payable")
    related_entity_id: int = Field(..., description="关联实体ID")
    amount: Decimal = Field(..., max_digits=12, decimal_places=2, description="付款金额（冲红可为负）")
    withholding_tax_amount: Decimal = Field(..., ge=0, max_digits=12, decimal_places=2,
        description="代扣个人所得税(仅 payment_type=salary 时使用,实发=amount,代扣=withholding_tax_amount,应发=amount+withholding_tax_amount)；无代扣必须显式传 0")
    payment_method: str = Field(description="付款方式: company/private_advance")
    client_request_id_l1: Optional[str] = Field(
        None, max_length=100,
        description="别名输入：付款业务唯一标识，统一映射为 idempotency_key=client:<值>；新调用请使用 idempotency_key")
    advancer_name: Optional[str] = Field(
        None, max_length=100,
        description="实际垫付人姓名；payment_method=private_advance 时必填，不得使用系统默认姓名")
    payment_date: BusinessDate = Field(..., description="付款日期")
    tax_type: Optional[str] = Field(
        None, pattern=PAYMENT_TAX_TYPE_PATTERN,
        description="缴款税种: vat/surcharge/income_tax/iit；payment_type=tax 时必填")
    tax_period: Optional[str] = Field(
        None, pattern="^(?:\\d{4}|\\d{4}-(?:0[1-9]|1[0-2]|Q[1-4]))$",
        description="缴款属期: YYYY-MM 或 YYYY-Qn 或 YYYY(所得税年度汇算清缴)，必须与申报快照期间一致")
    bank_account_id: Optional[int] = Field(None, description="银行账户ID")
    description: str = Field(default="", description="描述")
    idempotency_key: Optional[str] = Field(
        None, max_length=100,
        description="业务幂等键；同一账本内相同键只创建一笔付款，重复提交返回原记录；不传时按业务内容自动生成")

    @model_validator(mode="after")
    def _check_idempotency_alias(self):
        explicit = (self.idempotency_key or "").strip()
        legacy = (self.client_request_id_l1 or "").strip()
        if explicit and legacy and explicit != legacy and explicit != f"client:{legacy}":
            raise ValueError(
                "idempotency_key 与 client_request_id_l1 指向不同业务标识；请只传一个，或保持两者一致"
            )
        return self


class PaymentCreate(PaymentBase):
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="付款金额")
    payment_method: str = Field(pattern=PAYMENT_METHOD_PATTERN,
        description="付款方式: company=公司付款 | private_advance=个人垫付")
    expense_allocations: Optional[list[ExpenseAllocationIn]] = Field(
        None,
        description="一笔真实付款分摊到多张费用（仅 payment_type=expense）；"
                    "分摊合计必须等于付款金额，每条不超过该费用剩余应付；"
                    "不传时保持原单费用付款行为")


class PaymentOut(PaymentBase):
    id: int
    account_id: int
    amount: Decimal = Field(validation_alias="amount_l1")
    # 对外契约保持 related_entity_* 且保持必填（与 PaymentBase 同档，不放宽），
    # 但它映射的是「核销对象」列：来源（钱从哪条银行流水来）另有 source_type/source_id
    # 两组对外字段，两者不得兼作对方（§2.11）。
    related_entity_type: str = Field(..., validation_alias="settled_entity_type")
    related_entity_id: int = Field(..., validation_alias="settled_entity_id")
    source_type: Optional[str] = None
    source_id: Optional[int] = None
    withholding_tax_amount: Decimal = Field(default=Decimal("0"), validation_alias="withholding_tax_amount_l1")
    payment_date: datetime = Field(validation_alias="payment_date_l1")
    bank_transaction_id: Optional[int] = None
    tax_declaration_id: Optional[int] = None
    personal_advance_id: Optional[int] = None
    expense_allocations: list[ExpenseAllocationOut] = Field(default_factory=list)
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


from .common import PaginatedResponse


class PaymentListSummary(BaseModel):
    """付款列表合计（#180）：由后端按整个账套聚合，前端只显示。

    amount_total 是全量净额合计（冲红为负记录天然抵掉）；
    month_total 是本自然月（服务器日历月，左闭右开）净额合计。
    前端不得对 items（当前页，默认 20 条）filter+reduce 推算。
    """
    amount_total: Decimal = Field(..., description="全部付款净额合计")
    month_total: Decimal = Field(..., description="本自然月付款净额合计")


class PaymentListResponse(PaginatedResponse[PaymentOut]):
    summary: PaymentListSummary
