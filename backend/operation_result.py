"""OperationResult - 统一操作结果格式

所有写操作（创建/更新/删除）都返回此格式，让端侧Agent能够：
1. 知道操作是否成功
2. 知道具体发生了什么变化
3. 知道下一步该做什么
4. 自检是否出现幻觉
"""

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Optional


class OperationType(str, Enum):
    """操作类型"""
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"


class EntityType(str, Enum):
    """业务实体类型 — 全仓 source_model / related_entity_type / source_type 唯一真相源"""
    PURCHASE_ORDER = "purchase_order"
    SALE_ORDER = "sale_order"
    EXPENSE = "expense"
    PAYMENT = "payment"
    RECEIPT = "receipt"
    PRODUCT = "product"
    SUPPLIER = "supplier"
    CUSTOMER = "customer"
    INVOICE = "invoice"
    OPENING_BALANCE = "opening_balance"
    FIXED_ASSET = "fixed_asset"
    BANK_ENTRY = "bank_entry"
    PERSONAL_ADVANCE = "personal_advance"
    PERSONAL_ADVANCE_REPAYMENT = "personal_advance_repayment"
    # 个人垫付还款凭证 source_model（post_journal/查询/冲红同用；与上面
    # PERSONAL_ADVANCE_REPAYMENT 的 move_type 值并存，历史字面量不改）。
    PERSONAL_ADVANCE_REPAY = "personal_advance_repay"
    DEPRECIATION = "depreciation"
    ASSET_DISPOSAL = "asset_disposal"
    FIXED_ASSET_PURCHASE = "fixed_asset_purchase"
    INTANGIBLE_ASSET_PURCHASE = "intangible_asset_purchase"
    # 固定/无形资产折旧摊销凭证 source_model（资产引擎类属性 depreciation_source_model）。
    FIXED_ASSET_DEPRECIATION = "fixed_asset_depreciation"
    INTANGIBLE_ASSET_AMORTIZATION = "intangible_asset_amortization"
    # 固定/无形资产处置凭证 source_model 与处置款银行流水 related_entity_type。
    # 与 ASSET_DISPOSAL（post_journal 的 move_type 取值）是两个字段、两个值。
    FIXED_ASSET_DISPOSAL = "fixed_asset_disposal"
    INTANGIBLE_ASSET_DISPOSAL = "intangible_asset_disposal"
    CASH_FLOW = "cash_flow"
    SALE_RETURN = "sale_return"
    PURCHASE_RETURN = "purchase_return"
    TAX_SURCHARGE = "tax_surcharge"
    TAX_INCOME = "tax_income"
    # 缴款对象：税款没有对应的应付单据，付款按「税种 + 属期」定位申报快照，
    # 用这个成员作 related_entity_type 的取值（与报表行键 tax_payable 分属两个命名空间）。
    TAX_PAYABLE = "tax_payable"
    TAX_INCOME_REVERSAL = "tax_income_reversal"
    TAX_INCOME_PRIOR_YEAR = "tax_income_prior_year"
    TAX_INCOME_PRIOR_YEAR_REVERSAL = "tax_income_prior_year_reversal"
    TAX_INCOME_PRIOR_YEAR_CLOSE = "tax_income_prior_year_close"
    TAX_INCOME_PRIOR_YEAR_CLOSE_REVERSAL = "tax_income_prior_year_close_reversal"
    VAT_TRANSFER_OUT = "vat_transfer_out"
    VAT_EXEMPTION = "vat_exemption"
    BANK_FEE_ENTRY = "bank_fee_entry"
    REVERSE_ENTRY = "reverse_entry"
    PERIOD_CLOSE = "period_close"
    YEAR_CLOSE = "year_close"
    REVERSAL = "reversal"
    INVENTORY_ADJUSTMENT = "inventory_adjustment"
    INVENTORY_LOSS = "inventory_loss"
    INVENTORY_GAIN = "inventory_gain"
    INVENTORY_LOSS_APPROVED = "inventory_loss_approved"
    INVENTORY_GAIN_APPROVED = "inventory_gain_approved"
    # 存货盘点审批凭证 source_model（盘亏/盘盈转销审批，营业外支出来源白名单成员）。
    INVENTORY_ADJUSTMENT_APPROVAL = "inventory_adjustment_approval"
    # 无票采购后补专票的价税分离调整：凭证与纯价值型 StockMove 共用的来源标记（GT-D07）。
    # 只在票面认证后写一次，source_id=发票ID，post_journal 以它做重复过账防御。
    PURCHASE_INVOICE_SUPPLEMENT = "purchase_invoice_supplement"
    PROJECT = "project"
    PROJECT_COST_ENTRY = "project_cost_entry"
    # 项目领用出库：StockMove.source_type 与凭证 source_model 的唯一取值（ADR-0007/#165）。
    # 与销售出库（sale_order）互斥，是防双重结转护栏二的来源标记。
    PROJECT_ISSUE = "project_issue"
    # 项目完工结转：结转凭证 source_model 的唯一取值（ADR-0007/#166）。
    # 借 6401 主营业务成本 / 贷 4001 生产成本，source_id 用结转批次 ID。
    PROJECT_TRANSFER = "project_transfer"
    # 商品期初入库：StockMove.source_type 的唯一取值（CreateProduct 带期初库存）。
    # 与 OPENING_BALANCE（期初余额凭证）分属两个命名空间：前者是库存流水来源，
    # 后者是凭证来源。
    PRODUCT_OPENING = "product_opening"


@dataclass
class OperationResult:
    """统一操作结果格式"""
    operation: OperationType
    entity_type: EntityType
    entity_id: int
    summary: str
    ai_hint: str
    data: Dict[str, Any]
    changes: Dict[str, Any]
    success: bool

    def to_dict(self) -> Dict[str, Any]:
        """序列化为 JSON 响应体，处理 Decimal 类型"""
        def convert_decimals(obj: Any) -> Any:
            if isinstance(obj, Decimal):
                return float(obj)
            elif isinstance(obj, dict):
                return {k: convert_decimals(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [convert_decimals(v) for v in obj]
            return obj

        return {
            "success": self.success,
            "operation": self.operation.value,
            "entity_type": self.entity_type.value,
            "entity_id": self.entity_id,
            "summary": self.summary,
            "changes": convert_decimals(self.changes),
            "ai_hint": self.ai_hint,
            "data": convert_decimals(self.data),
        }
