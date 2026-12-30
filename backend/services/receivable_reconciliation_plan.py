"""收款补核销只读预演。

从已过账凭证读取收款的应收行与未结发票，按“关联销售单优先、其余按业务
日期顺延”生成逐笔建议；只读查询，不创建核销记录、不改凭证金额。确认清单
只作为审计输入，真正的核销记录须由后续业务命令在确认后写入。

设计约束：
- 关联销售单没有未结应收时，不改冲其他销售单，保持待核/预收；
- 无关联且存在多个候选时，不猜对应关系，保持待核；
- 每笔建议都要求确认清单（确认人、确认时间、依据）才标记为已确认；
- 回退时用 ReceivableEngine.unreconcile_records 定向撤销核销记录。
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session, load_only

from engine_receivable import ReceivableEngine
from models import Account, Customer, Invoice, Receipt, SaleOrder
from errors import BusinessError, ErrorCode
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, Ledger, LedgerAccount,
)
from utils import Q2
from utils.price import ROUND_HALF_UP, zero_if_absent
from operation_result import EntityType


PLAN_PROPOSED = "proposed"
PLAN_CONFIRMED = "confirmed"
PLAN_PARTIALLY_CONFIRMED = "partially_confirmed"
PLAN_REJECTED = "rejected"
PLAN_PENDING_USER = "pending_user"
PLAN_PENDING_AMBIGUOUS = "pending_ambiguous"
PLAN_PENDING_LINKED_TARGET_NOT_OPEN = "pending_linked_target_not_open"
PLAN_PENDING_NO_CANDIDATE = "pending_no_candidate"
PLAN_ALREADY_SETTLED = "already_settled"
PLAN_SKIPPED_REVERSAL = "skipped_reversal_document"
PLAN_SKIPPED_MISSING_DOC = "skipped_missing_receipt_document"
PLAN_SKIPPED_NO_PARTNER = "skipped_no_partner"
PLAN_SKIPPED_NO_RECEIVABLE_LINE = "skipped_no_receivable_line"

ALLOCATION_PROPOSED = "proposed"
ALLOCATION_CONFIRMED = "confirmed"
ALLOCATION_REJECTED = "rejected"

BASIS_LINKED_SALE_ORDER = "linked_sale_order"
BASIS_SAME_CUSTOMER_SAME_AMOUNT = "same_customer_same_amount"
BASIS_SINGLE_CANDIDATE = "single_candidate"
BASIS_BUSINESS_DATE_FIFO = "business_date_fifo"

CONFIDENCE_HIGH = "high"
CONFIDENCE_MEDIUM = "medium"
CONFIDENCE_LOW = "low"


def _money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(Q2, rounding=ROUND_HALF_UP)


def _money_text(value: Any) -> str:
    return str(_money(value))


def _reconcilable_account_ids(db: Session, ledger_id: int, account_type: str) -> set[int]:
    rows = db.query(LedgerAccount.id).filter(
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.account_type == account_type,
    ).all()
    return {row[0] for row in rows}


@dataclass
class CandidateView:
    """参与比对的未结往来分录（只读视图）。"""

    move_id: int
    line_id: int
    move_name: str
    move_date: date
    source_type: Optional[str]
    source_id: Optional[int]
    sale_order_id: Optional[int]
    sale_order_no: Optional[str]
    invoice_id: Optional[int]
    invoice_no: Optional[str]
    invoice_date: Optional[date]
    residual: Decimal
    is_linked: bool
    is_reversal: bool

    def to_dict(self) -> dict:
        return {
            "move_id": self.move_id,
            "line_id": self.line_id,
            "move_name": self.move_name,
            "move_date": self.move_date.isoformat(),
            "source_model": self.source_type,
            "source_id": self.source_id,
            "sale_order_id": self.sale_order_id,
            "sale_order_no": self.sale_order_no,
            "invoice_id": self.invoice_id,
            "invoice_no": self.invoice_no,
            "invoice_date": self.invoice_date.isoformat() if self.invoice_date else None,
            "residual": _money_text(self.residual),
            "is_linked": self.is_linked,
            "is_reversal": self.is_reversal,
        }


@dataclass
class Allocation:
    """一条建议核销：收款应收行 → 候选销售单应收行。"""

    receipt_id: int
    receipt_line_id: int
    candidate_move_id: int
    candidate_line_id: int
    candidate_move_name: str
    sale_order_id: Optional[int]
    sale_order_no: Optional[str]
    invoice_id: Optional[int]
    invoice_no: Optional[str]
    invoice_date: Optional[date]
    candidate_residual: Decimal
    amount: Decimal
    basis: str
    confidence: str
    status: str
    flags: list[str]
    date_gap_days: Optional[int] = None
    confirmation: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "receipt_line_id": self.receipt_line_id,
            "candidate_move_id": self.candidate_move_id,
            "candidate_line_id": self.candidate_line_id,
            "candidate_move_name": self.candidate_move_name,
            "sale_order_id": self.sale_order_id,
            "sale_order_no": self.sale_order_no,
            "invoice_id": self.invoice_id,
            "invoice_no": self.invoice_no,
            "invoice_date": self.invoice_date.isoformat() if self.invoice_date else None,
            "candidate_residual": _money_text(self.candidate_residual),
            "amount": _money_text(self.amount),
            "basis": self.basis,
            "confidence": self.confidence,
            "status": self.status,
            "flags": self.flags,
            "date_gap_days": self.date_gap_days,
            "confirmation": self.confirmation,
        }


@dataclass
class ReceiptPlan:
    """单笔收款的核对结果与补核销建议。"""

    receipt_id: int
    receipt_move_id: int
    receipt_move_name: str
    receipt_date: date
    receipt_amount: Decimal
    receipt_residual: Decimal
    partner_id: Optional[int]
    partner_name: Optional[str]
    partner_type: Optional[str]
    receivable_line_id: Optional[int]
    linked_sale_order_id: Optional[int]
    linked_sale_order_no: Optional[str]
    linked_order_status: Optional[str]
    linked_invoice_id: Optional[int]
    linked_invoice_no: Optional[str]
    status: str
    flags: list[str]
    allocations: list[Allocation]
    candidates: list[CandidateView]
    unapplied_amount: Decimal
    notes: list[str]

    def to_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "receipt_move_id": self.receipt_move_id,
            "receipt_move_name": self.receipt_move_name,
            "receipt_date": self.receipt_date.isoformat(),
            "receipt_amount": _money_text(self.receipt_amount),
            "receipt_residual": _money_text(self.receipt_residual),
            "partner_id": self.partner_id,
            "partner_name": self.partner_name,
            "partner_type": self.partner_type,
            "receivable_line_id": self.receivable_line_id,
            "linked_sale_order_id": self.linked_sale_order_id,
            "linked_sale_order_no": self.linked_sale_order_no,
            "linked_order_status": self.linked_order_status,
            "linked_invoice_id": self.linked_invoice_id,
            "linked_invoice_no": self.linked_invoice_no,
            "status": self.status,
            "flags": self.flags,
            "unapplied_amount": _money_text(self.unapplied_amount),
            "notes": self.notes,
            "allocations": [allocation.to_dict() for allocation in self.allocations],
            "candidates": [candidate.to_dict() for candidate in self.candidates],
        }


@dataclass
class ReconciliationPlan:
    """只读预演结果；plan_hash 可用于后续执行时比对建议未漂移。"""

    ledger_id: int
    as_of: date
    partner_type: str
    receipts: list[ReceiptPlan]
    summary: dict[str, int]
    total_proposed: Decimal
    total_unapplied: Decimal
    plan_hash: str
    notes: list[str]

    def to_dict(self) -> dict:
        return {
            "ledger_id": self.ledger_id,
            "as_of": self.as_of.isoformat(),
            "partner_type": self.partner_type,
            "summary": self.summary,
            "total_proposed": _money_text(self.total_proposed),
            "total_unapplied": _money_text(self.total_unapplied),
            "plan_hash": self.plan_hash,
            "notes": self.notes,
            "receipts": [receipt.to_dict() for receipt in self.receipts],
        }


def _latest_move_date(db: Session, ledger_id: int) -> date:
    latest = db.query(func.max(AccountMove.date_l1)).filter(
        AccountMove.ledger_id == ledger_id,
    ).scalar()
    return latest or date.min


def _index_confirmations(confirmations: Optional[list[dict]]):
    index: dict[int, list[dict]] = {}
    notes: list[str] = []
    for raw in confirmations or []:
        if not isinstance(raw, dict):
            notes.append("确认清单存在非对象条目，已忽略")
            continue
        receipt_id = raw.get("receipt_id")
        if receipt_id is None:
            notes.append("确认清单存在缺少 receipt_id 的条目，已忽略")
            continue
        try:
            receipt_id = int(receipt_id)
        except (TypeError, ValueError):
            notes.append("确认清单存在 receipt_id 非整数的条目，已忽略")
            continue
        index.setdefault(receipt_id, []).append(raw)
    return index, notes


def _linked_target(db: Session, receipt: Receipt):
    if receipt.settled_entity_type != EntityType.SALE_ORDER.value or not receipt.settled_entity_id:
        return None, None
    sale_order = db.query(SaleOrder).filter(
        SaleOrder.id == receipt.settled_entity_id,
        SaleOrder.account_id == receipt.account_id,
    ).first()
    if sale_order is None:
        return None, None
    invoice = db.query(Invoice).filter(
        Invoice.account_id == receipt.account_id,
        Invoice.related_order_type == EntityType.SALE_ORDER.value,
        Invoice.related_order_id == sale_order.id,
        Invoice.direction == "out",
    ).order_by(Invoice.id.desc()).first()
    return sale_order, invoice


def _candidate_identity(db: Session, move: AccountMove, cache: dict, account_id: int):
    key = (move.source_type, move.source_id)
    if key in cache:
        return cache[key]
    sale_order = None
    invoice = None
    if move.source_type == EntityType.SALE_ORDER.value and move.source_id is not None:
        sale_order = db.query(SaleOrder).filter_by(id=move.source_id, account_id=account_id).one_or_none()
        if sale_order is not None:
            invoice = db.query(Invoice).filter(
                Invoice.account_id == sale_order.account_id,
                Invoice.related_order_type == EntityType.SALE_ORDER.value,
                Invoice.related_order_id == sale_order.id,
                Invoice.direction == "out",
            ).order_by(Invoice.id.desc()).first()
    cache[key] = (sale_order, invoice)
    return sale_order, invoice


def _candidate_views(db: Session, engine: ReceivableEngine, move: AccountMove,
                     line: AccountMoveLine, account_type: str, as_of: date,
                     cache: dict, account_id: int) -> tuple[list[CandidateView], Optional[tuple]]:
    rows = engine.candidate_lines(move, line, account_type)
    rows = [
        (candidate, candidate_date) for candidate, candidate_date in rows
        if candidate_date <= as_of
    ]
    keys = engine.link_keys_for_moves(
        {move.id} | {candidate.move_id for candidate, _ in rows}
    )
    new_key = keys.get(move.id)
    views = []
    for candidate, candidate_date in rows:
        candidate_move = candidate.move
        if candidate_move.source_type != EntityType.SALE_ORDER.value:
            continue
        if candidate_move.state != "posted" or candidate_move.is_reversal:
            continue
        sale_order, invoice = _candidate_identity(db, candidate_move, cache, account_id)
        if sale_order is None or sale_order.customer_id != line.partner_id:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                                data={"details": "候选销售凭证缺同账同客户的实际销售原单，须先核对。"})
        views.append(CandidateView(
            move_id=candidate_move.id,
            line_id=candidate.id,
            move_name=candidate_move.name or "",
            move_date=candidate_date,
            source_type=candidate_move.source_type,
            source_id=candidate_move.source_id,
            sale_order_id=sale_order.id if sale_order else candidate_move.source_id,
            sale_order_no=sale_order.order_no if sale_order else None,
            invoice_id=invoice.id if invoice else None,
            invoice_no=invoice.invoice_no if invoice else None,
            invoice_date=invoice.issue_date_l1.date() if invoice and invoice.issue_date_l1 else None,
            residual=_money(candidate.amount_residual_l2),
            is_linked=new_key is not None and keys.get(candidate_move.id) == new_key,
            is_reversal=bool(candidate_move.is_reversal),
        ))
    views.sort(key=lambda view: (0 if view.is_linked else 1, view.move_date, view.move_id))
    return views, new_key


def _flag_for_gap(receipt_date: date, candidate_date: date) -> list[str]:
    return ["收款早于发票"] if candidate_date > receipt_date else []


def _make_allocation(receipt: Receipt, line: AccountMoveLine,
                     candidate: CandidateView, amount: Decimal,
                     basis: str, confidence: str) -> Allocation:
    flags = []
    if amount < candidate.residual:
        flags.append("部分核销")
    if candidate.is_reversal:
        flags.append("候选为冲红凭证")
    flags.extend(_flag_for_gap(receipt.receipt_date_l1.date(), candidate.move_date))
    if basis == BASIS_BUSINESS_DATE_FIFO:
        flags.append("按业务日期顺延")
    return Allocation(
        receipt_id=receipt.id,
        receipt_line_id=line.id,
        candidate_move_id=candidate.move_id,
        candidate_line_id=candidate.line_id,
        candidate_move_name=candidate.move_name,
        sale_order_id=candidate.sale_order_id,
        sale_order_no=candidate.sale_order_no,
        invoice_id=candidate.invoice_id,
        invoice_no=candidate.invoice_no,
        invoice_date=candidate.invoice_date,
        candidate_residual=candidate.residual,
        amount=_money(amount),
        basis=basis,
        confidence=confidence,
        flags=flags,
        date_gap_days=(receipt.receipt_date_l1.date() - candidate.move_date).days,
    status=ALLOCATION_PROPOSED)


def _allocate_line(receipt: Receipt, line: AccountMoveLine,
                   candidates: list[CandidateView], new_key,
                   residual: Decimal):
    """按证据强弱给出单行建议；返回建议、剩余额、状态、说明。"""
    notes: list[str] = []
    if not candidates:
        return [], residual, PLAN_PENDING_NO_CANDIDATE, ["没有同客户未结发票"]

    linked = [candidate for candidate in candidates if candidate.is_linked]
    if new_key is not None and not linked:
        return [], residual, PLAN_PENDING_LINKED_TARGET_NOT_OPEN, [
            "关联销售单没有未结应收；不改冲其他销售单",
        ]

    allocations: list[Allocation] = []
    remaining = residual
    if linked:
        for candidate in linked:
            if remaining <= 0:
                break
            amount = min(remaining, candidate.residual)
            allocations.append(_make_allocation(
                receipt, line, candidate, amount,
                BASIS_LINKED_SALE_ORDER, CONFIDENCE_HIGH,
            ))
            remaining -= amount
        others = [candidate for candidate in candidates if not candidate.is_linked]
        for candidate in others:
            if remaining <= 0:
                break
            amount = min(remaining, candidate.residual)
            allocations.append(_make_allocation(
                receipt, line, candidate, amount,
                BASIS_BUSINESS_DATE_FIFO, CONFIDENCE_LOW,
            ))
            remaining -= amount
        return allocations, remaining, PLAN_PROPOSED, notes

    if len(candidates) == 1:
        candidate = candidates[0]
        amount = min(remaining, candidate.residual)
        return [_make_allocation(
            receipt, line, candidate, amount,
            BASIS_SINGLE_CANDIDATE, CONFIDENCE_MEDIUM,
        )], remaining - amount, PLAN_PROPOSED, notes

    exact = [candidate for candidate in candidates if candidate.residual == residual]
    if len(exact) == 1:
        candidate = exact[0]
        return [_make_allocation(
            receipt, line, candidate, remaining,
            BASIS_SAME_CUSTOMER_SAME_AMOUNT, CONFIDENCE_MEDIUM,
        )], Decimal("0.00"), PLAN_PROPOSED, notes

    return [], residual, PLAN_PENDING_AMBIGUOUS, [
        "同客户存在多张金额相近的未结发票，无法确定对应关系",
    ]


def _existing_record_count(db: Session, line_id: int) -> int:
    return db.query(func.count(AccountPartialReconcile.id)).filter(
        or_(
            AccountPartialReconcile.debit_move_id == line_id,
            AccountPartialReconcile.credit_move_id == line_id,
        ),
    ).scalar() or 0


def _apply_confirmations(item: ReceiptPlan, decisions: list[dict],
                         plan_notes: list[str]):
    if not decisions:
        return
    if not item.allocations:
        plan_notes.append(
            f"收款 #{item.receipt_id} 没有可确认的建议，确认清单未生效"
        )
        return
    for decision in decisions:
        action = str(decision.get("action") or "confirm")
        if decision.get("sale_order_id") is None and decision.get("candidate_move_id") is None:
            plan_notes.append(
                f"收款 #{item.receipt_id} 的确认缺少 sale_order_id/candidate_move_id，未生效"
            )
            continue
        try:
            target_order = (int(decision["sale_order_id"])
                            if decision.get("sale_order_id") is not None else None)
            target_move = (int(decision["candidate_move_id"])
                           if decision.get("candidate_move_id") is not None else None)
        except (TypeError, ValueError):
            plan_notes.append(
                f"收款 #{item.receipt_id} 的确认目标不是整数，未生效"
            )
            continue
        matched = []
        for allocation in item.allocations:
            if target_order is not None and target_order != allocation.sale_order_id:
                continue
            if target_move is not None and target_move != allocation.candidate_move_id:
                continue
            matched.append(allocation)
        if not matched:
            plan_notes.append(
                f"收款 #{item.receipt_id} 的确认目标不在建议中，未生效"
            )
            continue
        for allocation in matched:
            amount = decision.get("amount")
            if amount is not None and _money(amount) != allocation.amount:
                item.notes.append(
                    f"确认金额与建议金额不一致：确认 {_money_text(amount)}，建议 {_money_text(allocation.amount)}"
                )
                continue
            if action == "reject":
                allocation.status = ALLOCATION_REJECTED
                item.status = PLAN_REJECTED
                continue
            if action == "keep_pending":
                item.status = PLAN_PENDING_USER
                continue
            if action != "confirm":
                item.notes.append(f"未知确认动作 {action}，未生效")
                continue
            if not decision.get("confirmed_by") or not decision.get("confirmed_at"):
                item.notes.append("确认缺少确认人或确认时间，未生效")
                continue
            if not decision.get("evidence"):
                item.notes.append("确认缺少依据，未生效")
                continue
            allocation.status = ALLOCATION_CONFIRMED
            allocation.confirmation = {
                "confirmed_by": decision.get("confirmed_by"),
                "confirmed_at": decision.get("confirmed_at"),
                "evidence": decision.get("evidence"),
            }
    if item.status == PLAN_REJECTED:
        item.unapplied_amount = item.receipt_residual
        return
    confirmed = [a for a in item.allocations if a.status == ALLOCATION_CONFIRMED]
    if len(confirmed) == len(item.allocations):
        item.status = PLAN_CONFIRMED
    elif confirmed:
        item.status = PLAN_PARTIALLY_CONFIRMED


def _plan_for_move(db: Session, engine: ReceivableEngine, move: AccountMove,
                   as_of: date, decisions: list[dict], plan_notes: list[str],
                   identity_cache: dict, account_id: int) -> ReceiptPlan:
    receipt = None
    if move.source_id is not None:
        receipt = db.query(Receipt).options(load_only(
            Receipt.id,
            Receipt.account_id,
            Receipt.settled_entity_type,
            Receipt.settled_entity_id,
            Receipt.amount_l1,
            Receipt.receipt_date_l1,
        )).filter(Receipt.id == move.source_id, Receipt.account_id == account_id).first()
    receipt_amount = _money(receipt.amount_l1) if receipt else Decimal("0.00")
    item = ReceiptPlan(
        receipt_id=receipt.id if receipt else 0,
        receipt_move_id=move.id,
        receipt_move_name=move.name or "",
        receipt_date=move.date_l1,
        receipt_amount=receipt_amount,
        receipt_residual=Decimal("0.00"),
        partner_id=None,
        partner_name=None,
        partner_type=None,
        receivable_line_id=None,
        linked_sale_order_id=None,
        linked_sale_order_no=None,
        linked_order_status=None,
        linked_invoice_id=None,
        linked_invoice_no=None,
        status=PLAN_PENDING_NO_CANDIDATE,
    allocations=[], candidates=[], flags=[], notes=[], unapplied_amount=Decimal("0.00"))
    if move.is_reversal or (receipt is not None and receipt_amount <= 0):
        item.status = PLAN_SKIPPED_REVERSAL
        item.flags.append("冲红收款凭证")
        return item
    if receipt is None:
        item.status = PLAN_SKIPPED_MISSING_DOC
        item.flags.append("找不到收款单据")
        return item

    linked_order, linked_invoice = _linked_target(db, receipt)
    if linked_order is not None:
        item.linked_sale_order_id = linked_order.id
        item.linked_sale_order_no = linked_order.order_no
        item.linked_order_status = linked_order.status
        if linked_order.status == "cancelled":
            item.flags.append("关联销售单已取消")
        if linked_order.payment_status == "paid":
            item.flags.append("销售单标记已收但应收未结")
    if linked_invoice is not None:
        item.linked_invoice_id = linked_invoice.id
        item.linked_invoice_no = linked_invoice.invoice_no
        if linked_invoice.is_reversed:
            item.flags.append("关联发票已冲红")

    ar_account_ids = _reconcilable_account_ids(db, move.ledger_id, "asset_receivable")
    ar_lines = [
        line for line in move.line_ids
        if line.ledger_account_id in ar_account_ids
    ]
    if not ar_lines:
        item.status = PLAN_SKIPPED_NO_RECEIVABLE_LINE
        item.flags.append("收款凭证没有应收行")
        return item
    if len(ar_lines) > 1:
        item.flags.append("存在多条应收行")

    total_residual = Decimal("0.00")
    pending_statuses: list[str] = []
    for line in ar_lines:
        residual = _money(line.amount_residual_l2)
        total_residual += residual
        if item.receivable_line_id is None:
            item.receivable_line_id = line.id
        if line.partner_id is None or not line.partner_type:
            pending_statuses.append(PLAN_SKIPPED_NO_PARTNER)
            item.flags.append("应收行缺少往来对象")
            item.unapplied_amount += residual
            continue
        if item.partner_id is None:
            item.partner_id = line.partner_id
            item.partner_type = line.partner_type
        if residual <= 0:
            continue
        existing = _existing_record_count(db, line.id)
        if existing:
            item.flags.append(f"已有核销记录 {existing} 条")
        candidates, new_key = _candidate_views(
            db, engine, move, line, "asset_receivable", as_of, identity_cache, account_id,
        )
        item.candidates.extend(candidates)
        allocations, remaining, status, notes = _allocate_line(
            receipt, line, candidates, new_key, residual,
        )
        item.allocations.extend(allocations)
        item.notes.extend(notes)
        pending_statuses.append(status)
        item.unapplied_amount += remaining

    item.receipt_residual = total_residual
    if item.partner_id is not None and item.partner_type == "customer":
        customer = db.query(Customer).filter_by(id=item.partner_id, account_id=account_id).one_or_none()
        if customer is not None and customer.account_id == receipt.account_id:
            item.partner_name = customer.name
    receivable_credit = sum(
        # A 类（§2.9）：分录行只有借/贷一方，credit_l2 的 NULL 会计上就是 0（该行在借方）
        (zero_if_absent(line.credit_l2) for line in ar_lines), Decimal("0.00"),
    )
    if _money(receivable_credit) != receipt_amount:
        item.flags.append("收款金额与应收行金额不一致")
    if (linked_order is not None and item.partner_id is not None
            and linked_order.customer_id != item.partner_id):
        item.flags.append("关联销售单客户与应收往来对象不一致")
    if total_residual <= 0:
        item.status = PLAN_ALREADY_SETTLED
        item.unapplied_amount = Decimal("0.00")
        return item
    if item.allocations:
        item.status = PLAN_PROPOSED
        if len(item.allocations) > len(ar_lines) or len(ar_lines) > 1:
            item.flags.append("建议跨多条应收行")
    else:
        for status in (
            PLAN_PENDING_AMBIGUOUS,
            PLAN_PENDING_LINKED_TARGET_NOT_OPEN,
            PLAN_PENDING_NO_CANDIDATE,
            PLAN_SKIPPED_NO_PARTNER,
        ):
            if status in pending_statuses:
                item.status = status
                break
        else:
            item.status = PLAN_PENDING_NO_CANDIDATE
    if item.unapplied_amount > 0 and item.allocations:
        item.flags.append("超额收款")
    elif item.unapplied_amount > 0 and not item.allocations:
        item.flags.append("未分摊预收")
    _apply_confirmations(item, decisions, plan_notes)
    return item


def _plan_hash(ledger_id: int, as_of: date, receipts: list[ReceiptPlan]) -> str:
    payload = {
        "ledger_id": ledger_id,
        "as_of": as_of.isoformat(),
        "partner_type": "customer",
        "allocations": [
            {
                "receipt_id": receipt.receipt_id,
                "receipt_line_id": allocation.receipt_line_id,
                "candidate_move_id": allocation.candidate_move_id,
                "candidate_line_id": allocation.candidate_line_id,
                "candidate_residual": _money_text(allocation.candidate_residual),
                "amount": _money_text(allocation.amount),
                "basis": allocation.basis,
            }
            for receipt in receipts
            for allocation in receipt.allocations
            if allocation.status != ALLOCATION_REJECTED
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_receipt_reconciliation_plan(
    db: Session,
    ledger_id: int,
    as_of: Optional[date] = None,
    confirmations: Optional[list[dict]] = None,
) -> ReconciliationPlan:
    """生成只读补核销建议；不写核销记录、不改分录剩余额。"""
    as_of = as_of or _latest_move_date(db, ledger_id)
    ledger = db.get(Ledger, ledger_id)
    account = (db.query(Account).filter_by(ledger_uid=ledger.account_uid, gl_ownership_verified=True).one_or_none()
               if ledger and ledger.account_uid else None)
    if account is None:
        raise BusinessError(code=ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED)
    decisions_by_receipt, plan_notes = _index_confirmations(confirmations)
    plan_notes.append(
        "只读预演：建议不等于已核实凭证；执行前必须逐笔确认并保留确认人、时间、依据"
    )
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.date_l1 <= as_of,
    ).order_by(AccountMove.date_l1.asc(), AccountMove.id.asc()).all()

    engine = ReceivableEngine(db)
    identity_cache: dict = {}
    receipts = [
        _plan_for_move(
            db, engine, move, as_of,
            decisions_by_receipt.get(move.source_id or 0, []),
            plan_notes, identity_cache, account.id,
        )
        for move in moves
    ]
    summary = dict(sorted(Counter(receipt.status for receipt in receipts).items()))
    total_proposed = sum(
        (allocation.amount for receipt in receipts for allocation in receipt.allocations
         if allocation.status != ALLOCATION_REJECTED),
        Decimal("0.00"),
    )
    total_unapplied = sum(
        (receipt.unapplied_amount for receipt in receipts), Decimal("0.00"),
    )
    return ReconciliationPlan(
        ledger_id=ledger_id,
        as_of=as_of,
        partner_type="customer",
        receipts=receipts,
        summary=summary,
        total_proposed=_money(total_proposed),
        total_unapplied=_money(total_unapplied),
        plan_hash=_plan_hash(ledger_id, as_of, receipts),
        notes=plan_notes,
    )


def build_audit_entries(plan: ReconciliationPlan) -> list[dict]:
    """生成已确认核销的审计载荷；供后续业务命令写入 operation_logs。"""
    entries = []
    for receipt in plan.receipts:
        for allocation in receipt.allocations:
            if allocation.status != ALLOCATION_CONFIRMED:
                continue
            entries.append({
                "operation": "reconcile",
                "entity_type": EntityType.RECEIPT.value,
                "entity_id": allocation.receipt_id,
                "detail": {
                    "plan_hash": plan.plan_hash,
                    "receipt_line_id": allocation.receipt_line_id,
                    "candidate_line_id": allocation.candidate_line_id,
                    "candidate_move_id": allocation.candidate_move_id,
                    "sale_order_id": allocation.sale_order_id,
                    "invoice_id": allocation.invoice_id,
                    "amount": _money_text(allocation.amount),
                    "basis": allocation.basis,
                    "confirmation": allocation.confirmation,
                },
            })
    return entries
