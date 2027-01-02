"""#30 报表预检：累计衔接、跨表桥接、年初衔接与导出前置门。

只读计算与显式刷新分开：
- ``build_precheck`` 不写库，供页面预览与测试；
- ``refresh_precheck`` 把未通过与待确认的检查写成 internal_check 警告，
  重复刷新按稳定指纹更新金额和 seen_count，保留用户已有决定；
- ``export_gate`` 同时核实时检查与已落库警告/用户决定，是否刷新不改变放行结论。

上期累计来源优先级固定：
1. ``saved_version``：同一报表类型、本年度内、当前属期之前的最近保存版本；
2. ``ledger``：账簿重算上期累计；
3. ``year_start``：本年度第一个属期，上期累计定义为 0；
4. ``None``：没有可用来源或账簿未建立，检查保持待确认，不返回通过。

#30 T2 在本文件追加：
- 未分配利润：资产负债表第 51 行期末 − 年初 vs 利润表第 32 行本年累计；
- 年初余额：对照上一会计年度期末保存版本，无版本时待确认而不是通过；
- 既有分类/平衡 issue 转成 internal_check 警告（不重复造检查）；
- 所得税四列桥只并列展示，不做“直接相等”校验；
- 0.01 尾差分级由 ``classify_difference`` 统一执行；
- 现金流量表第 21/22 行期初/期末现金余额是时点余额（滚动行），
  不参与“本期 + 上期累计 = 本年累计”，避免把年初银行余额重复计入每期。
"""
from __future__ import annotations

from services.tax_declaration_versions import active_version

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from enums import ReportDifferenceScope
from models import Payment
from models_finance import IncomeTaxDeclaration
from models_reporting import ReportExplanationDraft, ReportVersion, ReportWarning
from models_todos import TodoDecision
from services.report_contract import (
    STATEMENT_LABELS, STATEMENT_PREFIX, anchor_key, classify_difference, format_amount,
    internal_warning_fingerprint, resolve_report_target, upsert_internal_warning, warning_difference_policy,
    warning_task_key,
)
from services.report_versions import current_report
from services.tax_payment_differences import tax_payment_mismatch_for_window
from utils import Q2, _d, end_of_day
from utils.price import ROUND_HALF_UP
from utils.period import (month_period_of, month_start, next_month_start, next_quarter_start,
                          quarter_label_of, quarter_period_of)

CUMULATIVE_CHECK_CODE = 'cumulative_bridge'
UNALLOCATED_PROFIT_CHECK_CODE = 'unallocated_profit_bridge'
OPENING_BALANCE_CHECK_CODE = 'opening_balance_check'
CHECKED_STATEMENTS = ('income_statement', 'cash_flow_statement')
CHECK_COLUMN = 'cumulative_amount'
# 现金流量表第 21/22 行是时点余额，不是可加发生额：
# - 期初现金余额的本年累计列固定为年初数，本期列随属期滚动；
# - 期末现金余额 = 期初现金余额 + 现金净增加额，属于滚动公式。
# 二者都不满足“本期 + 上期累计 = 本年累计”。滚动关系由现金流引擎按定义
# 生成（cash_flow.py），与独立账面货币资金的核对由既有 cash_flow_unbalanced
# issue 负责，这里不重复造检查，也不把余额当作发生额。
CASH_FLOW_BALANCE_LINES = frozenset({21, 22})
LEVEL_LABELS = {
    'passed': '已通过',
    'pending': '待确认',
    'must_fix': '阻止定稿',
    'explainable': '可解释差异',
}
PRIOR_SOURCE_LABELS = {
    'saved_version': '同属期前一保存版本',
    'ledger': '账内上期',
    'year_start': '年初起点',
}
# 警告分类到预检级别的映射；汇总口径保持四类，不新增状态。
CATEGORY_LEVEL = {
    'pending_confirm': 'pending',
    'verify': 'pending',
    'must_fix': 'must_fix',
    'explainable': 'explainable',
}
# 底稿（cwbb_xqykjzz）生产的 issue 自带 statement/line_no/column 定位，不经这张表；
# 它只兜不由底稿生产的历史来源（business_readiness、负库存警告），不按名称模糊匹配。
ISSUE_TARGETS = {
    'missing_depreciation': ('income_statement', 0),
    'suspicious_source': ('balance_sheet', 9),
}


def _line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def _parse_date(value: str) -> date:
    return datetime.strptime(value, '%Y-%m-%d').date()


def _day_before(value: str) -> str:
    return (_parse_date(value) - timedelta(days=1)).isoformat()


def _year_start(report: dict) -> str:
    return (report.get('periods') or {}).get('year_start') or f"{report['period_end'][:4]}-01-01"


def _next_period_start(report_type: str, value: date) -> date:
    if report_type == 'monthly':
        return next_month_start(value)
    return next_quarter_start(value)


def _period_label(report_type: str, start: date) -> str:
    if report_type == 'monthly':
        return f'{start.year}年{start.month}月'
    return quarter_label_of(start)


def _periods_between(report_type: str, start: str, end: str) -> list[dict]:
    """按报表类型列出缺失属期；起点与终点都包含在缺失范围内。"""
    if start > end:
        return []
    cursor = month_start(_parse_date(start))
    boundary = _parse_date(end)
    periods = []
    while cursor <= boundary:
        next_start = _next_period_start(report_type, cursor)
        period_end = next_start - timedelta(days=1)
        periods.append({
            'period_start': cursor.isoformat(),
            'period_end': min(period_end, boundary).isoformat(),
            'label': _period_label(report_type, cursor),
        })
        cursor = next_start
    return periods


def _known_amount(row: dict, column: str):
    """报表金额未知或来源待确认时保持 None，不能当作 0。

    not_applicable（本账套没有这个事实）是恒为空的空档，在勾稽恒等式里
    按 0 参与求和（#248 bigboss 口径），不产生「金额未知」警告。
    """
    status = row.get(f"{column[:-len('_amount')]}_status")
    if status == 'not_applicable':
        return _d(0).quantize(Q2, rounding=ROUND_HALF_UP)
    value = row.get(column)
    if value is None:
        return None
    if status == 'pending':
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _row(report: dict, statement: str, line_no: int):
    return next((row for row in report.get(statement) or []
                 if row.get('line_no') == line_no), None)


def _is_rolling_balance_row(statement: str, row: dict) -> bool:
    """时点余额行不能按发生额做“本期 + 上期累计 = 本年累计”检查。"""
    return statement == 'cash_flow_statement' and row.get('line_no') in CASH_FLOW_BALANCE_LINES


def _values_from_snapshot(snapshot: dict) -> dict:
    values = {}
    for statement in CHECKED_STATEMENTS:
        rows = {}
        for row in snapshot.get(statement) or []:
            rows[row.get('line_no')] = _known_amount(row, CHECK_COLUMN)
        values[statement] = rows
    return values


def _ledger_missing(report: dict) -> bool:
    issues = (report.get('precheck') or {}).get('issues') or []
    return any(issue.get('code') == 'ledger_missing' for issue in issues)


def _prior_from_saved_version(db: Session, account_id: int, report: dict):
    report_type = report['report_type']
    period_start = report['period_start']
    year_start = _year_start(report)
    version = db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.report_type == report_type,
        ReportVersion.period_end < period_start,
        ReportVersion.period_end >= year_start,
    ).order_by(ReportVersion.period_end.desc(), ReportVersion.id.desc()).first()
    if version is None:
        return None
    return {
        'source': 'saved_version',
        'source_label': PRIOR_SOURCE_LABELS['saved_version'],
        'version_id': version.id,
        'period_start': version.period_start,
        'period_end': version.period_end,
        'values': _values_from_snapshot(version.snapshot),
        'missing_periods': _periods_between(
            report_type, month_start(_parse_date(version.period_end) + timedelta(days=1)).isoformat(),
            _day_before(period_start)),
    }


def _prior_from_ledger(db: Session, account_id: int, report: dict):
    report_type = report['report_type']
    period_start = report['period_start']
    year_start = _year_start(report)
    if period_start <= year_start:
        zero_values = {
            statement: {row.get('line_no'): Decimal('0.00')
                        for row in report.get(statement) or []}
            for statement in CHECKED_STATEMENTS
        }
        return {
            'source': 'year_start',
            'source_label': PRIOR_SOURCE_LABELS['year_start'],
            'version_id': None,
            'period_start': year_start,
            'period_end': _day_before(period_start) if period_start > year_start else None,
            'values': zero_values,
            'missing_periods': [],
        }
    prior_end = _day_before(period_start)
    prior_report = current_report(db, account_id, report_type, prior_end)
    if _ledger_missing(prior_report):
        return {
            'source': None,
            'source_label': None,
            'version_id': None,
            'period_start': None,
            'period_end': None,
            'values': {},
            'missing_periods': _periods_between(report_type, year_start, prior_end),
        }
    return {
        'source': 'ledger',
        'source_label': PRIOR_SOURCE_LABELS['ledger'],
        'version_id': None,
        'period_start': prior_report['period_start'],
        'period_end': prior_report['period_end'],
        'values': _values_from_snapshot(prior_report),
        'missing_periods': [],
    }


def resolve_prior_source(db: Session, account_id: int, report: dict) -> dict:
    """按固定优先级返回上期累计来源；任何一步缺数都留给下一步，不补 0。"""
    return _prior_from_saved_version(db, account_id, report) or _prior_from_ledger(
        db, account_id, report)


def _verified_system_warning(row: ReportWarning) -> bool:
    """只有实际内部检查的稳定标识才能自动销案；人工来源标签不是检查身份。"""
    return (row.source == 'internal_check'
            and isinstance(row.check_code, str) and bool(row.check_code.strip())
            and row.fingerprint == internal_warning_fingerprint(
                row.account_id, row.anchor_key, row.report_type, row.row_code,
                row.column_code, row.check_code))


def _internal_warnings(db: Session, account_id: int, anchor: str) -> dict:
    """内部检查按 check_code + 行/列生成稳定身份，金额变化不新建警告。"""
    rows = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.anchor_key == anchor,
        ReportWarning.source == 'internal_check',
    ).all()
    return {(row.check_code, row.row_code, row.column_code): row
            for row in rows if _verified_system_warning(row)}


def _check_payload(*, check_code: str, statement: str, line_no: int, name: str,
                   column: str, column_label: str, level: str, message: str,
                   current_value=None, expected_value=None, difference=None,
                   period_amount=None, cumulative_amount=None, prior_amount=None,
                   prior: dict | None = None, missing: list[dict] | None = None,
                   warning: ReportWarning | None = None, sources: list[dict] | None = None,
                   policy: dict | None = None, scope: str) -> dict:
    return {
        'check_code': check_code,
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line_no': line_no,
        'line_code': _line_code(statement, line_no),
        'name': name,
        'column': column,
        'column_label': column_label,
        'period_amount': format_amount(period_amount),
        'cumulative_amount': format_amount(cumulative_amount),
        'prior_amount': format_amount(prior_amount),
        'current_value': format_amount(current_value),
        'expected_value': format_amount(expected_value),
        'difference': format_amount(difference),
        'level': level,
        'level_label': LEVEL_LABELS[level],
        'message': message,
        'prior_source': (prior or {}).get('source'),
        'prior_source_label': (prior or {}).get('source_label'),
        'missing_periods': list(missing or []),
        'warning_id': warning.id if warning is not None else None,
        'category': (warning.category if warning is not None else
                     (policy or {}).get('category')),
        'scope': scope,
        'difference_policy': (policy or {}).get('level'),
        'sources': sources or [],
    }


def _source(statement: str, line_no: int, column: str, column_label: str,
            amount, role: str) -> dict:
    return {
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line_code': _line_code(statement, line_no),
        'column': column,
        'column_label': column_label,
        'amount': format_amount(amount),
        'role': role,
    }


def _level_for(level: str, warning: ReportWarning | None) -> str:
    """本次检查已相符时以相符为准；否则已有决定优先。"""
    # Existing user decisions cannot rewrite the outcome of the actual check:
    # a known inequality remains mandatory, an unknown remains pending.
    if level in ('passed','must_fix','pending'):
        return level
    if warning is not None and warning.category in CATEGORY_LEVEL:
        return CATEGORY_LEVEL[warning.category]
    return level


def _message(level: str, row: dict, period, cumulative, prior_value, difference,
             prior: dict, missing: list[dict]) -> str:
    name = row.get('name') or ''
    missing_text = '、'.join(item['label'] for item in missing)
    if level == 'passed':
        return (f"{name}：本期 {format_amount(period)} + 上期累计 "
                f"{format_amount(prior_value)} = 本年累计 {format_amount(cumulative)}，衔接相符")
    if level in ('must_fix', 'explainable'):
        text = (f"{name}：本年累计 {format_amount(cumulative)} 与 本期 "
                f"{format_amount(period)} + 上期累计 {format_amount(prior_value)}"
                f"（{prior['source_label']}）相差 {format_amount(difference)}")
        if missing_text:
            text += f"；上期来源缺少期间：{missing_text}"
        return text + '；请核对漏项或来源版本，不自动改数'
    if prior['source'] is None:
        return (f"{name}：上期累计来源缺失，不能当作 0；"
                '请先保存上期版本或核对账簿')
    if period is None or cumulative is None:
        return f"{name}：本期或本年累计金额未知，不能按 0 判断累计衔接"
    return f"{name}：上期累计金额未知，不能按 0 判断累计衔接"


def _cumulative_check(statement: str, row: dict, prior: dict, warnings: dict) -> dict:
    line_no = row.get('line_no')
    line_code = _line_code(statement, line_no)
    period = _known_amount(row, 'period_amount')
    cumulative = _known_amount(row, CHECK_COLUMN)
    prior_value = (prior.get('values') or {}).get(statement, {}).get(line_no)
    warning = warnings.get((CUMULATIVE_CHECK_CODE, line_code, CHECK_COLUMN))
    missing = list(prior.get('missing_periods') or [])

    current_value = None
    expected_value = None
    difference = None
    policy = {'level': 'pending', 'category': 'pending_confirm'}
    if period is not None and cumulative is not None and prior_value is not None:
        expected_value = (period + prior_value).quantize(Q2, rounding=ROUND_HALF_UP)
        difference = (cumulative - expected_value).quantize(Q2, rounding=ROUND_HALF_UP)
        current_value = cumulative
        policy = classify_difference(difference, scope=ReportDifferenceScope.LEDGER)
    level = _level_for(policy['level'], warning)

    return _check_payload(
        check_code=CUMULATIVE_CHECK_CODE, statement=statement, line_no=line_no,
        name=row.get('name') or '', column=CHECK_COLUMN, column_label='本年累计',
        level=level, message=_message(level, row, period, cumulative, prior_value,
                                      difference, prior, missing),
        current_value=current_value, expected_value=expected_value, difference=difference,
        period_amount=period, cumulative_amount=cumulative, prior_amount=prior_value,
        prior=prior, missing=missing, warning=warning, policy=policy, scope=ReportDifferenceScope.LEDGER,
        sources=[
            _source(statement, line_no, 'period_amount', '本期', period, '本期发生额'),
            _source(statement, line_no, CHECK_COLUMN, '本年累计', cumulative, '报表本年累计'),
            _source(statement, line_no, 'prior_amount', '上期累计', prior_value, '上期累计来源'),
        ],
    )


def _unallocated_profit_check(report: dict, warnings: dict) -> dict:
    """资产负债表第 51 行期末 − 年初 vs 利润表第 32 行本年累计净利润。"""
    balance = _row(report, 'balance_sheet', 51)
    income = _row(report, 'income_statement', 32)
    line_code = 'BS-51'
    warning = warnings.get((UNALLOCATED_PROFIT_CHECK_CODE, line_code, 'end_amount'))
    if balance is None or income is None:
        return _check_payload(
            check_code=UNALLOCATED_PROFIT_CHECK_CODE, statement='balance_sheet',
            line_no=51, name=(balance or {}).get('name') or '未分配利润',
            column='end_amount', column_label='期末',
            level=_level_for('pending', warning),
            message='未分配利润或净利润行缺失，不能判定跨表衔接，也不按 0 通过',
            warning=warning, scope=ReportDifferenceScope.LEDGER)
    end = _known_amount(balance, 'end_amount')
    start = _known_amount(balance, 'start_amount')
    cumulative = _known_amount(income, CHECK_COLUMN)
    policy = {'level': 'pending', 'category': 'pending_confirm'}
    current_value = expected_value = difference = None
    if end is not None and start is not None and cumulative is not None:
        current_value = (end - start).quantize(Q2, rounding=ROUND_HALF_UP)
        expected_value = cumulative
        difference = (current_value - cumulative).quantize(Q2, rounding=ROUND_HALF_UP)
        policy = classify_difference(difference, scope=ReportDifferenceScope.LEDGER)
    level = _level_for(policy['level'], warning)
    if level == 'passed':
        message = (f"未分配利润：资产负债表第51行期末 {format_amount(end)} − 年初 "
                   f"{format_amount(start)} = {format_amount(current_value)}；"
                   f"利润表第32行本年累计净利润 {format_amount(cumulative)}，衔接相符")
    elif level in ('must_fix', 'explainable'):
        message = (f"未分配利润：资产负债表第51行期末 {format_amount(end)} − 年初 "
                   f"{format_amount(start)} = {format_amount(current_value)}；"
                   f"利润表第32行本年累计净利润 {format_amount(cumulative)}；"
                   f"相差 {format_amount(difference)}；请核对利润分配、年初衔接或漏记损益，"
                   '不自动改数')
    else:
        message = ('未分配利润期末、年初或本年累计净利润未知，不能按 0 判断跨表衔接；'
                   '请先核对报表来源')
    return _check_payload(
        check_code=UNALLOCATED_PROFIT_CHECK_CODE, statement='balance_sheet', line_no=51,
        name=balance.get('name') or '未分配利润', column='end_amount', column_label='期末',
        level=level, message=message, current_value=current_value,
        expected_value=expected_value, difference=difference, warning=warning,
        policy=policy, scope=ReportDifferenceScope.LEDGER,
        sources=[
            _source('balance_sheet', 51, 'end_amount', '期末', end, '期末未分配利润'),
            _source('balance_sheet', 51, 'start_amount', '年初', start, '年初未分配利润'),
            _source('income_statement', 32, CHECK_COLUMN, '本年累计', cumulative,
                    '本年累计净利润'),
        ],
    )


def _prior_year_version(db: Session, account_id: int, report: dict):
    """上一会计年度期末版本：优先年报；没有年报时用该年度最后一期保存版本。"""
    prior_year = int(report['period_start'][:4]) - 1
    prior_year_end = f'{prior_year}-12-31'
    annual = db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.report_type == 'annual',
        ReportVersion.period_end == prior_year_end,
    ).order_by(ReportVersion.id.desc()).first()
    if annual is not None:
        return annual
    return db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.period_end >= f'{prior_year}-01-01',
        ReportVersion.period_end <= prior_year_end,
    ).order_by(ReportVersion.period_end.desc(), ReportVersion.id.desc()).first()


def _opening_balance_checks(db: Session, account_id: int, report: dict,
                            warnings: dict) -> list[dict]:
    """年初余额对照上一会计年度期末保存版本；无版本待确认，不自动交换。"""
    version = _prior_year_version(db, account_id, report)
    line_code = 'BS-0'
    warning = warnings.get((OPENING_BALANCE_CHECK_CODE, line_code, 'start_amount'))
    if version is None:
        message = (f"没有 {int(report['period_start'][:4]) - 1}-12-31 的年度报表保存版本，"
                   '年初余额不能判定为通过；请先保存上一年度年报，或记录决定')
        return [_check_payload(
            check_code=OPENING_BALANCE_CHECK_CODE, statement='balance_sheet', line_no=0,
            name='年初余额核对', column='start_amount', column_label='年初',
            level=_level_for('pending', warning), message=message, warning=warning,
            scope=ReportDifferenceScope.LEDGER)]

    prior_rows = {row.get('line_no'): row for row in version.snapshot.get('balance_sheet') or []}
    if not prior_rows:
        message = '上一会计年度期末保存版本缺少资产负债表，年初余额不能判定为通过'
        return [_check_payload(
            check_code=OPENING_BALANCE_CHECK_CODE, statement='balance_sheet', line_no=0,
            name='年初余额核对', column='start_amount', column_label='年初',
            level=_level_for('pending', warning), message=message, warning=warning,
            scope=ReportDifferenceScope.LEDGER)]

    checks = []
    compared = 0
    for row in report.get('balance_sheet') or []:
        line_no = row.get('line_no')
        current = _known_amount(row, 'start_amount')
        prior_row = prior_rows.get(line_no)
        prior_value = _known_amount(prior_row, 'end_amount') if prior_row else None
        if current is None or prior_value is None:
            continue
        compared += 1
        difference = (current - prior_value).quantize(Q2, rounding=ROUND_HALF_UP)
        if difference == 0:
            continue
        row_warning = warnings.get(
            (OPENING_BALANCE_CHECK_CODE, _line_code('balance_sheet', line_no), 'start_amount'))
        policy = classify_difference(difference, scope=ReportDifferenceScope.LEDGER)
        level = _level_for(policy['level'], row_warning)
        checks.append(_check_payload(
            check_code=OPENING_BALANCE_CHECK_CODE, statement='balance_sheet',
            line_no=line_no, name=row.get('name') or '', column='start_amount',
            column_label='年初', level=level,
            message=(f"{row.get('name') or ''}：年初余额 {format_amount(current)} 与 "
                     f"{version.period_end} 保存版本期末 {format_amount(prior_value)} "
                     f"相差 {format_amount(difference)}；请核对是否填反或跨年结转，"
                     '不自动交换'),
            current_value=current, expected_value=prior_value, difference=difference,
            warning=row_warning, policy=policy, scope=ReportDifferenceScope.LEDGER,
            sources=[
                _source('balance_sheet', line_no, 'start_amount', '年初', current,
                        '当前报表年初余额'),
                _source('balance_sheet', line_no, 'end_amount', '期末', prior_value,
                        f'{version.period_end} 保存版本期末余额'),
            ],
        ))
    if checks:
        return checks
    if compared == 0:
        message = ('上一会计年度期末保存版本或本期年初余额均为未知，'
                   '不能判定年初衔接，也不按 0 通过')
        return [_check_payload(
            check_code=OPENING_BALANCE_CHECK_CODE, statement='balance_sheet', line_no=0,
            name='年初余额核对', column='start_amount', column_label='年初',
            level=_level_for('pending', warning), message=message, warning=warning,
            scope=ReportDifferenceScope.LEDGER)]
    message = (f"年初余额与 {version.period_end} 保存版本期末一致，"
               f"共核对 {compared} 行")
    return [_check_payload(
        check_code=OPENING_BALANCE_CHECK_CODE, statement='balance_sheet', line_no=0,
        name='年初余额核对', column='start_amount', column_label='年初',
        level=_level_for('passed', warning), message=message, warning=warning,
        scope=ReportDifferenceScope.LEDGER)]


def _issue_target(issue: dict) -> tuple[str, int]:
    """定位三字段（statement/line_no）优先；无字段的历史来源走 ISSUE_TARGETS，
    未知 code 落资产负债表虚拟第 0 行。"""
    statement = issue.get('statement')
    line_no = issue.get('line_no')
    if statement is not None and line_no is not None:
        return statement, line_no
    return ISSUE_TARGETS.get(issue.get('code') or '', ('balance_sheet', 0))


def _issue_checks(report: dict, warnings: dict) -> list[dict]:
    """把既有分类/平衡 issue 转成 internal_check 检查，复用同一套警告与决定。

    行列定位读 issue 自带的 statement/line_no/column 字段，不从文案反推。
    """
    checks = []
    for issue in (report.get('precheck') or {}).get('issues') or []:
        code = issue.get('code') or 'report_precheck_issue'
        statement, line_no = _issue_target(issue)
        # 无字段来源（business_readiness、负库存警告）的 item 不带列前缀，
        # 旧的前缀解析对它们的实际结果恒为期末列，这里保持同值。
        column = issue.get('column') or 'end_amount'
        line_code = _line_code(statement, line_no)
        warning = warnings.get((code, line_code, column))
        amount = issue.get('amount')
        current = _d(amount).quantize(Q2, rounding=ROUND_HALF_UP) if amount not in (None, '') else None
        policy = {'level': 'must_fix', 'category': 'must_fix'}
        level = _level_for(policy['level'], warning)
        checks.append(_check_payload(
            check_code=code, statement=statement, line_no=line_no,
            name=issue.get('item') or code, column=column,
            column_label={'end_amount': '期末', 'start_amount': '年初',
                          'period_amount': '本期', 'cumulative_amount': '本年累计',
                          'prior_amount': '上年'}.get(column, column),
            level=level, message=issue.get('message') or code,
            current_value=current, warning=warning, policy=policy, scope=ReportDifferenceScope.LEDGER,
        ))
    return checks


def _tax_period(report: dict) -> str | None:
    end = _parse_date(report['period_end'])
    if report['report_type'] == 'monthly':
        return month_period_of(end)
    if report['report_type'] == 'quarterly':
        return quarter_period_of(end)
    return None


def _income_tax_declaration(db: Session, account_id: int, report: dict):
    query = db.query(IncomeTaxDeclaration).filter(active_version(IncomeTaxDeclaration), IncomeTaxDeclaration.account_id == account_id)
    exact = query.filter(IncomeTaxDeclaration.period_end == report['period_end']).order_by(
        IncomeTaxDeclaration.id.desc()).first()
    if exact is not None:
        return exact
    year_start = f"{report['period_start'][:4]}-01-01"
    return query.filter(IncomeTaxDeclaration.period_end >= year_start,
                        IncomeTaxDeclaration.period_end <= report['period_end']).order_by(
        IncomeTaxDeclaration.period_end.desc(), IncomeTaxDeclaration.id.desc()).first()


def _income_tax_payments(db: Session, account_id: int, report: dict, declaration):
    query = db.query(Payment).filter(
        Payment.account_id == account_id, Payment.tax_type == 'income_tax')
    target = declaration.period if declaration is not None else _tax_period(report)
    if target:
        rows = query.filter(Payment.tax_period == target).all()
        if rows or declaration is None:
            return rows
    if declaration is None:
        return []
    start = datetime.combine(declaration.period_start, time.min)
    end = end_of_day(datetime.combine(declaration.period_end, time.min))
    return query.filter(Payment.payment_date_l1 >= start,
                        Payment.payment_date_l1 <= end).all()


def _bridge_difference(key: str, label: str, left, right, explanation: str) -> dict:
    amount = (left - right).quantize(Q2, rounding=ROUND_HALF_UP) if left is not None and right is not None else None
    return {
        'key': key,
        'label': label,
        'amount': format_amount(amount),
        'explanation': explanation,
        'equals_check': False,
    }


def _declaration_form_labels(period: str) -> dict:
    """申报行次名称按属期分表（#299）：季度预缴 A200000 / 年度汇算清缴 A100000。

    A100000 行次按公司实际报送的年度原表核对（2025 年度受理件）：第36行实际
    应纳所得税额、第37行本年累计预缴所得税额、第38行本年应补（退）＝36−37
    （分摊前）、第45行本年实际应补（退）＝38−42−43−44。
    """
    if period and '-Q' in period:
        return {
            'prepaid_label': '申报表第30行 本年累计已预缴所得税额',
            'due_label': '申报表第32行 本期应补（退）所得税额',
            'due_short': '申报第32行应补（退）',
            'due_bare': '第32行',
            'prepaid_short': '第30行已预缴',
            'prepaid_vs_paid': '申报第30行累计已预缴 − 已记录所得税缴款',
            'note_lines': '申报第30/32行',
        }
    return {
        'prepaid_label': '申报表第37行 本年累计预缴所得税额（A100000）',
        'due_label': '申报表第45行 本年实际应补（退）所得税额（A100000）',
        'due_short': '申报第45行应补（退）',
        'due_bare': '第45行',
        'prepaid_short': '第37行已预缴',
        'prepaid_vs_paid': '申报第37行累计已预缴 − 已记录所得税缴款',
        'note_lines': '申报第37/45行',
    }


def _income_tax_bridge(db: Session, account_id: int, report: dict) -> dict:
    """所得税四列桥：只并列展示不同口径与差额来源，不做直接相等校验。"""
    balance = _row(report, 'balance_sheet', 36)
    income = _row(report, 'income_statement', 31)
    book_payable = _known_amount(balance, 'end_amount') if balance else None
    book_expense = _known_amount(income, CHECK_COLUMN) if income else None
    declaration = _income_tax_declaration(db, account_id, report)
    payments = _income_tax_payments(db, account_id, report, declaration)
    paid = (sum((_d(row.amount_l1) for row in payments), Decimal('0')).quantize(Q2, rounding=ROUND_HALF_UP)
            if payments else None)
    # 官方列未录入（新口径缺项）保持 None：桥列展示未知，不拿 0 或系统值顶替。
    declared_prepaid = (None if declaration is None or declaration.declared_prepaid_cumulative_l1 is None
                        else _d(declaration.declared_prepaid_cumulative_l1).quantize(Q2, rounding=ROUND_HALF_UP))
    declared_due = (None if declaration is None or declaration.tax_supplement_l1 is None
                    else _d(declaration.tax_supplement_l1).quantize(Q2, rounding=ROUND_HALF_UP))
    # 申报两列的快照属期必须可见：第30行是本年累计、第32行是"该属期"的应补（退），
    # 回退取年内上一属期快照时不标属期会被当成同属期数直接对照（#297）。
    same_period = (declaration is not None
                   and _parse_date(report['period_end']) == declaration.period_end)
    snapshot_source = (f'申报快照#{declaration.id}（属期 {declaration.period}）'
                       if declaration is not None else '缺少同属期申报快照')
    labels = _declaration_form_labels(
        declaration.period if declaration is not None
        else ('YYYY' if report.get('report_type') == 'annual' else 'YYYY-Qn'))

    columns = [
        {'key': 'book_payable', 'label': '资产负债表第36行 应交税费（期末，含各税种）',
         'amount': format_amount(book_payable), 'source': '资产负债表第36行·期末余额（账内）',
         'note': '账面负债含增值税、附加税等，不能只当作企业所得税'},
        {'key': 'book_expense', 'label': '利润表第31行 所得税费用（本年累计）',
         'amount': format_amount(book_expense), 'source': '利润表第31行·本年累计（账内）',
         'note': '按权责发生制计入当期损益'},
        {'key': 'declared_prepaid', 'label': labels['prepaid_label'],
         'amount': format_amount(declared_prepaid),
         'source': snapshot_source,
         'note': '外部申报事实；缺快照时保持未知，不当作 0'},
        {'key': 'declared_due', 'label': labels['due_label'],
         'amount': format_amount(declared_due),
         'source': snapshot_source,
         'note': '按累计税基、减免和已预缴计算的本期应补（退）'},
        {'key': 'paid', 'label': '已缴所得税（所得税缴款）',
         'amount': format_amount(paid),
         'source': ('缴款记录#' + ','.join(str(row.id) for row in payments)
                    if payments else '未找到已归属属期的所得税缴款记录'),
         'note': '实际缴款；没有记录时保持未知，不当作 0'},
    ]
    differences = [
        _bridge_difference(
            'expense_vs_due', f'所得税费用累计 − {labels["due_short"]}',
            book_expense, declared_due,
            f'费用按权责发生制，{labels["due_bare"]}只列本期应补（退）；差额通常来自已预缴、'
            '计提时点和属期归集，不能直接判定为错。'),
        _bridge_difference(
            'expense_vs_prepaid_due',
            f'所得税费用累计 −（{labels["prepaid_short"]} + {labels["due_bare"]}应补）',
            book_expense,
            (declared_prepaid + declared_due
             if declared_prepaid is not None and declared_due is not None else None),
            '三项口径相同时可衔接；本项只展示差额来源，不是“直接相等”校验。'),
        _bridge_difference(
            'prepaid_vs_paid', labels['prepaid_vs_paid'],
            declared_prepaid, paid,
            '差额反映申报口径的累计预缴与实际缴款记录的属期归集或未入账缴款。'),
        _bridge_difference(
            'payable_vs_due', f'应交税费期末 − {labels["due_short"]}',
            book_payable, declared_due,
            f'应交税费含增值税、附加税等其他税种，不能与所得税{labels["due_bare"]}直接相等。'),
    ]
    notes = [
        f'四个金额口径不同：账面负债、损益费用、{labels["note_lines"]}和实际缴款不能直接断言相等。',
        '只展示差额来源，不推定纳税资格、不自动计算减免、不自动改账。',
    ]
    if declaration is None:
        notes.append('未找到同属期企业所得税申报快照，申报两列保持未知。')
    elif not same_period:
        notes.append(f'申报两列取年内最近快照（属期 {declaration.period}，截至 '
                     f'{declaration.period_end}），非本报表同属期；{labels["due_bare"]}是该属期的应补（退）值。')
    if paid is None:
        notes.append('未找到已归属属期的所得税缴款记录，缴款列保持未知。')
    return {
        'columns': columns,
        'differences': differences,
        'notes': notes,
        'declaration_id': declaration.id if declaration is not None else None,
        'declaration_period': declaration.period if declaration is not None else None,
        'payment_ids': [row.id for row in payments],
    }


def _counts(checks: list[dict]) -> dict:
    counts = {level: 0 for level in LEVEL_LABELS}
    for check in checks:
        counts[check['level']] += 1
    counts['total'] = len(checks)
    return counts


def _response(report: dict, version, anchor: str, prior: dict, checks: list[dict],
              db: Session, account_id: int, refreshed: bool = False,
              refresh: dict | None = None,
              warning_ids: list[int] | None = None,
              skip_reason: str | None = None) -> dict:
    return {
        'report_type': report['report_type'],
        'period_start': report['period_start'],
        'period_end': report['period_end'],
        'anchor_key': anchor,
        'version_id': version.id if version is not None else None,
        'unit': '元',
        'prior_source': prior.get('source'),
        'prior_source_label': prior.get('source_label'),
        'prior_period_start': prior.get('period_start'),
        'prior_period_end': prior.get('period_end'),
        'prior_version_id': prior.get('version_id'),
        'missing_periods': prior.get('missing_periods') or [],
        'checks': checks,
        'counts': _counts(checks),
        'income_tax_bridge': _income_tax_bridge(db, account_id, report),
        'tax_payment_mismatch': tax_payment_mismatch_for_window(
            db, account_id, _parse_date(report['period_start']), _parse_date(report['period_end'])),
        'skip_reason': skip_reason,
        'refreshed': refreshed,
        'refresh': refresh or {'created': 0, 'updated': 0},
        'warning_ids': warning_ids or [],
        'generated_at': datetime.now().isoformat(timespec='seconds'),
    }


def _resolve(db: Session, account_id: int, version_id: int | None, anchor: str | None):
    return resolve_report_target(db, account_id, version_id=version_id, anchor=anchor)


def _group_actual_checks(checks):
    """Stable warning identity can have multiple independent issues; retain every reason, never sum unlike amounts."""
    grouped={}
    levels={"passed":0,"explainable":1,"pending":2,"must_fix":3}
    for check in checks:
        key=(check["check_code"],check["line_code"],check["column"])
        if key not in grouped:
            grouped[key]=dict(check)
            continue
        old=grouped[key]
        if old==check:
            continue
        messages=list(dict.fromkeys([old.get("message",""),check.get("message","")]))
        level=max((old["level"],check["level"]),key=lambda value:levels[value])
        old["message"]="；".join(messages)
        old["level"]=level
        old["level_label"]=LEVEL_LABELS[level]
        old["category"]={"must_fix":"must_fix","pending":"pending_confirm","explainable":"explainable","passed":None}[level]
        for field in ("current_value","expected_value","difference"):
            if old.get(field)!=check.get(field):
                old[field]=None
        if "source_refs" in old or "source_refs" in check:
            old["source_refs"]=[*old.get("source_refs",[]),*check.get("source_refs",[])]
    return list(grouped.values())


def _all_checks(db: Session, account_id: int, report: dict, anchor: str) -> tuple[dict, list[dict]]:
    warnings = _internal_warnings(db, account_id, anchor)
    if report['report_type'] == 'annual':
        prior = {'source': None, 'source_label': None, 'version_id': None,
                 'period_start': None, 'period_end': None, 'values': {},
                 'missing_periods': []}
        checks = []
    else:
        prior = resolve_prior_source(db, account_id, report)
        checks = [
            _cumulative_check(statement, row, prior, warnings)
            for statement in CHECKED_STATEMENTS
            for row in report.get(statement) or []
            if not _is_rolling_balance_row(statement, row)
        ]
    checks.append(_unallocated_profit_check(report, warnings))
    checks.extend(_opening_balance_checks(db, account_id, report, warnings))
    checks.extend(_issue_checks(report, warnings))
    return prior, _group_actual_checks(checks)


def _skip_reason(report: dict) -> str | None:
    if report['report_type'] == 'annual':
        return '年报只有本年累计和上年金额，不适用“本期 + 上期累计 = 本年累计”检查'
    return None


def build_precheck(db: Session, account_id: int, *, version_id: int | None = None,
                   anchor: str | None = None) -> dict:
    """只读计算报表预检，不写警告、不改账。"""
    report, version, resolved_anchor, _fingerprint = _resolve(
        db, account_id, version_id, anchor)
    prior, checks = _all_checks(db, account_id, report, resolved_anchor)
    return _response(report, version, resolved_anchor, prior, checks, db, account_id,
                     skip_reason=_skip_reason(report))


def prepare_refresh_precheck(db: Session, account_id: int, *, version_id: int | None = None,
                     anchor: str | None = None):
    """Read-only actual report, stable check identities and existing warnings."""
    report, version, resolved_anchor, _fingerprint = _resolve(
        db, account_id, version_id, anchor)
    prior, checks = _all_checks(db, account_id, report, resolved_anchor)
    warnings = _internal_warnings(db, account_id, resolved_anchor)

    return report,version,resolved_anchor,prior,checks,warnings


def _live_check_reopens_warning(check: dict, row: ReportWarning) -> bool:
    """实际检查变化时，刷新与只读导出门使用同一重开判据。

    认领身份稳定不代表事实永远不变。纯待确认项在同一金额/理由下可保留合法
    的解决或豁免；已证明差额、或此前说明/决定所据事实已变，则不能沿用旧决定。
    """
    level = check['level']
    if level == 'passed':
        return False
    if level == 'must_fix' or (level == 'pending' and row.category == 'explainable'):
        return True
    completed = row.status in ('resolved', 'waived')
    if completed and level != 'pending':
        return True
    if completed or (row.status == 'decided' and row.category == 'explainable'):
        return (row.unit != '元'
                or format_amount(row.current_value) != check['current_value']
                or format_amount(row.expected_value) != check['expected_value']
                or row.source_text != check['message'])
    return False


def refresh_precheck(db: Session, account_id: int, *, version_id: int | None = None,
                     anchor: str | None = None) -> dict:
    """计算预检并把未通过/待确认项写成 internal_check 警告。"""
    report,version,resolved_anchor,prior,checks,warnings=prepare_refresh_precheck(
        db,account_id,version_id=version_id,anchor=anchor)

    upserted = []
    current_keys = set()
    passed_keys = set()
    for check in checks:
        if check['level'] == 'passed':
            passed_keys.add((check['check_code'],check['line_code'],check['column']))
            continue
        key = (check['check_code'], check['line_code'], check['column'])
        current_keys.add(key)
        existing = warnings.get(key)
        # 刷新仅持久化实时检查；与导出门共用决定失效判据。
        if existing is not None and _live_check_reopens_warning(check, existing):
            existing.status = 'open'
        if check["level"]=="must_fix":
            category="must_fix"
            if existing is not None:
                existing.category="must_fix"
        elif check["level"]=="pending":
            category="pending_confirm"
            if existing is not None and existing.category=="explainable":
                existing.category=category
        else:
            category=existing.category if existing is not None else check.get("category") or "pending_confirm"
        row, is_created = upsert_internal_warning(
            db, account_id, anchor=resolved_anchor, report_type=report['report_type'],
            period_start=report['period_start'], period_end=report['period_end'],
            version_id=version.id if version is not None else None,
            check_code=check['check_code'], row_code=check['line_code'],
            column_code=check['column'], field_label=check['name'],
            current_value=check['current_value'], expected_value=check['expected_value'],
            source_text=check['message'], category=category,
        )
        upserted.append((check, row, is_created))

    closed = []
    now = datetime.now()
    for key, warning in warnings.items():
        if key not in passed_keys or warning.status in ('resolved', 'waived'):
            continue
        warning.status = 'resolved'
        warning.source_text = f"预检已相符，系统自动关闭；原提示：{warning.source_text}"
        warning.last_seen_at = now
        closed.append(warning.id)
    db.flush()

    created = sum(1 for _check, _row, is_created in upserted if is_created)
    warning_ids = []
    for check, row, _is_created in upserted:
        check['warning_id'] = row.id
        check['category'] = row.category
        check['level'] = _level_for(check['level'], row)
        check['level_label'] = LEVEL_LABELS[check['level']]
        warning_ids.append(row.id)

    return _response(report, version, resolved_anchor, prior, checks, db, account_id,
                     refreshed=True,
                     refresh={'created': created, 'updated': len(upserted) - created,
                              'closed': len(closed)},
                     warning_ids=warning_ids, skip_reason=_skip_reason(report)) | {'closed_warning_ids': closed}


def _latest_decision_payloads(db: Session, account_id: int, warning_ids: list[int]) -> dict:
    if not warning_ids:
        return {}
    keys = [warning_task_key(warning_id) for warning_id in warning_ids]
    rows = db.query(TodoDecision).filter(
        TodoDecision.account_id == account_id,
        TodoDecision.task_key.in_(keys),
    ).order_by(TodoDecision.task_key, TodoDecision.revision.desc()).all()
    latest = {}
    for row in rows:
        warning_id = int(row.task_key.rsplit(':', 1)[1])
        latest.setdefault(warning_id, row.payload or {})
    return latest


def _confirmed_explanation_ids(db: Session, account_id: int, warning_ids: list[int]) -> set:
    if not warning_ids:
        return set()
    rows = db.query(ReportExplanationDraft.warning_id).filter(
        ReportExplanationDraft.account_id == account_id,
        ReportExplanationDraft.warning_id.in_(warning_ids),
        ReportExplanationDraft.status == 'confirmed',
    ).all()
    return {row[0] for row in rows}


def export_gate(db: Session, account_id: int, report: dict) -> dict:
    """导出前置门：实时检查与已落库警告、用户决定共同决定是否放行。

    - 实时未通过检查无可信同键决定时阻止，刷新不是放行的前提；
    - open 的警告一律阻止（must_fix 与 pending_confirm/verify 都不放行）；
    - 决定为 must_fix/verify/pending_confirm 的继续阻止；
    - decide 为 explainable 时必须有已确认说明草稿；
    - resolve/waive 必须带理由，且账内实时校验仍为 must_fix 时继续阻止；
    - 既有报表 precheck issue 同样阻止。
    """
    resolved_anchor = anchor_key(report['report_type'], report['period_start'],
                                 report['period_end'])
    blockers = []
    for issue in (report.get('precheck') or {}).get('issues') or []:
        blockers.append({
            'kind': 'report_precheck', 'code': issue.get('code'),
            'level': 'must_fix', 'message': issue.get('message') or issue.get('code'),
        })

    # 刷新只是记录警告，不是取得门禁判据的开关。未形成可信同键警告的
    # 未通过检查，按刷新后 open 警告的阻断语义处理，保留实际检查级别。
    live_checks = _all_checks(db, account_id, report, resolved_anchor)[1]
    live_by_key = {
        (check['check_code'], check['line_code'], check['column']): check
        for check in live_checks
    }
    existing = _internal_warnings(db, account_id, resolved_anchor)
    for key, check in live_by_key.items():
        if check['level'] == 'passed' or key in existing:
            continue
        blockers.append({
            'kind': 'live_check', 'code': check['check_code'],
            'check_code': check['check_code'], 'row_code': check['line_code'],
            'level': check['level'], 'message': check['message'],
        })

    warnings = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.anchor_key == resolved_anchor,
    ).order_by(ReportWarning.id).all()
    decisions = _latest_decision_payloads(db, account_id, [row.id for row in warnings])
    confirmed = _confirmed_explanation_ids(db, account_id, [row.id for row in warnings])

    counts = {'open': 0, 'must_fix': 0, 'verify': 0, 'pending_confirm': 0,
              'explainable': 0, 'resolved': 0, 'waived': 0}
    for row in warnings:
        payload = decisions.get(row.id) or {}
        reason = str(payload.get('reason') or '').strip()
        base = {
            'kind': 'warning', 'warning_id': row.id, 'row_code': row.row_code,
            'field_label': row.field_label, 'check_code': row.check_code,
            'status': row.status, 'category': row.category,
            'source': row.source, 'message': row.source_text or row.field_label,
        }
        key = (row.check_code, row.row_code, row.column_code)
        verified = _verified_system_warning(row)
        live = live_by_key.get(key) if verified else None
        if verified and (live is None or live['level'] == 'passed'):
            counts['resolved'] += 1
            continue
        if row.status == 'open':
            counts['open'] += 1
            blockers.append({**base, 'level': 'must_fix',
                             'message': f'警告未处理：{row.source_text or row.field_label}'})
            continue
        # 同一真实检查将被刷新重开时，未刷新也不得沿用旧决定。这里只读取，
        # 刷新动作、历史记录和理由仍由现有显式命令维护。
        if live is not None and _live_check_reopens_warning(live, row):
            counts['open'] += 1
            blockers.append({**base, 'level': live['level'],
                             'message': f"账内实时校验：{live['message']}；"
                                        '原决定不能放行，请核对后刷新预检'})
            continue
        if row.status in ('resolved', 'waived'):
            counts[row.status] += 1
            # 人工内部来源标签不能冒充可自动销案的真实检查。
            if (row.source == 'internal_check' and not verified
                    and warning_difference_policy(row)['level'] == 'must_fix'):
                blockers.append({**base, 'level': 'must_fix',
                                 'message': '账内实时校验仍为必须修正，已解决/豁免决定不能放行；'
                                            '请修正账务后刷新预检'})
            elif not reason:
                blockers.append({**base, 'level': 'must_fix',
                                 'message': '已解决/豁免的警告必须带处理理由，当前缺少理由'})
            continue
        if row.category not in counts:
            blockers.append({**base, 'level': 'must_fix',
                             'message': f'警告分类 {row.category} 无法判定，需重新记录决定'})
            continue
        counts['explainable' if row.category == 'explainable' else row.category] += 1
        policy = warning_difference_policy(row)
        if not verified and policy['level'] == 'must_fix':
            blockers.append({**base, 'level': 'must_fix',
                             'message': f"差额 {policy.get('difference') or '未知'} 必须修正："
                                        f"{policy['reason']}；不能按可解释或豁免放行"})
            continue
        if row.category == 'explainable':
            if row.id not in confirmed:
                blockers.append({**base, 'level': 'must_fix',
                                 'message': '可解释差异需要已确认的说明草稿，当前只有草稿或没有说明'})
            continue
        blockers.append({**base, 'level': 'must_fix',
                         'message': f'警告决定为“{row.category}”，尚未处理完成'})

    report_ready = bool((report.get('precheck') or {}).get('ready'))
    return {
        'ready': report_ready and not blockers,
        'report_ready': report_ready,
        'blockers': blockers,
        'warning_count': len(warnings),
        'warning_counts': counts,
        'note': '导出不等于报送成功；导出文件不是税务回执。',
    }
