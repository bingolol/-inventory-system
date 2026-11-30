"""增值税属期：按确认的身份边界解析申报类型与区间。"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

import models
from enums import TaxpayerType
from errors import BusinessError, ErrorCode
from services.taxpayer_history import identity_segments
from utils.period import (month_period_of, month_start, next_month_start,
                          quarter_period_of, vat_calendar_window)

_VAT_IDENTITY_TYPES = (TaxpayerType.SMALL_SCALE, TaxpayerType.GENERAL)


def resolve_vat_period(db: Session, account_id: int, period: str,
                       taxpayer_type: str | None = None) -> dict:
    """按确认的身份边界解析 VAT 属期类型与区间。

    季度对应小规模、月度对应一般纳税人；格式只是申报节奏，若身份历史里
    没有该节奏对应的身份，抛 VAT_PERIOD_TYPE_MISMATCH，而不是按格式猜类型。
    """
    window = vat_calendar_window(period)
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    segments = identity_segments(db, account, window["start"], window["end_exclusive"])
    cadence_type = (TaxpayerType.SMALL_SCALE if window["is_quarter"]
                    else TaxpayerType.GENERAL)
    present_types = {segment.taxpayer_type for segment in segments}
    if taxpayer_type:
        if taxpayer_type not in _VAT_IDENTITY_TYPES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "纳税人类型必须是小规模纳税人或一般纳税人",
                      "taxpayer_type": taxpayer_type},
            )
        if taxpayer_type != cadence_type or taxpayer_type not in present_types:
            raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
                "period": period, "taxpayer_type": taxpayer_type})
    else:
        taxpayer_type = cadence_type
        if taxpayer_type not in present_types:
            raise BusinessError(code=ErrorCode.VAT_PERIOD_TYPE_MISMATCH, data={
                "period": period,
                "taxpayer_type": (TaxpayerType.GENERAL
                                  if cadence_type == TaxpayerType.SMALL_SCALE
                                  else TaxpayerType.SMALL_SCALE),
            })
    matching = [index for index, segment in enumerate(segments)
                if segment.taxpayer_type == taxpayer_type]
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

    与 #82 declaration-status 用同一套身份段解析：小规模段按季度、一般纳税人段
    按月；每段区间取该属期的完整身份边界（resolve_vat_period），不是窗口交集。
    属期多次切换无法用单一区间覆盖时由 resolve_vat_period 明确报错，不合并两段。
    """
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    labels: list[str] = []
    for segment_start, segment_end, taxpayer_type, _record in identity_segments(
            db, account, start, end_exclusive):
        if taxpayer_type == TaxpayerType.SMALL_SCALE:
            labels.append(quarter_period_of(segment_start))
            continue
        cursor = month_start(segment_start)
        while cursor < segment_end:
            labels.append(month_period_of(cursor))
            cursor = next_month_start(cursor)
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
