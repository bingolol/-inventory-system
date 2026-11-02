"""NumberTrace 数字下钻服务：金额只取报表快照，组成项与来源回查总账。"""
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy.orm import Session

import models
from crud.finance._snapshot import LedgerSnapshot
from crud.finance._non_operating import (
    CLASSIFIED_LATE_FEE, UNCLASSIFIED, classify_non_operating_expense,
)
from errors import BusinessError, ErrorCode
from knowledge.case_judgement import CaseContext, attach_case_judgements
from knowledge.report_rows import TEMPLATE_REPORT_ROWS, data_keys
from knowledge.resolver import RuleVersionConflict, load_records, resolve_target
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from models_knowledge import KnowledgeRuleGap
from models_reporting import (
    ReportBaselineDecision, ReportEvidence, ReportEvidenceReview, ReportExplanationDraft,
    ReportSourceLink, ReportVersion, ReportWarning,
)
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.dsl import Formula
from reports.engine import ReportEngine
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_LABELS, STATEMENT_PREFIX, STATEMENTS,
    anchor_key, format_amount, load_warning, resolve_report_target, serialize_explanation,
    serialize_source_link, serialize_warnings,
)
from services.report_labels import warning_check_label
from services.knowledge_rules import describe_rule_refs
from services.report_metrics import review_history_rows
from services.report_versions import current_report
from utils import _d, Q2, end_of_day
from utils.price import MONEY_TOLERANCE
from utils.period import quarter_start_of_date
from account_codes import ACCUMULATED_DEPRECIATION, ADMINISTRATIVE_EXPENSES, ASSET_DISPOSAL_GAINS, CITY_CONSTRUCTION_TAX_PAYABLE, CONSUMPTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE, FINANCIAL_EXPENSES, IIT_PAYABLE, INCOME_TAX_EXPENSE, INCOME_TAX_PAYABLE, INVENTORY_GOODS, LAND_VALUE_ADDED_TAX_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, MAIN_BUSINESS_COST, MAIN_BUSINESS_INCOME, NON_OPERATING_EXPENSES, NON_OPERATING_INCOME, OTHER_BUSINESS_INCOME, OTHER_PAYABLES, PROFIT_DISTRIBUTION, PROFIT_FOR_YEAR, PROPERTY_TAX_PAYABLE, RAW_MATERIALS, RESOURCE_TAX_PAYABLE, RETAINED_EARNINGS, SELLING_EXPENSES, STAMP_DUTY_PAYABLE, TAXES_AND_SURCHARGES_EXPENSE, TAX_LATE_FEE_EXPENSE, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_ENVIRONMENTAL, TAX_SURCHARGE_LAND_VALUE_ADDED, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL, URBAN_LAND_USE_TAX_PAYABLE, VAT_INPUT, VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID, VAT_UNPAID_TRANSFER, VEHICLE_AND_VESSEL_TAX_PAYABLE
from operation_result import EntityType

logger = logging.getLogger('inventory')

ASSET_LAST_LINE = 30

# 模板行到取数键：直接复用 knowledge.report_rows，避免在服务里复制行次。
REPORT_ROW_KEYS = {
    statement: {
        line_no: data_keys(statement, line_no, keys)
        for line_no, _name, keys in rows
    }
    for statement, rows in TEMPLATE_REPORT_ROWS.items()
}
BALANCE_SHEET_FIELDS = {field.key: field for field in BALANCE_SHEET}


# 应交税费明细科目到税种目标的映射；只覆盖 #36 已有税种规则的核心税种。
# 消费税、资源税等科目只取科目规则，不硬套到增值税/附加税目标。
ACCOUNT_TAX_TYPES = {
    VAT_OUTPUT: 'vat', VAT_INPUT: 'vat', VAT_SMALL_SCALE: 'vat',
    VAT_UNPAID_TRANSFER: 'vat', VAT_UNPAID: 'vat',
    INCOME_TAX_PAYABLE: 'cit', IIT_PAYABLE: 'iit',
    CITY_CONSTRUCTION_TAX_PAYABLE: 'surcharge', EDUCATION_SURCHARGE_PAYABLE: 'surcharge', LOCAL_EDUCATION_SURCHARGE_PAYABLE: 'surcharge',
}
# 利润表行到税种目标：金额没有税种明细科目时仍能引用对应税种规则。
LINE_TAX_TYPES = {
    ('income_statement', 3): ('surcharge',),
    ('income_statement', 6): ('surcharge',),
    ('income_statement', 10): ('surcharge',),
    ('income_statement', 31): ('cit',),
}


def _line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def _find_row(report: dict, statement: str, line: str) -> dict:
    rows = report.get(statement) or []
    for row in rows:
        if str(row.get('line_no')) == str(line):
            return row
        if _line_code(statement, row.get('line_no')).lower() == str(line).lower():
            return row
    raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                        data={'details': f'找不到报表行：{statement}/{line}'})


def _amount(row: dict, column: str):
    value = row.get(column)
    if value is None:
        return None
    return _d(value).quantize(Q2)


def _trace_periods(report: dict, statement: str, column: str):
    """与报表列口径一致的追溯区间；年初列包含当天正式期初凭证。"""
    periods = report.get('periods') or {}
    if statement == 'balance_sheet' and column == 'start_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(start), start
    if statement != 'balance_sheet' and column == 'cumulative_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d')), None
    if statement != 'balance_sheet' and column == 'prior_amount':
        # 上年列与生成器同窗：generate_income_statement(prior_start, prior_end)。
        prior_start = periods.get('prior_year_start')
        prior_end = periods.get('prior_year_end')
        if not prior_start or not prior_end:
            return None, None, None
        start = datetime.strptime(prior_start, '%Y-%m-%d')
        return start, end_of_day(datetime.strptime(prior_end, '%Y-%m-%d')), None
    start = datetime.strptime(report['period_start'], '%Y-%m-%d')
    end = end_of_day(datetime.strptime(report['period_end'], '%Y-%m-%d'))
    return start, end, None


def _aml_rows(db: Session, ids: list[int]):
    if not ids:
        return []
    return db.query(AccountMoveLine, AccountMove, LedgerAccount).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.id.in_(ids)).all()


def _group_components(db: Session, ids: list[int], side: str, group_by_source: bool = False):
    """按科目（或科目+来源）汇总凭证行，side=debit/credit 表示余额方向。"""
    groups = {}
    for line, move, account in _aml_rows(db, ids):
        debit, credit = _d(line.debit_l2), _d(line.credit_l2)
        amount = (debit - credit) if side == 'debit' else (credit - debit)
        key = (account.code, account.name, move.source_model if group_by_source else '')
        label = account.name
        if group_by_source and move.source_model:
            label = f'{account.name}（{move.source_model}）'
        group = groups.setdefault(key, {'label': label, 'account_code': account.code,
                                        'amount': Decimal('0'), 'sources': [], 'dates': []})
        group['amount'] += amount
        group['dates'].append(str(move.date_l1))
        group['sources'].append({
            'source_type': 'account_move', 'source_id': str(move.id),
            'verification': 'system_query', 'amount': format_amount(amount),
            'period': str(move.date_l1), 'note': move.name,
        })
    components = []
    for group in groups.values():
        if group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': group['account_code'],
            'rule_ids': [], 'sources': group['sources'], 'note': '',
        })
    return components


def resolve_coverage_status(row_amount, components, difference) -> str:
    """来源完整度：没有组成项时永远是 unknown，不能把整行差额伪装成 partial。"""
    if row_amount is None or not components:
        return 'unknown'
    return 'complete' if difference == 0 else 'partial'


def _row_data_keys(statement: str, line_no) -> tuple:
    return REPORT_ROW_KEYS.get(statement, {}).get(line_no, ())


def _account_is_debit(account_type: str | None) -> bool:
    """按科目类型判断正常余额方向；累计折旧等备抵科目仍在贷方为正。"""
    if not account_type:
        return False
    return account_type.startswith('asset') and account_type != 'asset_contra'


def _signed_aml_amount(line, account_type: str | None) -> Decimal:
    debit, credit = _d(line.debit_l2), _d(line.credit_l2)
    return debit - credit if _account_is_debit(account_type) else credit - debit


def _signed_by_side(line, side: str) -> Decimal:
    debit, credit = _d(line.debit_l2), _d(line.credit_l2)
    if side == 'net':
        return debit - credit
    if side == 'credit_net':
        return credit - debit
    return debit - credit if side == 'debit' else credit - debit


def _aml_row_map(db: Session, ids) -> dict:
    return {line.id: (line, move, account) for line, move, account in _aml_rows(db, ids)}


def _group_amounts(db: Session, amounts: dict) -> list[dict]:
    """按科目汇总已定号的凭证行金额；调用方负责金额方向。"""
    rows = _aml_row_map(db, sorted(amounts))
    groups = {}
    for aml_id, amount in amounts.items():
        if amount == 0 or aml_id not in rows:
            continue
        line, move, account = rows[aml_id]
        group = groups.setdefault(account.code, {
            'label': account.name, 'account_code': account.code,
            'amount': Decimal('0'), 'sources': [], 'dates': [],
        })
        group['amount'] += amount
        group['dates'].append(str(move.date_l1))
        group['sources'].append({
            'source_type': 'account_move', 'source_id': str(move.id),
            'verification': 'system_query', 'amount': format_amount(amount),
            'period': str(move.date_l1), 'note': move.name,
        })
    components = []
    for group in sorted(groups.values(), key=lambda item: item['account_code']):
        if group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': group['account_code'],
            'rule_ids': [], 'sources': group['sources'], 'note': '',
        })
    return components


def _adjustment_component(label: str, amount: Decimal, account_code: str = '') -> dict:
    """期初或报表回退来源：有金额但没有逐笔凭证，单列而不是假装成 0。"""
    return {
        'label': f'{label}（期初/回退）', 'amount': format_amount(amount),
        'period': None, 'account_code': account_code, 'rule_ids': [],
        'sources': [{
            'source_type': 'business_fact', 'source_id': '',
            'verification': 'system_query', 'amount': format_amount(amount),
            'period': None, 'note': '期初余额或报表回退来源，无逐笔凭证',
        }],
        'note': '报表取数来自期初余额或回退来源，没有逐笔凭证',
    }


def _scale_amounts(amounts: dict, scale: Decimal, expected: Decimal) -> dict:
    """把一个字段的金额按字段真值定号；只分配四舍五入尾差，不跨字段凑平。"""
    scaled = {aml_id: (amount * scale).quantize(Q2, rounding=ROUND_HALF_UP) for aml_id, amount in amounts.items()}
    residual = expected.quantize(Q2) - sum(scaled.values(), Decimal('0'))
    if residual and scaled:
        target = max(scaled, key=lambda aml_id: abs(scaled[aml_id]))
        scaled[target] += residual
    return scaled


def _balance_sheet_leaf_keys(key: str, seen=None) -> list[str]:
    """把合计字段展开到叶子字段，避免父子字段重复引用同一批凭证。"""
    field = BALANCE_SHEET_FIELDS.get(key)
    if field is None:
        return [key]
    seen = set() if seen is None else set(seen)
    if key in seen:
        return [key]
    seen.add(key)
    if field.source.formula == Formula.SUM_FIELDS and field.transform is None:
        leaves = []
        for dep in field.source.deps:
            leaves.extend(_balance_sheet_leaf_keys(dep, seen))
        return leaves
    return [key]


def _field_label(key: str) -> str:
    field = BALANCE_SHEET_FIELDS.get(key)
    return field.label if field and field.label else key


def _components_balance_sheet(db: Session, sn: LedgerSnapshot, statement: str, line_no,
                              column: str) -> list[dict]:
    """资产负债表通用组成项：引擎 values + contributions → 凭证行按科目分组。"""
    engine_trace = ReportEngine().execute(BALANCE_SHEET, sn, trace=True)
    leaves = []
    for key in _row_data_keys(statement, line_no):
        for leaf in _balance_sheet_leaf_keys(key):
            if leaf not in leaves:
                leaves.append(leaf)

    amounts = defaultdict(Decimal)
    adjustments = []
    for leaf in leaves:
        entry = engine_trace.get(leaf)
        if not entry:
            continue
        value = _d(str(entry.get('value')))
        if statement == 'balance_sheet' and line_no == 19 and leaf == 'accumulated_depreciation':
            # 报表第19行按绝对值列示累计折旧，组成项也必须用正数。
            value = abs(value)
        if value == 0:
            continue
        aml_ids = [item.get('aml_id') for item in entry.get('contributions') or []
                   if item.get('aml_id') is not None]
        rows = _aml_rows(db, aml_ids)
        field_amounts = {}
        raw = Decimal('0')
        for line, _move, account in rows:
            amount = _signed_aml_amount(line, account.account_type)
            field_amounts[line.id] = amount
            raw += amount
        if not field_amounts or raw == 0:
            if leaf == 'inventory':
                stock_components = _stock_components(sn)
                if stock_components:
                    adjustments.extend(stock_components)
                    continue
            field = BALANCE_SHEET_FIELDS.get(leaf)
            account_code = field.source.codes[0] if field and field.source.codes else ''
            adjustments.append(_adjustment_component(_field_label(leaf), value, account_code))
            continue
        gap = (raw - value).quantize(Q2)
        # 只兜四舍五入尾差；超过分位的口径差按原样展示，不按比例虚构金额。
        if abs(gap) <= MONEY_TOLERANCE:
            scale = Decimal('1') if gap == 0 else value / raw
            for aml_id, amount in _scale_amounts(field_amounts, scale, value).items():
                amounts[aml_id] += amount
        else:
            for aml_id, amount in field_amounts.items():
                amounts[aml_id] += amount

    return _group_amounts(db, amounts) + adjustments


# 利润表取数键 → 科目和正常方向；与 income_statement.py 的取数口径一致。
IS_SIMPLE_SOURCES = {
    'revenue': ((MAIN_BUSINESS_INCOME, 'credit'), (OTHER_BUSINESS_INCOME, 'credit')),
    'cost_of_goods_sold': ((MAIN_BUSINESS_COST, 'debit'),),
    'tax_surcharges': ((TAXES_AND_SURCHARGES_EXPENSE, 'debit'),),
    'consumption_tax': ((TAX_SURCHARGE_CONSUMPTION, 'debit'),),
    'urban_construction_tax_l1': ((TAX_SURCHARGE_CITY_CONSTRUCTION, 'debit'),),
    'education_surcharge_l1': ((TAX_SURCHARGE_EDUCATION, 'debit'),),
    'local_education_surcharge_l1': ((TAX_SURCHARGE_LOCAL_EDUCATION, 'debit'),),
    'resource_tax': ((TAX_SURCHARGE_RESOURCE, 'debit'),),
    'land_appreciation_tax': ((TAX_SURCHARGE_LAND_VALUE_ADDED, 'debit'),),
    'property_tax': ((TAX_SURCHARGE_PROPERTY, 'debit'),),
    'land_use_tax': ((TAX_SURCHARGE_URBAN_LAND_USE, 'debit'),),
    'vehicle_vessel_tax': ((TAX_SURCHARGE_VEHICLE_AND_VESSEL, 'debit'),),
    'stamp_tax': ((TAX_SURCHARGE_STAMP_DUTY, 'debit'),),
    'environmental_tax': ((TAX_SURCHARGE_ENVIRONMENTAL, 'debit'),),
    'selling_expenses': ((SELLING_EXPENSES, 'debit'),),
    'administrative_expenses': ((ADMINISTRATIVE_EXPENSES, 'debit'),),
    'financial_expenses': ((FINANCIAL_EXPENSES, 'debit'),),
    'non_operating_income': ((NON_OPERATING_INCOME, 'credit_net'), (ASSET_DISPOSAL_GAINS, 'credit_net')),
    'non_operating_expense': ((NON_OPERATING_EXPENSES, 'net'), (TAX_LATE_FEE_EXPENSE, 'net')),
    'tax_late_fee': ((TAX_LATE_FEE_EXPENSE, 'net'),),
    'income_tax_expense': ((INCOME_TAX_EXPENSE, 'debit'),),
}
IS_SURCHARGE_SUB_CODES = (
    TAX_SURCHARGE_CONSUMPTION, TAX_SURCHARGE_CITY_CONSTRUCTION, TAX_SURCHARGE_EDUCATION, TAX_SURCHARGE_LOCAL_EDUCATION, TAX_SURCHARGE_RESOURCE, TAX_SURCHARGE_LAND_VALUE_ADDED,
    TAX_SURCHARGE_PROPERTY, TAX_SURCHARGE_URBAN_LAND_USE, TAX_SURCHARGE_VEHICLE_AND_VESSEL, TAX_SURCHARGE_STAMP_DUTY, TAX_SURCHARGE_ENVIRONMENTAL,
)
IS_EXPENSE_DETAILS = {
    # 只认“商品维修费”，与生成器 _confirmed_expense_details 的类别映射一致；
    # “维修”类费用生成器不计入第 12 行，这里多算会触发缩放虚构金额。
    'goods_repair': ((SELLING_EXPENSES,), {'商品维修费'}),
    'advertising': ((SELLING_EXPENSES,), {'广告费', '业务宣传费', '广告费和业务宣传费'}),
    'startup': ((ADMINISTRATIVE_EXPENSES,), {'开办费'}),
    'entertainment': ((ADMINISTRATIVE_EXPENSES,), {'业务招待费'}),
    'research': ((ADMINISTRATIVE_EXPENSES,), {'研究费用', '研发费'}),
}
IS_COMPOSITE_KEYS = {
    'operating_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                         'selling_expenses', 'administrative_expenses', 'financial_expenses'),
    'gross_profit_total': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                           'selling_expenses', 'administrative_expenses', 'financial_expenses',
                           'non_operating_income', 'non_operating_expense'),
    'net_profit': ('revenue', 'cost_of_goods_sold', 'tax_surcharges',
                   'selling_expenses', 'administrative_expenses', 'financial_expenses',
                   'non_operating_income', 'non_operating_expense', 'income_tax_expense'),
}
# 计算利润行时，成本和费用要从收入中减去；单行报表仍按正数展示发生额。
IS_PROFIT_SIGNS = {
    'revenue': 1, 'cost_of_goods_sold': -1, 'tax_surcharges': -1,
    'selling_expenses': -1, 'administrative_expenses': -1, 'financial_expenses': -1,
    'non_operating_income': 1, 'non_operating_expense': -1, 'income_tax_expense': -1,
}


def _pnl_code_amounts(db: Session, sn: LedgerSnapshot, code: str, side: str,
                      start, end) -> dict:
    _debit, _credit, ids = sn.trace_pnl_dc(code, start, end)
    amounts = {}
    for line, _move, _account in _aml_rows(db, ids):
        amount = _signed_by_side(line, side)
        if amount:
            amounts[line.id] = amount
    return amounts


def _merge_amounts(target: dict, source: dict):
    for aml_id, amount in source.items():
        target[aml_id] += amount


def _expense_detail_amounts(db: Session, sn: LedgerSnapshot, codes, categories,
                            start, end) -> dict:
    amounts = {}
    for code in codes:
        _debit, _credit, ids = sn.trace_pnl_dc(code, start, end)
        rows = _aml_rows(db, ids)
        source_ids = {move.source_id for _line, move, _account in rows
                      if move.source_model == EntityType.EXPENSE.value and move.source_id}
        if not source_ids:
            continue
        expenses = db.query(models.Expense).filter(
            models.Expense.account_id == sn._account_id,
            models.Expense.id.in_(source_ids),
        ).all()
        by_id = {expense.id: expense.category for expense in expenses}
        for line, move, _account in rows:
            if move.source_model != EntityType.EXPENSE.value or by_id.get(move.source_id) not in categories:
                continue
            amount = _signed_by_side(line, 'debit')
            if amount:
                amounts[line.id] = amount
    return amounts


def _pnl_move_amounts(db: Session, move_ids, code: str, side: str) -> dict:
    if not move_ids:
        return {}
    rows = db.query(AccountMoveLine, AccountMove, LedgerAccount).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMove.id.in_(move_ids), LedgerAccount.code == code).all()
    amounts = {}
    for line, _move, _account in rows:
        amount = _signed_by_side(line, side)
        if amount:
            amounts[line.id] = amount
    return amounts


def _bank_interest_move_ids(db: Session, move_ids: list[int]) -> set[int]:
    """生成器第 19 行口径：银行流水来源（冲红回根）且方向为 inflow 的凭证。"""
    if not move_ids:
        return set()
    moves = db.query(AccountMove).filter(AccountMove.id.in_(move_ids)).all()
    origin_ids = {(move.reversed_entry_id or move.id) for move in moves}
    inflow_origins = {
        row[0] for row in db.query(AccountMove.id).join(
            models.BankTransaction, models.BankTransaction.id == AccountMove.source_id,
        ).filter(
            AccountMove.id.in_(origin_ids),
            AccountMove.source_model == EntityType.BANK_ENTRY.value,
            models.BankTransaction.transaction_type == 'inflow',
        ).all()
    }
    return {move.id for move in moves
            if (move.reversed_entry_id or move.id) in inflow_origins}


def _interest_net_amounts(db: Session, sn: LedgerSnapshot, start, end) -> dict:
    """第 19 行利息组成项：与 _bank_financial_details 同口径，只算银行流水利息。

    行金额只含 inflow 利息；把手续费等 6603 全额算进来会触发缩放虚构金额。
    """
    _debit, _credit, ids = sn.trace_pnl_dc(FINANCIAL_EXPENSES, start, end)
    rows = _aml_rows(db, ids)
    keep = _bank_interest_move_ids(db, [move.id for _line, move, _account in rows])
    amounts = {}
    for line, move, _account in rows:
        if move.id not in keep:
            continue
        amount = _signed_by_side(line, 'debit')
        if amount:
            amounts[line.id] = amount
    return amounts


def _pnl_key_amounts(db: Session, sn: LedgerSnapshot, key: str, start, end) -> dict:
    if key in IS_COMPOSITE_KEYS:
        merged = defaultdict(Decimal)
        for child in IS_COMPOSITE_KEYS[key]:
            _merge_amounts(merged, _pnl_key_amounts(db, sn, child, start, end))
        return dict(merged)
    if key in IS_EXPENSE_DETAILS:
        codes, categories = IS_EXPENSE_DETAILS[key]
        return _expense_detail_amounts(db, sn, codes, categories, start, end)
    if key == 'interest_net_expense':
        return _interest_net_amounts(db, sn, start, end)
    sources = IS_SIMPLE_SOURCES.get(key)
    if not sources:
        return {}
    merged = defaultdict(Decimal)
    for code, side in sources:
        _merge_amounts(merged, _pnl_code_amounts(db, sn, code, side, start, end))
    if key == 'tax_surcharges' and sum(merged.values(), Decimal('0')) == 0:
        # 与利润表口径一致：6403 主科目净额为 0 时回退到明细子科目。
        sub = defaultdict(Decimal)
        for code in IS_SURCHARGE_SUB_CODES:
            _merge_amounts(sub, _pnl_code_amounts(db, sn, code, 'debit', start, end))
        if sum(sub.values(), Decimal('0')) != 0:
            return dict(sub)
    return dict(merged)


def _components_income_statement(db: Session, sn: LedgerSnapshot, statement: str, line_no,
                                 row: dict, column: str, start, end,
                                 row_amount) -> list[dict]:
    keys = _row_data_keys(statement, line_no)
    simple = []
    for key in keys:
        expanded = IS_COMPOSITE_KEYS.get(key, (key,))
        for child in expanded:
            if child not in simple:
                simple.append(child)

    amounts = defaultdict(Decimal)
    composite = len(simple) > 1
    for key in simple:
        key_amounts = _pnl_key_amounts(db, sn, key, start, end)
        if not key_amounts:
            continue
        if composite:
            sign = Decimal(str(IS_PROFIT_SIGNS.get(key, 1)))
            key_amounts = {aml_id: amount * sign for aml_id, amount in key_amounts.items()}
        elif row_amount is not None and row_amount != 0:
            raw = sum(key_amounts.values(), Decimal('0'))
            if raw:
                gap = (raw - row_amount).quantize(Q2)
                # 只兜四舍五入尾差；超过分位的口径差按原样展示，
                # 覆盖率标 partial 并给出未解释差额，不按比例虚构金额。
                if abs(gap) <= MONEY_TOLERANCE:
                    key_amounts = _scale_amounts(key_amounts, row_amount / raw, row_amount)
        _merge_amounts(amounts, key_amounts)
    return _group_amounts(db, amounts)


CF_OUTFLOW_CODES = {
    'CF03', 'CF04', 'CF05', 'CF06', 'CF11', 'CF12', 'CF16', 'CF17', 'CF18',
}
CF_NET_CODES = {
    'net_operating': ('CF01', 'CF02', 'CF03', 'CF04', 'CF05', 'CF06'),
    'net_investing': ('CF08', 'CF09', 'CF10', 'CF11', 'CF12'),
    'net_financing': ('CF14', 'CF15', 'CF16', 'CF17', 'CF18'),
    'net_cash_flow': ('CF01', 'CF02', 'CF03', 'CF04', 'CF05', 'CF06',
                      'CF08', 'CF09', 'CF10', 'CF11', 'CF12',
                      'CF14', 'CF15', 'CF16', 'CF17', 'CF18'),
}


def _cf_period(report: dict, column: str):
    periods = report.get('periods') or {}
    if column == 'prior_amount':
        return periods.get('prior_year_start'), periods.get('prior_year_end')
    if column == 'cumulative_amount':
        return periods.get('year_start'), report['period_end']
    return report['period_start'], report['period_end']


def _cf_codes_for_row(keys) -> tuple[list[str], bool]:
    codes = []
    include_opening = False
    for key in keys:
        if key == 'beginning_cash':
            include_opening = True
        elif key == 'ending_cash':
            include_opening = True
            for code in CF_NET_CODES['net_cash_flow']:
                if code not in codes:
                    codes.append(code)
        elif key in CF_NET_CODES:
            for code in CF_NET_CODES[key]:
                if code not in codes:
                    codes.append(code)
        elif str(key).startswith('CF') and key not in codes:
            codes.append(key)
    return codes, include_opening


def _cf_flow_components(db: Session, account_id: int, generated: dict,
                        codes: list[str]) -> list[dict]:
    """现金流量表按业务流水来源展示，不强行套凭证科目。"""
    sources = generated.get('detail_sources') or {}
    wanted = codes
    bank_ids = set()
    cash_ids = set()
    for code in wanted:
        for source in sources.get(code, []):
            if source.get('source_type') == 'bank_transaction':
                bank_ids.add(source.get('source_id'))
            elif source.get('source_type') == EntityType.CASH_FLOW.value:
                cash_ids.add(source.get('source_id'))
    bank_rows = db.query(models.BankTransaction).filter(
        models.BankTransaction.account_id == account_id,
        models.BankTransaction.id.in_(bank_ids),
    ).all() if bank_ids else []
    cash_rows = db.query(models.CashFlowTransaction).filter(
        models.CashFlowTransaction.account_id == account_id,
        models.CashFlowTransaction.id.in_(cash_ids),
    ).all() if cash_ids else []
    bank_map = {row.id: row for row in bank_rows}
    cash_map = {row.id: row for row in cash_rows}

    groups = {}
    for code in wanted:
        factor = Decimal('-1') if code in CF_OUTFLOW_CODES else Decimal('1')
        for source in sources.get(code, []):
            source_type = source.get('source_type')
            if source_type == 'bank_transaction':
                txn = bank_map.get(source.get('source_id'))
                if txn is None:
                    continue
                signed = _d(txn.amount_l2) if txn.transaction_type == 'inflow' else -_d(txn.amount_l2)
                group_key, label, normalized = 'bank_txn', '银行流水（bank_txn）', 'bank_txn'
                note = txn.description or '银行流水'
            elif source_type == EntityType.CASH_FLOW.value:
                txn = cash_map.get(source.get('source_id'))
                if txn is None:
                    continue
                signed = _d(txn.amount_l2) if txn.type == 'inflow' else -_d(txn.amount_l2)
                group_key, label, normalized = 'cash_txn', '现金流水（cash_txn）', 'cash_txn'
                note = txn.description or '现金流水'
            else:
                continue
            amount = signed * factor
            group = groups.setdefault(group_key, {
                'label': label, 'account_code': '', 'amount': Decimal('0'),
                'sources': [], 'dates': [],
            })
            group['amount'] += amount
            group['dates'].append(str(txn.transaction_date_l1))
            group['sources'].append({
                'source_type': normalized, 'source_id': str(txn.id),
                'verification': 'system_query', 'amount': format_amount(amount),
                'period': str(txn.transaction_date_l1), 'note': note,
            })

    components = []
    for key in ('bank_txn', 'cash_txn'):
        group = groups.get(key)
        if not group or group['amount'] == 0:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max(group['dates']) if group['dates'] else None,
            'account_code': '', 'rule_ids': [], 'sources': group['sources'],
            'note': '现金流量表流水来源，不套用凭证科目',
        })
    return components


def _components_cash_flow(db: Session, account_id: int, report: dict, row: dict,
                          column: str) -> list[dict]:
    codes, include_opening = _cf_codes_for_row(_row_data_keys('cash_flow_statement',
                                                              row.get('line_no')))
    start, end = _cf_period(report, column)
    if not start or not end:
        return []
    from crud.finance.cash_flow import generate_cash_flow_statement
    generated = generate_cash_flow_statement(db, account_id, start, end)

    components = []
    opening_amount = _d(generated.get('beginning_cash_balance'))
    if include_opening and opening_amount != 0:
        components.append({
            'label': '期初现金余额', 'amount': format_amount(opening_amount),
            'period': start, 'account_code': '', 'rule_ids': [],
            'sources': [{
                'source_type': 'business_fact', 'source_id': '',
                'verification': 'system_query', 'amount': format_amount(opening_amount),
                'period': start, 'note': '期初余额',
            }],
            'note': '期初余额不是本期流水',
        })
    if codes:
        components.extend(_cf_flow_components(db, account_id, generated, codes))
    return components


def _opening_component(snapshot, key: str, label: str):
    opening = snapshot.opening_balance
    amount = _d(getattr(opening, key, 0)) if opening else Decimal('0')
    if amount == 0:
        return None
    return {
        'label': label, 'amount': format_amount(amount),
        'period': str(opening.date_l1) if opening else None,
        'account_code': '', 'rule_ids': [],
        'sources': [{'source_type': 'business_fact', 'source_id': str(opening.id),
                     'verification': 'system_query', 'amount': format_amount(amount),
                     'period': str(opening.date_l1), 'note': '期初余额'}],
        'note': '期初余额，无凭证来源',
    }


def _stock_components(snapshot):
    aggregates = {}
    for move in snapshot.stock_moves():
        quantity, value = aggregates.get(move.product_id, (Decimal('0'), Decimal('0')))
        delta = _d(move.quantity_l1)
        quantity += delta
        value += abs(_d(move.total_cost_l2)) * (Decimal('1') if delta > 0 else Decimal('-1'))
        aggregates[move.product_id] = (quantity, value)
    components = []
    for product_id, (quantity, value) in aggregates.items():
        if quantity <= 0 or value == 0:
            continue
        components.append({
            'label': f'库存商品 #{product_id}', 'amount': format_amount(value),
            'period': None, 'account_code': INVENTORY_GOODS, 'rule_ids': [],
            'sources': [{'source_type': 'business_fact', 'source_id': str(product_id),
                         'verification': 'system_query', 'amount': format_amount(value),
                         'period': None, 'note': '库存流水按商品汇总'}],
            'note': '无正式库存科目凭证时的库存流水来源',
        })
    return components


def _components_other_payable(db: Session, sn: LedgerSnapshot):
    _value, ids = sn.trace_crd(OTHER_PAYABLES)
    return _group_components(db, ids, 'credit', group_by_source=True)


def _components_inventory(db: Session, sn: LedgerSnapshot):
    ids = []
    for code in (RAW_MATERIALS, INVENTORY_GOODS, '1402', '1411'):
        _dbt, _crd, line_ids = sn.trace_cum_dc(code)
        ids.extend(line_ids)
    if ids:
        return _group_components(db, ids, 'debit')
    return _stock_components(sn)


def _components_tax_payable(db: Session, sn: LedgerSnapshot):
    components = []
    vat_credit = Decimal('0')
    vat_debit = Decimal('0')
    vat_ids = []
    for code in (VAT_OUTPUT, VAT_SMALL_SCALE, VAT_UNPAID):
        d, c, ids = sn.trace_cum_dc(code)
        vat_credit += c - d
        vat_ids.extend(ids)
    for code in (VAT_INPUT, VAT_UNPAID_TRANSFER):
        d, c, ids = sn.trace_cum_dc(code)
        vat_debit += d - c
        vat_ids.extend(ids)
    if vat_credit - vat_debit != 0:
        components.extend(_group_components(db, vat_ids, 'credit'))
    surcharge_ids = []
    for code in (CITY_CONSTRUCTION_TAX_PAYABLE, EDUCATION_SURCHARGE_PAYABLE, LOCAL_EDUCATION_SURCHARGE_PAYABLE, CONSUMPTION_TAX_PAYABLE, RESOURCE_TAX_PAYABLE, LAND_VALUE_ADDED_TAX_PAYABLE,
                 PROPERTY_TAX_PAYABLE, URBAN_LAND_USE_TAX_PAYABLE, VEHICLE_AND_VESSEL_TAX_PAYABLE, STAMP_DUTY_PAYABLE, ENVIRONMENTAL_PROTECTION_TAX_PAYABLE):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        surcharge_ids.extend(ids)
    components.extend(_group_components(db, surcharge_ids, 'credit'))
    for code in (INCOME_TAX_PAYABLE, IIT_PAYABLE):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        components.extend(_group_components(db, ids, 'credit'))
    return components


def _components_pl(db: Session, sn: LedgerSnapshot):
    """未月结时当期净利润的组成项：收入取贷方，成本费用取借方并转负。"""
    components = []
    revenue_ids = []
    for code in (MAIN_BUSINESS_INCOME, OTHER_BUSINESS_INCOME, NON_OPERATING_INCOME, ASSET_DISPOSAL_GAINS):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        revenue_ids.extend(ids)
    components.extend(_group_components(db, revenue_ids, 'credit'))
    expense_ids = []
    for code in (MAIN_BUSINESS_COST, TAXES_AND_SURCHARGES_EXPENSE, ADMINISTRATIVE_EXPENSES, SELLING_EXPENSES, FINANCIAL_EXPENSES, INCOME_TAX_EXPENSE, NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE):
        if code == TAXES_AND_SURCHARGES_EXPENSE:
            _dbt, _crd, ids = sn.trace_cum_dc_prefix(code)
        else:
            _dbt, _crd, ids = sn.trace_cum_dc(code)
        expense_ids.extend(ids)
    for item in _group_components(db, expense_ids, 'debit'):
        item = dict(item)
        item['amount'] = format_amount(-_d(item['amount']))
        for source in item['sources']:
            source['amount'] = format_amount(-_d(source['amount']))
        components.append(item)
    return components


def _components_retained(db: Session, sn: LedgerSnapshot):
    components = []
    opening = _opening_component(sn, 'retained_earnings_l1', '期初留存收益')
    if opening:
        components.append(opening)
    current_year_ids = []
    current_year_profit = Decimal('0')
    for code in (PROFIT_FOR_YEAR, PROFIT_DISTRIBUTION, RETAINED_EARNINGS):
        d, c, ids = sn.trace_cum_dc(code)
        current_year_profit += c - d
        current_year_ids.extend(ids)
    components.extend(_group_components(db, current_year_ids, 'credit'))
    if current_year_profit == 0:
        components.extend(_components_pl(db, sn))
    return components


def _components_income_tax_expense(db: Session, sn: LedgerSnapshot, start, end):
    _dbt, _crd, ids = sn.trace_pnl_dc(INCOME_TAX_EXPENSE, start, end)
    return _group_components(db, ids, 'debit', group_by_source=True)


def _account_move_source(line) -> dict:
    period = str(line.move_date)[:10] if line.move_date else None
    return {
        'source_type': 'account_move', 'source_id': str(line.move_id),
        'verification': 'system_query', 'amount': format_amount(line.amount),
        'period': period, 'note': line.move_name,
    }


def _components_non_operating(db: Session, sn: LedgerSnapshot, start, end) -> list[dict]:
    """第 24 行：6701/6711 借-贷净额，冲红行以负数保留在组成项里。"""
    classification = classify_non_operating_expense(
        db, sn.ledger, sn._account_id, start, end)
    groups = {}
    for line in classification.lines:
        label = '营业外支出—税收滞纳金' if line.code == TAX_LATE_FEE_EXPENSE else '营业外支出—其他'
        group = groups.setdefault(line.code, {
            'label': label, 'account_code': line.code, 'amount': Decimal('0'),
            'sources': [], 'dates': [],
        })
        group['amount'] += line.amount
        group['dates'].append(str(line.move_date)[:10] if line.move_date else None)
        group['sources'].append(_account_move_source(line))
    components = []
    for group in groups.values():
        if not group['sources']:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max((item for item in group['dates'] if item), default=None),
            'account_code': group['account_code'], 'rule_ids': [],
            'sources': group['sources'], 'note': '',
        })
    return components


def _components_tax_late_fee(db: Session, sn: LedgerSnapshot, start, end) -> list[dict]:
    """第 29 行：按个人垫付单/来源分组，保留凭证和业务单据双层来源。

    净额为零的冲红对也会保留组成项，避免“金额为零就看不到来源”。
    """
    classification = classify_non_operating_expense(
        db, sn.ledger, sn._account_id, start, end)
    groups = {}
    for line in classification.lines:
        if line.code != TAX_LATE_FEE_EXPENSE:
            continue
        if line.advance_id:
            key = ('advance', line.advance_id)
            label = f'个人垫付 {line.advance_no}（{line.advancer_name}）'
        elif line.classification == CLASSIFIED_LATE_FEE:
            key = ('source', line.source_model, line.source_id)
            label = f'凭证来源 {line.source_model}'
        else:
            key = ('unclassified',)
            label = '税收滞纳金来源待确认'
        group = groups.setdefault(key, {
            'label': label, 'amount': Decimal('0'), 'sources': [], 'dates': [],
            'note': '',
        })
        group['amount'] += line.amount
        group['dates'].append(str(line.move_date)[:10] if line.move_date else None)
        group['sources'].append(_account_move_source(line))
        if line.advance_id:
            group['sources'].append({
                'source_type': EntityType.PERSONAL_ADVANCE.value, 'source_id': str(line.advance_id),
                'verification': 'system_query', 'amount': format_amount(line.amount),
                'period': str(line.move_date)[:10] if line.move_date else None,
                'note': f'{line.advance_no} {line.advancer_name}：{line.advance_description}',
            })
        if line.classification == UNCLASSIFIED:
            group['note'] = line.reason
    components = []
    for group in groups.values():
        if not group['sources']:
            continue
        components.append({
            'label': group['label'], 'amount': format_amount(group['amount']),
            'period': max((item for item in group['dates'] if item), default=None),
            'account_code': TAX_LATE_FEE_EXPENSE, 'rule_ids': [],
            'sources': group['sources'], 'note': group['note'],
        })
    return components


def _components_for(db: Session, report: dict, sn: LedgerSnapshot, statement: str,
                    row: dict, column: str, start, end, row_amount=None, *,
                    account_id: int | None = None):
    line_no = row.get('line_no')
    if statement == 'balance_sheet':
        if line_no == 39:
            return _components_other_payable(db, sn)
        if line_no == 9:
            components = _components_inventory(db, sn)
            opening = _opening_component(sn, 'inventory_value_l1', '期初存货')
            if opening and not components:
                components.append(opening)
            return components
        if line_no == 36:
            return _components_tax_payable(db, sn)
        if line_no == 51:
            return _components_retained(db, sn)
        return _components_balance_sheet(db, sn, statement, line_no, column)
    if statement == 'income_statement':
        if line_no == 24:
            return _components_non_operating(db, sn, start, end)
        if line_no == 29:
            return _components_tax_late_fee(db, sn, start, end)
        if line_no == 31:
            return _components_income_tax_expense(db, sn, start, end)
        return _components_income_statement(db, sn, statement, line_no, row, column,
                                            start, end, row_amount)
    if statement == 'cash_flow_statement':
        return _components_cash_flow(db, account_id or sn._account_id, report, row, column)
    return []


def _warnings_for(db: Session, account_id: int, anchor: str, line_code: str, column: str,
                  version=None):
    """警告按属期锚点归属；version_id 只是保存时点，不改变同一行看到的警告集合。"""
    rows = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.row_code == line_code,
        ReportWarning.column_code.in_((column, '')),
        ReportWarning.anchor_key == anchor,
    ).order_by(ReportWarning.id).all()
    return serialize_warnings(db, account_id, rows)


def _drafts_for(db: Session, account_id: int, anchor: str, statement: str, line_code: str,
                version=None):
    line_no = line_code.split('-')[-1]
    query = db.query(ReportExplanationDraft).filter(
        ReportExplanationDraft.account_id == account_id,
        ReportExplanationDraft.anchor_key == anchor,
        ReportExplanationDraft.target_key.in_(
            (f'{statement}:{line_code}', f'{statement}:{line_no}', line_code)),
    )
    query = (query.filter(ReportExplanationDraft.version_id == version.id) if version is not None
             else query.filter(ReportExplanationDraft.version_id.is_(None)))
    return [serialize_explanation(db, row) for row in query.order_by(ReportExplanationDraft.id).all()]


ROW_SOURCE_TARGET_TYPES = ('report_line', 'trace_line')


def _row_source_links(db: Session, account_id: int, statement: str, line_code: str) -> list[dict]:
    """读取报表行级来源链接；没有来源时返回空列表，不伪造。"""
    line_no = line_code.split('-')[-1]
    rows = db.query(ReportSourceLink).filter(
        ReportSourceLink.account_id == account_id,
        ReportSourceLink.target_type.in_(ROW_SOURCE_TARGET_TYPES),
        ReportSourceLink.target_key.in_(
            (f'{statement}:{line_code}', f'{statement}:{line_no}', line_code)),
    ).order_by(ReportSourceLink.id).all()
    return [serialize_source_link(row) for row in rows]


def _trace_source_summary(components: list[dict], source_links: list[dict]) -> str:
    """抽屉默认摘要的一行来源；只复述已有来源，不推断缺失项。"""
    if source_links:
        first = source_links[0]
        note = ' '.join(str(first.get('note') or first.get('source_type') or '来源').split())
        suffix = f' 等 {len(source_links)} 条' if len(source_links) > 1 else ''
        return f'行级来源：{note}{suffix}'
    if not components:
        return '无逐笔来源'
    first = components[0]
    text = f"{first.get('label') or '组成项'} {first.get('amount')}"
    sources = first.get('sources') or []
    if sources:
        note = ' '.join(str(sources[0].get('note') or sources[0].get('source_type') or '').split())
        if note:
            text += f'（{note}）'
    if len(components) > 1:
        text += f' 等 {len(components)} 项'
    return text


def _previous_period(report_type: str, period_start: str) -> tuple[str, str]:
    """同类型前一期间：月报→上月，季报→上季度，年报→上一年。"""
    start = date.fromisoformat(period_start)
    if report_type == 'monthly':
        prior_end = start - timedelta(days=1)
        return prior_end.replace(day=1).isoformat(), prior_end.isoformat()
    if report_type == 'quarterly':
        prior_end = start - timedelta(days=1)
        prior_start = quarter_start_of_date(prior_end)
        return prior_start.isoformat(), prior_end.isoformat()
    return date(start.year - 1, 1, 1).isoformat(), date(start.year - 1, 12, 31).isoformat()


def _saved_version_for_period(db: Session, account_id: int, report_type: str,
                              period_start: str, period_end: str):
    """同账本、同类型、同属期的最新保存版本；没有时保持 None。"""
    return db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.report_type == report_type,
        ReportVersion.period_start == period_start,
        ReportVersion.period_end == period_end,
    ).order_by(ReportVersion.id.desc()).first()


def _change_direction(change) -> str:
    if change is None:
        return 'unknown'
    return 'increase' if change > 0 else 'decrease' if change < 0 else 'unchanged'


def _component_key(component: dict) -> tuple:
    return (str(component.get('account_code') or ''), str(component.get('label') or ''))


def _component_side_amount(component, components: list[dict], side_total):
    """读取一侧组成项金额；只有“该侧没有组成项且总额明确为0”才按 0 处理。"""
    if component and component.get('amount') is not None:
        return _d(str(component['amount']))
    if not components and side_total is not None and side_total == 0:
        return Decimal('0')
    return None


def _component_change_rows(current: list[dict], prior: list[dict], current_total,
                           prior_total) -> list[dict]:
    """按科目+名称对齐两侧组成项；未列示且总额非0时保持 None，不把未知当作 0。"""
    current_map = {_component_key(item): item for item in current or []}
    prior_map = {_component_key(item): item for item in prior or []}
    rows = []
    for key in sorted(set(current_map) | set(prior_map)):
        now, old = current_map.get(key), prior_map.get(key)
        item = now or old
        now_amount = _component_side_amount(now, current or [], current_total)
        old_amount = _component_side_amount(old, prior or [], prior_total)
        change = ((now_amount - old_amount).quantize(Q2)
                  if now_amount is not None and old_amount is not None else None)
        rows.append({
            'label': item.get('label') or '',
            'account_code': item.get('account_code') or '',
            'current_amount': format_amount(now_amount),
            'prior_amount': format_amount(old_amount),
            'change_amount': format_amount(change),
        })
    return rows


def _component_attribution(changes: list[dict], change_amount) -> dict:
    """组成项变化只做加总核对，不把未知当 0，也不自动生成业务结论。"""
    if not changes:
        return {
            'component_change_total': None,
            'unexplained_change': None,
            'attribution_status': 'pending',
            'attribution_note': '变化归因待补充：本行没有逐笔组成项，无法说明变化由哪些业务造成。',
        }
    missing = [item for item in changes if item['change_amount'] is None]
    if missing:
        return {
            'component_change_total': None,
            'unexplained_change': None,
            'attribution_status': 'pending',
            'attribution_note': f'变化归因待补充：{len(missing)} 个组成项只有一侧金额，不能当作 0。',
        }
    total = sum((_d(item['change_amount']) for item in changes), Decimal('0')).quantize(Q2)
    if change_amount is None:
        return {
            'component_change_total': format_amount(total),
            'unexplained_change': None,
            'attribution_status': 'available',
            'attribution_note': '组成项变化已列出；本行对比金额未知，未解释变化不能计算，不当作 0。',
        }
    unexplained = (change_amount - total).quantize(Q2)
    return {
        'component_change_total': format_amount(total),
        'unexplained_change': format_amount(unexplained),
        'attribution_status': 'available',
        'attribution_note': ('组成项变化与总额变化一致。' if unexplained == 0 else
                             '组成项变化已列出；未解释变化单列，不自动凑平。'),
    }


def _column_components(db: Session, account_id: int, report: dict, statement: str,
                       row: dict, column: str) -> list[dict]:
    """按指定列（年初/期末）重新计算组成项；与下钻口径共用同一快照规则。"""
    start, end, opening_at = _trace_periods(report, statement, column)
    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                        period_end=end, opening_at=opening_at)
    return _components_for(db, report, sn, statement, row, column, start, end,
                           _amount(row, column), account_id=account_id)


def _historical_comparisons(db: Session, account_id: int, version, live_report, statement: str,
                            line_no, column: str, baseline=None):
    """历史报表原件核对值的三列对照；差异只作历史衔接，不进入本期利润。"""
    if version is None:
        return [], None
    evidence_rows = db.query(ReportEvidence).filter(
        ReportEvidence.account_id == account_id,
        ReportEvidence.version_id == version.id,
        ReportEvidence.kind == 'historical_report',
    ).order_by(ReportEvidence.id).all()
    if not evidence_rows:
        return [], None
    if live_report is None:
        live_report = current_report(db, account_id, version.report_type,
                                     version.reference_date)
    rows = []
    for evidence in evidence_rows:
        review = db.query(ReportEvidenceReview).filter(
            ReportEvidenceReview.account_id == account_id,
            ReportEvidenceReview.evidence_id == evidence.id,
        ).order_by(ReportEvidenceReview.revision.desc()).first()
        if review is None:
            continue
        for item in review_history_rows(version.snapshot, live_report, review.payload or {}):
            if (item.get('statement') != statement or item.get('line_no') != line_no
                    or item.get('column') != column):
                continue
            rows.append({
                'evidence_id': evidence.id,
                'filename': evidence.filename,
                'revision': review.revision,
                **item,
                'effect': '历史报表原件只用于衔接核对；差异作为历史衔接差异保留，'
                          '不进入本期利润，不自动改账。',
            })
    if not rows:
        return [], None
    note = ('历史报表原件只用于衔接核对；external 与 saved/current 的差异是历史衔接差异，'
            '不进入本期利润，不自动改账。')
    if baseline and baseline.get('baseline_decision_id'):
        note += f"已有基准决定 #{baseline['baseline_decision_id']} 保留该差异。"
    return rows, note


def _comparison_base(report: dict, statement: str) -> dict:
    return {
        'current_period': f"{report['period_start']}~{report['period_end']}",
        'current_label': '期末' if statement == 'balance_sheet' else '本期',
        'prior_label': '年初' if statement == 'balance_sheet' else '上期',
        'readonly': True,
        'note': '变化解释只读：不改变金额，也不自动生成结论。',
    }


def _comparison_for(db: Session, account_id: int, report: dict, version, statement: str,
                    row: dict, column: str, components: list[dict], baseline=None) -> dict:
    """期末 vs 年初（资产负债表）或本期 vs 同类型前一期间（利润表/现金流量表）。"""
    if column == 'prior_amount':
        return {
            'available': False,
            'reason': '上年列不与本期/上期比较；请下钻本期或本年累计列查看变化。',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        }
    report_type = report.get('report_type') or 'monthly'
    current_components = components
    prior_components = []
    if statement == 'balance_sheet':
        current_amount = _amount(row, 'end_amount')
        prior_amount = _amount(row, 'start_amount')
        prior_period = (report.get('periods') or {}).get('year_start')
        basis, basis_label = 'year_start', '期末 vs 年初'
        prior_source, prior_source_label, prior_version_id = (
            'report_snapshot', '报表年初列', None)
        if components:
            if column == 'start_amount':
                prior_components = components
                current_components = _column_components(
                    db, account_id, report, statement, row, 'end_amount')
            else:
                prior_components = _column_components(
                    db, account_id, report, statement, row, 'start_amount')
    else:
        current_amount = _amount(row, column)
        prior_start, prior_end = _previous_period(report_type, report['period_start'])
        saved = _saved_version_for_period(db, account_id, report_type, prior_start, prior_end)
        if saved is not None:
            prior_report = saved.snapshot
            prior_source, prior_source_label, prior_version_id = (
                'saved_version', '保存版本', saved.id)
        else:
            prior_report = current_report(db, account_id, report_type, prior_end)
            prior_source, prior_source_label, prior_version_id = (
                'recalculated', '实时重算', None)
        prior_row = _find_row(prior_report, statement, row.get('line_no'))
        prior_amount = _amount(prior_row, column)
        prior_period = f'{prior_start}~{prior_end}'
        basis, basis_label = 'prior_period', '本期 vs 上期'
        if components:
            p_start, p_end, p_opening = _trace_periods(prior_report, statement, column)
            sn = LedgerSnapshot(db, account_id, bs_cutoff=p_end, period_start=p_start,
                                period_end=p_end, opening_at=p_opening)
            prior_components = _components_for(
                db, prior_report, sn, statement, prior_row, column, p_start, p_end,
                prior_amount, account_id=account_id)

    change = ((current_amount - prior_amount).quantize(Q2)
              if current_amount is not None and prior_amount is not None else None)
    changes = _component_change_rows(current_components or [], prior_components or [],
                                     current_amount, prior_amount)
    evidence_version = version
    if evidence_version is None:
        evidence_version = _saved_version_for_period(
            db, account_id, report_type, report['period_start'], report['period_end'])
    historical, historical_note = _historical_comparisons(
        db, account_id, evidence_version, report if version is None else None,
        statement, row.get('line_no'), column, baseline,
    )
    comparison = {
        **_comparison_base(report, statement),
        'available': True,
        'basis': basis,
        'basis_label': basis_label,
        'prior_period': prior_period,
        'current_amount': format_amount(current_amount),
        'prior_amount': format_amount(prior_amount),
        'change_amount': format_amount(change),
        'change_direction': _change_direction(change),
        'prior_source': prior_source,
        'prior_source_label': prior_source_label,
        'prior_version_id': prior_version_id,
        'component_changes': changes,
        **_component_attribution(changes, change),
        'historical': historical,
        'historical_note': historical_note,
    }
    if statement == 'balance_sheet' and column == 'start_amount':
        comparison['note'] = '本区块按本行期末与年初列对比，与当前查看的年初列无关；变化解释只读。'
    return comparison


def _baseline_diff(db: Session, account_id: int, period_end: str, statement: str,
                   line_code: str, version=None):
    query = db.query(ReportBaselineDecision).filter(
        ReportBaselineDecision.account_id == account_id,
        ReportBaselineDecision.period == period_end,
        ReportBaselineDecision.scope.in_((statement, 'all')),
    )
    if version is not None:
        # 旧报表仍按它当时绑定的基准版本解释，不被新修订静默覆盖。
        query = query.filter(ReportBaselineDecision.baseline_version_id == version.id)
    else:
        query = query.filter(ReportBaselineDecision.status.in_(('active', 'superseded')))
    rows = query.order_by(ReportBaselineDecision.revision.desc()).all()
    for row in rows:
        for item in row.difference_items or []:
            if item.get('line_code') == line_code or str(item.get('line_no')) == line_code.split('-')[-1]:
                return {'baseline_decision_id': row.id, **item}
    return None


def _unknowns(report: dict, row: dict, difference, row_amount=None):
    issues = []
    name = str(row.get('name') or '')
    if row_amount is None:
        issues.append({'code': 'amount_unknown', 'item': name, 'amount': None,
                       'message': '报表行金额未知，不能当作0解释'})
    for issue in (report.get('precheck') or {}).get('issues', []):
        item = str(issue.get('item') or '')
        if name and (name in item or item in name):
            issues.append(issue)
    if difference is not None and difference != 0:
        issues.append({'code': 'unexplained_balance', 'item': name,
                       'amount': format_amount(difference),
                       'message': '组成项与报表金额仍有差额，需核对未解释来源，不能自动凑平'})
    return issues


def _conflict_rule(code, details: str) -> dict:
    """规则元数据不可解析时的降级提示，不阻断金额下钻。"""
    title = ('规则版本冲突' if code == ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT
             else '规则来源冲突')
    return {
        'id': 'RULE-CONFLICT', 'title': title,
        'source': details, 'source_clause': '',
        'effective_period': '', 'status': 'conflict',
        'gap_reason': details, 'conditions': {}, 'targets': [],
    }


def rules_for_trace(db: Session, rule_ids, as_of=None, account_id=None) -> list[dict]:
    """下钻用规则元数据；来源/版本冲突降级为一行提示，不阻断金额下钻。"""
    try:
        return describe_rule_refs(db, rule_ids, as_of=as_of, account_id=account_id)
    except BusinessError as exc:
        if exc.code not in (ErrorCode.KNOWLEDGE_RULE_SOURCE_CONFLICT,
                            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT):
            raise
        return [_conflict_rule(exc.code, exc.data.get('details', '') or exc.message)]


def _account_target_keys(code: str) -> list[str]:
    """科目目标键：先精确科目，再逐级上溯到上级科目（640302 → 640301 → 6403）。"""
    text = str(code or '').strip()
    keys = [text] if text else []
    while len(text) > 4:
        text = text[:-2]
        keys.append(text)
    return keys


def _target_rule_ids(records, target_type: str, target_key: str, *, as_of,
                     account_id) -> list[str]:
    """用现有 resolver 取目标期末有效版本，只返回 rule_id。"""
    return [record.rule.rule_id for record in resolve_target(
        records, target_type, target_key, as_of=as_of, account_id=account_id,
    )]


def _gap_reasons(db: Session, target_type: str, keys) -> dict[str, str]:
    """批量读取显式缺口的说明，避免逐项查询。"""
    wanted = [key for key in dict.fromkeys(keys) if key]
    if not wanted:
        return {}
    rows = db.query(KnowledgeRuleGap).filter(
        KnowledgeRuleGap.target_type == target_type,
        KnowledgeRuleGap.target_key.in_(wanted),
    ).order_by(KnowledgeRuleGap.id).all()
    reasons = {}
    for row in rows:
        reasons.setdefault(row.target_key, row.reason)
    return reasons


def _component_gap_reason(code: str, reasons: dict[str, str]) -> str:
    for key in _account_target_keys(code):
        if reasons.get(key):
            return reasons[key]
    return '知识库没有该科目的生效规则'


def _rules_for_components(db: Session, components: list[dict], statement: str,
                          line_no, *, as_of: str, account_id: int) -> dict:
    """按报表行/科目/税种目标解析当前有效规则编号，并回填每个组成项。

    只引用 rule_id，不复制规则正文；目标期末没有生效版本时不虚构规则。
    返回规则编号、税种规则编号和缺口说明，供抽屉显示“规则待补充”的依据。
    """
    records = load_records(db)
    cache: dict[tuple[str, str], list[str]] = {}

    def ids_for(target_type: str, target_key: str) -> list[str]:
        key = (target_type, target_key)
        if key not in cache:
            cache[key] = _target_rule_ids(records, target_type, target_key,
                                          as_of=as_of, account_id=account_id)
        return cache[key]

    line_key = f'{statement}:{line_no}'
    rule_ids = set(ids_for('report_line', line_key))
    tax_types = set(LINE_TAX_TYPES.get((statement, line_no), ()))
    account_codes = []
    account_ids: dict[str, set[str]] = {}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        if not code or code in account_ids:
            continue
        account_codes.append(code)
        account_ids[code] = {
            rule_id for key in _account_target_keys(code)
            for rule_id in ids_for('account', key)
        }
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        if tax_type:
            tax_types.add(tax_type)
    tax_ids = {tax_type: set(ids_for('tax_type', tax_type)) for tax_type in tax_types}
    all_tax_ids = {rule_id for ids in tax_ids.values() for rule_id in ids}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        ids = set(account_ids.get(code, ()))
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        component_tax_ids = set(tax_ids.get(tax_type, ()))
        ids.update(component_tax_ids)
        item['rule_ids'] = sorted(ids)
        item['tax_rule_ids'] = sorted(component_tax_ids)
        rule_ids.update(ids)
    rule_ids.update(all_tax_ids)

    account_gap_keys = [key for code in account_codes for key in _account_target_keys(code)]
    account_gaps = _gap_reasons(db, 'account', account_gap_keys)
    for item in components:
        if not item.get('rule_ids'):
            item['gap_reason'] = _component_gap_reason(
                str(item.get('account_code') or '').strip(), account_gaps)

    line_gap = _gap_reasons(db, 'report_line', [line_key]).get(line_key, '')
    return {'rule_ids': sorted(rule_ids), 'tax_rule_ids': sorted(all_tax_ids),
            'line_gap_reason': line_gap}


def _line_no_from_code(line) -> int | None:
    try:
        return int(str(line).rsplit('-', 1)[-1])
    except (TypeError, ValueError):
        return None


def _synthetic_warning_for(db: Session, account_id: int, *, statement: str, line: str,
                           column: str | None, version_id: int | None,
                           anchor: str | None):
    line_code = _line_code(statement, 0)
    if str(line).upper() not in (line_code.upper(), '0'):
        return None
    query = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.row_code == line_code,
    )
    if column:
        query = query.filter(ReportWarning.column_code.in_((column, '')))
    if anchor:
        query = query.filter(ReportWarning.anchor_key == anchor)
    elif version_id is not None:
        query = query.filter(ReportWarning.version_id == version_id)
    rows = query.order_by(ReportWarning.id).all()
    if not rows:
        return None
    if len(rows) > 1:
        raise BusinessError(
            code=ErrorCode.REPORT_TRACE_INVALID,
            data={'details': f'虚拟行 {line_code} 对应多条警告，请从警告工作台指定 warning_id'},
        )
    return rows[0]


def build_number_trace(db: Session, account_id: int, *, statement: str, line: str,
                       column: str | None = None, version_id: int | None = None,
                       anchor: str | None = None, warning_id: int | None = None) -> dict:
    if statement not in STATEMENTS:
        raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                            data={'details': f'不支持的报表：{statement}'})
    if warning_id is not None:
        warning = load_warning(db, account_id, warning_id)
        if _line_no_from_code(line) == 0:
            expected = _line_code(statement, 0)
            if str(warning.row_code).upper() != expected.upper():
                raise BusinessError(
                    code=ErrorCode.REPORT_TRACE_INVALID,
                    data={'details': f'警告行次与下钻行次不一致：{warning.row_code}/{expected}'},
                )
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column)
    elif _line_no_from_code(line) == 0:
        warning = _synthetic_warning_for(
            db, account_id, statement=statement, line=line, column=column,
            version_id=version_id, anchor=anchor,
        )
        if warning is not None:
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column)
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor,
    )
    row = _find_row(report, statement, line)
    column = column or DEFAULT_COLUMN[statement]
    row_amount = _amount(row, column)
    line_code = _line_code(statement, row.get('line_no'))

    period_start = report['period_start']
    period_end = report['period_end']
    start, end, opening_at = _trace_periods(report, statement, column)

    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                        period_end=end, opening_at=opening_at)
    components = _components_for(db, report, sn, statement, row, column, start, end,
                                 row_amount, account_id=account_id)
    component_total = sum((_d(item['amount']) for item in components if item.get('amount') is not None), Decimal('0'))
    difference = None if row_amount is None else (row_amount - component_total).quantize(Q2)
    warnings = _warnings_for(db, account_id, resolved_anchor, line_code, column, version=version)
    drafts = _drafts_for(db, account_id, resolved_anchor, statement, line_code, version=version)
    baseline = _baseline_diff(db, account_id, period_end, statement, line_code, version=version)
    draft_rule_ids = {rule for draft in drafts for rule in (draft.get('rule_ids') or [])}
    rule_meta = {'tax_rule_ids': [], 'line_gap_reason': ''}
    try:
        rule_meta = _rules_for_components(
            db, components, statement, row.get('line_no'),
            as_of=period_end, account_id=account_id,
        )
        rule_ids = set(rule_meta['rule_ids']) | draft_rule_ids
        rules = rules_for_trace(db, sorted(rule_ids), as_of=period_end, account_id=account_id)
    except RuleVersionConflict:
        logger.exception('报表行规则版本冲突 statement=%s line=%s', statement, line)
        rules = [_conflict_rule(
            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
            '规则版本冲突，需人工核对规则生效期；金额下钻不受影响')]
    pending_gap = rule_meta.get('line_gap_reason') or '知识库没有该报表行的生效规则'
    for rule in rules:
        if rule.get('id') == 'RULE-PENDING':
            rule['gap_reason'] = rule.get('gap_reason') or pending_gap
    account_type = str(getattr(db.get(models.Account, account_id), 'type', '') or '')
    attach_case_judgements(rules, CaseContext(
        statement=statement,
        line_no=row.get('line_no'),
        column=column,
        amount=row_amount,
        components=tuple(components),
        report=report,
        snapshot=sn,
        start=start,
        end=end,
        account_type=account_type,
    ))
    unknowns = _unknowns(report, row, difference, row_amount)
    keys = _row_data_keys(statement, row.get('line_no'))
    if not components:
        unknowns.insert(0, {
            'code': 'no_data_keys' if not keys else 'no_components',
            'item': row.get('name'), 'amount': None,
            'message': ('该报表行没有取数键，系统无法拆出逐笔组成项；金额不能当作0解释'
                        if not keys else
                        '该报表行有取数键，但本期没有可列示的逐笔组成项；空白或0不代表已经核对'),
        })
    coverage = resolve_coverage_status(row_amount, components, difference)
    source_links = _row_source_links(db, account_id, statement, line_code)
    source_summary = _trace_source_summary(components, source_links)
    formula = ' + '.join(
        f"{item['label']} {item['amount']}" for item in components
    ) if components else str(row.get('name') or '')
    try:
        comparison = _comparison_for(db, account_id, report, version, statement, row,
                                     column, components, baseline)
    except BusinessError as exc:
        # 变化解释是只读附加信息，不能阻断金额与组成项下钻。
        comparison = {
            'available': False,
            'reason': f'变化解释暂不可用：{exc.message}',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        }

    return {
        'amount': format_amount(row_amount),
        'unit': '元',
        'period': f'{period_start}~{period_end}',
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line': {'code': line_code, 'label': row.get('name'), 'row': row.get('line_no')},
        'column': column,
        'formula': formula,
        'components': components,
        'difference': {'amount': format_amount(difference), 'reason': None if difference in (None, 0)
                       else ('没有逐笔组成项，整行金额保留为未解释来源' if not components
                             else '组成项与报表金额差额，保留为未解释来源')},
        'unexplained_balance': format_amount(difference),
        'unknowns': unknowns,
        'rules': rules,
        'tax_rule_ids': rule_meta.get('tax_rule_ids', []),
        'source_summary': source_summary,
        'source_links': source_links,
        'comparison': comparison,
        'baseline_diff': baseline,
        'warnings': warnings,
        'explanation_drafts': drafts,
        'status': coverage,
        'coverage_status': coverage,
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'report_fingerprint': fingerprint,
    }


def _synthetic_components(db: Session, warning: ReportWarning) -> list[dict]:
    if warning.check_code != 'missing_depreciation':
        return []
    from services.business_readiness import missing_depreciation
    try:
        as_of = datetime.strptime(warning.period_end, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return []
    label = str(warning.field_label or '').strip()
    rows = [
        row for row in missing_depreciation(db, warning.account_id, as_of)
        if not label or row.get('asset_name') == label
    ]
    return [{
        'label': f"{row.get('asset_name') or label or '固定资产'} 缺折旧",
        'amount': '待确认',
        'period': '、'.join(row.get('periods') or []),
        'account_code': ACCUMULATED_DEPRECIATION,
        'rule_ids': ['ACC-GL-1602'],
        'tax_rule_ids': [],
        'gap_reason': '',
        'sources': [],
        'note': '该资产存在未计提折旧月份，需按正式计提入口处理',
    } for row in rows]


def build_warning_trace(db: Session, account_id: int, *, warning: ReportWarning,
                        statement: str, column: str | None = None) -> dict:
    """虚拟警告行的下钻：只展示警告来源，不查询不存在的报表第 0 行。"""
    if warning.version_id is not None:
        report, version, resolved_anchor, fingerprint = resolve_report_target(
            db, account_id, version_id=warning.version_id)
    else:
        report, version, resolved_anchor, fingerprint = resolve_report_target(
            db, account_id, anchor=warning.anchor_key)
    column = column or warning.column_code or DEFAULT_COLUMN[statement]
    period_start = warning.period_start or report.get('period_start')
    period_end = warning.period_end or report.get('period_end')
    components = _synthetic_components(db, warning)
    warnings = serialize_warnings(db, account_id, [warning])
    drafts = _drafts_for(db, account_id, resolved_anchor, statement,
                         warning.row_code, version=version)
    rule_ids = ['ACC-GL-1602'] if warning.check_code == 'missing_depreciation' else []
    rules = rules_for_trace(db, rule_ids, as_of=period_end, account_id=account_id)
    check_label = warning_check_label(warning.check_code)
    source_text = warning.source_text or '无原文'
    unknowns = [{
        'code': 'synthetic_warning',
        'item': warning.field_label or warning.row_code,
        'amount': None,
        'message': (f'内部校验“{check_label}”：{source_text}；'
                    '该警告不是报表行，不能按报表行拆金额或当作0。'),
    }]
    return {
        'amount': None,
        'unit': warning.unit or '元',
        'period': f'{period_start}~{period_end}',
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line': {'code': warning.row_code,
                 'label': warning.field_label or warning.row_code, 'row': 0},
        'column': column,
        'formula': source_text,
        'components': components,
        'difference': {'amount': None, 'reason': '该警告不是报表行，没有报表金额可对差额'},
        'unexplained_balance': None,
        'unknowns': unknowns,
        'rules': rules,
        'tax_rule_ids': [],
        'source_summary': source_text,
        'source_links': [],
        'comparison': {
            'available': False,
            'reason': '该警告来自内部校验，不是报表行，没有上期/年初报表行可对比',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        },
        'baseline_diff': None,
        'warnings': warnings,
        'explanation_drafts': drafts,
        'status': 'unknown',
        'coverage_status': 'unknown',
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'report_fingerprint': fingerprint,
        'synthetic_warning': True,
    }


class ReportTraceService:
    """网页、报表页和 Agent 共用的数字下钻入口。"""

    @staticmethod
    def trace(db: Session, account_id: int, **kwargs) -> dict:
        return build_number_trace(db, account_id, **kwargs)
