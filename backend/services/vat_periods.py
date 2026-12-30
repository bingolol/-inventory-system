"""增值税属期：按确认的身份边界解析申报类型与区间。"""
from __future__ import annotations

from services.tax_declaration_versions import active_version

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

import models
from enums import TaxpayerType, VatFilingCycle, ACCOUNT_KIND_INDIVIDUAL_BUSINESS
from errors import BusinessError, ErrorCode
from services.taxpayer_history import identity_segments
from policy.taxpayer_context import vat_filing_cycle_for_type, vat_declaration_period_of
from models_finance import VATDeclaration
from utils.period import (month_start, next_month_start,
                          quarter_start, next_quarter_start, vat_calendar_window)

_VAT_IDENTITY_TYPES = (TaxpayerType.SMALL_SCALE, TaxpayerType.GENERAL)


def resolve_vat_period(db: Session, account_id: int, period: str,
                       taxpayer_type: str | None = None) -> dict:
    """按确认的身份边界解析 VAT 属期类型与区间。

    小规模按明确配置，其他身份保留既有周期；格式不是身份，
    匹配不到所属期的身份和周期时报错。
    """
    window = vat_calendar_window(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    segments = identity_segments(db, account, window["start"], window["end_exclusive"])
    filing_cycle = VatFilingCycle.QUARTERLY if window["is_quarter"] else VatFilingCycle.MONTHLY
    if taxpayer_type is not None and taxpayer_type not in _VAT_IDENTITY_TYPES:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "纳税人类型必须是小规模纳税人或一般纳税人",
            "taxpayer_type": taxpayer_type})
    matching = [index for index, segment in enumerate(segments)
                if vat_filing_cycle_for_type(account, segment.taxpayer_type) == filing_cycle
                and (taxpayer_type is None or segment.taxpayer_type == taxpayer_type)]
    if not matching:
        raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
            "period": period, "taxpayer_type": taxpayer_type})
    # 现有快照按账本+属期唯一，不能把两种身份同一月混成一张或静默遗漏一段。
    cadence_types = {segment.taxpayer_type for segment in segments
                     if vat_filing_cycle_for_type(account, segment.taxpayer_type) == filing_cycle}
    if len(cadence_types) != 1:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
            f"属期 {period} 内有不同身份的同周期申报段，当前快照无法独立保存；请核对核定依据")})
    taxpayer_type = segments[matching[0]].taxpayer_type
    if matching != list(range(matching[0], matching[-1] + 1)):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": (
            f"属期 {period} 内身份多次切换，无法用一个申报区间覆盖；请核对身份历史")})
    range_start = segments[matching[0]].start
    range_end_exclusive = segments[matching[-1]].end_exclusive
    return {
        "period": period,
        "taxpayer_type": taxpayer_type,
        "is_quarter": window["is_quarter"],
        "period_start": range_start,
        "period_end": range_end_exclusive - timedelta(days=1),
        "start_at": datetime.combine(range_start, datetime.min.time()),
        "end_at": datetime.combine(range_end_exclusive, datetime.min.time()),
    }


def declaration_periods_for_window(db: Session, account_id: int,
                                   start, end_exclusive) -> list[dict]:
    """列出查询窗口（左闭右开日期）内已确认身份段适用的申报属期，按段返回。

    与 #82 declaration-status 用同一套身份和周期解析，每段区间取该属期的
    完整身份边界（resolve_vat_period），不是窗口交集。
    属期多次切换无法用单一区间覆盖时由 resolve_vat_period 明确报错，不合并两段。
    """
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    labels: list[str] = []
    for segment_start, segment_end, taxpayer_type, _record in identity_segments(
            db, account, start, end_exclusive):
        cycle = vat_filing_cycle_for_type(account, taxpayer_type)
        quarterly = cycle == VatFilingCycle.QUARTERLY
        cursor = quarter_start(segment_start) if quarterly else month_start(segment_start)
        advance = next_quarter_start if quarterly else next_month_start
        while cursor < segment_end:
            labels.append(vat_declaration_period_of(account, cursor, taxpayer_type=taxpayer_type))
            cursor = advance(cursor)
    periods: dict[str, dict] = {}
    for label in dict.fromkeys(labels):
        periods[label] = resolve_vat_period(db, account_id, label)
    return sorted(periods.values(),
                  key=lambda item: (item["period_start"], item["period"]))


def is_legacy_period(db: Session, account_id: int, declaration) -> bool | None:
    """已保存快照是否仍符合当前确认边界；身份不明时返回 None，不改快照。"""
    try:
        resolved = resolve_vat_period(
            db, account_id, declaration.period, taxpayer_type=declaration.taxpayer_type)
    except BusinessError as error:
        if error.code in (ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED,
                          ErrorCode.ACCOUNT_NOT_FOUND):
            return None
        return True
    return (declaration.period_start != resolved["period_start"]
            or declaration.period_end != resolved["period_end"]
            or declaration.taxpayer_type != resolved["taxpayer_type"])


def conflicting_cycle_declarations(db: Session, account_id: int, start, end_exclusive):
    """现配置与已经保存的同账本小规模快照冲突时保留原证据，不推定历史周期。

    仅检查不相符的月/季标签，身份切换本身仍由既有历史解析器处理。
    """
    account = db.get(models.Account, account_id)
    if not account or account.type != ACCOUNT_KIND_INDIVIDUAL_BUSINESS:
        return []
    snapshots = db.query(VATDeclaration).filter(active_version(VATDeclaration),
        VATDeclaration.account_id == account_id,
        VATDeclaration.taxpayer_type == TaxpayerType.SMALL_SCALE,
        VATDeclaration.period_start < end_exclusive,
        VATDeclaration.period_end >= start,
    ).all()
    if not snapshots:
        return []
    cycle = vat_filing_cycle_for_type(account, TaxpayerType.SMALL_SCALE)
    return [item.period for item in snapshots
            if ("-Q" in item.period) != (cycle == VatFilingCycle.QUARTERLY)]


def require_cycle_evidence(db: Session, account_id: int, start, end_exclusive):
    conflicts = conflicting_cycle_declarations(db, account_id, start, end_exclusive)
    if conflicts:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": "现申报周期与已保存申报属期冲突，须核对税务机关原始依据；保留旧快照，不重记",
            "conflicting_periods": conflicts,
        })


def annotate_cycle_status(db: Session, account_id: int, status: dict, resolved: dict) -> dict:
    conflicts = conflicting_cycle_declarations(
        db, account_id, resolved["period_start"], resolved["period_end"] + timedelta(days=1))
    if conflicts:
        # 保留对应属期与已登记回款证据，不以错误口径推断已申报/缴清。
        status.update(status="缺项待核", declared_amount=None, suggested_amount=None,
                      remaining_amount=None, debit_lines=[], cycle_conflict_periods=conflicts)
    return status


def check_monthly_exemption_history(db: Session, account_id: int, period: str,
                                    start, end_exclusive, target):
    """检查既有减免凭证与本月周期一致；不冲红或补记历史。

    返回有效月度原凭证；原季度结转或已结期缺/不符时停下。
    """
    from decimal import Decimal
    from operation_result import EntityType
    from services.accounting_periods import effective_close_moves, get_ledger, is_period_closed
    from utils.period import period_hash
    ledger = get_ledger(db, account_id)
    if ledger is None:
        return []
    active = effective_close_moves(db, ledger.id, start, end_exclusive, EntityType.VAT_EXEMPTION.value)
    source_id = period_hash(period, "monthly_exemption")
    if any(move.source_id != source_id for move in active):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": f"{period} 存在旧口径增值税减免结转，请核对原税务周期与凭证，不自动改账"})
    if active and (len(active) != 1 or Decimal(str(active[0].amount_total_l2)) != target):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": f"{period} 已有减免结转且与本月测算不同，请核对申报与更正依据"})
    if not active and target > 0 and is_period_closed(db, account_id, start):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": f"{period} 已结账但缺本月减免结转，须核对原期而非自动改写历史"})
    return active
