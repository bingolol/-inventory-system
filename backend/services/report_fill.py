"""#29 照填清单：报表快照、对照版本与 #38 警告的只读汇总。

金额只取报表快照；旧值取同属期已保存版本；来源缺失显示说明，不伪造。
申报与缴款未匹配提示随清单并列返回（只展示不调平，不改任何报表数字）。
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from enums import ReportSourceKind
from models_reporting import ReportVersion
from services.report_contract import (
    STATEMENT_LABELS, STATEMENT_PREFIX, STATEMENTS,
    format_amount, list_warnings, resolve_report_target,
)
from services.report_labels import source_type_label
from services.report_versions import load_version
from services.tax_payment_differences import tax_payment_mismatch_for_window
from source_ref import SourceRef, source_gap
from utils import Q2, _d
from utils.price import ROUND_HALF_UP


def statement_columns(report_type: str, statement: str) -> list[tuple[str, str]]:
    if statement == 'balance_sheet':
        return [('end_amount', '期末'), ('start_amount', '年初')]
    if report_type == 'annual':
        return [('cumulative_amount', '本年累计'), ('prior_amount', '上年')]
    return [('period_amount', '本期'), ('cumulative_amount', '本年累计')]


def _line_code(statement: str, line_no) -> str:
    return f'{STATEMENT_PREFIX[statement]}-{line_no}'


def _amount(value):
    if value is None or value == '':
        return None
    return _d(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _status(row: dict, column: str, amount) -> str:
    state = row.get(f"{column[:-len('_amount')]}_status")
    if state == 'not_applicable':
        # 本账套没有这个事实（#248 第四态）：与「待确认」分开，不是可照填的空格
        return 'not_applicable'
    if state == 'pending':
        return 'pending'
    if amount is None:
        return 'unknown'
    return 'known'


def _sources(row: dict, column: str) -> list:
    return row.get(f"{column[:-len('_amount')]}_sources") or []


def _source_summary(row: dict, column: str, status: str) -> str:
    entries = _sources(row, column)
    if entries:
        parts = []
        for entry in entries[:3]:
            if entry.get('move_name'):
                date = f"（{entry['move_date']}）" if entry.get('move_date') else ''
                parts.append(f"凭证{entry['move_name']}{date}")
            elif entry.get('source_type'):
                parts.append(f"{source_type_label(entry['source_type'])}#{entry.get('source_id')}")
        if len(entries) > 3:
            parts.append(f"等{len(entries)}笔")
        return '；'.join(parts)
    if status in ('pending', 'unknown'):
        return '待确认'
    return row.get('source') or '报表汇总，无逐笔来源'


def _source_refs(row: dict, column: str) -> tuple[list[dict], list[dict]]:
    """一次算出来源链接与来源缺口：查不回原表的引用不发（#210）。

    贡献项里的 aml_id 是凭证行主键，把它当凭证编号会查到另一张凭证，
    因此凭证来源用 move_id 落标识；流水来源的类型已由 EntityType 给出。
    """
    links, gaps = [], []
    for entry in _sources(row, column)[:10]:
        if entry.get('move_name'):
            ref = SourceRef.of(ReportSourceKind.ACCOUNT_MOVE, entry.get('move_id'))
            note = f"凭证{entry['move_name']}（{entry.get('move_date')}）"
        else:
            ref = SourceRef.from_mapping(entry)
            note = ''
        if ref is None:
            kind = entry.get('source_type') or 'account_move'
            gaps.append(source_gap(f'来源不可回查：{kind} #{entry.get("move_id") or entry.get("source_id") or "无标识"}'))
            continue
        links.append(ref.to_dict(note=note))
    return links, gaps


def _find_row(report: dict, statement: str, line_no):
    for row in report.get(statement) or []:
        if row.get('line_no') == line_no:
            return row
    return None


def _changed(old, new) -> bool:
    if old is None and new is None:
        return False
    if old is None or new is None:
        return True
    return old != new


def _difference(old, new):
    if old is None or new is None:
        return None
    return (new - old).quantize(Q2, rounding=ROUND_HALF_UP)


def _pending_message(report: dict, row: dict) -> str:
    name = str(row.get('name') or '')
    for issue in (report.get('precheck') or {}).get('issues', []):
        item = str(issue.get('item') or '')
        if name and (name in item or item in name):
            return str(issue.get('message') or '')
    return ''


def _warning_index(warnings: list[dict]) -> dict:
    index = {}
    for warning in warnings:
        row_code = str(warning.get('row_code') or '').upper()
        column_code = warning.get('column_code') or ''
        index.setdefault((row_code, column_code), []).append(warning)
    return index


def _cell_warnings(index: dict, line_code: str, line_no, column: str) -> list[dict]:
    matched = {}
    for row_code in (line_code.upper(), str(line_no)):
        for column_code in (column, ''):
            for warning in index.get((row_code, column_code), []):
                matched[warning['id']] = warning
    return sorted(matched.values(), key=lambda item: item['id'])


def _reason(changed, old, new, compare_version, warnings, pending, pending_text) -> str:
    parts = []
    if changed:
        parts.append(
            f"较版本{compare_version.id}：{format_amount(old) or '—'} → "
            f"{format_amount(new) or '待确认'}"
        )
    if warnings:
        text = ' '.join((warnings[0].get('source_text') or '').split())
        if len(text) > 60:
            text = text[:60] + '…'
        suffix = f"（共{len(warnings)}条）" if len(warnings) > 1 else ''
        parts.append(f"警告：{text or '外部网页提示'}{suffix}")
    if pending:
        parts.append(f"待确认：{pending_text or '金额未知或来源未细分，不能当作0'}")
    return '；'.join(parts)


def _resolve_compare(db: Session, account_id: int, report: dict, target_version,
                     compare_version_id: int | None):
    if compare_version_id == 0:
        return None
    if compare_version_id is not None:
        version = load_version(db, account_id, compare_version_id)
        if (version.report_type != report['report_type']
                or version.period_start != report['period_start']
                or version.period_end != report['period_end']):
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': '对照版本必须与当前报表同类型、同属期'})
        if target_version is not None and version.id == target_version.id:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': '对照版本不能与当前版本相同'})
        return version
    query = db.query(ReportVersion).filter(
        ReportVersion.account_id == account_id,
        ReportVersion.report_type == report['report_type'],
        ReportVersion.period_start == report['period_start'],
        ReportVersion.period_end == report['period_end'],
    )
    if target_version is not None:
        query = query.filter(ReportVersion.id < target_version.id)
    return query.order_by(ReportVersion.id.desc()).first()


def build_fill_list(db: Session, account_id: int, *, version_id: int | None = None,
                    anchor: str | None = None,
                    compare_version_id: int | None = None) -> dict:
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor,
    )
    compare_version = _resolve_compare(db, account_id, report, version, compare_version_id)
    warnings = list_warnings(db, account_id, anchor=resolved_anchor)
    warning_index = _warning_index(warnings)

    rows = []
    for statement in STATEMENTS:
        for row in report.get(statement) or []:
            line_no = row.get('line_no')
            line_code = _line_code(statement, line_no)
            for column, column_label in statement_columns(report['report_type'], statement):
                new_amount = _amount(row.get(column))
                status = _status(row, column, new_amount)
                cell_warnings = _cell_warnings(warning_index, line_code, line_no, column)
                old_row = _find_row(compare_version.snapshot, statement, line_no) if compare_version else None
                old_amount = _amount(old_row.get(column)) if old_row else None
                changed = compare_version is not None and _changed(old_amount, new_amount)
                pending = status in ('pending', 'unknown')
                has_value = new_amount is not None and new_amount != 0
                if not (has_value or pending or cell_warnings or changed):
                    continue
                pending_text = _pending_message(report, row) if pending else ''
                source_links, source_gaps = _source_refs(row, column)
                rows.append({
                    'statement': statement,
                    'statement_label': STATEMENT_LABELS[statement],
                    'line_no': line_no,
                    'line_code': line_code,
                    'name': row.get('name'),
                    'column': column,
                    'column_label': column_label,
                    'unit': '元',
                    'suggested_value': format_amount(new_amount),
                    'value_status': status,
                    'old_value': format_amount(old_amount),
                    'difference': format_amount(_difference(old_amount, new_amount)),
                    'changed': changed,
                    'source_summary': _source_summary(row, column, status),
                    'source_links': source_links,
                    'source_gaps': source_gaps,
                    'reason': _reason(changed, old_amount, new_amount, compare_version,
                                      cell_warnings, pending, pending_text),
                    'warning_ids': [warning['id'] for warning in cell_warnings],
                    'has_warning': bool(cell_warnings),
                    'pending': pending,
                    'trace': {
                        'statement': statement, 'line': line_code, 'column': column,
                        'version_id': version.id if version else None,
                        'anchor_key': resolved_anchor,
                    },
                })

    return {
        'report_type': report['report_type'],
        'period_start': report['period_start'],
        'period_end': report['period_end'],
        'anchor_key': resolved_anchor,
        'version_id': version.id if version else None,
        'compare_version_id': compare_version.id if compare_version else None,
        'snapshot_sha256': fingerprint,
        'unit': '元',
        'precheck': report.get('precheck') or {'ready': True, 'issues': []},
        'tax_payment_mismatch': tax_payment_mismatch_for_window(
            db, account_id, date.fromisoformat(report['period_start']),
            date.fromisoformat(report['period_end'])),
        'rows': rows,
        'counts': {
            'rows': len(rows),
            'changed': sum(1 for row in rows if row['changed']),
            'pending': sum(1 for row in rows if row['pending']),
            'warning_cells': sum(1 for row in rows if row['has_warning']),
            'warnings': len(warnings),
        },
        'generated_at': datetime.now().isoformat(timespec='seconds'),
    }
