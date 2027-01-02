"""数字下钻入口：协调取数、版本来源、历史比较、规则与解释工作流。

金额取报表快照；分域只读服务各自提供证据，不写入会计数据。
"""
from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

import models
from crud.finance._snapshot import LedgerSnapshot
from errors import BusinessError, ErrorCode
from knowledge.case_judgement import (CaseContext, attach_case_judgements)
from knowledge.report_rows import row_data_keys
from knowledge.resolver import RuleVersionConflict
from models_reporting import (
    ReportExplanationDraft,
    ReportWarning,
)
from services.report_contract import (
    DEFAULT_COLUMN, STATEMENT_LABELS, STATEMENTS,
    format_amount, load_warning, resolve_report_target, serialize_explanation,
    serialize_warnings,
)
from services.report_assembly import (
    collect_unknowns, trace_balance, trace_source_summary,
)

from services.report_labels import warning_check_label
from account_codes import ACCUMULATED_DEPRECIATION
from source_ref import collect_source_gaps

from services.report_trace_snapshot import (
    find_trace_row, snapshot_ledger_id, trace_amount, trace_components,
    trace_line_code, trace_periods,
)
from services.report_trace_comparison import (
    compare_trace_row, previous_trace_period, require_saved_snapshot,
    require_trace_report_type, trace_baseline_diff,
)
from services.report_trace_sources import (
    require_frozen_source_scope, row_source_links, saved_column_sources,
)
from services.report_trace_rules import rules_for_components, trace_conflict_rule

# 保留既有调用方的入口，实际业务 owner 见所属服务。
from services.report_assembly import resolve_coverage_status as resolve_coverage_status
from services.report_trace_snapshot import SnapshotFactSource as SnapshotFactSource, _aml_rows as _aml_rows
from services.report_trace_sources import (
    attach_display_refs as attach_display_refs,
    build_version_source_chain as build_version_source_chain,
    version_source_target_key as version_source_target_key,
    ROW_SOURCE_TARGET_TYPES as ROW_SOURCE_TARGET_TYPES,
    SOURCE_DISPLAY_MODELS as SOURCE_DISPLAY_MODELS,
)
from services.report_trace_rules import (
    ACCOUNT_TAX_TYPES as ACCOUNT_TAX_TYPES, LINE_TAX_TYPES as LINE_TAX_TYPES,
    rules_for_trace as rules_for_trace,
)

# 既有测试/调用方的旧名称指向同一实现，不另建比较口径。
_previous_period = previous_trace_period
_report_type = require_trace_report_type

logger = logging.getLogger('inventory')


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


def _line_no_from_code(line) -> int | None:
    try:
        return int(str(line).rsplit('-', 1)[-1])
    except (TypeError, ValueError):
        return None


def _synthetic_warning_for(db: Session, account_id: int, *, statement: str, line: str,
                           column: str | None, version_id: int | None,
                           anchor: str | None):
    line_code = trace_line_code(statement, 0)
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
    if version_id is not None:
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
    warning = None
    if warning_id is not None:
        warning = load_warning(db, account_id, warning_id)
        if _line_no_from_code(line) == 0:
            expected = trace_line_code(statement, 0)
            if str(warning.row_code).upper() != expected.upper():
                raise BusinessError(
                    code=ErrorCode.REPORT_TRACE_INVALID,
                    data={'details': f'警告行次与下钻行次不一致：{warning.row_code}/{expected}'},
                )
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column,
                                       version_id=version_id, anchor=anchor)
    elif _line_no_from_code(line) == 0:
        warning = _synthetic_warning_for(
            db, account_id, statement=statement, line=line, column=column,
            version_id=version_id, anchor=anchor,
        )
        if warning is not None:
            return build_warning_trace(db, account_id, warning=warning,
                                       statement=statement, column=column,
                                       version_id=version_id, anchor=anchor)
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor,
    )
    if version is not None:
        require_saved_snapshot(version, report, account_id)
    row = find_trace_row(report, statement, line)
    column = column or DEFAULT_COLUMN[statement]
    row_amount = trace_amount(row, column)
    line_code = trace_line_code(statement, row.get('line_no'))
    if warning is not None and (warning.anchor_key != resolved_anchor
            or warning.row_code != line_code or (warning.column_code and warning.column_code != column)
            or (version is not None and warning.version_id != version.id)):
        raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                            data={'details': '警告归属版本、属期或行列与请求的下钻目标不一致'})

    period_start = report['period_start']
    period_end = report['period_end']

    if version is not None:
        from services.general_ledger_identity import get_existing_ledger
        ledger = get_existing_ledger(db, account_id)
        ledger_id = ledger.id if ledger is not None else None
        snapshot_sources = saved_column_sources(row, column)
        require_frozen_source_scope(db, account_id, ledger_id, snapshot_sources)
        # 既有持久化链只保留去重的来源引用，不保存完整组成项。
        # 即便金额相同，也不能用现在的业务组成替代保存时的证据。
        sn = None
        components = []
        difference, coverage = None, 'unknown'
    else:
        start, end, opening_at = trace_periods(report, statement, column)
        sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                            period_end=end, opening_at=opening_at)
        ledger_id = snapshot_ledger_id(sn)
        snapshot_sources = []
        components = trace_components(db, report, sn, statement, row, column, start, end,
                                     row_amount, account_id=account_id)
        difference, coverage = trace_balance(row_amount, components)
    warnings = _warnings_for(db, account_id, resolved_anchor, line_code, column, version=version)
    drafts = _drafts_for(db, account_id, resolved_anchor, statement, line_code, version=version)
    baseline = trace_baseline_diff(db, account_id, period_end, statement, line_code, version=version)
    draft_rule_ids = {rule for draft in drafts for rule in (draft.get('rule_ids') or [])}
    rule_meta = {'tax_rule_ids': [], 'line_gap_reason': ''}
    try:
        rule_meta = rules_for_components(
            db, components, statement, row.get('line_no'),
            as_of=period_end, account_id=account_id,
        )
        rule_ids = set(rule_meta['rule_ids']) | draft_rule_ids
        rules = rules_for_trace(db, sorted(rule_ids), as_of=period_end, account_id=account_id)
    except RuleVersionConflict:
        logger.exception('报表行规则版本冲突 statement=%s line=%s', statement, line)
        rules = [trace_conflict_rule(
            ErrorCode.KNOWLEDGE_RULE_VERSION_CONFLICT,
            '规则版本冲突，需人工核对规则生效期；金额下钻不受影响')]
    pending_gap = rule_meta.get('line_gap_reason') or '知识库没有该报表行的生效规则'
    for rule in rules:
        if rule.get('id') == 'RULE-PENDING':
            rule['gap_reason'] = rule.get('gap_reason') or pending_gap
    if sn is not None:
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
    unknowns = collect_unknowns(report, row, difference, row_amount)
    # 来源标识为空的组成项已在装配处落为缺口，行级再汇总一次，不能只留在组成项里
    unknowns.extend(collect_source_gaps(components))
    keys = row_data_keys(statement, row.get('line_no'))
    if version is not None:
        unknowns.insert(0, {
            'code': 'historical_components_unavailable', 'item': row.get('name'), 'amount': None,
            'message': '该版本只保存报表金额及原始来源引用，未固化完整逐笔组成，不能用当前明细冒充原版本；需核对原始凭证。',
        })
    elif not components:
        unknowns.insert(0, {
            'code': 'no_data_keys' if not keys else 'no_components',
            'item': row.get('name'), 'amount': None,
            'message': ('该报表行没有取数键，系统无法拆出逐笔组成项；金额不能当作0解释'
                        if not keys else
                        '该报表行有取数键，但本期没有可列示的逐笔组成项；空白或0不代表已经核对'),
        })
    source_links = ([] if version is not None and column != DEFAULT_COLUMN[statement] else
                    row_source_links(db, account_id, statement, line_code, version, ledger_id=ledger_id))
    # 可读单据标识在出口层补齐：票面已带单号就直取，否则按类型回查原表（#237）
    attach_display_refs(db, account_id, [
        *source_links,
        *snapshot_sources,
        *(source for item in components for source in (item.get('sources') or [])),
    ])
    if version is not None:
        for link in source_links:
            link['source_basis'] = 'saved_version_link'
        for ref in [*source_links, *snapshot_sources]:
            if ref.get('display_ref'):
                ref['display_ref_basis'] = 'current_locator_only'
    source_summary = trace_source_summary(components, source_links or snapshot_sources)
    formula = ' + '.join(
        f"{item['label']} {item['amount']}" for item in components
    ) if components else str(row.get('name') or '')
    try:
        comparison = compare_trace_row(db, account_id, report, version, statement, row,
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
        'difference': {'amount': format_amount(difference),
                       'reason': ('原版本未固化完整组成项，无法核对逐项差额' if version is not None else
                                  None if difference in (None, 0) else
                                  '没有逐笔组成项，整行金额保留为未解释来源' if not components else
                                  '组成项与报表金额差额，保留为未解释来源')},
        'unexplained_balance': format_amount(difference),
        'unknowns': unknowns,
        'rules': rules,
        'tax_rule_ids': rule_meta.get('tax_rule_ids', []),
        'source_summary': source_summary,
        'source_links': source_links,
        **({'snapshot_sources': snapshot_sources, 'rules_basis': 'current_catalog_as_of_period',
            'components_basis': 'historical_unavailable', 'warnings_basis': 'current_anchor_workflow'}
           if version is not None else {}),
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
                        statement: str, column: str | None = None,
                        version_id: int | None = None, anchor: str | None = None) -> dict:
    """虚拟警告行只展示自己的来源，不能以同账其他版本替代请求的报表。"""
    if version_id is None and anchor is None:
        version_id, anchor = warning.version_id, warning.anchor_key
    report, version, resolved_anchor, fingerprint = resolve_report_target(
        db, account_id, version_id=version_id, anchor=anchor)
    if (warning.anchor_key != resolved_anchor
            or (version is not None and warning.version_id != version.id)
            or (column and warning.column_code and column != warning.column_code)):
        raise BusinessError(code=ErrorCode.REPORT_TRACE_INVALID,
                            data={'details': '警告归属版本、属期或列与请求的下钻目标不一致'})
    if version is not None:
        require_saved_snapshot(version, report, account_id)
    column = column or warning.column_code or DEFAULT_COLUMN[statement]
    period_start = warning.period_start or report.get('period_start')
    period_end = warning.period_end or report.get('period_end')
    components = [] if version is not None else _synthetic_components(db, warning)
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
