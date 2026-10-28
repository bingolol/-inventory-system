"""NumberTrace 数字下钻服务：金额只取报表快照，组成项与来源回查总账。"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from crud.finance._snapshot import LedgerSnapshot
from errors import BusinessError, ErrorCode
from knowledge.resolver import RuleVersionConflict, load_records, resolve_target
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from models_reporting import ReportBaselineDecision, ReportExplanationDraft, ReportWarning
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_PREFIX, STATEMENTS,
    anchor_key, format_amount, resolve_report_target, serialize_explanation,
    serialize_warnings,
)
from services.knowledge_rules import describe_rule_refs
from utils import _d, Q2, end_of_day

ASSET_LAST_LINE = 30

# 应交税费明细科目到税种目标的映射；只覆盖 #36 已有税种规则的核心税种。
# 消费税、资源税等科目只取科目规则，不硬套到增值税/附加税目标。
ACCOUNT_TAX_TYPES = {
    '222101': 'vat', '222102': 'vat', '222103': 'vat',
    '222106': 'vat', '222107': 'vat',
    '222105': 'cit', '222108': 'iit',
    '222110': 'surcharge', '222111': 'surcharge', '222112': 'surcharge',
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
            'period': None, 'account_code': '1405', 'rule_ids': [],
            'sources': [{'source_type': 'business_fact', 'source_id': str(product_id),
                         'verification': 'system_query', 'amount': format_amount(value),
                         'period': None, 'note': '库存流水按商品汇总'}],
            'note': '无正式库存科目凭证时的库存流水来源',
        })
    return components


def _components_other_payable(db: Session, sn: LedgerSnapshot):
    _value, ids = sn.trace_crd('2241')
    return _group_components(db, ids, 'credit', group_by_source=True)


def _components_inventory(db: Session, sn: LedgerSnapshot):
    ids = []
    for code in ('1403', '1405', '1402', '1411'):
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
    for code in ('222101', '222103', '222107'):
        d, c, ids = sn.trace_cum_dc(code)
        vat_credit += c - d
        vat_ids.extend(ids)
    for code in ('222102', '222106'):
        d, c, ids = sn.trace_cum_dc(code)
        vat_debit += d - c
        vat_ids.extend(ids)
    if vat_credit - vat_debit != 0:
        components.extend(_group_components(db, vat_ids, 'credit'))
    surcharge_ids = []
    for code in ('222110', '222111', '222112', '222113', '222114', '222115',
                 '222116', '222117', '222118', '222119', '222120'):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        surcharge_ids.extend(ids)
    components.extend(_group_components(db, surcharge_ids, 'credit'))
    for code in ('222105', '222108'):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        components.extend(_group_components(db, ids, 'credit'))
    return components


def _components_pl(db: Session, sn: LedgerSnapshot):
    """未月结时当期净利润的组成项：收入取贷方，成本费用取借方并转负。"""
    components = []
    revenue_ids = []
    for code in ('6001', '6051', '6301', '6111'):
        _dbt, _crd, ids = sn.trace_cum_dc(code)
        revenue_ids.extend(ids)
    components.extend(_group_components(db, revenue_ids, 'credit'))
    expense_ids = []
    for code in ('6401', '6403', '6601', '6602', '6603', '6801', '6701', '6711'):
        if code == '6403':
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
    for code in ('4103', '4104', '3004'):
        d, c, ids = sn.trace_cum_dc(code)
        current_year_profit += c - d
        current_year_ids.extend(ids)
    components.extend(_group_components(db, current_year_ids, 'credit'))
    if current_year_profit == 0:
        components.extend(_components_pl(db, sn))
    return components


def _components_income_tax_expense(db: Session, sn: LedgerSnapshot, start, end):
    _dbt, _crd, ids = sn.trace_pnl_dc('6801', start, end)
    return _group_components(db, ids, 'debit', group_by_source=True)


def _components_for(db: Session, report: dict, sn: LedgerSnapshot, statement: str,
                    row: dict, column: str, start, end):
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
    if statement == 'income_statement' and line_no == 31:
        return _components_income_tax_expense(db, sn, start, end)
    return []


def _warnings_for(db: Session, account_id: int, anchor: str, line_code: str, column: str,
                  version=None):
    query = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.row_code == line_code,
        ReportWarning.column_code.in_((column, '')),
        ReportWarning.anchor_key == anchor,
    )
    query = (query.filter(ReportWarning.version_id == version.id) if version is not None
             else query.filter(ReportWarning.version_id.is_(None)))
    rows = query.order_by(ReportWarning.id).all()
    return serialize_warnings(db, account_id, rows)


def _drafts_for(db: Session, account_id: int, anchor: str, statement: str, line_code: str,
                version=None):
    query = db.query(ReportExplanationDraft).filter(
        ReportExplanationDraft.account_id == account_id,
        ReportExplanationDraft.anchor_key == anchor,
        ReportExplanationDraft.target_key.in_((f'{statement}:{line_code}', line_code)),
    )
    query = (query.filter(ReportExplanationDraft.version_id == version.id) if version is not None
             else query.filter(ReportExplanationDraft.version_id.is_(None)))
    return [serialize_explanation(db, row) for row in query.order_by(ReportExplanationDraft.id).all()]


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


def _rules_for_components(db: Session, components: list[dict], statement: str,
                          line_no, *, as_of: str, account_id: int) -> list[str]:
    """按报表行/科目/税种目标解析当前有效规则编号，并回填每个组成项。

    只引用 rule_id，不复制规则正文；目标期末没有生效版本时不虚构规则。
    """
    records = load_records(db)
    cache: dict[tuple[str, str], list[str]] = {}

    def ids_for(target_type: str, target_key: str) -> list[str]:
        key = (target_type, target_key)
        if key not in cache:
            cache[key] = _target_rule_ids(records, target_type, target_key,
                                          as_of=as_of, account_id=account_id)
        return cache[key]

    rule_ids = set(ids_for('report_line', f'{statement}:{line_no}'))
    tax_types = set(LINE_TAX_TYPES.get((statement, line_no), ()))
    account_ids: dict[str, set[str]] = {}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        if not code or code in account_ids:
            continue
        account_ids[code] = {
            rule_id for key in _account_target_keys(code)
            for rule_id in ids_for('account', key)
        }
        tax_type = ACCOUNT_TAX_TYPES.get(code)
        if tax_type:
            tax_types.add(tax_type)
    tax_ids = {tax_type: set(ids_for('tax_type', tax_type)) for tax_type in tax_types}
    for item in components:
        code = str(item.get('account_code') or '').strip()
        ids = set(account_ids.get(code, ()))
        ids.update(tax_ids.get(ACCOUNT_TAX_TYPES.get(code), ()))
        item['rule_ids'] = sorted(ids)
        rule_ids.update(ids)
    for ids in tax_ids.values():
        rule_ids.update(ids)
    return sorted(rule_ids)


def build_number_trace(db: Session, account_id: int, *, statement: str, line: str,
                       column: str | None = None, version_id: int | None = None,
                       anchor: str | None = None) -> dict:
    if statement not in STATEMENTS:
        raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                            data={'details': f'不支持的报表：{statement}'})
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor,
    )
    row = _find_row(report, statement, line)
    column = column or DEFAULT_COLUMN[statement]
    row_amount = _amount(row, column)
    line_code = _line_code(statement, row.get('line_no'))

    period_start = report['period_start']
    period_end = report['period_end']
    if statement == 'balance_sheet':
        if column == 'start_amount':
            start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
            end = end_of_day(start)
        else:
            start = datetime.strptime(period_start, '%Y-%m-%d')
            end = end_of_day(datetime.strptime(period_end, '%Y-%m-%d'))
    elif column == 'cumulative_amount':
        start = datetime.strptime(report['periods']['year_start'], '%Y-%m-%d')
        end = end_of_day(datetime.strptime(period_end, '%Y-%m-%d'))
    else:
        start = datetime.strptime(period_start, '%Y-%m-%d')
        end = end_of_day(datetime.strptime(period_end, '%Y-%m-%d'))

    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start, period_end=end)
    components = _components_for(db, report, sn, statement, row, column, start, end)
    component_total = sum((_d(item['amount']) for item in components if item.get('amount') is not None), Decimal('0'))
    difference = None if row_amount is None else (row_amount - component_total).quantize(Q2)
    warnings = _warnings_for(db, account_id, resolved_anchor, line_code, column, version=version)
    drafts = _drafts_for(db, account_id, resolved_anchor, statement, line_code, version=version)
    baseline = _baseline_diff(db, account_id, period_end, statement, line_code, version=version)
    draft_rule_ids = {rule for draft in drafts for rule in (draft.get('rule_ids') or [])}
    try:
        rule_ids = set(_rules_for_components(
            db, components, statement, row.get('line_no'),
            as_of=period_end, account_id=account_id,
        ))
        rule_ids |= draft_rule_ids
        rules = rules_for_trace(db, sorted(rule_ids), as_of=period_end, account_id=account_id)
    except RuleVersionConflict as exc:
        rules = [_conflict_rule(ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT, str(exc))]
    unknowns = _unknowns(report, row, difference, row_amount)
    if row_amount is None:
        coverage = 'unknown'
    elif difference == 0 and components:
        coverage = 'complete'
    elif components or unknowns:
        coverage = 'partial'
    else:
        coverage = 'unknown'
    formula = ' + '.join(
        f"{item['label']} {item['amount']}" for item in components
    ) if components else str(row.get('name') or '')

    return {
        'amount': format_amount(row_amount),
        'unit': '元',
        'period': f'{period_start}~{period_end}',
        'line': {'code': line_code, 'label': row.get('name'), 'row': row.get('line_no')},
        'column': column,
        'formula': formula,
        'components': components,
        'difference': {'amount': format_amount(difference), 'reason': None if difference in (None, 0)
                       else '组成项与报表金额差额，保留为未解释来源'},
        'unexplained_balance': format_amount(difference),
        'unknowns': unknowns,
        'rules': rules,
        'baseline_diff': baseline,
        'warnings': warnings,
        'explanation_drafts': drafts,
        'status': coverage,
        'coverage_status': coverage,
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'report_fingerprint': fingerprint,
    }


class ReportTraceService:
    """网页、报表页和 Agent 共用的数字下钻入口。"""

    @staticmethod
    def trace(db: Session, account_id: int, **kwargs) -> dict:
        return build_number_trace(db, account_id, **kwargs)
