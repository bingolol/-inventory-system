"""收款 Schema"""

from pydantic import BaseModel, Field, ConfigDict, model_validator
from typing import Optional
from datetime import datetime
from decimal import Decimal
from enums import PAYMENT_METHOD_PATTERN
from operation_result import EntityType
from .common import BusinessDate


class ReceiptBase(BaseModel):
    receipt_type: Optional[str] = Field(None, description="收款类型: sale")
    related_entity_type: Optional[str] = Field(None, description="关联实体类型: sale_order")
    related_entity_id: Optional[int] = Field(None, description="关联实体ID")
    sale_order_id: Optional[int] = Field(None, description="销售单ID捷径字段，自动填充以上三字段")
    amount: Decimal = Field(..., max_digits=12, decimal_places=2, description="收款金额（冲红可为负）")
    receipt_method: str = Field(description="收款方式: company/private_advance")
    receipt_date: BusinessDate = Field(..., description="收款日期")
    bank_account_id: Optional[int] = Field(None, description="银行账户ID")
    description: str = Field(default="", description="描述")
    idempotency_key: Optional[str] = Field(
        None, max_length=100,
        description="业务幂等键；同一账本内相同键只创建一笔收款，重复提交返回原记录；不传时按业务内容自动生成")

    @model_validator(mode="after")
    def _apply_sale_order_shortcut(self):
        if self.sale_order_id is not None:
            self.receipt_type = "sale"
            self.related_entity_type = EntityType.SALE_ORDER.value
            self.related_entity_id = self.sale_order_id
        else:
            if not self.receipt_type or not self.related_entity_type or self.related_entity_id is None:
                raise ValueError("provide sale_order_id OR (receipt_type + related_entity_type + related_entity_id)")
        return self


class ReceiptCreate(ReceiptBase):
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="收款金额")
    # 收款与付款共用 PaymentMethod 值域（company/private_advance，enums 派生同一真相源）；
    # 只加在 Create 上，Out 继承 Base 回显存量记录不因历史脏值变 500（与 PaymentCreate 同款）。
    receipt_method: str = Field(pattern=PAYMENT_METHOD_PATTERN,
        description="收款方式: company=公司收款 | private_advance=个人垫付")


class ReceiptOut(ReceiptBase):
    id: int
    account_id: int
    # 对外契约保持 related_entity_*（存量调用方不改），但它映射的是「核销对象」列：
    # 来源（钱从哪条银行流水来）另有 source_type/source_id 两组对外字段，两者不得兼作对方（§2.11）。
    related_entity_type: Optional[str] = Field(None, validation_alias="settled_entity_type")
    related_entity_id: Optional[int] = Field(None, validation_alias="settled_entity_id")
    source_type: Optional[str] = None
    source_id: Optional[int] = None
    amount: Decimal = Field(validation_alias="amount_l1")
    receipt_date: datetime = Field(validation_alias="receipt_date_l1")
    bank_transaction_id: Optional[int] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


from .common import PaginatedResponse


class ReceiptListSummary(BaseModel):
    """收款列表合计（#180）：由后端按整个账套聚合，前端只显示。

    amount_total 是全量净额合计（冲红为负记录天然抵掉）；
    month_total 是本自然月（服务器日历月，左闭右开）净额合计。
    前端不得对 items（当前页，默认 20 条）filter+reduce 推算。
    """
    amount_total: Decimal = Field(..., description="全部收款净额合计")
    month_total: Decimal = Field(..., description="本自然月收款净额合计")


class ReceiptListResponse(PaginatedResponse[ReceiptOut]):
    summary: ReceiptListSummary


from .common import OperationResultOut


class ReceiptCreateData(BaseModel):
    """Existing posted receipt facts in the command's public JSON.

    Preserve other receipt fields and legacy replay metadata. The command has
    already serialized monetary values as JSON numbers; this is readback only.
    """
    model_config = ConfigDict(extra="allow", strict=True)

    id: int
    account_id: int
    receipt_type: str
    related_entity_type: str
    related_entity_id: int
    receipt_method: str
    bank_account_id: int | None
    receipt_date: datetime
    amount: float
    idempotency_key: str


class ReceiptCreateOut(OperationResultOut):
    data: ReceiptCreateData
