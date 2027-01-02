"""其他应付款/个人垫付 — Pydantic 模式"""

from __future__ import annotations

from pydantic import BaseModel, Field, ConfigDict, computed_field, model_validator
from typing import Optional
from datetime import datetime, date
from decimal import Decimal

from enums import PERSONAL_ADVANCE_DEBIT_ACCOUNTS
from errors import BusinessError, ErrorCode, legal_values_text
from account_codes import TAX_LATE_FEE_EXPENSE


class PersonalAdvanceBase(BaseModel):
    advancer_name: str = Field(..., min_length=1, max_length=100, description="垫付人姓名")
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="垫付金额")
    advance_date: date = Field(..., description="垫付日期 YYYY-MM-DD")
    debit_account_code: str = Field(description="借方科目编码")
    business_nature: Optional[str] = Field(
        default=None,
        description="6711 必填：tax_late_fee（税收滞纳金）；其他科目不要填")
    description: str = Field(default="", max_length=500)
    image_url: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_debit_account(self):
        if self.debit_account_code not in PERSONAL_ADVANCE_DEBIT_ACCOUNTS:
            raise BusinessError(
                code=ErrorCode.PERSONAL_ADVANCE_DEBIT_ACCOUNT_INVALID,
                action_data={"options": list(PERSONAL_ADVANCE_DEBIT_ACCOUNTS)},
                data={
                    "debit_account_code": self.debit_account_code,
                    "valid_values_text": legal_values_text(PERSONAL_ADVANCE_DEBIT_ACCOUNTS),
                },
            )
        if self.debit_account_code == TAX_LATE_FEE_EXPENSE:
            if self.business_nature != "tax_late_fee":
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "使用 6711 时必须明确 business_nature='tax_late_fee'（税收滞纳金）；其他营业外支出请使用 6701"},
                    ai_instruction="STOP_RETRYING. 6711 只用于税收滞纳金，必须显式选择业务性质并写清属期/缴款书号；其他营业外支出不要记 6711。",
                )
            if not self.description.strip():
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "6711 税收滞纳金必须填写说明（属期/缴款书号/事由），便于报表追溯"},
                    ai_instruction="STOP_RETRYING. 请补充税收滞纳金的属期、缴款书号或事由后再创建。",
                )
        elif self.business_nature is not None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "business_nature 仅用于 6711 税收滞纳金；其他借方科目不要填写"},
            )
        return self


class PersonalAdvanceCreate(PersonalAdvanceBase):
    payment_id: Optional[int] = Field(
        None, description="为既有个人垫付付款补建明细；提供时不重复过账")
    purchase_order_id: Optional[int] = Field(
        None, description="为既有个人垫付采购单补建明细；提供时不重复过账")

    @model_validator(mode="after")
    def _validate_single_source(self):
        if self.payment_id is not None and self.purchase_order_id is not None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "payment_id 与 purchase_order_id 只能二选一，一笔垫付只挂接一个来源单据"})
        return self


class PersonalAdvanceOut(BaseModel):
    id: int
    account_id: int
    advance_no: str
    advancer_name: str
    amount: Decimal = Field(description="垫付金额：取 amount_l1（手工录入）或 amount_l2（关联单据派生）中有值的一列")
    advance_date: datetime = Field(validation_alias="advance_date_l1")
    debit_account_code: str
    settled_entity_type: Optional[str] = None
    settled_entity_id: Optional[int] = None
    description: str
    image_url: str = ""
    repayment_status: str
    paid_amount: Decimal = Field(validation_alias="paid_amount_l4")
    remaining_amount: Decimal = Field(default=Decimal("0"), description="未偿还余额 = amount - paid_amount")
    is_reversed: bool = False
    reversed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class PersonalAdvanceRepaymentCreate(BaseModel):
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="偿还金额")
    repayment_date: date = Field(..., description="偿还日期 YYYY-MM-DD")
    bank_account_id: Optional[int] = Field(default=None, gt=0, strict=True, description="新偿还须指定本账本实际出款银行；手工现金未开放")
    description: str = Field(default="", max_length=500)
    request_id: Optional[str] = Field(default=None, max_length=100,
                                      description="客户端原请求号；同一笔始终沿用，跨入口核对原事实")


class PersonalAdvanceRepaymentOut(BaseModel):
    id: int
    account_id: int
    advance_id: Optional[int] = Field(
        default=None, description="关联垫付单；待分配偿还为空，表示尚未指定冲哪张单；明细归属真相见分配明细")
    amount: Decimal = Field(validation_alias="amount_l1")
    repayment_date: datetime = Field(validation_alias="repayment_date_l1")
    bank_account_id: Optional[int] = None
    bank_transaction_id: Optional[int] = None
    description: str
    allocation_status: str = Field(
        default="pending", description="分配推进状态: pending 未分完 / allocated 已全额分配")
    is_reversed: bool = False
    reversed_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    @computed_field
    @property
    def warnings(self) -> list[str]:
        """Nonblocking advisory; absence does not attest to payee identity."""
        from services.repayment_facts import repayment_recipient_warnings
        return repayment_recipient_warnings(self.advance_id, self.is_reversed)


class RepaymentAllocationInput(BaseModel):
    """分配到一张垫付单的明细行"""
    advance_id: int = Field(..., description="分配目标垫付单ID")
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2,
                            description="分配金额；分配合计不得超过偿还的可分配余额，单张不得超过该垫付单未还余额")


class RepaymentAllocationCreate(BaseModel):
    """一笔偿还拆多行分配到多张垫付单（每行可部分金额）。分配不改总账，只改明细归属。"""
    allocations: list[RepaymentAllocationInput] = Field(
        ..., min_length=1, description="分配明细行；同一偿还对同一垫付单只允许一条活跃明细")


class RepaymentAllocationOut(BaseModel):
    id: int
    account_id: int
    repayment_id: int
    advance_id: int
    amount: Decimal = Field(validation_alias="amount_l1")
    source_type: str
    source_id: int
    is_reversed: bool = False
    reversed_at: Optional[datetime] = None
    created_at: datetime
    warnings: list[str] = Field(default_factory=list, description="原偿还收款归属的非阻断提示，不是身份认证")

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class UnallocatedRepaymentCreate(BaseModel):
    """关联已有支出流水生成待分配偿还凭证。

    金额、日期、银行账户一律取流水真相源，请求体不得携带——流水是已发生的银行事实，
    本操作只补总账侧凭证，绝不新建银行支出。
    """
    bank_transaction_id: int = Field(..., description="已登记的支出银行流水ID")
    description: str = Field(default="", max_length=500)

    model_config = ConfigDict(extra="forbid")


class PersonalAdvanceTotalsOut(BaseModel):
    """五个真实汇总字段的现有 JSON number 读侧形状；不参与金额计算。"""
    total_amount: float
    paid_amount: float
    remaining_amount: float
    pending_repayment_amount: float
    remaining_after_pending: float


class PersonalAdvanceSummary(BaseModel):
    """按垫付人聚合的汇总"""
    advancer_name: str
    advance_count: int
    total_amount: Decimal
    paid_amount: Decimal
    remaining_amount: Decimal
