from pydantic import BaseModel, Field, model_validator
from typing import Optional, List
from datetime import datetime
from decimal import Decimal

from .common import BusinessDate, PaginatedResponse
from .mappers import FieldMap, SchemaMapper
from account_codes import (ADMINISTRATIVE_EXPENSES, GAIN_ACCOUNT_PATTERN,
                           INVENTORY_ACCOUNT_PATTERN)
from enums import (
    NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES, ORDER_CANCEL_CASH_HANDLING_PATTERN,
    ORDER_STATUS_PATTERN, PAYMENT_METHOD_PATTERN, PAYMENT_STATUS_PATTERN, PaymentMethod,
)
from errors import BusinessError, ErrorCode


# ── 共享映射器 ──

_item_to_orm_mapper = SchemaMapper([
    FieldMap("product_id"),
    FieldMap("quantity", "quantity_l1"),
    FieldMap("unit_price", "unit_price_l1"),
    FieldMap("gross_unit_price", "gross_unit_price_l1"),
    FieldMap("tax_rate", "tax_rate_l1"),
    FieldMap("tax_amount", "tax_amount_l1"),
    FieldMap("amount_with_tax", "amount_with_tax_l1"),
])


# ── Purchase Order + Items ──

class PurchaseItemCreate(BaseModel):
    product_id: int
    quantity: int = Field(..., gt=0)
    # 0 单价行显式拒绝：本系统不支持赠品/无偿赠送业务，也不接视同销售引擎（#255）
    unit_price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=6,
        description="不含税单价，必须大于 0。0 单价行（赠品/无偿赠送）本系统不支持")
    tax_rate: Decimal = Field(..., ge=0, le=1, max_digits=12, decimal_places=3)
    tax_amount: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2,
        description="票面行税额；旧单为空")
    amount_with_tax: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2,
        description="票面行含税金额；旧单为空")

    def to_orm_kwargs(self) -> dict:
        return _item_to_orm_mapper.map(self.model_dump())


class PurchaseItemOut(BaseModel):
    id: int
    product_id: int
    product_name: Optional[str] = None
    quantity: int
    unit_price: Decimal
    tax_rate: Decimal
    total_price: Decimal
    tax_amount: Optional[Decimal] = None
    amount_with_tax: Optional[Decimal] = None
    notes: Optional[str] = ""

    model_config = {"from_attributes": True}


_purchase_order_lifecycle_mapper = SchemaMapper([
    FieldMap("supplier_id"),
    FieldMap("business_date", "purchase_date"),
    FieldMap("payment_method"),
    FieldMap("image_url"),
    FieldMap("notes"),
    FieldMap("items", transform=lambda items: [it.to_orm_kwargs() for it in items]),
])


class PurchaseOrderCreate(BaseModel):
    supplier_id: Optional[int] = None
    business_date: datetime
    payment_method: str = Field(pattern=PAYMENT_METHOD_PATTERN)
    image_url: Optional[str] = ""
    notes: str = ""
    items: List[PurchaseItemCreate]

    def to_lifecycle_kwargs(self) -> dict:
        return _purchase_order_lifecycle_mapper.map(self.model_dump())


class PurchaseOrderUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    supplier_id: Optional[int] = None
    payment_method: Optional[str] = Field(None, pattern=PAYMENT_METHOD_PATTERN)
    payment_status: Optional[str] = Field(None, pattern=PAYMENT_STATUS_PATTERN)
    status: Optional[str] = Field(None, pattern=ORDER_STATUS_PATTERN)
    # 取消时的收付款处理口径（#476 / BR-6）：不传=reject（默认拒绝）；refund=已确认实际退款
    cash_handling: Optional[str] = Field(None, pattern=ORDER_CANCEL_CASH_HANDLING_PATTERN)
    inventory_account_code: Optional[str] = Field(None, pattern=INVENTORY_ACCOUNT_PATTERN,
                                                  description="补齐历史采购单的存货科目（1403/1405）")
    notes: Optional[str] = None
    image_url: Optional[str] = None
    items: Optional[List[PurchaseItemCreate]] = None


class PurchaseOrderOut(BaseModel):
    id: int
    can_edit: bool
    order_no: Optional[str] = None
    supplier_id: Optional[int] = None
    supplier_name: Optional[str] = None
    order_type: str = "retail"
    total_price: Decimal
    payment_method: str
    payment_status: str
    status: str
    has_invoice: bool = False
    # 单据来源形态（invoice=发票驱动 / no_invoice=无票采购），与「已开票」列
    # （来自发票关联表）是两个概念；旧行 NULL=来源未知，不按有无票号反推。
    source_type: Optional[str] = None
    # 进项抵扣状态（#316）：无票采购按含税全额入存货成本、不产生进项税，恒为
    # not_deductible；发票驱动采购能否抵扣取决于身份段与票种认证，系统不在此猜，
    # 置空由票面认证状态回答。
    deduction_status: Optional[str] = None
    evidence: Optional[str] = None
    notes: str
    image_url: Optional[str] = ""
    business_date: datetime
    created_at: datetime
    items: List[PurchaseItemOut]

    model_config = {"from_attributes": True}


# ── 无票采购（#314）：没有票面字段，税额恒为 0 ──

class NoInvoicePurchaseItem(BaseModel):
    model_config = {"extra": "forbid"}

    product_id: int = Field(description="商品 ID，用 list_products 查到的真实 ID；必须跟踪库存")
    quantity: int = Field(..., gt=0, description="数量（正整数）")
    # 无票采购的成交单价就是成本单价：没有票面不含税价可分离，也不允许 0 单价行
    unit_price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=6,
        description="实际成交成本单价，必须大于 0；无票采购不分离进项税")


class NoInvoicePurchaseCreate(BaseModel):
    """无票采购录入：按实际成交金额入库存成本，不生成发票、不产生进项税。

    不设 invoice_no / tax_rate / tax_amount 字段：无票采购没有票面税额，
    这几种值出现就是伪造成本，故直接在入口层拒绝。
    """
    model_config = {"extra": "forbid"}

    supplier_id: int = Field(..., gt=0, description="供应商 ID（必须属于当前账本）")
    business_date: BusinessDate = Field(..., description="实际采购日期 YYYY-MM-DD")
    payment_method: str = Field(
        ..., pattern=PAYMENT_METHOD_PATTERN,
        description="company=挂应付账款 2202；private_advance=个人垫付 2241")
    payment_status: str = Field(..., pattern=PAYMENT_STATUS_PATTERN,
                                description="公司采购仅unpaid；实际个人已全额代付供应商时paid，个人偿还另核")
    advancer_name: Optional[str] = Field(None,max_length=100,description="实际个人垫付人，private_advance必填，不默认")
    advance_date: Optional[BusinessDate] = Field(None,description="实际垫付日期，private_advance必填")
    purpose: str = Field(
        ..., description="采购用途：materials（材料→1403）或 resale（商品→1405）")
    items: List[NoInvoicePurchaseItem] = Field(..., min_length=1,
        description="采购明细行，至少一行；只收跟踪库存的实物商品")
    evidence: Optional[str] = Field(
        None, max_length=4000,
        description="凭据说明（收据/转账记录/口述原文等）；空=未登记，不伪造")
    notes: str = Field("", description="备注（可选），只写用户确认的内容")
    idempotency_key: str = Field(
        ..., min_length=1, max_length=128,
        description="幂等键：同一笔无票采购重试必须沿用同一个，重复提交返回原单")

    @model_validator(mode="after")
    def require_no_company_advance_facts(self):
        """入口与命令（含重放）共用原垫付矛盾闸门。

        只有缺省/显式 null 才是没有垫付事实。先拒绝非 null 值，再允许原次
        按原有摘要兼容规则省略公司采购的两个 null 字段。
        """
        if self.payment_method != PaymentMethod.PRIVATE_ADVANCE and (
                self.advancer_name is not None or self.advance_date is not None):
            raise BusinessError(ErrorCode.VALIDATION_ERROR, data={
                "details": "公司采购挂应付不能同时声明未关联的个人垫付事实",
            }, ai_instruction="STOP_RETRYING. 请核实到底是公司挂应付还是实际个人垫付；不要丢弃已明确的垫付人或日期。")
        return self


# ── 无票销售：含税成交额，不生成发票 ──

class NoInvoiceSaleItem(BaseModel):
    model_config = {"extra": "forbid"}

    product_id: int = Field(description="商品 ID，用 list_products 查到的真实 ID")
    quantity: int = Field(..., gt=0, description="数量（正整数）")
    # 无票销售录入的是含税成交单价（顾客实际付的钱），由系统按身份征收率价税分离；
    # 0 单价行（赠品/无偿赠送）仍显式拒绝，与发票驱动销售同一口径。
    gross_unit_price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=6,
        description="含税成交单价，必须大于 0；不含税收入与销项税由系统按征收率分离")


class NoInvoiceSaleCreate(BaseModel):
    """无票销售录入：按实际成交含税金额确认收入，不生成发票。

    不设 invoice_no / tax_amount 字段：无票销售没有票面，这几种值出现就是伪造。
    tax_rate 只对一般纳税人必填（小规模由政策事实取档）。
    """
    model_config = {"extra": "forbid"}

    customer_id: Optional[int] = Field(
        None, gt=0, description="客户 ID（可空=散客）；填了必须属于当前账本")
    business_date: BusinessDate = Field(..., description="实际销售日期 YYYY-MM-DD")
    payment_status: str = Field(
        ..., pattern=PAYMENT_STATUS_PATTERN,
        json_schema_extra={"enum": list(NO_INVOICE_SALE_INITIAL_PAYMENT_STATUS_VALUES)},
        description="初建只登记应收；已实收须另关联真实收款，不能直接标为已收或部分收",
    )
    items: List[NoInvoiceSaleItem] = Field(..., min_length=1,
        description="销售明细行，至少一行")
    tax_rate: Optional[Decimal] = Field(
        None, ge=0, le=1, max_digits=12, decimal_places=3,
        description="适用税率；小规模不填（按政策征收率），一般纳税人必填")
    evidence: Optional[str] = Field(
        None, max_length=4000,
        description="凭据说明（收款记录/送货单/口述原文等）；空=未登记，不伪造")
    idempotency_key: str = Field(
        ..., min_length=1, max_length=128,
        description="幂等键：同一笔无票销售重试时必须沿用同一个值")
    notes: str = Field("", description="备注（可选），只写用户确认的内容")


# ── Sale Order + Items ──

class SaleItemCreate(BaseModel):
    product_id: int
    quantity: int = Field(..., gt=0)
    # 0 单价行显式拒绝：本系统不支持赠品/无偿赠送业务，也不接视同销售引擎（#255）
    unit_price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=6,
        description="不含税单价，必须大于 0。0 单价行（赠品/无偿赠送）本系统不支持")
    tax_rate: Decimal = Field(..., ge=0, le=1, max_digits=12, decimal_places=3)

    def to_orm_kwargs(self) -> dict:
        return _item_to_orm_mapper.map(self.model_dump())


class SaleItemOut(BaseModel):
    id: int
    product_id: int
    product_name: Optional[str] = None
    quantity: int
    gross_unit_price: Optional[Decimal] = None
    unit_price: Decimal
    tax_rate: Decimal
    total_price: Decimal
    notes: Optional[str] = ""

    model_config = {"from_attributes": True}


class SaleItemUpdate(BaseModel):
    """明细全量替换。命令先检查来源和关联发票，再校验单价口径。"""
    product_id: int
    quantity: int = Field(..., gt=0)
    gross_unit_price: Optional[Decimal] = Field(
        None, gt=0, max_digits=12, decimal_places=6, description="无票销售含税成交单价")
    unit_price: Optional[Decimal] = Field(
        None, gt=0, max_digits=12, decimal_places=6, description="不含税单价，不能用于无票改行")
    tax_rate: Optional[Decimal] = Field(
        None, ge=0, le=1, max_digits=12, decimal_places=3,
        description="缺省时沿用原单同商品行税率；原单没有该商品行则拒绝，不默认 0")

    def to_orm_kwargs(self) -> dict:
        return _item_to_orm_mapper.map(self.model_dump())


_sale_order_lifecycle_mapper = SchemaMapper([
    FieldMap("customer_id"),
    FieldMap("deduct_inventory"),
    FieldMap("payment_status"),
    FieldMap("has_invoice"),
    FieldMap("image_url"),
    FieldMap("notes"),
    FieldMap("total_price"),
    FieldMap("business_date", "sale_date"),
    FieldMap("items", transform=lambda items: [it.to_orm_kwargs() for it in items]),
])


class SaleOrderCreate(BaseModel):
    customer_id: Optional[int] = None
    deduct_inventory: bool
    payment_status: str = Field(pattern=PAYMENT_STATUS_PATTERN)
    has_invoice: bool  # 散客现金销售不开发票时传 False
    image_url: Optional[str] = ""
    notes: str = ""
    total_price: Optional[Decimal] = None
    business_date: datetime
    items: List[SaleItemCreate]

    def to_lifecycle_kwargs(self) -> dict:
        return _sale_order_lifecycle_mapper.map(self.model_dump())


class SaleOrderUpdate(BaseModel):
    model_config = {"extra": "forbid"}

    customer_id: Optional[int] = None
    payment_status: Optional[str] = Field(None, pattern=PAYMENT_STATUS_PATTERN)
    status: Optional[str] = Field(None, pattern=ORDER_STATUS_PATTERN)
    # 取消时的收付款处理口径（#476 / BR-6）：不传=reject（默认拒绝）；refund=已确认实际退款
    cash_handling: Optional[str] = Field(None, pattern=ORDER_CANCEL_CASH_HANDLING_PATTERN)
    notes: Optional[str] = None
    image_url: Optional[str] = None
    total_price: Optional[Decimal] = None
    items: Optional[List[SaleItemUpdate]] = None


class SaleOrderOut(BaseModel):
    id: int
    can_edit: bool
    order_no: Optional[str] = None
    customer_id: Optional[int] = None
    customer_name: Optional[str] = None
    remaining_receivable: Optional[Decimal] = None
    order_type: str = "retail"
    total_price: Decimal
    payment_status: str
    status: str
    has_invoice: bool
    source_type: Optional[str] = None
    evidence: Optional[str] = None
    notes: str
    image_url: Optional[str] = ""
    business_date: datetime
    created_at: datetime
    items: List[SaleItemOut]

    model_config = {"from_attributes": True}


class SaleOrderEditOut(SaleOrderOut):
    """编辑表单的只读预览，不能替代提交时的业务校验。"""
    customer_locked: bool
    line_lock_reason: Optional[str]
    requires_tax_rate: Optional[bool]


# ── Inventory ──

class InventoryOut(BaseModel):
    id: int
    product_id: int
    quantity: int
    average_cost: Optional[Decimal] = None
    total_value: Optional[Decimal] = None
    product_name: Optional[str] = None
    product_sku: Optional[str] = None
    product_category: Optional[str] = None
    product_unit: Optional[str] = None
    min_stock: Optional[int] = None
    purchase_price: Optional[Decimal] = None
    sale_price: Optional[Decimal] = None
    last_updated: Optional[datetime] = None
    is_alert: bool = False
    adjustment_id: Optional[int] = None  # 本次盘点调整单号，用于审批转销（#72）
    adjustment_receipt: Optional[dict] = None
    idempotent_replay: bool = False

    model_config = {"from_attributes": True}


class InventoryAdjust(BaseModel):
    quantity: int
    adjust_date: str = Field(...,description="实际盘点日期 YYYY-MM-DD")
    idempotency_key: str = Field(...,min_length=1,max_length=128,description="真实首次业务原次稳定键，断响应沿用")
    reason: str = Field(..., description="调整原因（delta != 0 的调整必须写明，AS-13）")
    # 盘盈缺少实际平均成本时须显式提供 unit_cost，商品目录采购价不能代替本次估值。
    # 否则零成本入库会污染 StockMove.total_cost_l2 和后续 COGS
    unit_cost: Optional[float] = Field(default=None, ge=0, description="盘盈估值单价（实物商品无成本时必填）")
    # 两阶段（#72）：默认只挂 1901 过渡；approved=True 时同事务完成 1901 → 损益转销
    approved: bool = Field(default=False, description="是否同时审批转销（小企业简化路径）")
    disposition: Optional[str] = Field(
        default=None, pattern=r"^(management|compensation|abnormal|gain)$",
        description="盘亏 management/compensation/abnormal；盘盈 gain；省略时按默认处置")
    gain_account_code: str = Field(default=ADMINISTRATIVE_EXPENSES, pattern=GAIN_ACCOUNT_PATTERN,
                                   description="盘盈转销贷方科目")


class InventoryReverse(BaseModel):
    reason: str = Field(...,min_length=1,max_length=500,description="原盘点实际冲红原因")


class InventoryAttemptCreate(InventoryAdjust):
    product_id: int = Field(...,gt=0)


class InventoryApprove(BaseModel):
    """盘盈盘亏审批转销（#72）。"""
    adj_id: int = Field(..., gt=0, description="盘点调整单号（调整响应中的 adjustment_id）")
    disposition: str = Field(
        ..., pattern=r"^(management|compensation|abnormal|gain)$",
        description="盘亏：management 管理责任/compensation 赔偿/abnormal 非常损失；盘盈：gain")
    approve_date: str = Field(..., description="审批日期 YYYY-MM-DD")
    gain_account_code: str = Field(
        default=ADMINISTRATIVE_EXPENSES, pattern=GAIN_ACCOUNT_PATTERN,
        description="盘盈转销贷方科目：6601 管理费用或 6301 营业外收入")


# ── 退货（部分冲红）──

class ReturnItemCreate(BaseModel):
    """退货明细"""
    product_id: int = Field(description="商品 ID，必须是原单明细里的商品")
    quantity: int = Field(..., gt=0, description="退货数量（必须>0）")


class SaleReturnCreate(BaseModel):
    """销售退货请求"""
    return_date: str = Field(..., description="退货业务日期 YYYY-MM-DD")
    reason: str = Field(default="", max_length=500, description="退货原因")
    idempotency_key: Optional[str] = Field(
        None, min_length=1, max_length=128,
        description="首次真实退货尝试固定键，断响应沿用；缺键正式退货会明确拒绝，不能随机换键重试",
    )
    items: List[ReturnItemCreate] = Field(..., min_length=1)
    red_invoice_id: Optional[int] = Field(
        None, description="已取得的红字发票ID；提供时税额以红票行税额为准")


class PurchaseReturnCreate(BaseModel):
    """采购退货请求"""
    return_date: str = Field(..., description="退货业务日期 YYYY-MM-DD")
    reason: str = Field(default="", max_length=500, description="退货原因")
    idempotency_key: Optional[str] = Field(
        None, min_length=1, max_length=128,
        description="首次真实退货尝试固定键，断响应沿用；缺键正式退货会明确拒绝，不能随机换键重试",
    )
    items: List[ReturnItemCreate] = Field(..., min_length=1)


# ── 列表合计（#180：合计一律后端聚合，前端只显示）──

class OrderListSummary(BaseModel):
    """销售/采购列表合计：整个筛选集的 total_price 之和（含税口径）。

    summary 键名与前端 useList 的 summaryColumn 同名，前端不得再对
    items（当前页）求和，否则会被默认 20 条分页静默截断（#174 同形态）。
    """
    total_price: Decimal


class SaleOrderListResponse(PaginatedResponse[SaleOrderOut]):
    summary: OrderListSummary


class PurchaseOrderListResponse(PaginatedResponse[PurchaseOrderOut]):
    summary: OrderListSummary
