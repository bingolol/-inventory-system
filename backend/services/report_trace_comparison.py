"""下钻的只读比较：年初/上期、固定版本指纹、历史原件及基准差异。

保存版本缺逐笔组成时保留缺口；不以当前业务数据补造历史组成。
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import get_args

from sqlalchemy.orm import Session

from crud.finance._snapshot import LedgerSnapshot
from enums import ReportBaselineStatus
from errors import BusinessError, ErrorCode
from models_reporting import (
    ReportBaselineDecision, ReportEvidence, ReportEvidenceReview, ReportVersion,
)
from services.report_contract import (
    format_amount,
)
from services.report_assembly import (
    component_attribution,
    component_change_rows,
)

from services.report_metrics import review_history_rows
from services.report_versions import current_report
from services.report_identity import report_fingerprint
from services.report_reads import report_field_missing_error, require_report_field
from schemas.report_contract import ReportType
from utils import Q2
from utils.price import ROUND_HALF_UP
from utils.period import quarter_start_of_date

from services.report_trace_snapshot import (
    find_trace_row, trace_amount, trace_components,
    trace_periods,
)


def require_saved_snapshot(version, report: dict, account_id: int) -> None:
    if (not isinstance(report, dict) or report_fingerprint(report) != version.snapshot_sha256
            or report.get('account_id', account_id) != account_id
            or report.get('report_type') != version.report_type
            or report.get('period_start') != version.period_start
            or report.get('period_end') != version.period_end):
        raise BusinessError(code=ErrorCode.REPORT_EVIDENCE_INVALID,
                            data={'reason': '固定报表内容、所属账套或期间与原版本指纹不符'})


def require_trace_report_type(report: dict) -> str:
    """未知报表类型不能按月报或年报猜测。"""
    report_type = require_report_field(report, 'report_type', '报表类型')
    if report_type == '':
        raise report_field_missing_error('report_type', '报表类型')
    if report_type not in get_args(ReportType):
        raise BusinessError(code=ErrorCode.REPORT_CONTRACT_INVALID,
                            data={'details': f'不支持的报表类型：{report_type}'})
    return report_type


def previous_trace_period(report_type: str, period_start: str) -> tuple[str, str]:
    """同类型前一期间：月报→上月，季报→上季度，年报→上一年。"""
    report_type = require_trace_report_type({'report_type': report_type})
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


def _column_components(db: Session, account_id: int, report: dict, statement: str,
                       row: dict, column: str) -> list[dict]:
    """按指定列（年初/期末）重新计算组成项；与下钻口径共用同一快照规则。"""
    start, end, opening_at = trace_periods(report, statement, column)
    sn = LedgerSnapshot(db, account_id, bs_cutoff=end, period_start=start,
                        period_end=end, opening_at=opening_at)
    return trace_components(db, report, sn, statement, row, column, start, end,
                           trace_amount(row, column), account_id=account_id)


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


def compare_trace_row(db: Session, account_id: int, report: dict, version, statement: str,
                    row: dict, column: str, components: list[dict], baseline=None) -> dict:
    """期末 vs 年初（资产负债表）或本期 vs 同类型前一期间（利润表/现金流量表）。"""
    if column == 'prior_amount':
        return {
            'available': False,
            'reason': '上年列不与本期/上期比较；请下钻本期或本年累计列查看变化。',
            'component_changes': [], 'historical': [], 'readonly': True,
            'note': '变化解释只读：不改变金额，也不自动生成结论。',
        }
    report_type = require_trace_report_type(report)
    current_components = components
    prior_components = []
    saved_prior_without_components = False
    if statement == 'balance_sheet':
        current_amount = trace_amount(row, 'end_amount')
        prior_amount = trace_amount(row, 'start_amount')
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
        current_amount = trace_amount(row, column)
        prior_start, prior_end = previous_trace_period(report_type, report['period_start'])
        saved = _saved_version_for_period(db, account_id, report_type, prior_start, prior_end)
        if saved is not None:
            prior_report = saved.snapshot
            require_saved_snapshot(saved, prior_report, account_id)
            prior_source, prior_source_label, prior_version_id = (
                'saved_version', '保存版本', saved.id)
            saved_prior_without_components = True
        else:
            prior_report = current_report(db, account_id, report_type, prior_end)
            prior_source, prior_source_label, prior_version_id = (
                'recalculated', '实时重算', None)
        prior_row = find_trace_row(prior_report, statement, row.get('line_no'))
        prior_amount = trace_amount(prior_row, column)
        prior_period = f'{prior_start}~{prior_end}'
        basis, basis_label = 'prior_period', '本期 vs 上期'
        if components and not saved_prior_without_components:
            p_start, p_end, p_opening = trace_periods(prior_report, statement, column)
            sn = LedgerSnapshot(db, account_id, bs_cutoff=p_end, period_start=p_start,
                                period_end=p_end, opening_at=p_opening)
            prior_components = trace_components(
                db, prior_report, sn, statement, prior_row, column, p_start, p_end,
                prior_amount, account_id=account_id)

    change = ((current_amount - prior_amount).quantize(Q2, rounding=ROUND_HALF_UP)
              if current_amount is not None and prior_amount is not None else None)
    # 原保存版本缺完整组成明细，不能以现在的同额业务解释它的变化；金额差仍如实展示。
    changes = ([] if saved_prior_without_components else component_change_rows(
        current_components or [], prior_components or [], current_amount, prior_amount))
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
        **component_attribution(changes, change),
        'historical': historical,
        'historical_note': historical_note,
    }
    if saved_prior_without_components or version is not None:
        comparison['attribution_note'] = '保存版本未固化完整逐笔组成，差额仅按报表金额比较，不用当前明细冒充历史归因。'
    if statement == 'balance_sheet' and column == 'start_amount':
        comparison['note'] = '本区块按本行期末与年初列对比，与当前查看的年初列无关；变化解释只读。'
    return comparison


def trace_baseline_diff(db: Session, account_id: int, period_end: str, statement: str,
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
        query = query.filter(ReportBaselineDecision.status.in_((ReportBaselineStatus.ACTIVE, ReportBaselineStatus.SUPERSEDED)))
    rows = query.order_by(ReportBaselineDecision.revision.desc()).all()
    for row in rows:
        for item in row.difference_items or []:
            if item.get('line_code') == line_code or str(item.get('line_no')) == line_code.split('-')[-1]:
                return {'baseline_decision_id': row.id, **item}
    return None
