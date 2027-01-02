from __future__ import annotations

from pydantic import BaseModel, Field, ConfigDict, computed_field, field_validator
from typing import Annotated, Optional, List
from datetime import date, datetime
from decimal import Decimal

from schemas.invoice import InvoiceOut
from .common import AssetCategoryInput, BusinessDate, PaginatedResponse
from enums import (ACTIVE_ASSET_STATUSES, ASSET_CATEGORY_PATTERN, ASSET_STATUS_PATTERN, DEPRECIATION_METHOD_PATTERN,
                   INTANGIBLE_ASSET_CATEGORY_PATTERN,
                   INTANGIBLE_ASSET_STATUS_PATTERN, PAYMENT_METHOD_PATTERN,
                   PAYMENT_TAX_TYPE_PATTERN, TRANSACTION_TYPE_PATTERN)
from policy.vat_facts import VAT_SMALL_SCALE_SYNDICATED_RATE
from policy.income_tax_facts import INCOME_TAX_STATUTORY_RATE


# ── Opening Balance (期初余额) ──

class OpeningBalanceBase(BaseModel):
    date: str  # YYYY-MM-DD格式
    # 流动资产
    cash_balance: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    bank_balance: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    accounts_receivable: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    inventory_value: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    # 非流动资产
    fixed_assets_original: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    accumulated_depreciation: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    intangible_assets_original: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    accumulated_amortization: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    # 流动负债
    accounts_payable: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    tax_payable: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    # 非流动负债
    long_term_borrowings: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    # 权益
    paid_in_capital: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    retained_earnings: Decimal = Field(max_digits=12, decimal_places=2)


class OpeningInventoryItem(BaseModel):
    """期初存货明细：某商品在账套起点有多少件、单价多少。

    明细与 `inventory_value` 是同一笔存货的两种表述（明细×单价之和对上总额），
    两者由同一条命令在一个事务里落库，避免「总账有存货、库存明细是空的」
    ——那种状态下采购/销售都做不了，还要靠盘盈去补，会把业主自有存货记成
    白得的货、冲减管理费用。
    """

    product_id: int = Field(..., gt=0, description="商品 ID，必须是当前账本里真实存在的商品")
    quantity: int = Field(..., gt=0, description="期初数量，正整数（与调库存量同一口径）")
    unit_cost: Decimal = Field(..., ge=0, max_digits=12, decimal_places=6,
                               description="期初单位成本；合计金额由数量×单价派生")


class OpeningBankItem(BaseModel):
    """外部明确的期初银行逐户金额，非从账户余额或总账猜测。"""
    bank_account_id: int = Field(..., gt=0)
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)


class OpeningBankBindRequest(BaseModel):
    bank_items: List[OpeningBankItem]


class OpeningBalanceCreate(OpeningBalanceBase):
    # 账套已有未冲红期初或已过账业务凭证时，必须显式确认后才落库；
    # 旧期初已影响后续业务时直接拒绝自动替换，force 不能绕过
    force: bool
    expected_current_ids: Optional[List[Annotated[int, Field(strict=True, gt=0)]]] = Field(
        None, description="真实更正预演返回的完整活动期初ID集合；替换原记录必填，不得猜测")
    expected_preview_fingerprint: Optional[str] = Field(
        None, pattern=r"^auto:opening-preview:[0-9a-f]{64}$",
        description="真实更正预演返回的原件与本次目标指纹；替换原记录必填")
    # 期初存货明细：给了明细就与 inventory_value 配对校验，合不上直接拒
    items: Optional[List[OpeningInventoryItem]] = None
    bank_items: Optional[List[OpeningBankItem]] = None


class OpeningBalancePreviewRequest(OpeningBalanceBase):
    """期初更正影响预览请求：与新建期初同一组金额与明细字段，不带 force（预览不改账）。"""
    items: Optional[List[OpeningInventoryItem]] = None
    bank_items: Optional[List[OpeningBankItem]] = None


class OpeningBalanceUpdate(BaseModel):
    date: Optional[str] = None
    cash_balance: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    bank_balance: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    accounts_receivable: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    inventory_value: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    fixed_assets_original: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    accumulated_depreciation: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    intangible_assets_original: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    accumulated_amortization: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    accounts_payable: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    tax_payable: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    long_term_borrowings: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    paid_in_capital: Optional[Decimal] = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    retained_earnings: Optional[Decimal] = Field(default=None, max_digits=12, decimal_places=2)


class OpeningBalanceOut(OpeningBalanceBase):
    id: int
    account_id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def model_validate(cls, obj):
        # 将 ORM 的 date_l1 字段映射到 Schema 的 date 字段
        if hasattr(obj, 'date_l1') and obj.date_l1:
            obj.date = obj.date_l1.isoformat()
        return super().model_validate(obj)


# ── Fixed Asset (固定资产) ──

class FixedAssetBase(BaseModel):
    asset_code: str = Field(..., max_length=50, description="资产编码")
    name: str = Field(..., max_length=100, description="资产名称")
    # Base 由 FixedAssetOut 继承：类别校验只加在写入侧，历史自由文本才读得出来（#191 只紧不松）
    category: Optional[str] = Field(None, max_length=50, description="资产类别")
    original_value: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="原值")
    salvage_rate: Decimal = Field(..., ge=0, le=1, max_digits=5, decimal_places=2, description="残值率（L3 政策配置，必填）")
    useful_life: int = Field(..., gt=0, description="使用寿命(月)")
    depreciation_method: str = Field(description="折旧方法")
    start_date: str = Field(..., description="开始折旧日期(YYYY-MM-DD)")
    accumulated_depreciation: Decimal = Field(ge=0, max_digits=12, decimal_places=2, description="累计折旧")
    status: str = Field(description="在用/停用/报废/已冲红")


class FixedAssetCreate(FixedAssetBase):
    category: AssetCategoryInput = Field(None, max_length=50, pattern=ASSET_CATEGORY_PATTERN,
        description="资产类别，合法值见 /api/enums 的 asset_categories")
    depreciation_method: str = Field(pattern=DEPRECIATION_METHOD_PATTERN, description="折旧方法")
    status: str = Field(pattern=ASSET_STATUS_PATTERN, description="在用/停用/报废/已冲红")
    tax_rate: Decimal = Field(ge=0, le=1, max_digits=5, decimal_places=2,
        description="增值税税率（一般纳税人价税分离用，0=不分离）")
    payment_method: str = Field(pattern=PAYMENT_METHOD_PATTERN,
        description="付款方式: company=公司付款(贷2202应付账款) | private_advance=个人垫付(贷2241其他应付款)")
    advancer_name: Optional[str] = Field(default=None, max_length=100,
        description="实际垫付人姓名，仅 payment_method=private_advance 时必填")


class FixedAssetUpdate(BaseModel):
    # 字段名写错不许静默忽略：这个端点的字段全都会改账，丢掉一个等于"用户以为改了"。
    model_config = {"extra": "forbid"}

    asset_code: Optional[str] = None
    name: Optional[str] = None
    # 类别不在这里加 pattern：PUT 会把界面读出的历史自由文本原样送回，
    # 校验在写入口按「与存量不同才判」执行（services/asset_category，#191 只紧不松）
    category: Optional[str] = None
    original_value: Optional[Decimal] = None
    salvage_rate: Optional[Decimal] = None
    useful_life: Optional[int] = None
    depreciation_method: Optional[str] = Field(None, pattern=DEPRECIATION_METHOD_PATTERN)
    start_date: Optional[str] = None
    accumulated_depreciation: Optional[Decimal] = None
    status: Optional[str] = Field(None, pattern=ASSET_STATUS_PATTERN)


class FixedAssetWithInvoiceUpdate(BaseModel):
    """固定资产更新（联动发票）"""
    original_value: Optional[Decimal] = Field(None, gt=0, max_digits=12, decimal_places=2)
    tax_amount: Optional[Decimal] = Field(None, ge=0, max_digits=12, decimal_places=2,
        description="税额（更新原值时必填，系统不推导）")
    name: Optional[str] = None
    # 类别校验在写入口按「与存量不同才判」执行（#191 只紧不松）
    category: Optional[str] = None
    salvage_rate: Optional[Decimal] = None
    useful_life: Optional[int] = None
    depreciation_method: Optional[str] = Field(None, pattern=DEPRECIATION_METHOD_PATTERN)
    start_date: Optional[str] = None
    status: Optional[str] = Field(None, pattern=ASSET_STATUS_PATTERN)


class FixedAssetOut(FixedAssetBase):
    @computed_field
    @property
    def can_edit(self) -> bool:
        return self.status in ACTIVE_ASSET_STATUSES

    id: int
    account_id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def model_validate(cls, obj):
        # 将 ORM 的 start_date_l1 字段映射到 Schema 的 start_date 字段
        if hasattr(obj, 'start_date_l1') and obj.start_date_l1:
            obj.start_date = obj.start_date_l1.isoformat()
        return super().model_validate(obj)


class FixedAssetListSummary(BaseModel):
    """固定资产列表合计（#180）：整个筛选集的原值/累计折旧，不受分页影响。

    前端不得对 items（当前页）reduce；净值显示由两项合计相减派生。
    """
    original_value_total: Decimal = Field(..., description="原值合计")
    accumulated_depreciation_total: Decimal = Field(..., description="累计折旧合计")


class FixedAssetListResponse(PaginatedResponse[FixedAssetOut]):
    summary: FixedAssetListSummary


# ── Intangible Asset (无形资产) ──

class IntangibleAssetBase(BaseModel):
    asset_code: str = Field(..., max_length=50, description="资产编码")
    name: str = Field(..., max_length=100, description="资产名称")
    # Base 由 IntangibleAssetOut 继承：类别校验只加在写入侧，历史自由文本才读得出来（#191 只紧不松）
    category: Optional[str] = Field(None, max_length=50, description="类别(专利/软件/商标等)")
    original_value: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2, description="原值")
    useful_life: int = Field(..., gt=0, description="使用寿命(月)")
    start_date: str = Field(..., description="开始摊销日期(YYYY-MM-DD)")
    accumulated_amortization: Decimal = Field(ge=0, max_digits=12, decimal_places=2, description="累计摊销")
    status: str = Field(pattern=INTANGIBLE_ASSET_STATUS_PATTERN, description="使用中/已报废")


class IntangibleAssetCreate(IntangibleAssetBase):
    category: AssetCategoryInput = Field(None, max_length=50, pattern=INTANGIBLE_ASSET_CATEGORY_PATTERN,
        description="无形资产类别，合法值见 /api/enums 的 intangible_asset_categories")


class IntangibleAssetUpdate(BaseModel):
    asset_code: Optional[str] = None
    name: Optional[str] = None
    # 类别校验在写入口按「与存量不同才判」执行（#191 只紧不松）
    category: Optional[str] = None
    original_value: Optional[Decimal] = None
    useful_life: Optional[int] = None
    start_date: Optional[str] = None
    accumulated_amortization: Optional[Decimal] = None
    status: Optional[str] = Field(None, pattern=INTANGIBLE_ASSET_STATUS_PATTERN)


class IntangibleAssetOut(IntangibleAssetBase):
    id: int
    account_id: int
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @classmethod
    def model_validate(cls, obj):
        # 将 ORM 的 start_date_l1 字段映射到 Schema 的 start_date 字段
        if hasattr(obj, 'start_date_l1') and obj.start_date_l1:
            obj.start_date = obj.start_date_l1.isoformat()
        return super().model_validate(obj)


# ── TaxReport (增值税季度报表) ──

class InvoiceDisplaySummary(BaseModel):
    """报表页「涉及发票」卡片的后端合计（#180）。

    口径与页面展示的 invoice_list 完全同源（out=全部有效销项票，
    in=全部进项票），out_amount_without_tax 与申报表 output_total 同数；
    与 input_total（仅已认证专票的抵扣口径）不同口径，故单列字段而非复用。
    前端不得对 invoice_list 在前端 filter+reduce。
    """
    out_count: int = Field(..., description="销项发票张数")
    out_amount_without_tax: Decimal = Field(..., description="销项发票不含税合计")
    in_count: int = Field(..., description="进项发票张数")
    in_amount_without_tax: Decimal = Field(..., description="进项发票不含税合计")


class TaxReport(BaseModel):
    year: int
    quarter: int
    period_start: str
    period_end: str
    taxpayer_type: str
    vat_filing_cycle: str
    tax_payable_basis: str
    output_total: Decimal
    output_tax_l1: Decimal
    input_total: Decimal
    input_tax_l1: Decimal
    tax_payable: Decimal
    invoice_list: List[InvoiceOut]
    invoice_summary: InvoiceDisplaySummary


class TaxReportMonth(BaseModel):
    year: int
    month: int
    period_start: str
    period_end: str
    taxpayer_type: str
    vat_filing_cycle: str
    tax_payable_basis: str
    output_total: Decimal
    output_tax_l1: Decimal
    input_total: Decimal
    input_tax_l1: Decimal
    tax_payable: Decimal
    invoice_list: List[InvoiceOut]
    invoice_summary: InvoiceDisplaySummary


# ── VAT Declaration (增值税纳税申报表 - 小规模纳税人) ──

class VATDeclaration(BaseModel):
    year: int
    quarter: int
    period_start: str
    period_end: str
    # 一、计税依据
    total_revenue_l1: Decimal = Decimal('0')  # 应税不含税销售额
    tax_rate: Decimal = VAT_SMALL_SCALE_SYNDICATED_RATE.value    # 征收率（从政策事实源取值）
    tax_reduction: Decimal = Decimal('0')  # 减免税额
    # 二、税款计算
    tax_payable: Decimal = Decimal('0')    # 应纳税额
    tax_paid: Decimal = Decimal('0')       # 已预缴税额
    tax_supplement: Decimal = Decimal('0') # 本期应补(退)税额
    # 三、减免税明细
    reduction_item: str = ""  # 减免项目
    reduction_amount: Decimal = Decimal('0')  # 减免金额
    # 发票明细
    invoice_list: List[InvoiceOut] = []


# ── IncomeTaxReport (企业所得税年度报表) ──

class IncomeTaxReport(BaseModel):
    year: int
    quarter: Optional[int] = None
    account_id: int
    # ── 会计准则口径核心字段（利润表说话）──
    # 收入
    total_revenue_l1: Decimal  # 利润表营业收入（总账 6001+6051 贷方净额）
    # 成本
    total_cost: Decimal     # 利润表营业成本（总账 6401 借方净额）
    # 费用
    operating_expenses: Decimal  # 利润表期间费用（6601+6602+6603，不含税金及附加）
    # 利润
    gross_profit: Decimal   # 营业毛利 = 营业收入 - 营业成本
    taxable_income: Decimal # 应纳税所得额 = 利润总额（简化，暂不处理纳税调整）
    # 税率
    tax_rate: Decimal       # 小微企业实际税率（如5%或更低）
    tax_amount: Decimal     # 应纳企业所得税 = taxable_income * tax_rate
    reduction_amount: Decimal = Decimal('0')   # 减免税额
    reduction_item: str = ""  # 减免说明（如"小型微利企业减免"）
    # GT-D10：利润在门槛内但从业人数/资产总额未采集 → 小微资格未确认
    small_micro_unconfirmed: bool = False
    small_micro_missing: str = ""  # 未采集项，如「从业人数、资产总额」


# ── Income Tax Prepayment (企业所得税预缴申报表 - A类) ──

class IncomeTaxPrepayment(BaseModel):
    year: int
    quarter: int
    period_start: str
    period_end: str
    # 一、营业收入
    operating_revenue: Decimal = Decimal('0')  # 营业收入
    # 二、营业成本
    operating_cost: Decimal = Decimal('0')     # 营业成本
    # 三、利润总额
    gross_profit: Decimal = Decimal('0')       # 利润总额
    # 四、加：特定业务计算的应纳税所得额
    special_business_income: Decimal = Decimal('0')  # 特定业务
    # 五、减：免税收入、减计收入、加计扣除
    tax_exempt_income: Decimal = Decimal('0')  # 免税收入
    tax_deduction_income: Decimal = Decimal('0')  # 减计收入
    additional_deduction: Decimal = Decimal('0')  # 加计扣除
    # 六、减：减免所得额
    tax_reduction_income: Decimal = Decimal('0')  # 减免所得额
    # 七、实际利润额
    actual_profit: Decimal = Decimal('0')      # 实际利润额 = 利润总额 + 特定业务 - 免税 - 减计 - 加计扣除 - 减免
    # 八、税率
    tax_rate: Decimal = INCOME_TAX_STATUTORY_RATE.value        # 税率（从政策事实源取值）
    # 九、应纳所得税额
    tax_payable: Decimal = Decimal('0')        # 应纳所得税额 = 实际利润额 × 税率
    # 十、减：减免所得税额
    small_micro_discount: Decimal = Decimal('0')  # 小微企业减免
    # 十一、实际应纳所得税额
    actual_tax_payable: Decimal = Decimal('0') # 实际应纳所得税额
    # 十二、加：特定业务预缴所得税额
    special_business_prepaid: Decimal = Decimal('0')  # 特定业务预缴
    # 十三、减：已预缴所得税额
    prepaid_tax: Decimal = Decimal('0')        # 已预缴所得税额
    # 十四、本期应补(退)所得税额
    tax_supplement: Decimal = Decimal('0')     # 本期应补(退)所得税额
    # GT-D10：实际生效口径与未确认说明（申报侧也要能解释为什么不是 5%）
    income_type: str = ""
    reduction_item: str = ""
    small_micro_unconfirmed: bool = False
    small_micro_missing: str = ""


# ── Asset Depreciation Detail (资产加速折旧明细表 A201020) ──

class AssetDepreciationDetail(BaseModel):
    year: int
    quarter: int
    account_id: int
    # 资产明细列表
    assets: List[dict] = []  # 每项包含：资产名称、原值、折旧方法、本期折旧、累计折旧等
    # 汇总
    total_original_value: Decimal = Decimal('0')  # 资产原值合计
    total_depreciation: Decimal = Decimal('0')    # 本期折旧合计
    total_accumulated: Decimal = Decimal('0')     # 累计折旧合计


# ── Financial Reports (三大报表) ──

class BalanceSheet(BaseModel):
    """资产负债表 (会小企01表)"""
    date: str  # 报表日期
    # 资产
    monetary_funds: Decimal = Decimal('0')  # 货币资金
    accounts_receivable: Decimal = Decimal('0')  # 应收账款
    prepayments: Decimal = Decimal('0')  # 预付账款
    inventory: Decimal = Decimal('0')  # 存货
    total_current_assets: Decimal = Decimal('0')  # 流动资产合计
    fixed_assets_original: Decimal = Decimal('0')  # 固定资产原值
    accumulated_depreciation: Decimal = Decimal('0')  # 累计折旧
    fixed_assets_net: Decimal = Decimal('0')  # 固定资产净值
    intangible_assets_original: Decimal = Decimal('0')  # 无形资产原值
    accumulated_amortization: Decimal = Decimal('0')  # 累计摊销
    intangible_assets_net: Decimal = Decimal('0')  # 无形资产净值
    total_non_current_assets: Decimal = Decimal('0')  # 非流动资产合计
    total_assets: Decimal = Decimal('0')  # 资产总计
    # 负债和所有者权益
    accounts_payable: Decimal = Decimal('0')  # 应付账款
    tax_payable: Decimal = Decimal('0')  # 应交税费
    total_current_liabilities: Decimal = Decimal('0')  # 流动负债合计
    long_term_borrowings: Decimal = Decimal('0')  # 长期借款
    total_non_current_liabilities: Decimal = Decimal('0')  # 非流动负债合计
    total_liabilities: Decimal = Decimal('0')  # 负债合计
    paid_in_capital: Decimal = Decimal('0')  # 实收资本
    retained_earnings: Decimal = Decimal('0')  # 未分配利润
    total_equity: Decimal = Decimal('0')  # 所有者权益合计
    total_liabilities_and_equity: Decimal = Decimal('0')  # 负债和所有者权益总计


class IncomeStatement(BaseModel):
    """利润表 (会小企02表)"""
    period: str  # 期间
    # 一、营业收入
    revenue: Decimal = Decimal('0')
    # 二、营业成本
    cost_of_goods_sold: Decimal = Decimal('0')
    # 三、营业毛利
    gross_profit: Decimal = Decimal('0')
    # 四、营业费用
    selling_expenses: Decimal = Decimal('0')  # 销售费用
    administrative_expenses: Decimal = Decimal('0')  # 管理费用
    financial_expenses: Decimal = Decimal('0')  # 财务费用
    total_operating_expenses: Decimal = Decimal('0')  # 营业费用合计
    # 五、营业利润
    operating_profit: Decimal = Decimal('0')
    # 六、营业外收支
    non_operating_income: Decimal = Decimal('0')  # 营业外收入
    non_operating_expense: Decimal = Decimal('0')  # 营业外支出
    # 七、利润总额
    gross_profit_total: Decimal = Decimal('0')
    # 八、所得税费用
    income_tax_expense: Decimal = Decimal('0')
    # 九、净利润
    net_profit: Decimal = Decimal('0')


# ── Cash Flow (现金流) ──

class CashFlowTransactionCreate(BaseModel):
    type: str = Field(..., pattern=TRANSACTION_TYPE_PATTERN)
    amount: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    # flow_category 入参已随 #216 撤销：分类由引擎按对方科目（业务事实）派生，
    # API 不再接受调用方传分类字面量
    description: str = ""
    transaction_date: str
    # 对方科目是现金流分类的唯一派生输入（#216）：缺值即拒，不默认 2202 归经营
    counter_account_code: str = Field(..., description="对方科目编码（必填，分类按它派生）")
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None


class CashFlowTransactionUpdate(BaseModel):
    type: Optional[str] = Field(None, pattern=TRANSACTION_TYPE_PATTERN)
    amount: Optional[Decimal] = Field(None, gt=0, max_digits=12, decimal_places=2)
    description: Optional[str] = None
    transaction_date: Optional[str] = None
    related_entity_type: Optional[str] = None
    related_entity_id: Optional[int] = None


class CashFlowTransactionOut(BaseModel):
    id: int
    account_id: int
    type: str
    amount: Decimal = Field(validation_alias="amount_l1")
    flow_category: str = Field(validation_alias="flow_category_l2")
    description: str
    transaction_date: datetime = Field(validation_alias="transaction_date_l1")
    # 对外字段名保持 related_entity_*，列已统一为 source_type/source_id（#211）
    related_entity_type: Optional[str] = Field(None, validation_alias="source_type")
    related_entity_id: Optional[int] = Field(None, validation_alias="source_id")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class CashFlowStatement(BaseModel):
    period: str
    operating_activities: dict
    investing_activities: dict
    financing_activities: dict
    net_cash_flow: Decimal
    beginning_cash_balance: Decimal
    ending_cash_balance: Decimal


# ── VAT / 附加税申报声明（L1 外部输入）──

class MonthEndCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: str = Field(description="目标月份 YYYY-MM")
    force: bool = Field(False, description="仅真实已关且未形成申报历史时，管理员明确原事实后标准重开再关")
    reason: str = Field("",max_length=2000,description="强制重算的用户真实原因（force=true必填；普通月结不填）")
    expected_period_id: Optional[int] = Field(None,strict=True,gt=0,description="force_review.account_period_id；旧无状态行明确null")
    expected_close_move_ids: Optional[list[int]] = Field(None,description="force_review.original_move_ids 完整原券ID列表；无原券明确[]，不猜替换")
    require_confirm: bool = Field(
        False, description="存在未结转项目时先阻断在确认步；确认后传 False 继续")

    @field_validator("expected_close_move_ids",mode="before")
    @classmethod
    def strict_original_ids(cls,value):
        if value is not None and (not isinstance(value,list) or any(type(key) is not int or key<=0 for key in value)
                                  or len(value)!=len(set(value))):
            raise ValueError("原结转ID必须是明确不重复的正整数列表")
        return value

    @field_validator("period")
    @classmethod
    def validate_period(cls, value: str) -> str:
        import re
        if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
            raise ValueError("period 格式必须为 YYYY-MM")
        return value


class DeclarationRevisionIn(BaseModel):
    expected_current_id: Optional[int] = Field(None, strict=True, gt=0, description="更正前已核对的当前申报版本ID；不得猜测")
    revision_reason: str = Field(default="", description="真实更正原因，属期原历史保留")


class VATDeclarationCreate(DeclarationRevisionIn):
    period: str                    # "2026-Q2" | "2026-07"
    # 空则按身份历史判定；提供时只用于校验是否与解析结果一致
    taxpayer_type: str = ""
    declared_vat_l1: Optional[Decimal] = Field(
        None, description="实际申报应缴数（申报表口径）；不传=缺证，缴款基准回落计算建议值 vat_payable_l1")
    declared_at: Optional[BusinessDate] = Field(
        None, description="实际申报日期 YYYY-MM-DD；不传=缺证待核")
    source_evidence: str = Field(default="", description="申报查询页/回执等来源证据")


    @field_validator("declared_at", mode="before")
    @classmethod
    def _reject_timestamp_without_calendar_date(cls, value):
        if isinstance(value, (int, float, Decimal)) or (
            isinstance(value, str) and
            not (len(value) >= 10 and value[4] == "-" and value[7] == "-")
        ):
            raise ValueError("实际申报日期必须为 YYYY-MM-DD 或带时区的 ISO 时间")
        return value


class VATDeclarationOut(BaseModel):
    id: int
    is_current: bool = True
    supersedes_id: Optional[int] = None
    revision_reason: Optional[str] = None
    period: str
    taxpayer_type: str
    total_revenue_l1: Decimal = Decimal("0")
    output_tax_l1: Decimal = Decimal("0")
    output_tax_special_l1: Optional[Decimal] = Field(
        None, description="专票票面税额合计（小规模销项核对基数）；一般纳税人与存量快照为 NULL")
    input_tax_l1: Decimal = Decimal("0")
    vat_payable_l1: Decimal = Decimal("0")
    carry_forward_l1: Decimal = Decimal("0")
    period_start: str
    period_end: str
    snapshot_at: datetime
    declared_vat_l1: Optional[Decimal] = Field(
        None, description="实际申报应缴数；NULL=缺证，缴款基准用 vat_payable_l1")
    declared_at: Optional[datetime] = Field(
        None, description="实际申报日期；NULL=缺证待核")
    source_evidence: str = ""
    verification_status: str = "pending"
    created_at: datetime = Field(description="录入时间（系统时间，与实际申报日可区分）")

    model_config = ConfigDict(from_attributes=True)


class SurchargeDeclarationCreate(DeclarationRevisionIn):
    """附加税申报：未知字段 422，理由同 TaxPaymentRegistrationCreate（防 _l1 写错静默存 0）。"""
    model_config = ConfigDict(extra="forbid")

    period: str
    vat_declaration_id: Optional[int] = Field(None, strict=True, gt=0, description="明确的VAT申报版本ID；已有附加的VAT活动版变化时必须选择")
    urban_construction_tax_l1: Decimal
    education_surcharge_l1: Decimal
    local_education_surcharge_l1: Decimal
    notes: str = ""
    declared_at: Optional[BusinessDate] = Field(
        None, description="实际申报日期 YYYY-MM-DD；不传=缺证，declared_at 留空并标待核")
    source_evidence: str = Field(default="", description="申报查询页/回执等来源证据")


class SurchargeDeclarationOut(BaseModel):
    id: int
    is_current: bool = True
    supersedes_id: Optional[int] = None
    revision_reason: Optional[str] = None
    period: str
    vat_declaration_id: Optional[int] = None
    vat_payable_l1: Decimal
    urban_construction_tax_l1: Decimal
    education_surcharge_l1: Decimal
    local_education_surcharge_l1: Decimal
    total_l1: Decimal
    status: str
    declared_at: Optional[datetime] = Field(
        None, description="实际申报日期；NULL=缺证待核")
    created_at: datetime = Field(description="录入时间（系统时间，与实际申报日可区分）")
    source_evidence: str = ""
    verification_status: str = "pending"

    model_config = ConfigDict(from_attributes=True)


class IncomeTaxDeclarationCreate(DeclarationRevisionIn):
    period: str = Field(..., pattern="^(?:\\d{4}|\\d{4}-Q[1-4])$",
                        description="YYYY-Qn 季度预缴 或 YYYY 年度汇算清缴")
    declared_prepaid_cumulative: Optional[Decimal] = Field(
        None, max_digits=14, decimal_places=2,
        description="本年累计已预缴所得税额（官方申报事实）：季度预缴 A200000（2021年版）第30行 / 年度汇算清缴 A100000（现行表样）第37行；传入即原样保存，不传=保持为空并标缺项待核，不由系统推定顶替")
    tax_supplement: Optional[Decimal] = Field(
        None, max_digits=14, decimal_places=2,
        description="应补（退）所得税额（官方申报事实）：季度预缴 A200000（2021年版）第32行 / 年度汇算清缴 A100000（现行表样）第38行（36−37，分摊前口径；无调整时等于第45行）；负数按原表多缴/退税语义保存；官方实际应纳与累计已预缴齐备时按官方字段核验 应补=累计实际应纳−累计已预缴−特定业务预缴（年度按36−37）；不传=保持为空并标缺项待核")
    actual_tax_payable: Optional[Decimal] = Field(
        None, max_digits=14, decimal_places=2,
        description="实际应纳所得税额（官方申报事实，本年累计口径）：季度 A200000（2021年版）第27行−第28行 / 年度 A100000（现行表样）第36行；传入即原样保存，不传=保持为空并标缺项待核，不采用系统测算值")
    reduction_amount: Optional[Decimal] = Field(
        None, max_digits=14, decimal_places=2,
        description="减免所得税额（官方申报事实）：季度 A200000（2021年版）第28行 / 年度 A100000（现行表样）第31行；传入即原样保存，不传=保持为空并标缺项待核，不采用系统测算减免")
    special_business_prepaid: Decimal = Field(
        max_digits=14, decimal_places=2,
        description="特定业务预缴（征）所得税额（官方申报事实）：季度 A200000（2021年版）第31行；年度 A100000 无此行，填 0")
    form_version: str = Field(default="", description="申报表版本/表单编号")
    source_evidence: str = Field(default="", description="申报表/回执等来源证据")
    notes: str = ""
    declared_at: Optional[BusinessDate] = Field(
        None, description="实际申报日期 YYYY-MM-DD；不传=缺证待核")


class IncomeTaxDeclarationOut(BaseModel):
    id: int
    is_current: bool = True
    supersedes_id: Optional[int] = None
    revision_reason: Optional[str] = None
    period: str
    period_start: date
    period_end: date
    income_type: str
    operating_revenue_l1: Decimal
    operating_cost_l1: Decimal
    tax_and_surcharge_l1: Decimal
    operating_expenses_l1: Decimal
    actual_profit_l1: Decimal
    tax_rate_l1: Decimal
    tax_payable_l1: Optional[Decimal] = Field(
        None, description="申报口径应纳税额（A200000 第27行/A100000 第30行）＝官方实际应纳+官方减免；两官方成分齐备时为官方和，任一缺失为空（缺项待核），不拼系统测算值")
    reduction_amount_l1: Optional[Decimal] = Field(
        None, description="减免所得税额（官方申报事实）；未录入为空，不取系统测算减免顶替")
    actual_tax_payable_l1: Optional[Decimal] = Field(
        None, description="实际应纳所得税额（官方申报事实，本年累计口径）；未录入为空，不取系统测算值顶替")
    cumulative_actual_tax_payable_l1: Optional[Decimal] = Field(
        None, description="本年累计实际应纳所得税额（1月1日至属期末累计口径）；新口径存官方实际应纳同值，未录入官方时为空；旧快照由系统推定落库（GT-D12），标旧口径待核")
    declared_prepaid_cumulative_l1: Optional[Decimal] = Field(
        None, description="本年累计已预缴所得税额（官方申报事实）；未录入为空")
    special_business_prepaid_l1: Decimal
    tax_supplement_l1: Optional[Decimal] = Field(
        None, description="应补（退）所得税额（官方申报事实）；未录入为空并标缺项待核；负数为多缴/退税语义")
    fact_source: Optional[str] = Field(
        None, description="申报事实来源状态：official=官方申报录入口径（非空官方列按官方事实读，空列缺项待核）；None=旧口径快照（官方列来自系统推定或旧订正，标旧口径待核）")
    form_version: str
    source_evidence: str
    notes: str
    declared_at: Optional[datetime] = None
    snapshot_at: datetime
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

    def _official_fact_note(self, field: str, row_desc: str) -> str:
        """官方事实列的三态口径标注（方案§2）：官方事实 / 缺项待核 / 旧口径待核。"""
        value = getattr(self, field)
        if value is None:
            return (f"缺项待核·外部申报{row_desc}；官方未录入，保持为空，"
                    "不补系统测算值或 0，涉及该列的核验未完成")
        if self.fact_source != "official":
            return (f"旧口径待核·外部申报{row_desc}；旧快照该列来自系统推定或旧订正，"
                    "来源不明，不认定为官方事实")
        return f"外部申报事实·{row_desc}"

    def _cumulative_fact_note(self, row_desc: str) -> str:
        """累计应纳列的三态标注：新口径存官方值，旧快照由系统推定落库（GT-D12）。"""
        if self.cumulative_actual_tax_payable_l1 is None:
            return (f"缺项待核·外部申报·本年累计（1月1日至属期末）——{row_desc}；"
                    "未录入官方累计实际应纳，保持为空，不补系统测算值或 0")
        if self.fact_source != "official":
            return (f"旧口径待核·本年累计（1月1日至属期末）——{row_desc}；"
                    "旧快照由系统按累计利润推定落库（GT-D12），不认定为官方事实")
        return (f"外部申报事实·本年累计（1月1日至属期末）——{row_desc}；"
                "取官方实际应纳同值，不再按订正差额推算")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def caliber_notes(self) -> dict[str, str]:
        """字段级口径标注（#297/#299/GT-D12）：每个金额字段都标明「本季本期数 / 本年累计 /
        年度数」及对应行次，不允许留空或只写裸行号。

        行次依据（引用前已核对表样）：
        - 季度预缴：A200000《企业所得税月（季）度预缴纳税申报表（A类）》2021年版
          （国家税务总局 2021 年发布，12366 公示表样，行次 1~32）；表内金额列统一为
          「本年累计金额」，系统测算的利润表槽位是「本季本期数」，两者错位，不可直接对照。
        - 年度汇算：A100000《企业所得税年度纳税申报主表》现行表样（12366 公示，
          与 2025 年度受理件行次一致）；系统测算窗口为全年，与年度表同口径。
        两份表都有「第30行」但含义不同：A200000 第30行＝本年累计已预缴所得税额，
        A100000 第30行＝应纳所得税额。因此每条标注都带表名与版本，不写裸「第30行」。

        官方金额字段按三态标注：官方申报事实（已录入）/ 缺项待核（未录入，保持为空）/
        旧口径待核（旧快照系统推定值，来源不明）。
        """
        if "-Q" in self.period:
            return {
                "operating_revenue_l1": "系统测算·本季本期数（属期窗口）——A200000（2021年版）第1行 营业收入为「本年累计金额」列，不可直接对照",
                "operating_cost_l1": "系统测算·本季本期数（属期窗口）——A200000（2021年版）第2行 营业成本为「本年累计金额」列，不可直接对照",
                "tax_and_surcharge_l1": "系统测算·本季本期数（属期窗口）——A200000（2021年版）第3行 税金及附加为「本年累计金额」列，不可直接对照",
                "operating_expenses_l1": "系统测算·本季本期数（属期窗口）——A200000（2021年版）无「营业费用」单行，费用分列第4~7行（销售/管理/研发/财务费用），均为本年累计",
                "actual_profit_l1": "系统测算·本季本期数（属期窗口）——A200000（2021年版）第25行 实际利润额（18+19−20−21−22−23−24）按本年累计填列，不可直接对照",
                "tax_rate_l1": "系统测算·适用税率（非金额、无期间口径）——A200000（2021年版）第26行 税率(25%)",
                "tax_payable_l1": self._official_fact_note(
                    "tax_payable_l1",
                    "本年累计——A200000（2021年版）第27行 应纳所得税额（25×26）＝实际应纳+减免；两官方成分齐备为官方和，任一缺失为空"),
                "reduction_amount_l1": self._official_fact_note(
                    "reduction_amount_l1",
                    "本年累计——A200000（2021年版）第28行 减免所得税额（明细自28.1起）"),
                "actual_tax_payable_l1": self._official_fact_note(
                    "actual_tax_payable_l1",
                    "本年累计——A200000（2021年版）第27行−第28行（表内无单列行；第29行 抵免所得税额另计）"),
                "declared_prepaid_cumulative_l1": self._official_fact_note(
                    "declared_prepaid_cumulative_l1",
                    "本年累计——A200000（2021年版）第30行 本年累计已预缴所得税额"),
                "special_business_prepaid_l1": self._official_fact_note(
                    "special_business_prepaid_l1",
                    "本年累计——A200000（2021年版）第31行 特定业务预缴（征）所得税额"),
                "tax_supplement_l1": self._official_fact_note(
                    "tax_supplement_l1",
                    "本年累计——A200000（2021年版）第32行 本期应补（退）所得税额（27−28−29−30−31）；负数为多缴/退税语义"),
                "cumulative_actual_tax_payable_l1": self._cumulative_fact_note(
                    "A200000（2021年版）第27行−第28行累计口径"),
            }
        return {
            "operating_revenue_l1": "系统测算·年度数（测算窗口=全年）——A100000（现行表样）第1行 营业收入",
            "operating_cost_l1": "系统测算·年度数（测算窗口=全年）——A100000（现行表样）第2行 营业成本",
            "tax_and_surcharge_l1": "系统测算·年度数（测算窗口=全年）——A100000（现行表样）第3行 税金及附加",
            "operating_expenses_l1": "系统测算·年度数（费用总槽位）——A100000（现行表样）第4~7行分列销售/管理/研发/财务费用，无「营业费用」单行",
            "actual_profit_l1": "系统测算·年度数（测算窗口=全年）——A100000（现行表样）第18行 利润总额（15+16−17）",
            "tax_rate_l1": "系统测算·适用税率（非金额）——A100000（现行表样）第29行 税率(25%)",
            "tax_payable_l1": self._official_fact_note(
                "tax_payable_l1",
                "年度数——A100000（现行表样）第30行 应纳所得税额（28×29）＝实际应纳+减免；两官方成分齐备为官方和，任一缺失为空"),
            "reduction_amount_l1": self._official_fact_note(
                "reduction_amount_l1",
                "年度数——A100000（现行表样）第31行 减免所得税额（其中第31.1行 小型微利减免）"),
            "actual_tax_payable_l1": self._official_fact_note(
                "actual_tax_payable_l1",
                "年度数——A100000（现行表样）第36行 实际应纳所得税额（33+34−35）"),
            "declared_prepaid_cumulative_l1": self._official_fact_note(
                "declared_prepaid_cumulative_l1",
                "年度数——A100000（现行表样）第37行 本年累计预缴所得税额"),
            "special_business_prepaid_l1": self._official_fact_note(
                "special_business_prepaid_l1",
                "年度数——A100000（现行表样）无此行（仅季度预缴表第31行有），年度汇算填 0"),
            "tax_supplement_l1": self._official_fact_note(
                "tax_supplement_l1",
                "年度数——A100000（现行表样）第38行 本年应补（退）所得税额（36−37，分摊前口径）；无第42~44行调整时等于第45行 本年实际应补（退）"),
            "cumulative_actual_tax_payable_l1": self._cumulative_fact_note(
                "A100000（现行表样）第36行累计口径"),
        }


class TaxDebitLineOut(BaseModel):
    account_code: str
    account_name: str
    amount: Decimal


class TaxDeclarationStatusOut(BaseModel):
    tax_type: str
    period: str
    status: str
    declared_amount: Optional[Decimal] = None
    # 建议值（系统计算）：vat=快照 vat_payable_l1；有实际申报数时与 declared_amount 并列展示差异
    suggested_amount: Optional[Decimal] = None
    paid_amount: Decimal = Decimal("0")
    remaining_amount: Optional[Decimal] = None
    snapshot_id: Optional[int] = None
    basis_review_required: bool = False
    basis_review_reason: Optional[str] = None
    payment_version_evidence: dict = Field(default_factory=dict)
    debit_lines: list[TaxDebitLineOut] = []
    unattributed_payment_count: int = 0
    unattributed_payment_amount: Decimal = Decimal("0")
    period_start: Optional[date] = None
    period_end: Optional[date] = None
    taxpayer_type: Optional[str] = None
    cycle_conflict_periods: list[str] = Field(default_factory=list)


class DeclaredPeriodOut(BaseModel):
    period: str
    period_start: str
    period_end: str
    due_date: str
    taxpayer_type: str
    vat_declared: bool
    surcharge_declared: bool
    status: str  # pending / vat_declared / surcharge_declared / overdue


# ── 缴款登记（事实层，登记≠过账）──

TAX_PAYMENT_REGISTRATION_PERIOD_PATTERN = "^(?:\\d{4}|\\d{4}-(?:0[1-9]|1[0-2]|Q[1-4]))$"


class TaxPaymentRegistrationCreate(BaseModel):
    """创建缴款登记：未核实字段留空并记入 unverified_fields（缺证=空，不写中性值）。

    未知字段一律 422：pydantic 默认忽略未知键，前端写错字段名（如漏 _l1 后缀）
    会被静默丢弃并存 0，金额就没了。这里把静默失败改成显式拒绝。
    """
    model_config = ConfigDict(extra="forbid")
    tax_type: str = Field(..., pattern=PAYMENT_TAX_TYPE_PATTERN,
                          description="缴款税种: vat/surcharge/income_tax/iit")
    tax_period: str = Field(..., pattern=TAX_PAYMENT_REGISTRATION_PERIOD_PATTERN,
                            description="缴款属期: YYYY-MM / YYYY-Qn / YYYY(所得税年度)")
    declaration_id: Optional[int] = Field(None, strict=True, gt=0, description="用户明确核实的原税种申报版本ID，未知留空")
    amount_l1: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2,
                               description="实缴金额")
    declared_amount_l1: Optional[Decimal] = Field(
        None, ge=0, max_digits=14, decimal_places=2,
        description="登记时手录的申报表口径金额；不传=缺证待核")
    tax_office_query_date_l1: Optional[date] = Field(
        None, description="税务查询日期：电子税务局查得的缴款日")
    personal_payment_date_l1: Optional[date] = Field(
        None, description="个人付款日期；与税务查询日并存，不覆盖任何一方")
    payer_name_l1: Optional[str] = Field(None, max_length=100,
                                         description="实际付款人姓名（自由填写）")
    source_evidence: str = Field(default="", description="实缴来源证据：缴款书/电子税务局回执等")
    declared_source_evidence: str = Field(default="", description="申报来源证据：申报查询页/回执等")
    declared_date: Optional[date] = Field(None, description="申报日期；缺证为空")
    idempotency_key: Optional[str] = Field(
        None, max_length=100,
        description="业务幂等键；同一账本内相同键只落一条登记，重复提交返回原记录")


class TaxPaymentRegistrationUpdate(BaseModel):
    """核实订正：只填值（填了即移出 unverified_fields）；不支持清空，事实层只增改。

    extra=forbid：amount_l1/status/payment_id 等不在待核范围的字段传了即拒，
    不静默吞掉。
    """
    model_config = ConfigDict(extra="forbid")

    declaration_id: Optional[int] = Field(None, strict=True, gt=0, description="旧登记缺关联时按原回执核实后一次性补明确版本，不能换原来源")
    declared_amount_l1: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=2)
    tax_office_query_date_l1: Optional[date] = None
    personal_payment_date_l1: Optional[date] = None
    payer_name_l1: Optional[str] = Field(None, max_length=100)
    source_evidence: Optional[str] = None
    declared_source_evidence: Optional[str] = None
    declared_date: Optional[date] = None
    date_relation_note: Optional[str] = Field(
        None, max_length=1000,
        description="日期关系确认说明：双日期不同时人工确认两者各自真实的核对依据；填了才算确认")


class TaxPaymentRegistrationConvertIn(BaseModel):
    """核实转正请求体：无参数——转正条件全部由登记行事实派生
    （verified + 实缴与申报快照等额），不提供金额/日期入参，不给猜测入口。

    extra=forbid：传任何字段都拒，转正不可被外部指定金额或日期。
    """
    model_config = ConfigDict(extra="forbid")


class TaxPaymentRegistrationOut(BaseModel):
    id: int
    tax_type: str
    tax_period: str
    declaration_id: Optional[int] = None
    amount_l1: Decimal
    declared_amount_l1: Optional[Decimal] = None
    tax_office_query_date_l1: Optional[date] = None
    personal_payment_date_l1: Optional[date] = None
    payer_name_l1: Optional[str] = None
    source_evidence: str = ""
    declared_source_evidence: str = ""
    declared_date: Optional[date] = None
    date_relation_note: Optional[str] = None
    date_relation_status: str
    unverified_fields: list[str] = []
    verification_status: str = "pending"
    idempotency_key: Optional[str] = None
    status: str
    payment_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

# ── 增值税业务信息表（公告 2026 年第 24 号，2027-01-01 起）──

class VatBusinessInfoIn(BaseModel):
    """业务信息表录入。**所有字段可空且无默认值**——未采集就是未采集。

    不设默认值是刻意的：默认「非汇总纳税」「内销业务」会让缺口看起来像已确认的
    事实（单一真相源原则 §2.9、G-40）。
    """
    filing_item: Optional[str] = Field(
        None, description="101 办理事项：vat_declaration / prepay")
    filing_frequency: Optional[str] = Field(
        None, description="按期纳税 / 按次纳税")
    declaration_type: Optional[str] = Field(
        None, description="102 申报类型：normal / correction_full / ...")
    consolidation: Optional[str] = Field(
        None, description="103 增值税汇总纳税情况")
    taxpayer_qualification: Optional[str] = Field(
        None, description="104 纳税人资格：small_scale / general")
    taxpayer_qualification_effective_from: Optional[date] = Field(
        None, description="一般纳税人有效期起")
    business_types: Optional[List[str]] = Field(
        None, description="105 业务类型（多选）")
    special_taxpayer_types: Optional[List[str]] = Field(
        None, description="106 特殊纳税人类型（多选）")
    policy_types: Optional[List[str]] = Field(
        None, description="107 适用政策类型（多选）")
    notes: str = Field(default="", description="备注")


class VatBusinessInfoOut(BaseModel):
    account_id: int
    period: str
    filing_item: Optional[str] = None
    filing_frequency: Optional[str] = None
    declaration_type: Optional[str] = None
    consolidation: Optional[str] = None
    taxpayer_qualification: Optional[str] = None
    taxpayer_qualification_effective_from: Optional[date] = None
    taxpayer_qualification_source: Optional[str] = None
    business_types: Optional[List[str]] = None
    special_taxpayer_types: Optional[List[str]] = None
    policy_types: Optional[List[str]] = None
    notes: str = ""
    # 未采集字段清单：读侧据此标「未采集」，而不是把 None 当默认值
    missing_fields: List[str] = []
