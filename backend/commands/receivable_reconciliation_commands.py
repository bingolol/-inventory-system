"""同账真实应收核销与回退，只改核销关系和原凭证分录剩余额。"""
from __future__ import annotations

from dataclasses import dataclass as value_dataclass
from datetime import date
from decimal import Decimal
import json
from hashlib import sha256
import re
from typing import Optional

import models
from commands.base import Command, CommandHandler, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.confirmation import ConfirmationDecl
from commands.impact_receivable_reconciliation import APPLY_IMPACT, REVERT_IMPACT
from engine_receivable import ReceivableEngine, _residual
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
from operation_result import EntityType, OperationResult, OperationType
from schemas.receivable_reconciliation import ReconciliationConfirmation
from services.receivable_reconciliation_plan import ALLOCATION_CONFIRMED, build_receipt_reconciliation_plan
from utils.dataclass_compat import dataclass


@value_dataclass(frozen=True)
class ActualPair:
    debit_id: int
    credit_id: int
    receipt_id: int
    sale_id: int
    candidate_move_id: int
    source_dates: frozenset[date]


def require_pair(db, scope, debit_id, credit_id):
    debit, credit = (db.get(AccountMoveLine, ident) for ident in (debit_id, credit_id))
    if debit is None or credit is None or debit.id == credit.id:
        raise _invalid("无法核实实际核销双方分录。")
    deb, cre = db.get(AccountMove, debit.move_id), db.get(AccountMove, credit.move_id)
    owners = [db.get(LedgerAccount, line.ledger_account_id) for line in (debit, credit)]
    if not deb or not cre or deb.ledger_id != scope.gl_ledger_id or cre.ledger_id != scope.gl_ledger_id:
        raise _invalid("核销双方不属于同一真实总账。")
    if (any(not owner or owner.ledger_id != scope.gl_ledger_id or owner.account_type != "asset_receivable" for owner in owners)
            or deb.source_type != EntityType.SALE_ORDER.value or cre.source_type != EntityType.RECEIPT.value
            or deb.state != "posted" or cre.state != "posted" or deb.is_reversal or cre.is_reversal
            or debit.debit_l2 is None or debit.debit_l2 <= 0 or credit.credit_l2 is None or credit.credit_l2 <= 0
            or debit.partner_type != "customer" or credit.partner_type != "customer"
            or debit.partner_id is None or debit.partner_id != credit.partner_id
            or type(deb.date_l1) is not date or type(cre.date_l1) is not date):
        raise _invalid("须为两个真实已入账、同客户、借贷相对的销售应收和收款原分录。")
    if db.query(AccountMove.id).filter(AccountMove.ledger_id == scope.gl_ledger_id, AccountMove.state == "posted",
            AccountMove.is_reversal.is_(True), AccountMove.reversed_entry_id.in_([deb.id, cre.id])).first():
        raise _invalid("原凭证已被冲红，不能继续核销或将旧核销当作当前结果。")
    receipt, sale = db.get(models.Receipt, cre.source_id), db.get(models.SaleOrder, deb.source_id)
    customer = db.get(models.Customer, debit.partner_id)
    if (not receipt or not sale or not customer
            or receipt.account_id != scope.account_id or sale.account_id != scope.account_id
            or customer.account_id != scope.account_id or sale.customer_id != customer.id):
        raise _invalid("原收款、销售单或客户所属账套待核对。")
    return ActualPair(debit.id, credit.id, receipt.id, sale.id, deb.id, frozenset({deb.date_l1, cre.date_l1}))


def _invalid(message):
    return BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": message})


def _scope(db, cmd):
    actual = require_authorized_ledger(db, account_id=cmd.account_id, check_write_intent=True)
    if actual.gl_ledger_id is None:
        raise _invalid("账本未建立可核实的总账，不能执行核销。")
    return actual


def _actual_actor(db, cmd):
    actual = _scope(db, cmd)
    actor = db.get(models.User, actual.authenticated_user_id)
    if actor is None:
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    cmd.operator = actor.username


def live_record(db, scope, record_id):
    return db.query(AccountPartialReconcile).filter_by(ledger_id=scope.gl_ledger_id, id=record_id).one_or_none()


def _hash(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise _invalid("请先核对并明确提供原核销方案的指纹。")
    return value


def _confirmation_items(cmd):
    _hash(cmd.expected_plan_hash)
    if type(cmd.as_of) is not date or not cmd.confirmations:
        raise _invalid("请明确核对截止日期及逐笔确认清单。")
    result = []
    for raw in cmd.confirmations:
        # 旧接口默认动作，如缺，不能推断确认意图。
        if not isinstance(raw, dict) or raw.get("action") != "confirm":
            raise _invalid("每笔核销应明确确认，请重新核对确认清单。")
        from pydantic import ValidationError
        try:
            parsed = ReconciliationConfirmation.model_validate(raw)
        except ValidationError:
            raise _invalid("逐笔核销确认缺少原收款、销售单、金额、日期或依据。") from None
        if not parsed.confirmed_by.strip() or not parsed.evidence.strip():
            raise _invalid("每笔核销必须注明真实确认人和依据。")
        result.append(parsed.model_dump(mode="json"))
    return result


def requested_revert_ids(cmd):
    _hash(cmd.plan_hash)
    if not isinstance(cmd.reason, str) or not cmd.reason.strip() or len(cmd.reason) > 500:
        raise _invalid("回退原因不能为空。")
    if not cmd.record_ids or any(type(ident) is not int or ident <= 0 for ident in cmd.record_ids):
        raise _invalid("请明确核对要回退的实际核销记录。")
    if len(set(cmd.record_ids)) != len(cmd.record_ids):
        raise _invalid("回退清单含重复核销记录，请逐笔核对。")
    return tuple(sorted(cmd.record_ids))


def _log_details(row):
    try:
        value = json.loads(row.detail)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def latest_reconcile_logs(db, scope):
    """原日志提供核销发生/回退的实际次序；不能把可复用记录号当成独立回执。"""
    result = {}
    logs = db.query(models.OperationLog).filter_by(account_id=scope.account_id, entity_type=EntityType.RECEIPT.value
        ).filter(models.OperationLog.operation.in_(("reconcile", "unreconcile"))).order_by(models.OperationLog.id).all()
    for row in logs:
        details = _log_details(row)
        if (details is not None and isinstance(row.business_source, dict)
                and row.business_source.get("source") in {"receivable_reconciliation", "receivable_reconciliation_revert"}
                and type(details.get("reconcile_record_id")) is int
                and details.get("plan_hash") == row.business_source.get("plan_hash")):
            result[details["reconcile_record_id"]] = (row, details)
    return result


def _decision_matches(decision, pair, amount):
    return (decision["receipt_id"] == pair.receipt_id
            and (decision["sale_order_id"] is None or decision["sale_order_id"] == pair.sale_id)
            and (decision["candidate_move_id"] is None or decision["candidate_move_id"] == pair.candidate_move_id)
            and Decimal(str(decision["amount"])) == amount)


def _verify_prior_pair(db, scope, record, logged):
    log, detail = logged
    pair = require_pair(db, scope, record.debit_move_id, record.credit_move_id)
    receipt_line = detail.get("receipt_line_id", detail.get("credit_move_id"))
    candidate_line = detail.get("candidate_line_id", detail.get("debit_move_id"))
    if (log.entity_id != pair.receipt_id or record.debit_move_id != candidate_line
            or record.credit_move_id != receipt_line or str(record.amount_l2) != detail.get("amount")):
        raise _invalid("原核销回执与当前真实关系不一致，须人工核对。")
    return pair


def apply_replay(db, cmd, scope):
    decisions = _confirmation_items(cmd)
    actual = []
    relevant = [(ident, item) for ident, item in latest_reconcile_logs(db, scope).items()
                if item[1].get("plan_hash") == cmd.expected_plan_hash]
    if not relevant:
        return ()
    for ident, item in relevant:
        if item[0].operation != "reconcile":
            raise _invalid("这份原核销已回退，不能按旧方案重新执行。请先核对原回执。")
        record = live_record(db, scope, ident)
        if record is None:
            raise _invalid("这份原核销记录与实际账簿不一致，不能重做。")
        pair = _verify_prior_pair(db, scope, record, item)
        matching = [decision for decision in decisions if _decision_matches(decision, pair, record.amount_l2)
                    and item[1].get("confirmation") == {key: decision[key] for key in
                                                        ("confirmed_by", "confirmed_at", "evidence")}]
        if len(matching) != 1 or matching[0] in [known[0] for known in actual]:
            raise _invalid("确认内容与原核销回执不符，不能作为同次重放。")
        actual.append((matching[0], record))
    if len(actual) != len(decisions):
        raise _invalid("确认清单与原核销的实际范围不一致。")
    return tuple(record for _, record in actual)


def apply_work(db, cmd, scope):
    decisions = _confirmation_items(cmd)
    plan = build_receipt_reconciliation_plan(db, scope.gl_ledger_id, as_of=cmd.as_of, confirmations=decisions)
    if plan.plan_hash != cmd.expected_plan_hash:
        raise _invalid("方案指纹已变化，请重新预演并逐笔核对。")
    planned, matched = [], set()
    confirmed = [item for receipt in plan.receipts for item in receipt.allocations if item.status == ALLOCATION_CONFIRMED]
    for allocation in confirmed:
        pair = require_pair(db, scope, allocation.candidate_line_id, allocation.receipt_line_id)
        candidates = [i for i, decision in enumerate(decisions) if _decision_matches(decision, pair, allocation.amount)]
        if (len(candidates) != 1 or candidates[0] in matched or allocation.receipt_id != pair.receipt_id
                or allocation.sale_order_id != pair.sale_id or allocation.candidate_move_id != pair.candidate_move_id):
            raise _invalid("一个确认必须唯一对应一条当前真实核销建议。")
        matched.add(candidates[0])
        exists = db.query(AccountPartialReconcile.id).filter_by(ledger_id=scope.gl_ledger_id,
            debit_move_id=pair.debit_id, credit_move_id=pair.credit_id, amount_l2=allocation.amount).first()
        if exists:
            raise _invalid("已有相同双方和金额的核销，未重复处理，请先核对现有记录。")
        planned.append((allocation, pair))
    if not planned or len(matched) != len(decisions):
        raise _invalid("一项或多项确认未对应当前建议，未执行任何核销。")
    totals = {}
    for allocation, pair in planned:
        for ident in (pair.debit_id, pair.credit_id):
            totals[ident] = totals.get(ident, Decimal("0")) + allocation.amount
    if any(_residual(db.get(AccountMoveLine, ident)) < total for ident, total in totals.items()):
        raise _invalid("原分录可用剩余额不足，未执行核销。")
    return planned


def revert_work(db, cmd, scope):
    requested = requested_revert_ids(cmd)
    histories = latest_reconcile_logs(db, scope)
    changes, replay = [], []
    for ident in requested:
        logged = histories.get(ident)
        if not logged or logged[1].get("plan_hash") != cmd.plan_hash:
            raise _invalid("无法核实该原核销回执，未执行任何回退。")
        record = live_record(db, scope, ident)
        if record is None and logged[0].operation == "unreconcile":
            replay.append(logged[0])
            continue
        if record is None or logged[0].operation != "reconcile":
            raise _invalid("原核销已变化、号码被重新使用或关系未核实，未执行回退。")
        changes.append((record, _verify_prior_pair(db, scope, record, logged)))
    if changes and replay:
        raise _invalid("原次核销的回退状态不一致，请核对全部记录，不做部分回退。")
    totals = {}
    for record, pair in changes:
        for ident, side in ((pair.debit_id, "debit_l2"), (pair.credit_id, "credit_l2")):
            line = db.get(AccountMoveLine, ident)
            pending = totals.get(ident, Decimal("0")) + record.amount_l2
            if record.amount_l2 <= 0 or _residual(line) + pending > getattr(line, side):
                raise _invalid("实际核销关系与原凭证剩余额不符，未执行回退。")
            totals[ident] = pending
    return changes, replay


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
        confirmation=ConfirmationDecl(summary="补核销应收：{approval_summary}；不新记收款或凭证", reversible=True))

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
            details = {"plan_hash": cmd.expected_plan_hash, "reconcile_record_id": row.id, "receipt_id": pair.receipt_id,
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
        confirmation=ConfirmationDecl(summary="回退应收核销：{approval_summary}；只恢复原分录剩余额", reversible=True))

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
