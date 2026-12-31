from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Literal
from datetime import date, datetime
from decimal import Decimal
from enums import (ASSET_CATEGORY_PATTERN, ASSET_STATUS_PATTERN, DEPRECIATION_METHOD_PATTERN,
                   INVOICE_CHANGE_TYPE_PATTERN, INVOICE_DOCUMENT_LINKED_ORDER_TYPE_VALUES,
                   INVOICE_DIRECTION_PATTERN, INVOICE_LINK_ORDER_TYPE_PATTERN,
                   INVOICE_REVIEW_STATUS_PATTERN, INVOICE_TYPE_PATTERN,
                   ORDER_ACTION_PATTERN, ORDER_ACTION_VALUES,
                   PAYMENT_METHOD_PATTERN, CHANGE_TYPES_NEEDING_CHANGE_DATE, InvoiceChangeType,
                   RED_INVOICE_CHANGE_TYPES)
from errors import BusinessError, ErrorCode, legal_values_text
from utils import normalize_business_key
from .common import AssetCategoryInput, PaginatedResponse


_NO_INVOICE_SENTINEL = "无票"


def normalize_invoice_no(value: Optional[str]) -> Optional[str]:
    """发票号码归一化：NFKC（全角转半角）+ 去所有空白 + 大写。

    空串或纯空格明确拒绝，不允许落空号码；None 用于更新时表示「本次不改号码」。
    「无票」是保留哨兵值：归一化后完全相等即显式拒绝，含前缀的票号
    （如「无票-2026-001」）不受影响；无票业务走正式无票采购入口。
    只在录入 schema 与命令层调用；InvoiceOut 回显路径不调用。
    """
    if value is None:
        return None
    normalized = normalize_business_key(value)
    if not normalized:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "发票号码不能为空"},
            ai_instruction="STOP_RETRYING. 请提供真实发票号码；无票采购请走正式无票采购入口。",
        )
    if normalized == _NO_INVOICE_SENTINEL:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "发票号码不能为『无票』；无票业务请走正式无票采购入口"},
            ai_instruction="STOP_RETRYING. 『无票』是无票业务的保留哨兵值，不能当发票号码；"
                           "无票采购请走正式无票采购入口。",
        )
    return normalized


def normalize_invoice_code(value: Optional[str]) -> Optional[str]:
    """发票代码归一化：NFKC + 去所有空白 + 大写；空值表示未填（走无代码唯一索引）。"""
    if value is None:
        return None
    return normalize_business_key(value)


def validate_private_advance_purchase(*, payment_method, direction, purchase_order_action,
                                      has_fixed_asset, is_red_invoice,
                                      business_date, advance_date, advancer_name) -> None:
    """个人垫付采购的统一校验（schema 与命令层共用，单一真相源）。

    实际采购日期、垫付日期、垫付人必须显式提供；日期不明时不得默认为发票日期。
    """
    if payment_method == "private_advance":
        if (direction != "in" or purchase_order_action != "auto_create"
                or has_fixed_asset or is_red_invoice):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "个人垫付仅支持正向进项发票自动生成采购单；其他业务请分别记录采购和付款"})
        if not business_date or not advance_date or not (advancer_name or "").strip():
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "个人垫付采购必须明确填写实际采购日期、垫付日期和垫付人"},
                ai_instruction="STOP_RETRYING. 请提供 business_date、advance_date 和 advancer_name，不得猜测。")
        if advance_date < business_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "个人付款早于采购，属于预付场景；请分别核对并记录预付款，不能按采购后付款处理"})
    elif advancer_name or advance_date:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": "垫付人和垫付日期只用于个人垫付采购"})


# ── Invoice ──




def require_blue_invoice_order_action(*, direction: str, is_red_invoice: bool,
                                      sale_order_action: Optional[str],
                                      purchase_order_action: Optional[str],
                                      related_order_id: Optional[int],
                                      related_order_type: Optional[str] = None,
                                      exempt: bool = False) -> None:
    """蓝字发票必须显式给建单动作：销项要 sale_order_action，
    进项要 purchase_order_action，缺省即拒绝。

    不接受订单类单据的替代：只给 related_order_id 不算——否则「动作」这一栏又
    变成可省略的兜底，录入侧无法区分「忘了填」和「确实关联好了」；订单类关联
    必须写 link_existing。没有货物的费用票、固资票按类型豁免（不建订单）。
    红票豁免（先独立录入红票、再走 /reverse 关联）；进项固定资产合并入账走
    专用 schema，用 exempt 显式跳过。单一实现：普通建票、PDF 上传、快捷录入、
    以及命令层 CreateInvoice 共用，避免「一处拦一处漏」。
    """
    if is_red_invoice or exempt:
        return
    if direction == "out":
        action, field_name, label = (sale_order_action, "sale_order_action",
                                     "销项发票建单动作（sale_order_action）")
    elif direction == "in":
        action, field_name, label = (purchase_order_action, "purchase_order_action",
                                     "进项发票建单动作（purchase_order_action）")
    else:
        return
    if not action:
        if related_order_id and related_order_type in INVOICE_DOCUMENT_LINKED_ORDER_TYPE_VALUES:
            return
        raise BusinessError(
            code=ErrorCode.INVOICE_ORDER_ACTION_REQUIRED,
            data={"field_label": label,
                  "valid_values_text": legal_values_text(ORDER_ACTION_VALUES)},
        )
    if action == "link_existing" and not related_order_id:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"{field_name}=link_existing 时必填 related_order_id"})


class InvoiceBase(BaseModel):
    invoice_no: str = Field(..., max_length=50)
    invoice_code: str = Field(default="", max_length=50)
    direction: str = Field(..., pattern=INVOICE_DIRECTION_PATTERN)
    invoice_type: str = Field(..., pattern=INVOICE_TYPE_PATTERN)
    tax_rate: Optional[Decimal] = Field(None, ge=0, le=1, max_digits=12, decimal_places=3,
        description="整票税率摘要；单税率票填写，多税率票可留空")
    amount_without_tax: Decimal = Field(..., max_digits=12, decimal_places=2)
    tax_amount: Decimal = Field(..., max_digits=12, decimal_places=2)
    amount_with_tax: Decimal = Field(..., max_digits=12, decimal_places=2)
    counterparty_name: str = Field(..., max_length=200)
    issue_date: datetime
    pdf_path: Optional[str] = None
    image_url: Optional[str] = ""
    certification_status: str
    certification_date: Optional[datetime] = None
    related_order_id: Optional[int] = None
    related_order_type: Optional[str] = Field(None, pattern=INVOICE_LINK_ORDER_TYPE_PATTERN)
    sale_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="销项蓝票必填：link_existing=关联已有销售单, auto_create=自动生成销售单")
    purchase_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="进项蓝票必填：link_existing=关联已有采购单, auto_create=自动生成采购单")
    related_original_invoice_id: Optional[int] = None
    is_red_invoice: bool = Field(description="真=红字发票（负数金额冲销票）；专票/普票看 invoice_type")
    change_type: Optional[str] = Field(None, pattern=INVOICE_CHANGE_TYPE_PATTERN,
        description="normal=蓝票；correction=开票错误/撤销错误凭证；return=实物退货；allowance=销售折让")
    original_business_date: Optional[datetime] = None
    change_date: Optional[datetime] = None
    review_status: Optional[str] = Field(None, pattern=INVOICE_REVIEW_STATUS_PATTERN)
    review_reason: Optional[str] = Field(None, max_length=500)
    notes: str = ""

    @model_validator(mode="after")
    def validate_red_flag_consistency(self):
        """蓝字发票不得携带原票引用；is_red_invoice 是红字标志的唯一真相源。"""
        if not self.is_red_invoice and self.related_original_invoice_id is not None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "蓝字发票不得携带 related_original_invoice_id；红字发票请设置 is_red_invoice=true"})
        return self


class InvoiceItemCreate(BaseModel):
    """发票商品明细行"""
    product_id: int
    quantity: int = Field(..., ge=0, description="普通发票必须 >0；销售折让红字行可为 0")
    # 0 单价行显式拒绝：本系统不支持赠品/无偿赠送业务，也不接视同销售引擎
    unit_price: Decimal = Field(..., gt=0, max_digits=12, decimal_places=6,
        description="不含税单价，必须大于 0。0 单价行（赠品/无偿赠送）本系统不支持")
    tax_rate: Decimal = Field(..., ge=0, le=1, max_digits=12, decimal_places=3,
        description="行项税率，必填。一般纳税人 13%/9%/6%，小规模 1%，出口 0%")
    amount_without_tax: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2,
        description="红字行票面不含税金额（负数）；折让/无数量行必填")
    tax_amount: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2,
        description="票面行税额；多行含税票必填，单行票可留空用整票税额兜底；红字为零也要显式 0.00")
    amount_with_tax: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2,
        description="票面行含税金额；须等于行不含税+行税额")
    original_invoice_item_id: Optional[int] = Field(None, description="红字行对应的原蓝票行ID")


class InvoiceCreate(InvoiceBase):
    purpose: Optional[str] = Field(None, description="自动采购须选择实际用途，materials 为材料，resale 为转售商品")
    payment_method: Optional[str] = Field(None, pattern=PAYMENT_METHOD_PATTERN)
    advancer_name: Optional[str] = Field(None, max_length=100)
    advance_date: Optional[date] = None
    partner_id: Optional[int] = Field(None,gt=0)
    business_date: Optional[date] = None
    # 创建发票时金额可正可负；红字发票由用户独立录入，也走此 schema
    amount_without_tax: Decimal = Field(..., max_digits=12, decimal_places=2)
    tax_amount: Decimal = Field(..., max_digits=12, decimal_places=2)
    amount_with_tax: Decimal = Field(..., max_digits=12, decimal_places=2)
    # 蓝票要有明细行才能驱动建单（auto_create）；没有明细的上传入口已不再建票
    items: List[InvoiceItemCreate] = Field(default_factory=list, description="商品明细行")

    @field_validator("invoice_no")
    @classmethod
    def _invoice_no_not_blank(cls, value):
        return normalize_invoice_no(value)

    @field_validator("invoice_code")
    @classmethod
    def _invoice_code_normalized(cls, value):
        return normalize_invoice_code(value) or ""

    @model_validator(mode="after")
    def validate_blue_invoice_has_order(self):
        """蓝字发票必须有订单去向；红票豁免。

        放在 InvoiceCreate 而不是 InvoiceBase：InvoiceOut 也继承 InvoiceBase，
        回显存量无订单发票不能抛错。
        """
        require_blue_invoice_order_action(
            direction=self.direction, is_red_invoice=self.is_red_invoice,
            sale_order_action=self.sale_order_action,
            purchase_order_action=self.purchase_order_action,
            related_order_id=self.related_order_id,
            related_order_type=self.related_order_type,
        )
        return self


class InvoiceUpdate(BaseModel):
    invoice_no: Optional[str] = None
    invoice_code: Optional[str] = None
    direction: Optional[str] = None
    invoice_type: Optional[str] = None
    tax_rate: Optional[Decimal] = None
    amount_without_tax: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    amount_with_tax: Optional[Decimal] = None
    counterparty_name: Optional[str] = None
    issue_date: Optional[datetime] = None
    pdf_path: Optional[str] = None
    related_order_id: Optional[int] = None
    related_order_type: Optional[str] = Field(None, pattern=INVOICE_LINK_ORDER_TYPE_PATTERN)
    related_original_invoice_id: Optional[int] = None
    change_type: Optional[str] = Field(None, pattern=INVOICE_CHANGE_TYPE_PATTERN)
    original_business_date: Optional[datetime] = None
    change_date: Optional[datetime] = None
    review_status: Optional[str] = Field(None, pattern=INVOICE_REVIEW_STATUS_PATTERN)
    review_reason: Optional[str] = Field(None, max_length=500)
    notes: Optional[str] = None
    items: Optional[List[InvoiceItemCreate]] = Field(
        None, min_length=1, description="行明细更正；普通票仅未关联业务且未冲红可改，待核红票可确认原行")

    @field_validator("invoice_no")
    @classmethod
    def _invoice_no_not_blank(cls, value):
        # None 表示本次不更新发票号码；一旦提供就必须是真实号码，不接受空串顶替。
        return normalize_invoice_no(value)

    @field_validator("invoice_code")
    @classmethod
    def _invoice_code_normalized(cls, value):
        # None 表示本次不改代码；空串表示清空代码（回到无代码唯一索引）
        return normalize_invoice_code(value)


class InvoiceItemOut(BaseModel):
    id: int
    product_id: int
    product_name: Optional[str] = None
    quantity: int
    unit_price: Decimal
    tax_rate: Decimal
    total_price: Decimal
    tax_amount: Optional[Decimal] = None
    amount_with_tax: Optional[Decimal] = None
    original_invoice_item_id: Optional[int] = None
    red_applied_quantity: Optional[Decimal] = None
    red_applied_without_tax: Optional[Decimal] = None
    red_applied_tax: Optional[Decimal] = None
    red_applied_with_tax: Optional[Decimal] = None
    remaining_quantity: Optional[Decimal] = None
    remaining_without_tax: Optional[Decimal] = None
    remaining_tax: Optional[Decimal] = None
    remaining_with_tax: Optional[Decimal] = None

    model_config = {"from_attributes": True}


class InvoiceOut(InvoiceBase):
    id: int
    can_edit: bool
    is_reversed: bool
    created_at: datetime
    booked_date: Optional[datetime] = None
    original_invoice_no: Optional[str] = None
    red_status: Optional[str] = None
    red_applied_without_tax: Optional[Decimal] = None
    red_applied_tax: Optional[Decimal] = None
    red_applied_with_tax: Optional[Decimal] = None
    remaining_without_tax: Optional[Decimal] = None
    remaining_tax: Optional[Decimal] = None
    remaining_with_tax: Optional[Decimal] = None
    red_pending_count: int = 0
    items: List[InvoiceItemOut] = []

    model_config = {"from_attributes": True}


class FixedAssetBlock(BaseModel):
    """发票关联固定资产的嵌套对象（用于 /quick 合并原 /with-fixed-asset 能力）

    当发票同时入账一项固定资产（如购入设备）时，携带本对象，
    系统会在同一事务内原子创建发票 + 固定资产并自动关联。
    """
    asset_code: str = Field(..., max_length=50)
    asset_name: str = Field(..., max_length=100)
    category: AssetCategoryInput = Field(None, pattern=ASSET_CATEGORY_PATTERN,
        description="资产类别，合法值见 /api/enums 的 asset_categories")
    salvage_rate: Decimal = Field(..., ge=0, le=1, description="残值率（L3 政策配置，必填）")
    useful_life: int = Field(..., gt=0)
    depreciation_method: str = Field(default="年限平均法", pattern=DEPRECIATION_METHOD_PATTERN)
    start_date: str  # YYYY-MM-DD
    accumulated_depreciation: Decimal = Field(default=Decimal('0'), ge=0)
    asset_status: str = Field(default="在用", pattern=ASSET_STATUS_PATTERN)


# ── 金额推导预填（唯一真相源 utils/price.py 的 HTTP 出口）──

DeriveMode = Literal["价税合计", "不含税金额", "票面税额", "含税合成"]


class DeriveAmountsLineInput(BaseModel):
    mode: DeriveMode
    amount_with_tax: Optional[Decimal] = None
    amount_without_tax: Optional[Decimal] = None
    tax_amount: Optional[Decimal] = None
    tax_rate: Optional[Decimal] = Field(None, ge=0, le=1)


class DeriveAmountsRequest(BaseModel):
    lines: List[DeriveAmountsLineInput] = Field(..., min_length=1, max_length=200)


class DeriveAmountsLineResult(BaseModel):
    amount_without_tax: Decimal = Field(max_digits=12, decimal_places=2)
    tax_amount: Decimal = Field(max_digits=12, decimal_places=2)
    amount_with_tax: Decimal = Field(max_digits=12, decimal_places=2)


class DeriveAmountsResponse(BaseModel):
    results: List[DeriveAmountsLineResult]


class InvoiceQuickCreate(BaseModel):
    invoice_no: str = Field(..., max_length=50)
    invoice_code: str = Field(default="", max_length=50)
    direction: str = Field(..., pattern=INVOICE_DIRECTION_PATTERN)
    invoice_type: str = Field(..., pattern=INVOICE_TYPE_PATTERN)
    amount_with_tax: Decimal = Field(..., max_digits=12, decimal_places=2,
        description="价税合计。红字发票为负数。")
    tax_amount: Decimal = Field(..., max_digits=12, decimal_places=2,
        description="税额（外部输入，发票上的实际税额。必须手动填写，系统不推导。0税率发票可填0；红字发票为负数）")
    tax_rate: Optional[Decimal] = Field(None, ge=0, le=1, max_digits=12, decimal_places=3,
        description="整票税率摘要；单税率票填写，多税率票可留空")
    counterparty_name: str = Field(..., max_length=200)
    seller_name: str = Field(..., max_length=200, description="销方名称")
    buyer_name: str = Field(..., max_length=200, description="买方名称")
    issue_date: str  # YYYY-MM-DD
    items: List[InvoiceItemCreate] = Field(..., min_length=1, description="商品明细（至少1行）")
    sale_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="销项发票必填：link_existing=关联已有销售单, auto_create=自动生成销售单")
    purchase_order_action: Optional[str] = Field(None, pattern=ORDER_ACTION_PATTERN,
        description="进项发票必填：link_existing=关联已有采购单, auto_create=自动生成采购单")
    payment_method: Optional[str] = Field(None, pattern=PAYMENT_METHOD_PATTERN,
        description="自动采购必须明确付款方式，company 为公司采购，private_advance 为个人垫付")
    business_date: Optional[date] = Field(None, description="明确实际购销业务日期")
    partner_id: Optional[int] = Field(None,gt=0,description="自动建单真实同账客户/供应商ID")
    advancer_name: Optional[str] = Field(None, max_length=100, description="实际垫付人；个人垫付采购必填")
    advance_date: Optional[date] = Field(None, description="个人实际垫付日期；个人垫付采购必填")
    purpose: Optional[str] = Field(None,
        description="进项发票自动生成采购单的用途：materials=维修/生产材料(借1403原材料), resale=转售商品(借1405库存商品)。"
                    "自动采购必须明确用途，不能按转售默认入账")
    related_order_id: Optional[int] = Field(None, description="关联订单ID（link_existing时必填）")
    related_order_type: Optional[str] = Field(None, pattern=INVOICE_LINK_ORDER_TYPE_PATTERN)
    related_original_invoice_id: Optional[int] = Field(None, description="红字发票关联的原发票ID")
    is_red_invoice: bool = Field(description="真=红字发票（负数金额冲销票）；专票/普票看 invoice_type")
    change_type: Optional[str] = Field(None, pattern=INVOICE_CHANGE_TYPE_PATTERN,
        description="红字必填语义：correction=开票错误；return=实物退货；allowance=销售折让")
    original_business_date: Optional[str] = None
    change_date: Optional[str] = Field(None, description="实际退货/折让日期；return/allowance 必填")
    review_status: Optional[str] = Field(None, pattern=INVOICE_REVIEW_STATUS_PATTERN)
    review_reason: Optional[str] = Field(None, max_length=500)
    # GT-D06：专票进项抵扣以认证为前提，录入时必须能携带认证状态与认证日期；
    # 未提供按 n_a 处理（与既有入口口径一致，认证可在创建后走 /certify 补办）
    certification_status: Optional[str] = Field(
        None, description="认证状态：certified=已认证 / pending=待认证 / n_a=不适用；缺省 n_a")
    certification_date: Optional[date] = None
    # 上传入口只存文件并返回路径；建票时把路径带回，原件仍挂在这张票上
    pdf_path: Optional[str] = None
    image_url: Optional[str] = None
    notes: str = ""
    # 可选：发票同时入账固定资产（合并自原 POST /with-fixed-asset）
    fixed_asset: Optional[FixedAssetBlock] = None

    @field_validator("invoice_no")
    @classmethod
    def _invoice_no_not_blank(cls, value):
        return normalize_invoice_no(value)

    @field_validator("invoice_code")
    @classmethod
    def _invoice_code_normalized(cls, value):
        return normalize_invoice_code(value) or ""

    @model_validator(mode="after")
    def validate_order_action(self):
        """销项发票必填 sale_order_action；进项发票必填 purchase_order_action；link_existing 时必填 related_order_id

        例外：携带 fixed_asset 块的进项发票走固定资产过账分支（dr 1601/222102 / cr 2202），
        不再生成采购单，因此 purchase_order_action 可留空。
        """
        if not self.is_red_invoice and self.related_original_invoice_id is not None:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "蓝字发票不得携带 related_original_invoice_id；红字发票请设置 is_red_invoice=true"})
        validate_private_advance_purchase(
            payment_method=self.payment_method, direction=self.direction,
            purchase_order_action=self.purchase_order_action,
            has_fixed_asset=self.fixed_asset is not None,
            is_red_invoice=self.is_red_invoice,
            business_date=self.business_date, advance_date=self.advance_date,
            advancer_name=self.advancer_name,
        )
        if self.direction == "out":
            # 红冲发票：必须关联原发票，且不参与销售单 action 校验
            if self.is_red_invoice:
                if self.related_original_invoice_id is None:
                    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "红冲发票必须填写 related_original_invoice_id"})
                return self
            require_blue_invoice_order_action(
                direction=self.direction, is_red_invoice=self.is_red_invoice,
                sale_order_action=self.sale_order_action,
                purchase_order_action=self.purchase_order_action,
                related_order_id=self.related_order_id,
                related_order_type=self.related_order_type,
            )
        elif self.direction == "in":
            # 红冲发票：必须关联原发票，且不参与订单/固定资产 action 校验
            if self.is_red_invoice:
                if self.related_original_invoice_id is None:
                    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "红冲发票必须填写 related_original_invoice_id"})
                return self
            # 固定资产场景跳过 purchase_order_action 强制校验（红字票已在上方提前返回）
            require_blue_invoice_order_action(
                direction=self.direction, is_red_invoice=self.is_red_invoice,
                sale_order_action=self.sale_order_action,
                purchase_order_action=self.purchase_order_action,
                related_order_id=self.related_order_id,
                related_order_type=self.related_order_type,
                exempt=self.fixed_asset is not None,
            )
        return self

    @model_validator(mode="after")
    def validate_change_type(self):
        if not self.is_red_invoice:
            if self.change_type in RED_INVOICE_CHANGE_TYPES:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "普通发票的 change_type 只能为 normal"})
            return self
        if self.change_type is None:
            self.change_type = InvoiceChangeType.CORRECTION
        if self.change_type in CHANGE_TYPES_NEEDING_CHANGE_DATE and not self.change_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "实物退货/销售折让必须填写实际退货或折让日期 change_date"})
        if self.change_type == "allowance" and any(it.quantity != 0 for it in self.items):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "销售折让不退货，行数量必须为 0"})
        if self.change_type == "return" and any(it.quantity <= 0 for it in self.items):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": "实物退货行数量必须大于 0"})
        return self

    @model_validator(mode="after")
    def validate_tax_amount(self):
        """BR-27: tax_amount 必须手动输入，系统不推导。tax_rate > 0 时 tax_amount 必须非零。"""
        if self.tax_rate is not None and self.tax_rate > 0 and self.tax_amount == 0:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "tax_rate > 0 时 tax_amount 必须手动填写，系统不再内部推导税额（BR-27）"})
        # 红字发票：价税合计与税额同为负数，且价税合计绝对值 >= 税额绝对值
        if (self.amount_with_tax >= 0 and self.tax_amount < 0) or (self.amount_with_tax < 0 and self.tax_amount > 0):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"红字发票的 amount_with_tax ({self.amount_with_tax}) 与 tax_amount ({self.tax_amount}) 必须同为负数"})
        if abs(self.amount_with_tax) < abs(self.tax_amount):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": f"amount_with_tax 绝对值不能小于 tax_amount 绝对值"})
        return self


class InvoiceList(BaseModel):
    total: int
    items: List[InvoiceOut]


class InvoiceWithFixedAssetCreate(BaseModel):
    """发票 + 固定资产联合创建"""
    # 发票字段
    invoice_no: str = Field(..., max_length=50)
    direction: str = Field(pattern=INVOICE_DIRECTION_PATTERN)
    invoice_type: str = Field(pattern=INVOICE_TYPE_PATTERN)
    tax_rate: Decimal = Field(..., ge=0, le=1, max_digits=12, decimal_places=3)
    amount_with_tax: Decimal = Field(..., ge=0, max_digits=12, decimal_places=2)
    counterparty_name: str = Field(..., max_length=200)
    issue_date: str  # YYYY-MM-DD
    notes: str = ""

    # 固定资产字段
    asset_code: str = Field(..., max_length=50)
    asset_name: str = Field(..., max_length=100)
    category: AssetCategoryInput = Field(None, pattern=ASSET_CATEGORY_PATTERN,
        description="资产类别，合法值见 /api/enums 的 asset_categories")
    salvage_rate: Decimal = Field(..., ge=0, le=1, description="残值率（L3 政策配置，必填）")
    useful_life: int = Field(..., gt=0)
    depreciation_method: str = Field(pattern=DEPRECIATION_METHOD_PATTERN)
    start_date: str  # YYYY-MM-DD
    accumulated_depreciation: Decimal = Field(ge=0)
    asset_status: str = Field(pattern=ASSET_STATUS_PATTERN)


# ── 发票列表合计（合计由后端聚合，前端只显示）──

class InvoiceListSummary(BaseModel):
    """发票列表「筛选合计」：整个筛选集的三项票面金额合计。

    口径与增值税报表 aggregate_vat_invoices 一致：只计有效发票
    （正常蓝票 + 已入账红票），未入账红字草稿（冲抵额）不计入；
    红票金额为负数，合计天然净额。前端不得对 items（当前页）求和。
    """
    amount_without_tax: Decimal = Field(..., description="不含税金额合计")
    tax_amount: Decimal = Field(..., description="税额合计")
    amount_with_tax: Decimal = Field(..., description="价税合计")


class InvoiceListResponse(PaginatedResponse[InvoiceOut]):
    summary: InvoiceListSummary
