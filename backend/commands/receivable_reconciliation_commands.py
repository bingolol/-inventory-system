"""应收核销执行与回退命令。

只新增 AccountPartialReconcile 核销记录并写 operation_logs 审计；不改已过账
凭证的借贷金额，不新建收入、收款、付款或银行流水。
"""
from __future__ import annotations

from dataclasses import field
from utils.dataclass_compat import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Optional
import json

from commands.base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op
from engine_receivable import ReceivableEngine
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from models_finance import (
    AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount,
)
from operation_result import EntityType, OperationResult, OperationType
from services.receivable_reconciliation_plan import (
    ALLOCATION_CONFIRMED,
    build_receipt_reconciliation_plan,
)
from utils import Q2, to_decimal
from utils.price import ROUND_HALF_UP


def _money(value: Any) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _find_record(db: Any, ledger_id: int, debit_line_id: int,
                 credit_line_id: int, amount: Decimal):
    return db.query(AccountPartialReconcile).filter(
        AccountPartialReconcile.ledger_id == ledger_id,
        AccountPartialReconcile.debit_move_id == debit_line_id,
        AccountPartialReconcile.credit_move_id == credit_line_id,
        AccountPartialReconcile.amount_l2 == amount,
    ).order_by(AccountPartialReconcile.id.asc()).first()


def _receipt_lines(db: Any, ledger_id: int, receipt_id: int):
    return db.query(AccountMoveLine).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.RECEIPT.value,
        AccountMove.source_id == receipt_id,
        AccountMove.is_reversal == False,
        LedgerAccount.account_type == "asset_receivable",
        AccountMoveLine.credit_l2 > 0,
    ).order_by(AccountMoveLine.id.asc()).all()


def _candidate_lines(db: Any, ledger_id: int, decision: dict):
    if decision.get("candidate_move_id") is not None:
        move_id = int(decision["candidate_move_id"])
        return db.query(AccountMoveLine).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).filter(
            AccountMove.id == move_id,
            AccountMove.ledger_id == ledger_id,
            LedgerAccount.account_type == "asset_receivable",
            AccountMoveLine.debit_l2 > 0,
        ).order_by(AccountMoveLine.id.asc()).all()
    sale_order_id = decision.get("sale_order_id")
    if sale_order_id is None:
        return []
    return db.query(AccountMoveLine).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.SALE_ORDER.value,
        AccountMove.source_id == int(sale_order_id),
        AccountMove.is_reversal == False,
        LedgerAccount.account_type == "asset_receivable",
        AccountMoveLine.debit_l2 > 0,
    ).order_by(AccountMoveLine.id.asc()).all()


def _record_for_confirmation(db: Any, ledger_id: int, decision: dict):
    amount = _money(decision.get("amount"))
    if amount <= 0:
        return None
    receipt_id = decision.get("receipt_id")
    if receipt_id is None:
        return None
    receipt_lines = _receipt_lines(db, ledger_id, int(receipt_id))
    candidate_lines = _candidate_lines(db, ledger_id, decision)
    for receipt_line in receipt_lines:
        for candidate_line in candidate_lines:
            record = _find_record(
                db, ledger_id, candidate_line.id, receipt_line.id, amount,
            )
            if record is not None:
                return record
    return None


def _decision_action(decision: dict) -> str:
    """核销决策动作必须显式给出：缺值拒绝，不按 confirm 猜测（G-40，#177）。"""
    action = decision.get("action")
    if not action:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "action", "field_label": "核销决策动作"},
        )
    return action


def _confirmations_already_applied(db: Any, ledger_id: int,
                                   confirmations: list[dict]):
    record_ids = []
    for decision in confirmations:
        if _decision_action(decision) != "confirm":
            return False, []
        record = _record_for_confirmation(db, ledger_id, decision)
        if record is None:
            return False, []
        record_ids.append(record.id)
    return bool(record_ids), sorted(set(record_ids))


def _record_receipt_id(db: Any, record: AccountPartialReconcile) -> int:
    for line_id in (record.credit_move_id, record.debit_move_id):
        line = db.get(AccountMoveLine, line_id)
        if line is None:
            continue
        move = db.get(AccountMove, line.move_id)
        if move is not None and move.source_type == EntityType.RECEIPT.value:
            return move.source_id or 0
    return 0


def _apply_result(created_ids: list[int], existing_ids: list[int],
                  plan_hash: str, as_of: Optional[date], receipt_id: int,
                  idempotent: bool):
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.RECEIPT,
        entity_id=receipt_id or 0,
        summary=("重复执行已识别，未新增核销记录" if idempotent
                 else f"核销完成，新增 {len(created_ids)} 条记录"),
        ai_hint=("该方案已执行，未重复核销；如需更正请先按记录 ID 回退。"
                 if idempotent else "核销记录与审计日志已写入，未修改凭证金额。"),
        data={
            "plan_hash": plan_hash,
            "as_of": as_of.isoformat() if as_of else None,
            "created_count": len(created_ids),
            "existing_count": len(existing_ids),
            "created_record_ids": created_ids,
            "existing_record_ids": existing_ids,
        },changes={}, success=True).to_dict()
    result["_idempotent"] = idempotent
    return result


@dataclass(kw_only=True)
class ApplyReceiptReconciliation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    as_of: Optional[date] = None
    expected_plan_hash: str = ""
    confirmations: list[dict]


@register(ApplyReceiptReconciliation)
class ApplyReceiptReconciliationHandler(CommandHandler):
    def handle(self, cmd: ApplyReceiptReconciliation, db: Any) -> Any:
        ledger_id = get_existing_ledger_id(db, cmd.account_id)
        if ledger_id is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "账本未初始化，不能执行核销"},
            )
        if not cmd.confirmations:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "缺少逐笔确认清单，不能执行核销"},
            )

        already_applied, existing_ids = _confirmations_already_applied(
            db, ledger_id, cmd.confirmations,
        )
        plan = build_receipt_reconciliation_plan(
            db, ledger_id, as_of=cmd.as_of, confirmations=cmd.confirmations,
        )
        first_receipt_id = int(cmd.confirmations[0].get("receipt_id") or 0)

        if not cmd.expected_plan_hash or plan.plan_hash != cmd.expected_plan_hash:
            if already_applied:
                return _apply_result(
                    [], existing_ids, cmd.expected_plan_hash, cmd.as_of,
                    first_receipt_id, idempotent=True,
                )
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "方案哈希不一致，请重新预演并逐笔确认后再执行"},
            )

        allocations = [
            allocation
            for receipt in plan.receipts
            for allocation in receipt.allocations
        ]
        if not allocations:
            if already_applied:
                return _apply_result(
                    [], existing_ids, plan.plan_hash, cmd.as_of,
                    first_receipt_id, idempotent=True,
                )
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "没有可执行的已确认核销建议"},
            )
        unconfirmed = [allocation for allocation in allocations
                       if allocation.status != ALLOCATION_CONFIRMED]
        if unconfirmed:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "存在未确认的核销建议，拒绝执行",
                      "receipt_ids": sorted({a.receipt_id for a in unconfirmed})},
            )

        engine = ReceivableEngine(db)
        new_allocations = []
        for allocation in allocations:
            existing = _find_record(
                db, ledger_id, allocation.candidate_line_id,
                allocation.receipt_line_id, allocation.amount,
            )
            if existing is not None:
                existing_ids.append(existing.id)
                continue
            debit_line = db.get(AccountMoveLine, allocation.candidate_line_id)
            credit_line = db.get(AccountMoveLine, allocation.receipt_line_id)
            if debit_line is None or credit_line is None:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "核销分录不存在，请重新预演",
                          "candidate_line_id": allocation.candidate_line_id,
                          "receipt_line_id": allocation.receipt_line_id},
                )
            if _money(debit_line.amount_residual_l2) < allocation.amount:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "候选发票剩余额不足，请重新预演",
                          "candidate_line_id": allocation.candidate_line_id},
                )
            if _money(credit_line.amount_residual_l2) < allocation.amount:
                raise BusinessError(
                    code=ErrorCode.VALIDATION_ERROR,
                    data={"details": "收款剩余额不足，请重新预演",
                          "receipt_line_id": allocation.receipt_line_id},
                )
            engine.reconcile(
                ledger_id, allocation.candidate_line_id,
                allocation.receipt_line_id, allocation.amount,
            )
            new_allocations.append(allocation)
        db.flush()

        created_ids = []
        for allocation in new_allocations:
            record = _find_record(
                db, ledger_id, allocation.candidate_line_id,
                allocation.receipt_line_id, allocation.amount,
            )
            if record is None:
                raise BusinessError(
                    code=ErrorCode.INTERNAL_ERROR,
                    data={"details": "核销记录写入后未找到，请检查事务"},
                )
            created_ids.append(record.id)
            detail = {
                "plan_hash": plan.plan_hash,
                "receipt_id": allocation.receipt_id,
                "receipt_line_id": allocation.receipt_line_id,
                "candidate_line_id": allocation.candidate_line_id,
                "candidate_move_id": allocation.candidate_move_id,
                "sale_order_id": allocation.sale_order_id,
                "invoice_id": allocation.invoice_id,
                "amount": str(allocation.amount),
                "basis": allocation.basis,
                "confirmation": allocation.confirmation,
                "reconcile_record_id": record.id,
            }
            log_op(
                db, cmd.account_id, "reconcile", EntityType.RECEIPT.value, allocation.receipt_id,
                detail=json.dumps(detail, ensure_ascii=False, sort_keys=True),
                operator=cmd.operator,
                business_source={
                    "source": "receivable_reconciliation",
                    "plan_hash": plan.plan_hash,
                },
            )
        db.flush()

        return _apply_result(
            created_ids, sorted(set(existing_ids)), plan.plan_hash, cmd.as_of,
            first_receipt_id, idempotent=not created_ids,
        )


def _revert_result(reverted_ids: list[int], requested_ids: list[int],
                   receipt_id: int, idempotent: bool, reason: str):
    result = OperationResult(
        operation=OperationType.UPDATE,
        entity_type=EntityType.RECEIPT,
        entity_id=receipt_id or 0,
        summary=("没有可回退的核销记录，可能已回退" if idempotent
                 else f"已回退 {len(reverted_ids)} 条核销记录"),
        ai_hint="仅删除核销记录并恢复剩余额，未冲销或修改任何凭证。",
        data={
            "reverted_count": len(reverted_ids),
            "record_ids": reverted_ids,
            "requested_count": len(requested_ids),
            "reason": reason,
        },changes={}, success=True).to_dict()
    result["_idempotent"] = idempotent
    return result


@dataclass
class RevertReceiptReconciliation(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    record_ids: list[int]
    reason: str = ""
    plan_hash: str = ""


@register(RevertReceiptReconciliation)
class RevertReceiptReconciliationHandler(CommandHandler):
    def handle(self, cmd: RevertReceiptReconciliation, db: Any) -> Any:
        ledger_id = get_existing_ledger_id(db, cmd.account_id)
        if ledger_id is None:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "账本未初始化，不能回退核销"},
            )
        if not cmd.reason.strip():
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "回退原因不能为空"},
            )
        ids = sorted({int(record_id) for record_id in cmd.record_ids})
        if not ids:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "缺少核销记录 ID"},
            )
        records = db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.ledger_id == ledger_id,
            AccountPartialReconcile.id.in_(ids),
        ).order_by(AccountPartialReconcile.id.asc()).all()
        found = {record.id for record in records}
        if not found:
            return _revert_result([], ids, 0, idempotent=True, reason=cmd.reason)
        if found != set(ids):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "部分核销记录不存在，未执行回退",
                      "missing_record_ids": sorted(set(ids) - found)},
            )

        audit_rows = []
        for record in records:
            audit_rows.append({
                "record_id": record.id,
                "receipt_id": _record_receipt_id(db, record),
                "debit_move_id": record.debit_move_id,
                "credit_move_id": record.credit_move_id,
                "amount": str(_money(record.amount_l2)),
            })
        engine = ReceivableEngine(db)
        engine.unreconcile_records(ledger_id, ids)
        db.flush()
        for row in audit_rows:
            detail = {
                "reconcile_record_id": row["record_id"],
                "debit_move_id": row["debit_move_id"],
                "credit_move_id": row["credit_move_id"],
                "amount": row["amount"],
                "reason": cmd.reason,
                "plan_hash": cmd.plan_hash or None,
            }
            log_op(
                db, cmd.account_id, "unreconcile", EntityType.RECEIPT.value, row["receipt_id"],
                detail=json.dumps(detail, ensure_ascii=False, sort_keys=True),
                operator=cmd.operator,
                business_source={
                    "source": "receivable_reconciliation_revert",
                    "plan_hash": cmd.plan_hash or None,
                },
            )
        db.flush()
        return _revert_result(
            ids, ids, audit_rows[0]["receipt_id"], idempotent=False,
            reason=cmd.reason,
        )
