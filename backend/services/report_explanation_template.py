"""#29 说明草稿模板：本地确定性拼接，不调外部服务、不写库。"""
from __future__ import annotations

from enums import ReportVerification

from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from enums import ReportSourceKind
from knowledge.resolver import ELIGIBLE_STATUSES
from models_reporting import ReportWarning
from models_todos import TodoDecision
from source_ref import SourceRef
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_LABELS, STATEMENT_PREFIX, anchor_key, format_amount,
    list_source_links, load_warning, resolve_report_target, warning_task_key,
)
from services.report_trace import build_number_trace
from services.report_labels import warning_check_label
from services.knowledge_rules import describe_rule_refs
from services.report_versions import load_version
from utils import Q2, _d
from utils.price import ROUND_HALF_UP

STATEMENT_BY_PREFIX = {value: key for key, value in STATEMENT_PREFIX.items()}
VALID_COLUMNS = {
    'balance_sheet': {'end_amount', 'start_amount'},
    'income_statement': {'period_amount', 'cumulative_amount', 'prior_amount'},
    'cash_flow_statement': {'period_amount', 'cumulative_amount', 'prior_amount'},
}
COLUMN_LABELS = {
    'end_amount': '期末', 'start_amount': '年初',
    'period_amount': '本期', 'cumulative_amount': '本年累计', 'prior_amount': '上年',
}
COLUMN_MEANING = {
    'end_amount': '期末余额',
    'start_amount': '年初余额',
    'period_amount': '本期金额',
    'cumulative_amount': '本年累计（本期 + 上期累计）',
    'prior_amount': '上年金额',
}


def _statement_for(row_code: str, report: dict) -> tuple[str, int]:
    text = str(row_code)
    prefix = text.split('-')[0].upper()
    if prefix in STATEMENT_BY_PREFIX and '-' in text:
        try:
            return STATEMENT_BY_PREFIX[prefix], int(text.split('-', 1)[1])
        except ValueError:
            raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                                data={'details': f'警告行次格式无效：{row_code}'}) from None
    matches = []
    for statement in STATEMENT_PREFIX:
        for row in report.get(statement) or []:
            if str(row.get('line_no')) == text:
                matches.append((statement, row.get('line_no')))
    if len(matches) == 1:
        return matches[0]
    reason = '行次在多张报表重复，请带 BS-/IS-/CF- 前缀' if matches else f'警告行次无法定位：{row_code}'
    raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID, data={'details': reason})


def _latest_decision(db: Session, account_id: int, warning_id: int):
    return db.query(TodoDecision).filter(
        TodoDecision.account_id == account_id,
        TodoDecision.task_key == warning_task_key(warning_id),
    ).order_by(TodoDecision.revision.desc()).first()


def _source_summary(trace: dict) -> str:
    if trace.get('source_summary'):
        return trace['source_summary']
    components = trace.get('components') or []
    if not components:
        return '规则待补充' if trace.get('status') == 'unknown' else '无逐项来源'
    parts = [f"{item.get('label')} {item.get('amount')}" for item in components[:3]]
    if len(components) > 3:
        parts.append(f'等{len(components)}项')
    return '；'.join(parts)


def _source_refs(db: Session, warning: ReportWarning, version) -> list[dict]:
    """草稿的来源引用：一律经值对象构形，标识缺失或不可回查的落缺口不发假链接（#210）。"""
    links = list_source_links(db, warning.account_id, 'warning', f'warning:{warning.id}')
    refs = [SourceRef(link['source_type'], link['source_id']).to_dict(
        role=link['role'], amount=link['amount'], period=link['period'],
        as_of=link['as_of'], verification=link['verification'], note=link['note'],
    ) for link in links]
    if warning.source_url:
        # 外部页面没有系统内主键，按报表族的字符串定位符落标识（#203 第 11 条的复合键例外）
        refs.append(SourceRef.report(
            ReportSourceKind.USER_STATEMENT, warning.source_url).to_dict(
            role='evidence', verification=ReportVerification.UNVERIFIED,
            note=f"税务网页：{warning.source_url}（查阅 {warning.source_date or '日期未记'}）",
        ))
    if version is not None:
        refs.append(SourceRef.report(
            ReportSourceKind.REPORT_VERSION, version.id).to_dict(
            role='baseline', verification=ReportVerification.SYSTEM_QUERY, note='固定报表版本',
        ))
    return refs


def _difference(system_amount, page_amount):
    if system_amount is None or page_amount is None:
        return None
    return format_amount((_d(system_amount) - _d(page_amount)).quantize(Q2, rounding=ROUND_HALF_UP))



def format_rule_refs(rule_refs) -> str:
    """格式化规则依据；历史 superseded 也算已解析，缺失/待核实才提示补充。"""
    resolved = [ref for ref in rule_refs
                if ref['status'] in ELIGIBLE_STATUSES]
    parts = [f"{ref['id']} {ref['title']}" for ref in resolved]
    if any(ref['status'] not in ELIGIBLE_STATUSES for ref in rule_refs):
        parts.append('规则待补充')
    return '、'.join(parts) if parts else '规则待补充'

def build_preview(db: Session, account_id: int, data) -> dict:
    warning = load_warning(db, account_id, data.warning_id)
    version = None
    if data.version_id is not None:
        version = load_version(db, account_id, data.version_id)
        bound_anchor = anchor_key(version.report_type, version.period_start, version.period_end)
        if bound_anchor != warning.anchor_key:
            raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                                data={'details': '说明草稿版本与警告不属于同一报表锚点'})
    elif warning.version_id is not None:
        version = load_version(db, account_id, warning.version_id)

    if version is not None:
        report = version.snapshot
        trace_kwargs = {'version_id': version.id}
    else:
        report, _version, _anchor, _fingerprint = resolve_report_target(
            db, account_id, anchor=warning.anchor_key,
        )
        trace_kwargs = {'anchor': warning.anchor_key}

    statement, line_no = _statement_for(warning.row_code, report)
    line_code = f'{STATEMENT_PREFIX[statement]}-{line_no}'
    column = (warning.column_code
              if warning.column_code in VALID_COLUMNS[statement]
              else DEFAULT_COLUMN[statement])
    trace = build_number_trace(db, account_id, statement=statement, line=line_code,
                               column=column, warning_id=warning.id, **trace_kwargs)
    column_label = COLUMN_LABELS.get(column, column)
    statement_label = STATEMENT_LABELS[statement]
    field_label = warning.field_label or (trace.get('line') or {}).get('label') or line_code
    decision = _latest_decision(db, account_id, warning.id)
    rule_ids = list((decision.payload or {}).get('rule_ids') or []) if decision else []
    if line_no == 0 and not rule_ids:
        rule_ids = [rule.get('id') for rule in (trace.get('rules') or [])
                    if rule.get('id') and rule.get('id') != 'RULE-PENDING']
    page_current = warning.current_value
    page_expected = warning.expected_value
    unit_note = '' if warning.unit == '元' else f'（页面单位：{warning.unit}；系统账面单位：元，需换算后核对）'
    difference = _difference(trace.get('amount'), page_current) if warning.unit == '元' else None
    source_summary = _source_summary(trace)
    note = data.extra_note.strip() or '待核实'
    period = f'{warning.period_start} 至 {warning.period_end}'
    rule_refs = describe_rule_refs(db, rule_ids, as_of=warning.period_end,
                                   account_id=account_id)
    rules = format_rule_refs(rule_refs)
    if line_no == 0:
        title = f'{field_label}（{warning_check_label(warning.check_code)}）差异说明'
    else:
        title = f'{statement_label}第{line_no}行{field_label}（{column_label}）差异说明'
    locator = (f'内部校验 / {field_label} / {column_label}' if line_no == 0
               else f'{statement_label} / 第{line_no}行 / {field_label} / {column_label}')
    table_label = '内部校验' if line_no == 0 else statement_label
    line_label = field_label if line_no == 0 else f'第{line_no}行 {field_label}'

    source_title = {
        'external_tax_page': '税务网页提示',
        'internal_check': '内部校验提示',
        'user_note': '用户备注',
    }.get(warning.source, '警告原文')
    body_plain = '\n'.join([
        f'{source_title}：{warning.source_text or "未保存原文"}',
        '',
        f'定位：{locator} / 单位：{warning.unit}',
        f'涉及期间：{period}',
        f'页面值：{column_label} {format_amount(page_current, warning.unit) or "未提供"}；'
        f'期望值 {format_amount(page_expected, warning.unit) or "未提供"}（{COLUMN_MEANING.get(column, column)}）'
        f'{unit_note}',
        f'系统账面：{trace.get("amount") or "待确认"}',
        f'差额（系统 - 页面）：{difference or "待确认"}{unit_note}',
        f'来源：{source_summary}',
        f'原因：{note}',
        '处理：不在系统中修改本期发生额去凑校验；保留差异待核实。',
        f'依据：{rules}',
    ])
    body_markdown = '\n'.join([
        f'### {source_title}', warning.source_text or '未保存原文', '',
        '### 定位',
        f'- 表：{table_label}',
        f'- 行次：{line_label}',
        f'- 列名：{column_label}',
        f'- 单位：{warning.unit}',
        f'- 涉及期间：{period}', '',
        '### 页面值与系统账面',
        f'- 页面值：{column_label} {format_amount(page_current, warning.unit) or "未提供"}',
        f'- 期望值：{format_amount(page_expected, warning.unit) or "未提供"}'
        f'（{COLUMN_MEANING.get(column, column)}）{unit_note}',
        f'- 系统账面：{trace.get("amount") or "待确认"}',
        f'- 差额（系统 - 页面）：{difference or "待确认"}{unit_note}', '',
        '### 来源与处理',
        f'- 来源：{source_summary}',
        f'- 原因：{note}',
        '- 处理：不在系统中修改本期发生额去凑校验；保留差异待核实。',
        f'- 依据：{rules}',
    ])
    return {
        'title': title,
        'body_markdown': body_markdown,
        'body_plain': body_plain,
        'target_key': f'{statement}:{line_code}',
        'rule_ids': rule_ids,
        'source_refs': _source_refs(db, warning, version),
    }
