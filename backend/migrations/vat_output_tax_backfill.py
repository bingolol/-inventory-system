"""把历史增值税申报快照的 output_tax_l1 回填为票面销项税额合计。

49aba84c4 起，新建申报的 output_tax_l1 从「按标准税率估算的应纳合计」改为
「销项发票票面税额合计」，并用 output_tax_semantics 标记口径；变更前生成的行
没有标记，税务核对的 output_vat 项会拿旧值和发票汇总比对，产生假差异。

本迁移只改这一列并补口径标记，不动销售额、应缴税额和申报时间；默认只读，
--apply 才写，每一行变更都写 operation_logs 审计记录。没有发票且旧值非 0 的
属期不自动回填，留给人工核对。回填窗口以申报快照的 period_start/period_end
为准；身份切换截断属期不能扩成整月/整季，否则会把后续身份的发票重复计入。
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Session

from crud.base import log_op
from models import Invoice
from models_finance import OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL, VATDeclaration
from utils import Q2, _d
from utils.price import ROUND_HALF_UP

INVOICE_TAX_SEMANTICS = OUTPUT_TAX_SEMANTICS_INVOICE_TAX_TOTAL
SOURCE_MODEL = "vat_output_tax_backfill"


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
    """返回每条旧口径快照的差异计划；no_invoices 表示无法从发票重算，需人工核对。"""
    base_columns = (
        VATDeclaration.id, VATDeclaration.account_id, VATDeclaration.period,
        VATDeclaration.output_tax_l1, VATDeclaration.period_start, VATDeclaration.period_end,
    )
    columns = {
        column["name"]
        for column in inspect(db.connection()).get_columns(VATDeclaration.__tablename__)
    }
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
        decl_id, decl_account_id, period, output_tax, period_start, period_end = row
        invoice_count, proposed = _invoice_tax_total(
            db, decl_account_id, period_start, period_end)
        old = _d(output_tax).quantize(Q2, rounding=ROUND_HALF_UP)
        if invoice_count == 0:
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
            "old": old,
            "proposed": target,
            "invoice_count": invoice_count,
            "status": status,
        })
    return items


def apply_backfill(db: Session, plan: list[dict], operator: str = SOURCE_MODEL) -> dict:
    """按计划写入差异行并补口径标记；重复执行不会二次写入。"""
    counts = {"changed": 0, "confirmed": 0, "no_invoices": 0, "stale": 0}
    for item in plan:
        if item["status"] == "no_invoices":
            counts["no_invoices"] += 1
            continue

        declaration = db.query(VATDeclaration).filter(
            VATDeclaration.id == item["id"],
            VATDeclaration.account_id == item["account_id"],
        ).one()
        current = _d(declaration.output_tax_l1).quantize(Q2, rounding=ROUND_HALF_UP)
        if current == item["proposed"]:
            declaration.output_tax_semantics = INVOICE_TAX_SEMANTICS
            log_op(
                db, declaration.account_id, "migrate", "vat_declaration", declaration.id,
                f"output_tax_l1 旧口径确认一致：{current}",
                operator=operator, business_source=SOURCE_MODEL,
            )
            counts["confirmed"] += 1
            continue
        if current != item["old"]:
            counts["stale"] += 1
            continue

        declaration.output_tax_l1 = item["proposed"]
        declaration.output_tax_semantics = INVOICE_TAX_SEMANTICS
        log_op(
            db, declaration.account_id, "migrate", "vat_declaration", declaration.id,
            f"output_tax_l1 旧口径回填：{item['old']} -> {item['proposed']}",
            operator=operator, business_source=SOURCE_MODEL,
        )
        counts["changed"] += 1

    db.flush()
    return counts
