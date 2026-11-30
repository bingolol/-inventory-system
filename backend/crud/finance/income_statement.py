"""利润表 (会小企02表)"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from sqlalchemy.orm import Session, aliased
from sqlalchemy import func as sqlfunc, or_, case

import models
from utils import _d, Q2, end_of_day
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP
from domain.ledger_sign import signed_by_side
from errors import BusinessError, ErrorCode
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from lineage import reads
from enums import EXPENSE_CATEGORIES_WITHOUT_TAX_DETAIL

from ._snapshot import LedgerSnapshot
from ._profit import compute_cumulative_profit
from ._non_operating import classify_non_operating_expense, serialize_lines
from account_codes import ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, SELLING_EXPENSES, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_ENVIRONMENTAL, TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL
from operation_result import EntityType

# 损益类科目清单唯一出处：crud/finance/_profit.py（BR-23 全覆盖）。
# 本模块只借用清单，取数路径仍然独立——_ledger_independent_profit 走 SQL 直查，
# compute_cumulative_profit 走 LedgerSnapshot 内存聚合，两条路径互不复用实现，
# 差异才能作为对账证据（见该函数 docstring）。
from ._profit import (
    COST_CODES as _COST_CODES,
    EXPENSE_CODES as _EXPENSE_CODES,
    NON_OP_EXPENSE_CODES as _NON_OP_EXPENSE_CODES,
    NON_OP_INCOME_CODES as _NON_OP_INCOME_CODES,
    REVENUE_CODES as _REVENUE_CODES,
    SURCHARGE_SUB_CODES as _SURCHARGE_SUB_CODES,
)
# 月结结转凭证不计入损益发生额（避免收入/费用被结平后双重计数）
_CLOSE_SOURCE_MODELS = {EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value}


def _confirmed_expense_details(db: Session, account_id: int, ledger: Ledger,
                               start_dt: datetime, end_dt: datetime) -> dict:
    """按费用单明确类别细分；只有总科目或未知类别时保留待确认来源。"""
    totals = dict.fromkeys(['goods_repair', 'advertising', 'startup', 'entertainment', 'research'], Decimal('0'))
    unknown = {ADMINISTRATIVE_EXPENSES: [], SELLING_EXPENSES: []}
    if ledger is None:
        return {'amounts': totals, 'unknown': unknown}
    categories = {'商品维修费': (SELLING_EXPENSES, 'goods_repair'), '广告费': (SELLING_EXPENSES, 'advertising'),
        '业务宣传费': (SELLING_EXPENSES, 'advertising'), '广告费和业务宣传费': (SELLING_EXPENSES, 'advertising'),
        '开办费': (ADMINISTRATIVE_EXPENSES, 'startup'), '业务招待费': (ADMINISTRATIVE_EXPENSES, 'entertainment'),
        '研究费用': (ADMINISTRATIVE_EXPENSES, 'research'), '研发费': (ADMINISTRATIVE_EXPENSES, 'research')}
    other_categories = set(EXPENSE_CATEGORIES_WITHOUT_TAX_DETAIL)
    origin = aliased(AccountMove)
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
        origin.source_type, models.Expense.category, AccountMove.id).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).join(
        origin, origin.id == case((AccountMove.is_reversal == True, AccountMove.reversed_entry_id), else_=AccountMove.id)).outerjoin(
        models.Expense, (origin.source_type == EntityType.EXPENSE.value) & (models.Expense.id == origin.source_id)
        & (models.Expense.account_id == account_id)).filter(
        AccountMove.ledger_id == ledger.id, origin.ledger_id == ledger.id, LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code.in_([ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES]), AccountMove.date_l1 >= start_dt.date(),
        AccountMove.date_l1 <= end_dt.date(), AccountMove.state == "posted",
        or_(AccountMove.source_type.is_(None), ~AccountMove.source_type.in_(_CLOSE_SOURCE_MODELS)),
    ).all()
    for code, debit, credit, source_type, category, move_id in rows:
        amount = signed_by_side(_d(debit), _d(credit), "debit")
        if not amount:
            continue
        detail = categories.get(category)
        if detail and detail[0] == code:
            totals[detail[1]] += amount
        elif (source_type == EntityType.EXPENSE.value and category in other_categories) or source_type in {
            EntityType.FIXED_ASSET_DEPRECIATION.value, EntityType.INTANGIBLE_ASSET_AMORTIZATION.value}:
            continue
        else:
            unknown[code].append({'move_id': move_id, 'amount': str(amount)})
    return {'amounts': totals, 'unknown': unknown}


def _bank_financial_details(db, account_id, ledger, start_dt, end_dt):
    """按已确认银行业务识别利息及手续费，不从描述或商品名称猜分类。"""
    if ledger is None:
        return {'interest_net_expense': Decimal('0'), 'classified_financial_net': Decimal('0'), 'source_move_ids': []}
    origin = aliased(AccountMove)
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
        models.BankTransaction.transaction_type, AccountMove.id).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).join(
        origin, origin.id == case((AccountMove.is_reversal == True, AccountMove.reversed_entry_id), else_=AccountMove.id)).join(
        models.BankTransaction, models.BankTransaction.id == origin.source_id).filter(
        AccountMove.ledger_id == ledger.id, origin.ledger_id == ledger.id,
        LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == FINANCIAL_EXPENSES,
        origin.source_type == EntityType.BANK_ENTRY.value, models.BankTransaction.account_id == account_id,
        AccountMove.date_l1 >= start_dt.date(), AccountMove.date_l1 <= end_dt.date(),
        AccountMove.state == "posted",
    ).all()
    interest = Decimal('0')
    classified = Decimal('0')
    ids = set()
    for debit, credit, direction, move_id in rows:
        net = signed_by_side(_d(debit), _d(credit), "debit")
        classified += net
        if direction == 'inflow':
            interest += net
        ids.add(move_id)
    return {'interest_net_expense': interest.quantize(Q2, rounding=ROUND_HALF_UP),
            'classified_financial_net': classified.quantize(Q2, rounding=ROUND_HALF_UP), 'source_move_ids': sorted(ids)}


def _ledger_independent_profit(db: Session, ledger: Ledger, start_dt: datetime, end_dt: datetime) -> Decimal:
    """独立总账直查损益类科目净额（不经过 LedgerSnapshot 缓存）。

    作为 compute_cumulative_profit 的对账基准，两条路径独立取数、口径一致
    （都只统计已过账凭证）：
      - 报表路径：LedgerSnapshot.pnl_dc（内存计算）
      - 校验路径：本函数 SQL 直查（数据库聚合）
    若两者不一致，差异本身就是对账证据，由 INCOME_STATEMENT_INVALID 暴露。
    """

    def _net(codes: list[str], debit_positive: bool) -> Decimal:
        # AccountMove.date_l1 是 Date 类型，用 date 对象比较避免 SQLite 字符串比较歧义
        start_d = start_dt.date() if isinstance(start_dt, datetime) else start_dt
        end_d = end_dt.date() if isinstance(end_dt, datetime) else end_dt
        rows = db.query(
            LedgerAccount.code,
            sqlfunc.sum(AccountMoveLine.debit_l2),
            sqlfunc.sum(AccountMoveLine.credit_l2),
        ).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(
            AccountMove, AccountMoveLine.move_id == AccountMove.id
        ).filter(
            LedgerAccount.ledger_id == ledger.id,
            LedgerAccount.code.in_(codes),
            AccountMove.date_l1 >= start_d,
            AccountMove.date_l1 <= end_d,
            AccountMove.state == "posted",
            # source_model 为 NULL 时不算结转凭证（旧数据/手工凭证），需包含
            or_(AccountMove.source_type.is_(None), ~AccountMove.source_type.in_(_CLOSE_SOURCE_MODELS)),
        ).group_by(LedgerAccount.code).all()
        total = Decimal("0")
        for _, d_sum, c_sum in rows:
            d = _d(d_sum)
            c = _d(c_sum)
            total += (d - c) if debit_positive else (c - d)
        return total

    revenue = _net(_REVENUE_CODES, debit_positive=False)
    cogs = _net(_COST_CODES, debit_positive=True)
    # 6403 子科目回退：主科目余额为 0 时汇总明细科目（与 _profit.py 逻辑一致）
    main_6403 = _net([TAXES_AND_SURCHARGES_EXPENSE], debit_positive=True)
    if main_6403 == Decimal("0"):
        surcharge_sub = _net(_SURCHARGE_SUB_CODES, debit_positive=True)
        expenses = _net([ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES], debit_positive=True) + surcharge_sub
    else:
        expenses = _net(_EXPENSE_CODES, debit_positive=True)
    non_op_income = _net(_NON_OP_INCOME_CODES, debit_positive=False)
    non_op_expense = _net(_NON_OP_EXPENSE_CODES, debit_positive=True)
    return (revenue - cogs - expenses + non_op_income - non_op_expense).quantize(Q2, rounding=ROUND_HALF_UP)


@reads(AccountMoveLine.debit_l2)
@reads(AccountMoveLine.credit_l2)
def generate_income_statement(db: Session, account_id: int, start_date: str, end_date: str):
    """生成利润表"""
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    end_dt = end_of_day(datetime.strptime(end_date, "%Y-%m-%d"))

    sn = LedgerSnapshot(db, account_id, bs_cutoff=end_dt, period_start=start_dt, period_end=end_dt)

    # 营业收入
    rev_d, rev_c = sn.pnl_dc(MAIN_BUSINESS_INCOME, start_dt, end_dt)
    other_rev_d, other_rev_c = sn.pnl_dc(OTHER_BUSINESS_INCOME, start_dt, end_dt)
    revenue = (rev_c - rev_d + other_rev_c - other_rev_d).quantize(Q2, rounding=ROUND_HALF_UP)
    cogs_d, cgs_c = sn.pnl_dc(MAIN_BUSINESS_COST, start_dt, end_dt)
    cost_of_goods_sold = (cogs_d - cgs_c).quantize(Q2, rounding=ROUND_HALF_UP)
    # 费用科目取净额（借方 - 贷方），处理贷方冲减
    _adm_d, _adm_c = sn.pnl_dc(ADMINISTRATIVE_EXPENSES, start_dt, end_dt)
    administrative_expenses = (_adm_d - _adm_c).quantize(Q2, rounding=ROUND_HALF_UP)
    _sell_d, _sell_c = sn.pnl_dc(SELLING_EXPENSES, start_dt, end_dt)
    selling_expenses = (_sell_d - _sell_c).quantize(Q2, rounding=ROUND_HALF_UP)
    fin_d, fin_c = sn.pnl_dc(FINANCIAL_EXPENSES, start_dt, end_dt)
    financial_expenses = (fin_d - fin_c).quantize(Q2, rounding=ROUND_HALF_UP)
    financial_details = _bank_financial_details(db, account_id, sn.ledger, start_dt, end_dt)
    expense_details = _confirmed_expense_details(db, account_id, sn.ledger, start_dt, end_dt)
    depr_d, depr_c = sn.pnl_dc(ACCUMULATED_DEPRECIATION, start_dt, end_dt)
    depreciation_expense = depr_c.quantize(Q2, rounding=ROUND_HALF_UP)
    total_operating_expenses = (selling_expenses + administrative_expenses + financial_expenses).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 营业毛利 ──
    gross_profit = revenue - cost_of_goods_sold

    # ── 营业利润 ──
    operating_profit = gross_profit - total_operating_expenses

    # ── 税金及附加 + 所得税 ──
    sur_d, sur_c = sn.pnl_dc(TAXES_AND_SURCHARGES_EXPENSE, start_dt, end_dt)
    tax_surcharges = (sur_d - sur_c).quantize(Q2, rounding=ROUND_HALF_UP)
    # 明细科目
    surcharge_detail_codes = {
        "consumption_tax": TAX_SURCHARGE_CONSUMPTION,
        "urban_construction_tax_l1": TAX_SURCHARGE_CITY_CONSTRUCTION,
        "education_surcharge_l1": TAX_SURCHARGE_EDUCATION,
        "local_education_surcharge_l1": TAX_SURCHARGE_LOCAL_EDUCATION,
        "resource_tax": TAX_SURCHARGE_RESOURCE,
        "land_appreciation_tax": TAX_SURCHARGE_LAND_VALUE_ADDED,
        "property_tax": TAX_SURCHARGE_PROPERTY,
        "land_use_tax": TAX_SURCHARGE_URBAN_LAND_USE,
        "vehicle_vessel_tax": TAX_SURCHARGE_VEHICLE_AND_VESSEL,
        "stamp_tax": TAX_SURCHARGE_STAMP_DUTY,
        "environmental_tax": TAX_SURCHARGE_ENVIRONMENTAL,
    }
    surcharge_details = {}
    for key, code in surcharge_detail_codes.items():
        d, c = sn.pnl_dc(code, start_dt, end_dt)
        surcharge_details[key] = (d - c).quantize(Q2, rounding=ROUND_HALF_UP)
    # 若 6403 有旧数据而明细为 0，总额用 6403；否则用明细合计
    detail_total = sum(surcharge_details.values())
    if tax_surcharges == Decimal("0") and detail_total != Decimal("0"):
        tax_surcharges = detail_total
    total_operating_expenses = (total_operating_expenses + tax_surcharges).quantize(Q2, rounding=ROUND_HALF_UP)
    operating_profit = gross_profit - total_operating_expenses

    # ── 营业外收支 ──
    noi_d, noi_c = sn.pnl_dc(NON_OPERATING_INCOME, start_dt, end_dt)
    ado_d, ado_c = sn.pnl_dc(ASSET_DISPOSAL_GAINS, start_dt, end_dt)
    non_operating_income = ((noi_c - noi_d) + (ado_c - ado_d)).quantize(Q2, rounding=ROUND_HALF_UP)
    noe_d, noe_c = sn.pnl_dc(NON_OPERATING_EXPENSES, start_dt, end_dt)
    adl_d, adl_c = sn.pnl_dc(TAX_LATE_FEE_EXPENSE, start_dt, end_dt)
    non_operating_expense_other = (noe_d - noe_c).quantize(Q2, rounding=ROUND_HALF_UP)
    tax_late_fee = (adl_d - adl_c).quantize(Q2, rounding=ROUND_HALF_UP)
    non_operating_expense = (non_operating_expense_other + tax_late_fee).quantize(Q2, rounding=ROUND_HALF_UP)
    non_op_classification = classify_non_operating_expense(
        db, sn.ledger, account_id, start_dt, end_dt)

    # ── 利润总额（复用统一损益汇总）──
    gross_profit_total = compute_cumulative_profit(sn, start_dt, end_dt)

    # ── 所得税 ──
    it_d, it_c = sn.pnl_dc(INCOME_TAX_EXPENSE, start_dt, end_dt)
    income_tax_expense = (it_d - it_c).quantize(Q2, rounding=ROUND_HALF_UP)

    # ── 净利润 ──
    net_profit = gross_profit_total - income_tax_expense

    # ── 真校验：报表利润总额 vs 独立总账直查 ──
    # 两条独立取数路径：snapshot 内存聚合 vs SQL 直查聚合，都只统计已过账凭证。
    # 两侧不一致时差异本身就是对账证据，校验保留，不得删改或凑平。
    if sn.ledger is not None:
        independent_profit = _ledger_independent_profit(db, sn.ledger, start_dt, end_dt)
        if abs(gross_profit_total - independent_profit) > MONEY_TOLERANCE:
            raise BusinessError(
                code=ErrorCode.INCOME_STATEMENT_INVALID,
                data={
                    "report_profit": float(gross_profit_total),
                    "ledger_independent_profit": float(independent_profit),
                    "diff": float((gross_profit_total - independent_profit).quantize(Q2, rounding=ROUND_HALF_UP)),
                    "period": f"{start_date} 至 {end_date}",
                },
            )

    return {
        "period": f"{start_date} 至 {end_date}",
        "revenue": revenue.quantize(Q2, rounding=ROUND_HALF_UP),
        "cost_of_goods_sold": cost_of_goods_sold.quantize(Q2, rounding=ROUND_HALF_UP),
        "gross_profit": gross_profit.quantize(Q2, rounding=ROUND_HALF_UP),
        "selling_expenses": selling_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        "administrative_expenses": administrative_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        "financial_expenses": financial_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        'interest_net_expense': financial_details['interest_net_expense'],
        'financial_unclassified': (financial_expenses - financial_details['classified_financial_net']).quantize(Q2, rounding=ROUND_HALF_UP),
        'financial_detail_move_ids': financial_details['source_move_ids'],
        'expense_details': expense_details,
        "tax_surcharges": tax_surcharges.quantize(Q2, rounding=ROUND_HALF_UP),
        **{k: v.quantize(Q2, rounding=ROUND_HALF_UP) for k, v in surcharge_details.items()},
        "total_operating_expenses": total_operating_expenses.quantize(Q2, rounding=ROUND_HALF_UP),
        "operating_profit": operating_profit.quantize(Q2, rounding=ROUND_HALF_UP),
        "non_operating_income": non_operating_income.quantize(Q2, rounding=ROUND_HALF_UP),
        "non_operating_expense": non_operating_expense,
        "non_operating_expense_other": non_operating_expense_other,
        "tax_late_fee": tax_late_fee,
        "tax_late_fee_unclassified": serialize_lines(
            non_op_classification.tax_late_fee_unclassified),
        "non_operating_expense_unclassified": serialize_lines(
            non_op_classification.unclassified),
        "gross_profit_total": gross_profit_total.quantize(Q2, rounding=ROUND_HALF_UP),
        "income_tax_expense": income_tax_expense.quantize(Q2, rounding=ROUND_HALF_UP),
        "net_profit": net_profit.quantize(Q2, rounding=ROUND_HALF_UP)
    }


def income_statement_credibility(snapshot: LedgerSnapshot, values: dict) -> dict:
    """利润表金额之外的分类缺口与已确认来源，不重新计算报表金额。"""
    start, end = snapshot.window_start, snapshot.window_end
    financial = _bank_financial_details(
        snapshot.session, snapshot.account_id, snapshot.ledger, start, end)
    expense = _confirmed_expense_details(
        snapshot.session, snapshot.account_id, snapshot.ledger, start, end)
    non_operating = classify_non_operating_expense(
        snapshot.session, snapshot.ledger, snapshot.account_id, start, end)
    return {
        'financial_detail_move_ids': financial['source_move_ids'],
        'financial_unclassified': (_d(values['financial_expenses'])
                                   - financial['classified_financial_net']).quantize(Q2, rounding=ROUND_HALF_UP),
        'expense_unknown': expense['unknown'],
        'non_operating_expense_unclassified': serialize_lines(non_operating.unclassified),
        'tax_late_fee_unclassified': serialize_lines(non_operating.tax_late_fee_unclassified),
    }
