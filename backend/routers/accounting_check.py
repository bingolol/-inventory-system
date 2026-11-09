"""会计准则约束检查接口 - 让端侧Agent在操作前验证是否符合会计准则"""

from datetime import date
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from account_dep import get_account_id
from database import get_db
from enums import DEPRECIATION_METHODS
from errors import legal_values_text
from services.accounting_checks import (
    amortization_check, balance_sheet_check, cash_flow_check, depreciation_check,
    income_statement_check, income_tax_check, invoice_amounts_check, vat_check,
)

router = APIRouter()

# 折旧方法名取自分类真相源（描述文本与 services 层共用 enums 的取值）
_DEPRECIATION_METHOD_TEXT = legal_values_text(DEPRECIATION_METHODS)


@router.get("/invoice-amounts")
def check_invoice_amounts(
    amount_with_tax: Decimal = Query(..., description="含税金额"),
    tax_amount: Decimal = Query(..., description="税额（发票上的实际值）"),
    account_id: int = Depends(get_account_id),
):
    """检查发票金额等式：不含税金额 + 税额 == 含税金额（BR-27: 税额手动输入，不推导）"""
    return invoice_amounts_check(amount_with_tax, tax_amount)


@router.get("/depreciation")
def check_depreciation(
    method: str = Query(..., description=f"折旧方法：{_DEPRECIATION_METHOD_TEXT}"),
    original_value: Decimal = Query(..., description="原值"),
    salvage_rate: Optional[Decimal] = Query(default=None, description="残值率（不传则从账本固定资产配置读取）"),
    useful_life: int = Query(..., gt=0, description="使用寿命(月)"),
    months_used: int = Query(..., gt=0, description="已使用月数"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查固定资产折旧计算是否正确"""
    return depreciation_check(method, original_value, salvage_rate, useful_life, months_used,
                              account_id, db)


@router.get("/amortization")
def check_amortization(
    original_value: Decimal = Query(..., description="无形资产原值"),
    useful_life: int = Query(..., gt=0, description="使用寿命(月)"),
    months_used: int = Query(..., ge=0, description="已使用月数"),
    account_id: int = Depends(get_account_id),
):
    """检查无形资产摊销计算是否正确"""
    return amortization_check(original_value, useful_life, months_used)


@router.get("/balance-sheet")
def check_balance_sheet(
    date: str = Query(..., description="报表日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查资产负债表是否平衡"""
    return balance_sheet_check(db, account_id, date)


@router.get("/vat")
def check_vat(
    total_revenue_l1: Decimal = Query(..., description="不含税销售额"),
    taxpayer_type: Optional[str] = Query(default=None, description="纳税人类型: small_scale/general（不传则从账本配置读取）"),
    input_tax_l1: Decimal = Query(default=Decimal("0"), description="进项税额（一般纳税人）"),
    output_tax_l1: Optional[Decimal] = Query(default=None, description="销项税额（一般纳税人必填，取自发票明细汇总）"),
    ordinary_revenue: Decimal = Query(default=Decimal("0"), description="小规模普票不含税销售额"),
    special_revenue_1pct: Decimal = Query(default=Decimal("0"), description="小规模 1% 专票不含税销售额"),
    special_revenue_3pct: Decimal = Query(default=Decimal("0"), description="小规模 3% 专票不含税销售额"),
    ref_date: date = Query(..., description="所属期参考日 YYYY-MM-DD（用于政策分段，必填）"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查增值税计算是否正确"""
    return vat_check(total_revenue_l1, taxpayer_type, input_tax_l1, output_tax_l1,
                     ordinary_revenue, special_revenue_1pct, special_revenue_3pct,
                     ref_date, account_id, db)


@router.get("/income-tax")
def check_income_tax(
    profit: Decimal = Query(..., description="利润总额"),
    income_type: Optional[str] = Query(
        default=None,
        description="所得税口径：personal（个体户不缴企业所得税）/ small_micro（小微优惠）/ "
                    "general（法定25%）；也接受纳税人资格 small_scale/general 归一。"
                    "不传则按所属期从账本解析（含主体类型）"),
    ref_date: date = Query(..., description="所属期参考日 YYYY-MM-DD（用于政策分段，必填）"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查所得税计算是否正确"""
    return income_tax_check(profit, income_type, ref_date, account_id, db)


@router.get("/income-statement")
def check_income_statement(
    start_date: str = Query(..., description="开始日期 (YYYY-MM-DD)"),
    end_date: str = Query(..., description="结束日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查利润表等式是否正确"""
    return income_statement_check(db, account_id, start_date, end_date)


@router.get("/cash-flow")
def check_cash_flow_statement(
    start_date: str = Query(..., description="开始日期 (YYYY-MM-DD)"),
    end_date: str = Query(..., description="结束日期 (YYYY-MM-DD)"),
    account_id: int = Depends(get_account_id),
    db: Session = Depends(get_db),
):
    """检查现金流量表等式是否正确"""
    return cash_flow_check(db, account_id, start_date, end_date)
