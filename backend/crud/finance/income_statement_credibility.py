"""利润表分类可信度辅助：金额之外的分类缺口与已确认来源。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from sqlalchemy.orm import Session, aliased
from sqlalchemy import or_, case

import models
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from domain.ledger_sign import signed_by_side
from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
from enums import EXPENSE_CATEGORIES_WITHOUT_TAX_DETAIL

from ._snapshot import LedgerSnapshot
from ._non_operating import classify_non_operating_expense, serialize_lines
from account_codes import ADMINISTRATIVE_EXPENSES, FINANCIAL_EXPENSES, SELLING_EXPENSES
from operation_result import EntityType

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


def bank_financial_details(db, account_id, ledger, start_dt, end_dt, codes=(FINANCIAL_EXPENSES,)):
    """按已确认银行业务识别利息及手续费，不从描述或商品名称猜分类。"""
    if ledger is None:
        return {'interest_net_expense': Decimal('0'), 'classified_financial_net': Decimal('0'), 'source_move_ids': [], 'interest_lines': {}}
    origin = aliased(AccountMove)
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
        models.BankTransaction.transaction_type, AccountMove.id, AccountMoveLine.id).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).join(
        origin, origin.id == case((AccountMove.is_reversal == True, AccountMove.reversed_entry_id), else_=AccountMove.id)).join(
        models.BankTransaction, models.BankTransaction.id == origin.source_id).filter(
        AccountMove.ledger_id == ledger.id, origin.ledger_id == ledger.id,
        LedgerAccount.ledger_id == ledger.id, LedgerAccount.code.in_(codes),
        origin.source_type == EntityType.BANK_ENTRY.value, models.BankTransaction.account_id == account_id,
        AccountMove.date_l1 >= start_dt.date(), AccountMove.date_l1 <= end_dt.date(),
        AccountMove.state == "posted",
    ).all()
    interest = {}
    classified = Decimal('0')
    ids = set()
    for debit, credit, direction, move_id, line_id in rows:
        net = signed_by_side(_d(debit), _d(credit), "debit")
        classified += net
        if direction == 'inflow' and net:
            interest[line_id] = net
        ids.add(move_id)
    return {'interest_lines': interest,
            'interest_net_expense': sum(interest.values(), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP),
            'classified_financial_net': classified.quantize(Q2, rounding=ROUND_HALF_UP), 'source_move_ids': sorted(ids)}


def income_statement_credibility(snapshot: LedgerSnapshot, values: dict) -> dict:
    """利润表金额之外的分类缺口与已确认来源，不重新计算报表金额。"""
    start, end = snapshot.window_start, snapshot.window_end
    financial = bank_financial_details(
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
