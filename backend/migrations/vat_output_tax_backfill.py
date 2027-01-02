"""审计历史增值税申报的 output_tax_l1 口径，不改写不可变申报版本。

旧快照可能按估算应纳税额记录销项，现口径取发票票面税额。这里按原快照
账套、起止日比较当前可见的销项票面，不推断当时曾申报的外部事实。即使金额
一致也不能替旧快照补标口径。若需更正，使用正式申报版本更正及真实来源证据；
历史版本保持原样，不改旧缴款、附加税或凭证引用。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Session

from errors import BusinessError, ErrorCode
from models import Invoice
from models_finance import OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL, VATDeclaration
from utils import Q2, _d
from utils.price import ROUND_HALF_UP

INVOICE_TAX_SEMANTICS = OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL
SOURCE_MODEL = "vat_output_tax_backfill"
CORRECTION_PATH = "/api/tax/declare?force=true"
CORRECTION_MESSAGE = ("历史增值税申报版本不可改写；票面汇总只是核对依据，不是新的实际申报回执。"
                      "请先核对当前版本、真实申报来源及日期，再通过正式增值税申报更正新增版本。")


def _invoice_tax_total(db: Session, account_id: int,
                       period_start: date, period_end: date) -> tuple[int, Decimal]:
    """汇总申报快照属期内的销项发票票面税额；红字发票负数自然抵减。"""
    start = datetime.combine(period_start, time.min)
    end = datetime.combine(period_end + timedelta(days=1), time.min)
    count, total = db.query(
        func.count(Invoice.id),
        func.coalesce(func.sum(Invoice.tax_amount_l1), 0),
    ).filter(
        Invoice.account_id == account_id,
        Invoice.direction == "out",
        Invoice.issue_date_l1 >= start,
        Invoice.issue_date_l1 < end,
    ).one()
    return int(count or 0), _d(total).quantize(Q2, rounding=ROUND_HALF_UP)


def plan_backfill(db: Session, account_id: int | None = None) -> list[dict]:
    """返回只读审计差异；历史/未知版本不得被当作当前活动申报。"""
    base_columns = (
        VATDeclaration.id, VATDeclaration.account_id, VATDeclaration.period,
        VATDeclaration.output_tax_l1, VATDeclaration.period_start, VATDeclaration.period_end,
    )
    columns = {
        column["name"]
        for column in inspect(db.connection()).get_columns(VATDeclaration.__tablename__)
    }
    version_column = "is_current" in columns
    if version_column:
        base_columns += (VATDeclaration.is_current,)
    if "output_tax_semantics" in columns:
        query = db.query(*base_columns).filter(or_(
            VATDeclaration.output_tax_semantics.is_(None),
            VATDeclaration.output_tax_semantics != INVOICE_TAX_SEMANTICS,
        ))
    else:
        # 旧库还没有语义列：全部按旧口径处理，且不能 SELECT 不存在的列
        query = db.query(*base_columns)
    if account_id is not None:
        query = query.filter(VATDeclaration.account_id == account_id)

    items = []
    for row in query.order_by(VATDeclaration.id).all():
        decl_id, decl_account_id, period, output_tax, period_start, period_end = row[:6]
        version_state = "unknown"
        if version_column and row[6] is not None:
            version_state = "current" if row[6] else "historical"
        invoice_count, proposed = _invoice_tax_total(
            db, decl_account_id, period_start, period_end)
        old = None if output_tax is None else _d(output_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        if old is None:
            status, target = "missing_original", proposed if invoice_count else None
        elif invoice_count == 0:
            if old == 0:
                status, target = "unchanged", Decimal("0")
            else:
                status, target = "no_invoices", None
        elif proposed == old:
            status, target = "unchanged", proposed
        else:
            status, target = "diff", proposed
        items.append({
            "id": decl_id,
            "account_id": decl_account_id,
            "period": period,
            "period_start": period_start.isoformat(),
            "period_end": period_end.isoformat(),
            "version_state": version_state,
            "comparison_basis": "current_invoice_rows_in_original_period",
            "old": old,
            "proposed": target,
            "invoice_count": invoice_count,
            "status": status,
        })
    return items


def apply_backfill(db: Session, plan: list[dict], operator: str = SOURCE_MODEL) -> dict:
    """旧入口保留明确拒写；旧版逐行确认并不等于合法新增申报版本的授权。"""
    if plan:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={
            "details": CORRECTION_MESSAGE,
            "reason_code": "immutable_declaration_requires_formal_revision",
            "correction_path": CORRECTION_PATH,
            "row_ids": sorted(item["id"] for item in plan),
        })
    return {"changed": 0, "confirmed": 0, "no_invoices": 0, "stale": 0}
