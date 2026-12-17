"""报表快照及逐行差异查询，不更新会计数据或历史快照。"""

from __future__ import annotations

from sqlalchemy.orm import Session
import models
from errors import BusinessError, ErrorCode
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from crud.finance import generate_cwbb_xqykjzz
from services.report_identity import report_fingerprint


def current_report(db: Session, account_id: int, report_type: str, date: str) -> dict:
    """复用软件及助手的分类报表，不另建账务口径。"""
    account = db.get(models.Account, account_id)
    return generate_cwbb_xqykjzz(db, account_id, report_type, date, account)


def require_current_report_for_save(db: Session, account_id: int, data) -> dict:
    """保存前再次核对已选账本、期间和数据指纹；预演也用同一只读检查。"""
    report = current_report(db, account_id, data.report_type, data.date.isoformat())
    if report_fingerprint(report) != data.expected_fingerprint:
        raise BusinessError(code=ErrorCode.REPORT_VERSION_STALE)
    return report


def report_differences(saved: dict, current: dict) -> list[dict]:
    """列出确定的金额差异，未知值不转换成0或用于凑平。"""
    differences = []
    for statement in ('balance_sheet', 'income_statement', 'cash_flow_statement'):
        columns = ('end_amount', 'start_amount') if statement == 'balance_sheet' else (
            ('cumulative_amount', 'prior_amount') if saved['report_type'] == 'annual' else ('period_amount', 'cumulative_amount'))
        current_rows = {row['line_no']: row for row in current[statement]}
        for row in saved[statement]:
            for column in columns:
                old, new = row[column], current_rows[row['line_no']][column]
                if old == new:
                    continue
                def money(value):
                    return str(_d(value).quantize(Q2, rounding=ROUND_HALF_UP)) if value is not None else None
                delta = (_d(new) - _d(old)).quantize(Q2, rounding=ROUND_HALF_UP) if old is not None and new is not None else None
                differences.append({'statement': statement, 'line_no': row['line_no'], 'name': row['name'],
                    'column': column, 'saved_amount': money(old), 'current_amount': money(new),
                    'difference': str(delta) if delta is not None else None})
    return differences


def load_version(db: Session, account_id: int, version_id: int) -> models.ReportVersion:
    """只查当前账本的固定版本，跨账本与不存在均返回不存在。"""
    version = db.query(models.ReportVersion).filter_by(account_id=account_id, id=version_id).first()
    if version is None:
        raise BusinessError(code=ErrorCode.REPORT_VERSION_NOT_FOUND, data={'version_id': version_id})
    return version


def version_detail(db: Session, account_id: int, version_id: int) -> dict:
    """返回原快照和当前差异，读取不会覆盖原版本。"""
    version = load_version(db, account_id, version_id)
    current = current_report(db, account_id, version.report_type, version.reference_date)
    fingerprint = report_fingerprint(current)
    from services.report_evidence import evidence_summary
    return {'id': version.id, 'account_id': account_id, 'report_type': version.report_type,
        'date': version.reference_date, 'period_start': version.period_start, 'period_end': version.period_end,
        'basis_note': version.basis_note, 'snapshot': version.snapshot,
        'snapshot_sha256': version.snapshot_sha256, 'current_sha256': fingerprint,
        'stale': fingerprint != version.snapshot_sha256,
        'differences': report_differences(version.snapshot, current),
        'created_at': version.created_at.isoformat(), **evidence_summary(db, account_id, version_id, current)}
