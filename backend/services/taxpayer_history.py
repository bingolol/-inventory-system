"""纳税人身份历史：建账基线、类型变更与历史期间解析。"""
import re
from datetime import date, datetime
from typing import Optional

from sqlalchemy.orm import Session

import models
from errors import BusinessError, ErrorCode

_PERIOD_PATTERN = re.compile(r"[1-9][0-9]{3}-(0[1-9]|1[0-2])")


def _period_of(value) -> str:
    """把日期或已格式化期间统一成 YYYY-MM，非法期间明确报错。"""
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m")
    if isinstance(value, str) and value:
        period = value[:7]
        if _PERIOD_PATTERN.fullmatch(period):
            return period
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": f"期间必须为 YYYY-MM：{value}"})
    return datetime.now().strftime("%Y-%m")


def account_creation_period(account) -> str:
    """返回账本创建月份。"""
    return _period_of(account.created_at)


def _history_rows(db: Session, account_id: int):
    """返回账本的有效身份历史（不预设排序，由调用方按语义排序）。"""
    return db.query(models.TaxpayerTypeHistory).filter(
        models.TaxpayerTypeHistory.account_id == account_id,
        models.TaxpayerTypeHistory.effective_period != "",
    )


def record_initial_history(db: Session, account, taxpayer_type: Optional[str] = None):
    """写入初始身份记录；已有历史时不改动（存量缺基线走补录流程）。"""
    existing = _history_rows(db, account.id).order_by(
        models.TaxpayerTypeHistory.effective_period.asc(),
        models.TaxpayerTypeHistory.id.asc()).first()
    if existing:
        return existing
    row = models.TaxpayerTypeHistory(
        account_id=account.id,
        taxpayer_type_l3=taxpayer_type or account.taxpayer_type_l3 or "small_scale",
        effective_period=account_creation_period(account),
        is_initial=True,
    )
    db.add(row)
    db.flush()
    return row


def record_type_change(db: Session, account, new_type: str,
                       change_period: Optional[str] = None):
    """记录身份变更；首次变更时先补建旧身份的初始记录。"""
    if new_type == account.taxpayer_type_l3:
        return None
    period = _period_of(change_period)
    old_type = account.taxpayer_type_l3 or "small_scale"
    if not _history_rows(db, account.id).first():
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id,
            taxpayer_type_l3=old_type,
            effective_period=min(account_creation_period(account), period),
            is_initial=True,
        ))
        db.flush()
    account.taxpayer_type_l3 = new_type
    same_period = _history_rows(db, account.id).filter(
        models.TaxpayerTypeHistory.effective_period == period,
    ).order_by(models.TaxpayerTypeHistory.id.desc()).first()
    if same_period and not same_period.is_initial:
        same_period.taxpayer_type_l3 = new_type
        same_period.changed_at = datetime.now()
        row = same_period
    else:
        row = models.TaxpayerTypeHistory(
            account_id=account.id,
            taxpayer_type_l3=new_type,
            effective_period=period,
            is_initial=False,
        )
        db.add(row)
    db.flush()
    return row


def historical_taxpayer_type_record_by_account(db: Session, account_id: int, ref_date) -> dict:
    """按账本 ID 读取指定期间身份，避免调用方自行查询 ORM。"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    return historical_taxpayer_type_record(db, account, ref_date)


def historical_taxpayer_type_record(db: Session, account, ref_date) -> dict:
    """返回指定期间适用的身份记录；缺初始基线时拒绝猜测。"""
    if account is None:
        return {"taxpayer_type_l3": "small_scale", "effective_period": "",
                "is_initial": False, "source": "default"}
    ref_period = _period_of(ref_date)
    rows = _history_rows(db, account.id)
    row = rows.filter(models.TaxpayerTypeHistory.effective_period <= ref_period).order_by(
        models.TaxpayerTypeHistory.effective_period.desc(),
        models.TaxpayerTypeHistory.id.desc()).first()
    if row:
        return {"taxpayer_type_l3": row.taxpayer_type_l3,
                "effective_period": row.effective_period,
                "is_initial": bool(row.is_initial),
                "source": "initial" if row.is_initial else "history"}
    earliest = rows.order_by(
        models.TaxpayerTypeHistory.effective_period.asc(),
        models.TaxpayerTypeHistory.id.asc()).first()
    if earliest and earliest.is_initial:
        return {"taxpayer_type_l3": earliest.taxpayer_type_l3,
                "effective_period": earliest.effective_period,
                "is_initial": True, "source": "initial"}
    if earliest:
        raise BusinessError(
            code=ErrorCode.TAXPAYER_HISTORY_INCOMPLETE,
            data={"account_id": account.id, "period": ref_period},
            action_data={"account_id": account.id, "period": ref_period},
        )
    return {"taxpayer_type_l3": account.taxpayer_type_l3 or "small_scale",
            "effective_period": "", "is_initial": False, "source": "current"}


def resolve_historical_taxpayer_type(db: Session, account, ref_date) -> str:
    """返回 ref_date 所属月份生效的类型；历史缺基线时拒绝猜测。"""
    return historical_taxpayer_type_record(db, account, ref_date)["taxpayer_type_l3"]


def audit_initial_history(db: Session, account_id: Optional[int] = None):
    """按账本检查是否有初始身份记录。"""
    query = db.query(models.Account)
    if account_id is not None:
        query = query.filter(models.Account.id == account_id)
    result = []
    for account in query.order_by(models.Account.id).all():
        creation_period = account_creation_period(account)
        history = _history_rows(db, account.id).order_by(
            models.TaxpayerTypeHistory.effective_period.asc(),
            models.TaxpayerTypeHistory.id.asc()).all()
        earliest = history[0].effective_period if history else None
        if not history:
            status = "auto_backfill"
        elif any(row.is_initial for row in history):
            status = "ok"
        else:
            status = "needs_review"
        result.append({
            "account_id": account.id,
            "account_name": account.name,
            "current_type": account.taxpayer_type_l3,
            "creation_period": creation_period,
            "earliest_period": earliest,
            "status": status,
        })
    return result


def backfill_initial_history(db: Session, account_id: int,
                             initial_type: Optional[str] = None,
                             initial_period: Optional[str] = None,
                             apply: bool = False):
    """补录初始身份；无历史账本可按当前类型自动补，已有历史必须显式指定。"""
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND,
                            data={"account_id": account_id})
    creation_period = account_creation_period(account)
    history = _history_rows(db, account.id).order_by(
        models.TaxpayerTypeHistory.effective_period.asc(),
        models.TaxpayerTypeHistory.id.asc()).all()
    base = {
        "account_id": account.id,
        "account_name": account.name,
        "creation_period": creation_period,
        "earliest_period": history[0].effective_period if history else None,
    }
    if not history:
        if initial_type is not None and initial_type not in ("small_scale", "general"):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "初始纳税人类型必须是 small_scale 或 general"})
        chosen_type = initial_type or account.taxpayer_type_l3 or "small_scale"
        chosen_period = _period_of(initial_period) if initial_period else creation_period
        if not apply:
            status = "ready" if (initial_type or initial_period) else "auto_backfill"
            return {**base, "status": status, "taxpayer_type_l3": chosen_type,
                    "effective_period": chosen_period}
        row = models.TaxpayerTypeHistory(
            account_id=account.id,
            taxpayer_type_l3=chosen_type,
            effective_period=chosen_period,
            is_initial=True,
        )
        db.add(row)
        db.flush()
        return {**base, "status": "backfilled", "history_id": row.id,
                "taxpayer_type_l3": row.taxpayer_type_l3,
                "effective_period": row.effective_period}
    if history and any(row.is_initial for row in history):
        return {**base, "status": "ok"}
    if not initial_type or not initial_period:
        return {**base, "status": "needs_review"}
    if initial_type not in ("small_scale", "general"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "初始纳税人类型必须是 small_scale 或 general"})
    initial_period = _period_of(initial_period)
    if initial_period >= history[0].effective_period:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": (
                                f"初始身份期间 {initial_period} 必须早于最早变更期间 "
                                f"{history[0].effective_period}")})
    if not apply:
        return {**base, "status": "ready", "taxpayer_type_l3": initial_type,
                "effective_period": initial_period}
    row = models.TaxpayerTypeHistory(
        account_id=account.id,
        taxpayer_type_l3=initial_type,
        effective_period=initial_period,
        is_initial=True,
    )
    db.add(row)
    db.flush()
    return {**base, "status": "backfilled", "history_id": row.id,
            "taxpayer_type_l3": row.taxpayer_type_l3,
            "effective_period": row.effective_period}
