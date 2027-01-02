"""资料收件 Schema：上传原件后的票面草稿与状态输出"""

from datetime import datetime
from decimal import Decimal
from typing import Any, List, Optional

from pydantic import AliasPath, BaseModel, Field, computed_field, field_serializer

from enums import INVOICE_DIRECTION_PATTERN, INVOICE_TYPE_PATTERN, ORDER_ACTION_PATTERN
from .common import BusinessDate
from .invoice import InvoiceItemCreate

def clean_intake_text(value: Any) -> Optional[str]:
    """空字符串视为未填写；保留文本内部空白和大小写。"""
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return str(value)


# 正式入账前必须齐备的票面字段（与任务03方案一致）
REQUIRED_POSTING_FIELDS = ("invoice_no",
    "direction",
    "invoice_type",
    "counterparty_name",
    "issue_date",
    "amount_with_tax",
    "tax_amount",
)


def missing_posting_fields(intake, line_rates=None) -> List[str]:
    """返回尚未补齐的必填票面字段名（命令层与输出模型共用同一实现）。

    整票税率是单税率摘要，各行税率不同时为空，所以不排在必填清单里。入账时带不带
    行税率决定它是否必填：带（采购、销售票的明细行）就不必填；不带（费用票、
    固定资产票）时没有行税率可依，必须由票面给出。草稿阶段还不知道走哪种业务，
    line_rates 传 None，不把整票税率列为缺失。
    """
    missing = [name for name in REQUIRED_POSTING_FIELDS if getattr(intake, name, None) in (None, "")]
    if line_rates is False and getattr(intake, "tax_rate", None) in (None, ""):
        missing.append("tax_rate")
    return missing


class IntakeDraftUpdate(BaseModel):
    """补全/修正票面草稿；未提供的字段保持不变"""

    invoice_no: Optional[str] = Field(None, max_length=50)
    direction: Optional[str] = Field(None, pattern=INVOICE_DIRECTION_PATTERN)
    invoice_type: Optional[str] = Field(None, pattern=INVOICE_TYPE_PATTERN)
    counterparty_name: Optional[str] = Field(None, max_length=200)
    seller_name: Optional[str] = Field(None, max_length=200)
    buyer_name: Optional[str] = Field(None, max_length=200)
    issue_date: Optional[BusinessDate] = None
    business_date: Optional[BusinessDate] = None
    tax_rate: Optional[Decimal] = Field(None, ge=0, le=1, max_digits=12, decimal_places=3)
    amount_with_tax: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2)
    tax_amount: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2)
    notes: Optional[str] = None


class IntakePostRequest(BaseModel):
    """确认入账时的订单去向：蓝字发票必须显式给建单动作。

    收件草稿不存订单关系，所以动作与明细行由入账调用方显式给出：
    已经下过单的收件用 link_existing + related_order_id，其余用 auto_create
    并给出商品明细。缺省不补齐，由 CreateInvoice 的同一个守卫拒绝。
    """

    items: List[InvoiceItemCreate] = Field(default_factory=list, description="商品明细行")
    sale_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="销项必填：link_existing=关联已有销售单, auto_create=自动生成销售单")
    purchase_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="进项必填：link_existing=关联已有采购单, auto_create=自动生成采购单")
    related_order_id: Optional[int] = Field(None, description="动作=link_existing 时必填")
    payment_method: str = Field("company", description="进项自动建单的付款方式：company / private_advance")
    purpose: Optional[str] = Field(None, description="进项自动建单的用途：materials / resale")


class IntakeNotesUpdate(BaseModel):
    """只允许更正备注；原因必填，其他票面与关联字段不能经此入口修改"""

    model_config = {"extra": "forbid"}

    notes: str = Field(..., max_length=2000)
    reason: str = Field(..., min_length=1, max_length=500)


class IntakeOut(BaseModel):
    """收件记录输出；missing_fields 由当前草稿即时计算"""

    id: int
    account_id: int
    source: str
    status: str
    invoice_no: Optional[str] = None
    direction: Optional[str] = None
    invoice_type: Optional[str] = None
    counterparty_name: Optional[str] = None
    seller_name: Optional[str] = None
    buyer_name: Optional[str] = None
    issue_date: Optional[datetime] = None
    business_date: Optional[datetime] = None
    tax_rate: Optional[Decimal] = None
    amount_without_tax: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    amount_with_tax: Optional[Decimal] = None
    notes: str = ""
    invoice_id: Optional[int] = None
    file_path: Optional[str] = None
    original_filename: Optional[str] = None
    duplicate: bool = False
    extraction: Optional[dict] = Field(None, validation_alias=AliasPath('extraction', 'result'))
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}

    @field_serializer("file_path")
    def _authorized_original_url(self, original):
        """所有HTTP/MCP收件输出只给授权入口，不返回工作区内部原件引用。"""
        return f"/api/intakes/{self.id}/file" if original else None

    @computed_field
    @property
    def missing_fields(self) -> List[str]:
        """尚未补全、且入账前必须齐备的字段名"""
        return missing_posting_fields(self)


class IntakeList(BaseModel):
    total: int
    items: List[IntakeOut]
