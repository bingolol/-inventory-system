# ⚠️ 注意：本路由当前仅包含只读操作（GET），不需要 uow 包裹。
# 如未来新增写操作（POST/PUT/DELETE）：单命令走 dispatch（自带事务），复合写入用 write_transaction 包裹。
#
# 企业所得税报表 — 会计准则口径（总账说话）
# 收入/成本/费用/利润全部取自《小企业会计准则》利润表，确保与财务报表一致。

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated, Optional

from database import get_db
from models import Account
from schemas import IncomeTaxReport
from account_dep import get_account_id
from utils import _d, Q2
from utils.period import quarter_bounds
from utils.price import minus, ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from services.report_statements import read_income_statement
from policy.entity_profile import build_profile
from policy.qualification import resolve_filing_qualification
from services.taxpayer_history import resolve_identity_for_period
from services.report_reads import require_report_field
from policy.policy_engine import calculate_income_tax as policy_income_tax

router = APIRouter()


def _get_date_range(year: int, quarter: Optional[int]):
    """计算起止日期"""
    if quarter and 1 <= quarter <= 4:
        return quarter_bounds(year, quarter)
    return datetime(year, 1, 1), datetime(year + 1, 1, 1)


def _calc_accounting_caliber(db: Session, account_id: int, start_date: datetime, end_date: datetime):
    """会计准则口径：直接复用利润表，避免税务/财务双轨。

    利润表输出键缺失一律抛 TRUTH_SOURCE_FIELD_MISSING（#267）：这些字段要落进
    IncomeTaxReport 申报口径，缺键折 0 会算出负营业费用之类的假数。
    """
    is_data = read_income_statement(
        db, account_id,
        start_date.strftime("%Y-%m-%d"),
        (end_date - timedelta(days=1)).strftime("%Y-%m-%d")
    )

    revenue = _d(require_report_field(is_data, "revenue", "利润表营业收入"))
    cost = _d(require_report_field(is_data, "cost_of_goods_sold", "利润表营业成本"))
    tax_surcharge = _d(require_report_field(is_data, "tax_surcharges", "利润表税金及附加"))
    operating_expenses = minus(
        require_report_field(is_data, "total_operating_expenses", "利润表营业费用合计"), tax_surcharge)
    gross_profit = _d(require_report_field(is_data, "gross_profit", "利润表营业毛利"))
    non_operating_income = _d(require_report_field(is_data, "non_operating_income", "利润表营业外收入"))
    non_operating_expense = _d(require_report_field(is_data, "non_operating_expense", "利润表营业外支出"))
    gross_profit_total = _d(require_report_field(is_data, "gross_profit_total", "利润表利润总额"))

    return {
        "revenue": revenue,
        "cost": cost,
        "tax_surcharge": tax_surcharge,
        "operating_expenses": operating_expenses,
        "gross_profit": gross_profit,
        "non_operating_income": non_operating_income,
        "non_operating_expense": non_operating_expense,
        "taxable_income": gross_profit_total,
    }


@router.get("", response_model=IncomeTaxReport)
async def get_income_tax_report(
    year: int,
    quarter: Annotated[Optional[int], Query(ge=1, le=4)] = None,
    db: Session = Depends(get_db),
    account_id: int = Depends(get_account_id)
):
    """获取企业所得税报表（会计准则口径：利润表说话）"""
    # 获取账本信息
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)

    start_date, end_date = _get_date_range(year, quarter)

    # 会计准则口径：直接复用利润表（总账 6001/6401/6403/6601-6603/6301/6701 等）
    data = _calc_accounting_caliber(db, account_id, start_date, end_date)

    revenue = data["revenue"]
    cost = data["cost"]
    expenses = data["operating_expenses"]
    taxable_income = data["taxable_income"]
    if taxable_income < 0:
        taxable_income = Decimal('0')

    # 使用 policy_engine 计算所得税；报表可回溯历史期间，画像按所属期解析。
    identity = resolve_identity_for_period(db, account, start_date, end_date)
    profile = build_profile(
        account, start_date.date(), vat_type_override=identity["taxpayer_type_l3"],
        surcharge_halved_l3=account.surcharge_halved_l3)
    tax_result = policy_income_tax(
        profile=profile,
        profit=taxable_income,
        ref_date=start_date.date(),
        qualification=resolve_filing_qualification(db, account_id, year, quarter),
    )

    # 构建报表
    report = IncomeTaxReport(
        year=year,
        quarter=quarter,
        account_id=account_id,
        total_revenue_l1=revenue.quantize(Q2, rounding=ROUND_HALF_UP),
        total_cost=cost.quantize(Q2, rounding=ROUND_HALF_UP),
        operating_expenses=expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        gross_profit=data["gross_profit"].quantize(Q2, rounding=ROUND_HALF_UP),
        taxable_income=taxable_income.quantize(Q2, rounding=ROUND_HALF_UP),
        tax_rate=tax_result.tax_rate,
        tax_amount=tax_result.tax_payable,
        reduction_amount=tax_result.reduction_amount,
        reduction_item=tax_result.reduction_item,
        small_micro_unconfirmed=tax_result.small_micro_unconfirmed,
        small_micro_missing=tax_result.small_micro_missing,
    )

    return report