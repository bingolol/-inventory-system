"""同账真实应收核销与回退，只改核销关系和原凭证分录剩余额。"""
from __future__ import annotations

from datetime import date
import json
from hashlib import sha256
from typing import Optional

import models
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.confirmation import ConfirmationDecl
from commands.impact_receivable_reconciliation import APPLY_IMPACT, REVERT_IMPACT
from engine_receivable import ReceivableEngine, _residual
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger
from models_finance import AccountMoveLine, AccountPartialReconcile
from operation_result import EntityType, OperationResult, OperationType
from services.receivable_reconciliation_plan import (
    _invalid, apply_replay, apply_work, requested_revert_ids, revert_work,
    ActualPair as ActualPair,
    latest_reconcile_logs as latest_reconcile_logs,
    live_record as live_record,
    require_pair as require_pair,
)
from utils.dataclass_compat import dataclass


def _scope(db, cmd):
    actual = require_authorized_ledger(db, account_id=cmd.account_id, check_write_intent=True)
    if actual.gl_ledger_id is None:
        raise _invalid("账本未建立可核实的总账，不能执行核销。")
    return actual


def _actual_actor(cmd, db):
    actual = _scope(db, cmd)
    actor = db.get(models.User, actual.authenticated_user_id)
    if actor is None:
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    cmd.operator = actor.username


def _actual_apply_days(cmd, db):
    return tuple(sorted(set().union(*(pair.source_dates for _, pair in apply_work(db, cmd, _scope(db, cmd))))))


def _actual_revert_days(cmd, db):
    changes, _ = revert_work(db, cmd, _scope(db, cmd))
    return tuple(sorted(set().union(*(pair.source_dates for _, pair in changes))))


def _apply_result(created, known, cmd, receipt):
    result = OperationResult(operation=OperationType.UPDATE, entity_type=EntityType.RECEIPT, entity_id=receipt,
        summary="原核销仍有效，未重复处理" if known else f"已保存 {len(created)} 条核销记录",
        ai_hint="只变动核销关系和原分录剩余额，未修改凭证借贷或资金。",
        data={"plan_hash": cmd.expected_plan_hash, "as_of": cmd.as_of.isoformat(), "created_count": len(created),
              "existing_count": len(known), "created_record_ids": created, "existing_record_ids": known},
        changes={}, success=True).to_dict()
    result["_idempotent"] = bool(known)
    return result


def _revert_result(done, cmd, receipt):
    result = OperationResult(operation=OperationType.UPDATE, entity_type=EntityType.RECEIPT, entity_id=receipt,
        summary=f"已回退 {len(done)} 条核销关系" if done else "原核销已经回退，未重复处理",
        ai_hint="只恢复原分录剩余额，未冲销或修改凭证借贷或资金。",
        data={"reverted_count": len(done), "record_ids": done, "requested_count": len(cmd.record_ids),
              "reason": cmd.reason}, changes={}, success=True).to_dict()
    result["_idempotent"] = not done
    return result


def _audit(cmd, db, result):
    return tuple(db.info.pop("_receivable_explicit_audit", ()))


def _approval_rows(cmd, db):
    verified = _scope(db, cmd)
    if type(cmd) is ApplyReceiptReconciliation:
        return [(pair, allocation.amount, None) for allocation, pair in apply_work(db, cmd, verified)]
    if type(cmd) is RevertReceiptReconciliation:
        changes, _ = revert_work(db, cmd, verified)
        return [(pair, record.amount_l2, record.id) for record, pair in changes]
    return []


def actual_confirmation_stamp(db, cmd):
    """批准卡绑定原记录、原日期和两条分录的真实当前剩余额。"""
    rows = [
        (pair.debit_id, pair.credit_id, pair.receipt_id, pair.sale_id, pair.candidate_move_id,
         sorted(day.isoformat() for day in pair.source_dates), str(amount), record_id,
         str(_residual(db.get(AccountMoveLine, pair.debit_id))), str(_residual(db.get(AccountMoveLine, pair.credit_id))))
        for pair, amount, record_id in _approval_rows(cmd, db)
    ]
    if not rows:
        return None
    return sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _validate_for_approval(cmd, db):
    rows = _approval_rows(cmd, db)
    items = []
    for pair, amount, record_id in rows:
        sale = db.get(models.SaleOrder, pair.sale_id)
        dates = "/".join(day.isoformat() for day in sorted(pair.source_dates))
        label = f"核销记录#{record_id}，" if record_id is not None else ""
        items.append(f"{label}收款#{pair.receipt_id} ↔ 销售单{sale.order_no}，{amount:.2f}元，原日{dates}")
    cmd.approval_summary = "；".join(items)
    if not cmd.approval_summary:
        raise _invalid("找不到本次仍有效的原核销目标。")


@dataclass(kw_only=True)
class ApplyReceiptReconciliation(Command):
    business_date_field = staticmethod(_actual_apply_days)
    as_of: Optional[date] = None
    expected_plan_hash: str = ""
    confirmations: list[dict]
    contract = CommandContract(validation=(ValidationCheck("actual_actor", _actual_actor),
                                           ValidationCheck("exact_current_receipts_and_sales", _validate_for_approval)),
        idempotency=IdempotencyDecl(key="expected_plan_hash", source="同账原方案、完整逐笔确认和实际核销凭据"),
        audit=_audit, impact=APPLY_IMPACT,
        confirmation=ConfirmationDecl(summary="补核销应收：{approval_summary}；不新记收款或凭证", reversible=True, target_stamp=actual_confirmation_stamp))

    def replay_if_already_applied(self, db):
        records = apply_replay(db, self, _scope(db, self))
        if records:
            return _apply_result([], sorted(row.id for row in records), self, self.confirmations[0]["receipt_id"])
        return None


@register(ApplyReceiptReconciliation)
class ApplyReceiptReconciliationHandler(CommandHandler):
    def handle(self, cmd, db):
        scope = _scope(db, cmd)
        work = apply_work(db, cmd, scope)
        engine = ReceivableEngine(db)
        ids, audits = [], []
        for allocation, pair in work:
            engine.reconcile(scope.gl_ledger_id, pair.debit_id, pair.credit_id, allocation.amount)
            db.flush()
            row = db.query(AccountPartialReconcile).filter_by(ledger_id=scope.gl_ledger_id,
                debit_move_id=pair.debit_id, credit_move_id=pair.credit_id, amount_l2=allocation.amount).one()
            ids.append(row.id)
            details = {"plan_hash": cmd.expected_plan_hash, "as_of": cmd.as_of.isoformat(),
                       "reconcile_record_id": row.id, "receipt_id": pair.receipt_id,
                       "receipt_line_id": pair.credit_id, "candidate_line_id": pair.debit_id,
                       "candidate_move_id": pair.candidate_move_id, "sale_order_id": pair.sale_id,
                       "invoice_id": allocation.invoice_id, "amount": str(allocation.amount),
                       "basis": allocation.basis, "confirmation": allocation.confirmation,
                       "actual_voucher_dates": sorted(day.isoformat() for day in pair.source_dates)}
            audits.append(AuditRecord("reconcile", EntityType.RECEIPT.value, pair.receipt_id,
                json.dumps(details, ensure_ascii=False, sort_keys=True),
                business_source={"source": "receivable_reconciliation", "plan_hash": cmd.expected_plan_hash}))
        db.info["_receivable_explicit_audit"] = audits
        return _apply_result(ids, [], cmd, cmd.confirmations[0]["receipt_id"])


@dataclass
class RevertReceiptReconciliation(Command):
    business_date_field = staticmethod(_actual_revert_days)
    record_ids: list[int]
    reason: str = ""
    plan_hash: str = ""
    contract = CommandContract(validation=(ValidationCheck("actual_actor", _actual_actor),
                                           ValidationCheck("exact_original_reconciliation_receipt", _validate_for_approval)),
        idempotency=IdempotencyDecl(key=lambda cmd, db: (cmd.plan_hash, requested_revert_ids(cmd)),
                                   source="同账核销原方案及明确请求的实际记录集合"),
        audit=_audit, impact=REVERT_IMPACT,
        confirmation=ConfirmationDecl(summary="回退应收核销：{approval_summary}；只恢复原分录剩余额", reversible=True, target_stamp=actual_confirmation_stamp))

    def replay_if_already_applied(self, db):
        _, logs = revert_work(db, self, _scope(db, self))
        return _revert_result([], self, logs[0].entity_id) if logs else None


@register(RevertReceiptReconciliation)
class RevertReceiptReconciliationHandler(CommandHandler):
    def handle(self, cmd, db):
        scope = _scope(db, cmd)
        work, _ = revert_work(db, cmd, scope)
        ids, audits = [], []
        for row, pair in work:
            ids.append(row.id)
            details = {"reconcile_record_id": row.id, "debit_move_id": pair.debit_id, "credit_move_id": pair.credit_id,
                       "amount": str(row.amount_l2), "reason": cmd.reason, "plan_hash": cmd.plan_hash,
                       "actual_voucher_dates": sorted(day.isoformat() for day in pair.source_dates)}
            audits.append(AuditRecord("unreconcile", EntityType.RECEIPT.value, pair.receipt_id,
                json.dumps(details, ensure_ascii=False, sort_keys=True),
                business_source={"source": "receivable_reconciliation_revert", "plan_hash": cmd.plan_hash}))
        if ReceivableEngine(db).unreconcile_records(scope.gl_ledger_id, ids) != len(ids):
            raise _invalid("实际回退条数已变化，整笔保留原状。")
        db.info["_receivable_explicit_audit"] = audits
        return _revert_result(ids, cmd, work[0][1].receipt_id)
