"""营业外支出（6701/6711）来源分类。

第 29 行「税收滞纳金」不能只看科目余额，也不能只看借方是 6711：
- 6711 必须同时有明确的个人垫付业务性质 tax_late_fee（或未来的专用滞纳金来源）；
- 6701 只把已知非滞纳金来源（处置、盘亏审批）视为“确定不是滞纳金”；
- 其他来源（旧账未分类、手工凭证、来源缺失）一律列为未分类，报表第 29 行显示待确认。

月结/年结（period_close/year_close）不参与业务分类；冲红行沿用原业务来源，
但净额为零时仍会保留未分类行，不能因为借贷相抵就跳过来源检查。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable

from sqlalchemy import or_
from sqlalchemy.orm import Session

import models
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from utils import Q2, _d
from utils.price import ROUND_HALF_UP
from domain.ledger_sign import signed_by_side

from ._ledger_helpers import PNL_CLOSE_MODELS
from account_codes import NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE
from operation_result import EntityType

TAX_LATE_FEE_NATURE = "tax_late_fee"
KNOWN_OTHER_SOURCES = frozenset({
    EntityType.FIXED_ASSET_DISPOSAL.value,
    EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value,
})
CLASSIFIED_LATE_FEE = "tax_late_fee"
KNOWN_OTHER = "known_other"
UNCLASSIFIED = "unclassified"


@dataclass(frozen=True)
class NonOperatingLine:
    aml_id: int
    move_id: int
    move_name: str
    move_date: date | datetime | None
    code: str
    amount: Decimal
    source_type: str
    source_id: int | None
    is_reversal: bool
    reversed_entry_id: int | None
    classification: str
    reason: str
    advance_id: int | None = None
    advance_no: str | None = None
    advancer_name: str | None = None
    advance_description: str = ""
    advance_is_reversed: bool = False


@dataclass
class NonOperatingClassification:
    lines: list[NonOperatingLine]

    @property
    def tax_late_fee_net(self) -> Decimal:
        """只统计已确认滞纳金的 6711 净额。"""
        return sum((line.amount for line in self.lines
                    if line.code == TAX_LATE_FEE_EXPENSE and line.classification == CLASSIFIED_LATE_FEE),
                   Decimal("0"))

    @property
    def tax_late_fee_raw_net(self) -> Decimal:
        """6711 全部净额；未分类时只能用于展示组成，不能直接填第 29 行。"""
        return sum((line.amount for line in self.lines if line.code == TAX_LATE_FEE_EXPENSE), Decimal("0"))

    @property
    def other_net(self) -> Decimal:
        return sum((line.amount for line in self.lines if line.code == NON_OPERATING_EXPENSES), Decimal("0"))

    @property
    def total_net(self) -> Decimal:
        return sum((line.amount for line in self.lines), Decimal("0"))

    @property
    def tax_late_fee_unclassified(self) -> list[NonOperatingLine]:
        return [line for line in self.lines
                if line.code == TAX_LATE_FEE_EXPENSE and line.classification == UNCLASSIFIED]

    @property
    def other_unclassified(self) -> list[NonOperatingLine]:
        return [line for line in self.lines
                if line.code == NON_OPERATING_EXPENSES and line.classification == UNCLASSIFIED]

    @property
    def unclassified(self) -> list[NonOperatingLine]:
        return self.tax_late_fee_unclassified + self.other_unclassified

    @property
    def has_unclassified(self) -> bool:
        """按行数判断，不看净额：净额为零仍可能含未分类业务。"""
        return bool(self.unclassified)


def classify_non_operating_expense(
    db: Session,
    ledger: Ledger | None,
    account_id: int,
    start_dt: datetime | date,
    end_dt: datetime | date,
) -> NonOperatingClassification:
    if ledger is None:
        return NonOperatingClassification([])
    start = start_dt.date() if isinstance(start_dt, datetime) else start_dt
    end = end_dt.date() if isinstance(end_dt, datetime) else end_dt

    rows = db.query(
        AccountMoveLine.id.label("aml_id"),
        AccountMove.id.label("move_id"),
        AccountMove.name.label("move_name"),
        AccountMove.date_l1,
        AccountMove.source_type,
        AccountMove.source_id,
        AccountMove.is_reversal,
        AccountMove.reversed_entry_id,
        LedgerAccount.code,
        AccountMoveLine.debit_l2,
        AccountMoveLine.credit_l2,
    ).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
    ).filter(
        LedgerAccount.ledger_id == ledger.id,
        LedgerAccount.code.in_((NON_OPERATING_EXPENSES, TAX_LATE_FEE_EXPENSE)),
        AccountMove.date_l1 >= start,
        AccountMove.date_l1 <= end,
        or_(AccountMove.source_type.is_(None),
            ~AccountMove.source_type.in_(PNL_CLOSE_MODELS)),
    ).order_by(AccountMove.date_l1, AccountMove.id, AccountMoveLine.id).all()

    advance_ids = sorted({row.source_id for row in rows
                          if (row.source_type or "") == EntityType.PERSONAL_ADVANCE.value and row.source_id})
    advances = {}
    if advance_ids:
        advances = {
            advance.id: advance
            for advance in db.query(models.PersonalAdvance).filter(
                models.PersonalAdvance.account_id == account_id,
                models.PersonalAdvance.id.in_(advance_ids),
            ).all()
        }

    lines = []
    for row in rows:
        source_type = (row.source_type or "").strip()
        advance = advances.get(row.source_id) if source_type == EntityType.PERSONAL_ADVANCE.value else None
        classification, reason = _classify(row.code, source_type, advance)
        lines.append(NonOperatingLine(
            aml_id=row.aml_id,
            move_id=row.move_id,
            move_name=row.move_name,
            move_date=row.date_l1,
            code=row.code,
            amount=signed_by_side(_d(row.debit_l2), _d(row.credit_l2), "debit").quantize(Q2, rounding=ROUND_HALF_UP),
            source_type=source_type,
            source_id=row.source_id,
            is_reversal=bool(row.is_reversal),
            reversed_entry_id=row.reversed_entry_id,
            classification=classification,
            reason=reason,
            advance_id=advance.id if advance else None,
            advance_no=advance.advance_no if advance else None,
            advancer_name=advance.advancer_name if advance else None,
            advance_description=(advance.description or "") if advance else "",
            advance_is_reversed=bool(advance.is_reversed) if advance else False,
        ))
    return NonOperatingClassification(lines)


def _classify(code: str, source_type: str, advance) -> tuple[str, str]:
    if code == TAX_LATE_FEE_EXPENSE:
        if source_type == "tax_late_fee":
            return CLASSIFIED_LATE_FEE, "专用税收滞纳金业务来源"
        if source_type != EntityType.PERSONAL_ADVANCE.value:
            return UNCLASSIFIED, "6711 不是个人垫付税收滞纳金来源"
        if advance is None:
            return UNCLASSIFIED, "个人垫付来源找不到对应垫付单"
        if advance.debit_account_code != TAX_LATE_FEE_EXPENSE:
            return UNCLASSIFIED, f"垫付单借方科目为 {advance.debit_account_code}，不是 6711"
        if advance.settled_entity_type != TAX_LATE_FEE_NATURE:
            return UNCLASSIFIED, "垫付单未明确税收滞纳金业务性质"
        return CLASSIFIED_LATE_FEE, "垫付单已明确税收滞纳金业务性质"
    if code == NON_OPERATING_EXPENSES:
        if source_type in KNOWN_OTHER_SOURCES:
            return KNOWN_OTHER, f"已知非滞纳金来源：{source_type}"
        return UNCLASSIFIED, "6701 来源不能排除税收滞纳金"
    return UNCLASSIFIED, f"未知科目：{code}"


def serialize_lines(lines: Iterable[NonOperatingLine]) -> list[dict]:
    return [{
        "aml_id": line.aml_id,
        "move_id": line.move_id,
        "move_name": line.move_name,
        "date": str(line.move_date)[:10] if line.move_date else None,
        "code": line.code,
        "amount": str(line.amount.quantize(Q2, rounding=ROUND_HALF_UP)),
        "source_model": line.source_type,
        "source_id": line.source_id,
        "is_reversal": line.is_reversal,
        "reversed_entry_id": line.reversed_entry_id,
        "classification": line.classification,
        "reason": line.reason,
        "advance_id": line.advance_id,
        "advance_no": line.advance_no,
        "advancer_name": line.advancer_name,
        "advance_description": line.advance_description,
        "advance_is_reversed": line.advance_is_reversed,
    } for line in lines]
