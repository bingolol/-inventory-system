"""Public read-only month-end preview: compose existing core and report views."""
import logging
from datetime import date
from typing import Any, Optional

from sqlalchemy.exc import OperationalError

from commands.month_end_precheck import read_month_end_precheck, unavailable_month_end_precheck
from commands.reconciliation_summary import build_reconciliation_summary, degraded_reconciliation_summary

logger = logging.getLogger("inventory")


def preview_month_close(db: Any, account_id: int, period: str,
                        *, require_confirm: bool = True,
                        cutoff_date: Optional[date] = None) -> dict:
    """Return the same read-only gates and report evidence, without a recursive call."""
    core = read_month_end_precheck(db, account_id, period,
                                  require_confirm=require_confirm, cutoff_date=cutoff_date)
    preview = core.preview
    if core.failure_reason is not None:
        preview["reconciliation"] = degraded_reconciliation_summary(period, core.failure_reason)
        return preview
    try:
        preview["reconciliation"] = build_reconciliation_summary(
            db, account_id, as_of_date=core.as_of_date, period=period,
            month_end_preview=preview, precomputed_business=core.business,
        )
    except OperationalError:  # same degraded behavior if report reading fails
        logger.exception("月结预检数据库读取失败，账户=%s 属期=%s", account_id, period)
        core = unavailable_month_end_precheck(account_id, period, cutoff_date=cutoff_date)
        preview = core.preview
        preview["reconciliation"] = degraded_reconciliation_summary(period, core.failure_reason)
    return preview
