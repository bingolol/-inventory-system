"""#30 T1 报表预检：本期 + 上期累计 = 本年累计。

只读计算与显式刷新分开：
- ``build_precheck`` 不写库，供页面预览与测试；
- ``refresh_precheck`` 把未通过与待确认的检查写成 internal_check 警告，
  重复刷新按稳定指纹更新金额和 seen_count，保留用户已有决定。

上期累计来源优先级固定：
1. ``saved_version``：同一报表类型、本年度内、当前属期之前的最近保存版本；
2. ``ledger``：账簿重算上期累计；
3. ``year_start``：本年度第一个属期，上期累计定义为 0；
4. ``None``：没有可用来源或账簿未建立，检查保持待确认，不返回通过。
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

from models_reporting import ReportVersion, ReportWarning
from services.report_contract import (
    STATEMENT_LABELS, STATEMENT_PREFIX, format_amount, resolve_report_target,
    upsert_internal_warning,
)
from services.report_versions import current_report
from utils import Q2, _d

CHECK_CODE = 'cumulative_bridge'
CHECKED_STATEMENTS = ('income_statement', 'cash_flow_statement')
CHECK_COLUMN = 'cumulative_amount'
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


def _line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def _parse_date(value: str) -> date:
    return datetime.strptime(value, '%Y-%m-%d').date()


def _day_before(value: str) -> str:
    return (_parse_date(value) - timedelta(days=1)).isoformat()


def _year_start(report: dict) -> str:
    return (report.get('periods') or {}).get('year_start') or f"{report['period_end'][:4]}-01-01"


def _month_start(value: date) -> date:
    return value.replace(day=1)


def _next_period_start(report_type: str, value: date) -> date:
    if report_type == 'monthly':
        if value.month == 12:
            return date(value.year + 1, 1, 1)
        return date(value.year, value.month + 1, 1)
    quarter_month = ((value.month - 1) // 3 + 1) * 3
    if quarter_month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, quarter_month + 1, 1)


def _period_label(report_type: str, start: date) -> str:
    if report_type == 'monthly':
        return f'{start.year}年{start.month}月'
    return f'{start.year}年第{(start.month - 1) // 3 + 1}季度'


def _periods_between(report_type: str, start: str, end: str) -> list[dict]:
    """按报表类型列出缺失属期；起点与终点都包含在缺失范围内。"""
    if start > end:
        return []
    cursor = _month_start(_parse_date(start))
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
    """报表金额未知或来源待确认时保持 None，不能当作 0。"""
    value = row.get(column)
    if value is None:
        return None
    status = row.get(f"{column[:-len('_amount')]}_status")
    if status == 'pending':
        return None
    return _d(value).quantize(Q2)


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
            report_type, _month_start(_parse_date(version.period_end) + timedelta(days=1)).isoformat(),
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


def _internal_warnings(db: Session, account_id: int, anchor: str) -> dict:
    rows = db.query(ReportWarning).filter(
        ReportWarning.account_id == account_id,
        ReportWarning.anchor_key == anchor,
        ReportWarning.source == 'internal_check',
        ReportWarning.check_code == CHECK_CODE,
    ).all()
    return {(row.row_code, row.column_code): row for row in rows}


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


def _check_row(statement: str, row: dict, prior: dict, warnings: dict) -> dict:
    line_no = row.get('line_no')
    line_code = _line_code(statement, line_no)
    period = _known_amount(row, 'period_amount')
    cumulative = _known_amount(row, CHECK_COLUMN)
    prior_value = (prior.get('values') or {}).get(statement, {}).get(line_no)
    warning = warnings.get((line_code, CHECK_COLUMN))
    missing = list(prior.get('missing_periods') or [])

    current_value = None
    expected_value = None
    difference = None
    if period is not None and cumulative is not None and prior_value is not None:
        expected_value = (period + prior_value).quantize(Q2)
        difference = (cumulative - expected_value).quantize(Q2)
        current_value = cumulative
        if difference == 0:
            level = 'passed'
        elif warning is not None:
            level = CATEGORY_LEVEL.get(warning.category, 'must_fix')
        else:
            level = 'must_fix'
    else:
        level = 'pending'

    return {
        'check_code': CHECK_CODE,
        'statement': statement,
        'statement_label': STATEMENT_LABELS[statement],
        'line_no': line_no,
        'line_code': line_code,
        'name': row.get('name') or '',
        'column': CHECK_COLUMN,
        'column_label': '本年累计',
        'period_amount': format_amount(period),
        'cumulative_amount': format_amount(cumulative),
        'prior_amount': format_amount(prior_value),
        'current_value': format_amount(current_value),
        'expected_value': format_amount(expected_value),
        'difference': format_amount(difference),
        'level': level,
        'level_label': LEVEL_LABELS[level],
        'message': _message(level, row, period, cumulative, prior_value, difference,
                            prior, missing),
        'prior_source': prior.get('source'),
        'prior_source_label': prior.get('source_label'),
        'missing_periods': missing,
        'warning_id': warning.id if warning is not None else None,
        'category': warning.category if warning is not None else None,
    }


def _counts(checks: list[dict]) -> dict:
    counts = {level: 0 for level in LEVEL_LABELS}
    for check in checks:
        counts[check['level']] += 1
    counts['total'] = len(checks)
    return counts


def _response(report: dict, version, anchor: str, prior: dict, checks: list[dict],
              refreshed: bool = False, refresh: dict | None = None,
              warning_ids: list[int] | None = None) -> dict:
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
        'skip_reason': None,
        'refreshed': refreshed,
        'refresh': refresh or {'created': 0, 'updated': 0},
        'warning_ids': warning_ids or [],
        'generated_at': datetime.now().isoformat(timespec='seconds'),
    }


def _resolve(db: Session, account_id: int, version_id: int | None, anchor: str | None):
    return resolve_report_target(db, account_id, version_id=version_id, anchor=anchor)


def build_precheck(db: Session, account_id: int, *, version_id: int | None = None,
                   anchor: str | None = None) -> dict:
    """只读计算累计衔接预检，不写警告、不改账。"""
    report, version, resolved_anchor, _fingerprint = _resolve(
        db, account_id, version_id, anchor)
    if report['report_type'] == 'annual':
        prior = {'source': None, 'source_label': None, 'version_id': None,
                 'period_start': None, 'period_end': None, 'values': {},
                 'missing_periods': []}
        result = _response(report, version, resolved_anchor, prior, [])
        result['skip_reason'] = '年报只有本年累计和上年金额，不适用“本期 + 上期累计 = 本年累计”检查'
        return result

    prior = resolve_prior_source(db, account_id, report)
    warnings = _internal_warnings(db, account_id, resolved_anchor)
    checks = [
        _check_row(statement, row, prior, warnings)
        for statement in CHECKED_STATEMENTS
        for row in report.get(statement) or []
    ]
    return _response(report, version, resolved_anchor, prior, checks)


def refresh_precheck(db: Session, account_id: int, *, version_id: int | None = None,
                     anchor: str | None = None) -> dict:
    """计算预检并把未通过/待确认项写成 internal_check 警告。"""
    report, version, resolved_anchor, _fingerprint = _resolve(
        db, account_id, version_id, anchor)
    if report['report_type'] == 'annual':
        prior = {'source': None, 'source_label': None, 'version_id': None,
                 'period_start': None, 'period_end': None, 'values': {},
                 'missing_periods': []}
        result = _response(report, version, resolved_anchor, prior, [],
                           refreshed=True, refresh={'created': 0, 'updated': 0},
                           warning_ids=[])
        result['skip_reason'] = '年报只有本年累计和上期金额，不适用“本期 + 上期累计 = 本年累计”检查'
        return result

    prior = resolve_prior_source(db, account_id, report)
    warnings = _internal_warnings(db, account_id, resolved_anchor)
    checks = [
        _check_row(statement, row, prior, warnings)
        for statement in CHECKED_STATEMENTS
        for row in report.get(statement) or []
    ]

    upserted = []
    for check in checks:
        if check['level'] == 'passed':
            continue
        existing = warnings.get((check['line_code'], CHECK_COLUMN))
        category = (existing.category if existing is not None
                    else 'must_fix' if check['level'] == 'must_fix' else 'pending_confirm')
        row, is_created = upsert_internal_warning(
            db, account_id, anchor=resolved_anchor, report_type=report['report_type'],
            period_start=report['period_start'], period_end=report['period_end'],
            version_id=version.id if version is not None else None,
            check_code=CHECK_CODE, row_code=check['line_code'], column_code=CHECK_COLUMN,
            field_label=check['name'], current_value=check['current_value'],
            expected_value=check['expected_value'], source_text=check['message'],
            category=category,
        )
        upserted.append((check, row, is_created))
    db.flush()

    created = sum(1 for _check, _row, is_created in upserted if is_created)
    warning_ids = []
    for check, row, _is_created in upserted:
        check['warning_id'] = row.id
        check['category'] = row.category
        if check['level'] in ('must_fix', 'explainable'):
            check['level'] = CATEGORY_LEVEL.get(row.category, check['level'])
            check['level_label'] = LEVEL_LABELS[check['level']]
        warning_ids.append(row.id)

    return _response(report, version, resolved_anchor, prior, checks, refreshed=True,
                     refresh={'created': created, 'updated': len(upserted) - created},
                     warning_ids=warning_ids)
