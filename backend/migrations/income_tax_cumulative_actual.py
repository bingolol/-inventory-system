"""GT-D12：重算已落库所得税申报快照的「本年累计实际应纳所得税额」。

不得用「本年累计已预缴 + 特定业务预缴 + 本期应补」反推：GT-D11 修复前的
tax_supplement 是「本季实际应纳 − 累计已预缴」，正数行反推出来也是本季数，
不是本年累计。唯一正确口径是按 1月1日至属期末的累计利润重算，因此本模块
直接复用 generate_income_tax_prepayment 的累计计算，不另写一套公式。

本模块只提供 plan/apply 两个纯函数，由 scripts/backfill_income_tax_cumulative_actual.py
按 AP-29 的逐行确认关口调用；**不接入 init_db，不在启动时静默改金额列**。
"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import inspect
from sqlalchemy.orm import Session

from crud.base import log_op
from crud.finance.tax_declarations import generate_income_tax_prepayment
from errors import BusinessError
from models_finance import IncomeTaxDeclaration
from utils import Q2, _d
from utils.price import ROUND_HALF_UP

SOURCE_MODEL = "income_tax_cumulative_actual"


def _period_parts(period: str) -> tuple[int, int | None]:
    """'2026-Q2' → (2026, 2)；'2026' → (2026, None)。"""
    if "-Q" in period:
        year, quarter = period.split("-Q", 1)
        return int(year), int(quarter)
    return int(period), None


def plan_backfill(db: Session, account_id: int | None = None) -> list[dict]:
    """逐条给出重算计划；needs_review 表示身份/利润表无法解析，必须人工核对。"""
    columns = {
        column["name"]
        for column in inspect(db.connection()).get_columns(
            IncomeTaxDeclaration.__tablename__)
    }
    if "cumulative_actual_tax_payable_l1" not in columns:
        return []

    query = db.query(IncomeTaxDeclaration)
    if account_id is not None:
        query = query.filter(IncomeTaxDeclaration.account_id == account_id)

    items = []
    for row in query.order_by(IncomeTaxDeclaration.id).all():
        year, quarter = _period_parts(row.period)
        try:
            estimate = generate_income_tax_prepayment(db, row.account_id, year, quarter)
        except BusinessError as error:
            items.append({
                "id": row.id,
                "account_id": row.account_id,
                "period": row.period,
                "old": (None if row.cumulative_actual_tax_payable_l1 is None
                        else _d(row.cumulative_actual_tax_payable_l1).quantize(
                            Q2, rounding=ROUND_HALF_UP)),
                "proposed": None,
                "status": "needs_review",
                "reason": error.code.value,
            })
            continue

        proposed = _d(estimate["cumulative_actual_tax_payable"]).quantize(
            Q2, rounding=ROUND_HALF_UP)
        old = (None if row.cumulative_actual_tax_payable_l1 is None
               else _d(row.cumulative_actual_tax_payable_l1).quantize(
                   Q2, rounding=ROUND_HALF_UP))
        if old == proposed:
            status = "unchanged"
        elif old is None:
            status = "fill"
        else:
            status = "diff"
        items.append({
            "id": row.id,
            "account_id": row.account_id,
            "period": row.period,
            "old": old,
            "proposed": proposed,
            "status": status,
        })
    return items


def apply_backfill(db: Session, plan: list[dict], operator: str = SOURCE_MODEL) -> dict:
    """按已确认的计划写入；计划生成后被改动过的行按 stale 跳过，不覆盖新值。"""
    counts = {"changed": 0, "needs_review": 0, "stale": 0}
    for item in plan:
        if item["status"] == "needs_review":
            counts["needs_review"] += 1
            continue
        if item["status"] == "unchanged":
            continue

        declaration = db.query(IncomeTaxDeclaration).filter(
            IncomeTaxDeclaration.id == item["id"],
            IncomeTaxDeclaration.account_id == item["account_id"],
        ).one()
        current = (None if declaration.cumulative_actual_tax_payable_l1 is None
                   else _d(declaration.cumulative_actual_tax_payable_l1).quantize(
                       Q2, rounding=ROUND_HALF_UP))
        if current != item["old"]:
            counts["stale"] += 1
            continue

        declaration.cumulative_actual_tax_payable_l1 = Decimal(str(item["proposed"]))
        log_op(
            db, declaration.account_id, "migrate", "income_tax_declaration", declaration.id,
            f"cumulative_actual_tax_payable_l1 按累计利润重算：{item['old']} -> {item['proposed']}",
            operator=operator, business_source=SOURCE_MODEL,
        )
        counts["changed"] += 1

    db.flush()
    return counts
