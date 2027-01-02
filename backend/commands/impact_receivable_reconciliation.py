"""Observe actual partial relationships and conservation of the two original residuals."""
from operation_result import EntityType
from decimal import Decimal
import json

import models
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from engine_receivable import _residual
from models_finance import AccountMoveLine
from services.receivable_reconciliation_plan import (
    apply_replay, apply_work, latest_reconcile_logs, live_record,
    requested_revert_ids, require_pair, revert_work,
)

_PARTIAL = "account_partial_reconciles"
_LINE = "account_move_lines"


def _pair_slot(debit, credit, amount):
    return f"pair:{debit}:{credit}:{amount:.2f}"


def _line_refs(pair):
    return frozenset({RowRef(_LINE, pair.debit_id), RowRef(_LINE, pair.credit_id)})


def _attrs(pair, amount):
    return (("debit", pair.debit_id), ("credit", pair.credit_id), ("amount", amount))


def _readonly(cmd, scope, refs):
    refs = tuple(refs)
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
        frozenset(name for name, _ in refs), proven_replay_refs=tuple(refs),
        no_financial_effect_reason="原核销或回退的实际持久回执已核实，同次只读、不改变任何剩余额")


def _financial_plan(cmd, db, scope, rows, *, revert):
    permits, dates, effects, absent, slots = [], set(), {}, set(), set()
    for basis, pair, amount in rows:
        dates.update(pair.source_dates)
        relation = _line_refs(pair)
        slot = f"deleted:{basis.id}" if revert else _pair_slot(pair.debit_id, pair.credit_id, amount)
        slots.add(slot)
        if revert:
            absent.add(slot)
        permits.append(WritePermit(f"settle_{slot}", _PARTIAL, Operation.DELETE if revert else Operation.INSERT,
            WriteRole.SETTLEMENT, row_refs=frozenset({RowRef(_PARTIAL, basis.id)}) if revert else frozenset(),
            result_slot=None if revert else slot, relation_refs=relation, expected_attrs=_attrs(pair, amount),
            min_count=1, max_count=1))
        permits.append(WritePermit(f"audit_{slot}", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_refs=relation, expected_attrs=(*_attrs(pair, amount), ("operation", "unreconcile" if revert else "reconcile")),
            min_count=1, max_count=1))
        for ident in (pair.debit_id, pair.credit_id):
            total, count = effects.get(ident, (Decimal("0"), 0))
            effects[ident] = (total + amount, count + 1)
    for ident, (total, count) in effects.items():
        before = _residual(db.get(AccountMoveLine, ident))
        after = before + total if revert else before - total
        permits.append(WritePermit(f"residual:{ident}", _LINE, Operation.UPDATE, WriteRole.SETTLEMENT,
            row_refs=frozenset({RowRef(_LINE, ident)}), fields=frozenset({"amount_residual_l2", "reconciled"}),
            expected_attrs=(("actual_final_residual", after), ("actual_closed", after == 0)),
            min_count=1, max_count=count))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.REVERSAL if revert else ImpactKind.POSTING,
        frozenset(dates), tuple(permits), frozenset(slots), absent_slots=frozenset(absent))


def _apply_plan(cmd, db, scope):
    previous = apply_replay(db, cmd, scope)
    if previous:
        return _readonly(cmd, scope, ((f"known:{row.id}", RowRef(_PARTIAL, row.id)) for row in previous))
    work = apply_work(db, cmd, scope)
    return _financial_plan(cmd, db, scope, [(allocation, pair, allocation.amount) for allocation, pair in work], revert=False)


def _revert_plan(cmd, db, scope):
    changes, logs = revert_work(db, cmd, scope)
    if logs:
        return _readonly(cmd, scope, ((f"prior:{log.id}", RowRef("operation_logs", log.id)) for log in logs))
    return _financial_plan(cmd, db, scope, [(row, pair, row.amount_l2) for row, pair in changes], revert=True)


def _apply_result(cmd, db, result, scope):
    payload = result["data"]
    known = result["_idempotent"]
    ids = payload["existing_record_ids"] if known else payload["created_record_ids"]
    expected = sorted(record.id for record in apply_replay(db, cmd, scope))
    valid = payload["plan_hash"] == cmd.expected_plan_hash and sorted(ids) == expected
    histories = latest_reconcile_logs(db, scope)
    proofs = []
    for ident in ids:
        row = live_record(db, scope, ident)
        if row:
            pair = require_pair(db, scope, row.debit_move_id, row.credit_move_id)
            slot = f"known:{ident}" if known else _pair_slot(pair.debit_id, pair.credit_id, row.amount_l2)
            author = db.get(models.User, int(scope.authenticated_user_id))
            audit = histories[ident][0] if ident in histories else None
            proofs.append(ResultProof(slot, RowRef(_PARTIAL, ident), scope, True,
                verified=valid and (known or bool(author and audit and audit.operator == author.username))))
    return tuple(proofs)


def _revert_result(cmd, db, result, scope):
    payload = result["data"]
    requested = requested_revert_ids(cmd)
    histories = latest_reconcile_logs(db, scope)
    replay = result["_idempotent"]
    author = db.get(models.User, int(scope.authenticated_user_id))
    proofs = []
    for ident in requested:
        item = histories.get(ident)
        exists = live_record(db, scope, ident) is not None
        valid = (item is not None and not exists and item[0].operation == "unreconcile"
                 and item[1].get("plan_hash") == cmd.plan_hash)
        if replay and item:
            proofs.append(ResultProof(f"prior:{item[0].id}", RowRef("operation_logs", item[0].id),
                                      scope, True, verified=valid and payload["record_ids"] == []))
        elif not replay:
            proofs.append(ResultProof(f"deleted:{ident}", RowRef(_PARTIAL, ident), scope, exists,
                verified=bool(valid and author and item[0].operator == author.username
                              and sorted(payload["record_ids"]) == list(requested))))
    return tuple(proofs)


def _observe(db, records, scope):

    writes, failures, line_dates = [], [], {}
    for item in records:
        table, op, ident = item.get("table"), item.get("operation"), item.get("row_id")
        if table != _PARTIAL:
            continue
        if op not in ("insert", "delete") or type(ident) is not int or ident <= 0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", _PARTIAL))
            continue
        actual = item["after"] if op == "insert" else item["before"]
        debit, credit, amount = (actual.get(key) for key in ("debit_move_id", "credit_move_id", "amount_l2"))
        if (actual.get("ledger_id") != scope.gl_ledger_id or not isinstance(amount, Decimal)
                or amount <= 0 or type(debit) is not int or type(credit) is not int):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", _PARTIAL, RowRef(_PARTIAL, ident)))
            continue
        pair = require_pair(db, scope, debit, credit)
        for line in (debit, credit):
            line_dates.setdefault(line, set()).update(pair.source_dates)
        writes.append(ObservedWrite(_PARTIAL, RowRef(_PARTIAL, ident), Operation(op), WriteRole.SETTLEMENT,
            scope, pair.source_dates, item["changed_fields"], _line_refs(pair), attributes=_attrs(pair, amount)))

    actor = db.get(models.User, int(scope.authenticated_user_id))
    for item in records:
        table, op, ident = item.get("table"), item.get("operation"), item.get("row_id")
        if table == _PARTIAL:
            continue
        if type(ident) is not int or ident <= 0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        row = RowRef(table, ident)
        if table == _LINE and op == "update" and ident in line_dates:
            source = db.get(AccountMoveLine, ident)
            writes.append(ObservedWrite(table, row, Operation.UPDATE, WriteRole.SETTLEMENT,
                scope, frozenset(line_dates[ident]), item["changed_fields"],
                attributes=(("actual_final_residual", source.amount_residual_l2), ("actual_closed", source.reconciled))))
        elif table == "operation_logs" and op == "insert":
            log = db.get(models.OperationLog, ident)
            if (log is None or log.account_id != scope.account_id or log.entity_type != EntityType.RECEIPT.value or actor is None
                    or log.operator != actor.username or not isinstance(log.business_source, dict)):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
                continue
            detail = json.loads(log.detail)
            debit = detail.get("candidate_line_id", detail.get("debit_move_id"))
            credit = detail.get("receipt_line_id", detail.get("credit_move_id"))
            pair = require_pair(db, scope, debit, credit)
            if log.entity_id != pair.receipt_id or detail.get("plan_hash") != log.business_source.get("plan_hash"):
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
                continue
            writes.append(ObservedWrite(table,row,Operation.INSERT,WriteRole.AUDIT,scope,
                changed_fields=item["changed_fields"], related=_line_refs(pair),
                attributes=(*_attrs(pair,Decimal(detail["amount"])),("operation",log.operation))))
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row))
    return tuple(writes), tuple(failures)


def _apply_read_prior(cmd, db, scope):
    """Only the exact persisted, same-ledger audited reconciliation can replay.

    The dispatcher supplies a read-authorized scope here. Do not use a
    command handler or acquire a write lock during pre-approval probing.
    The same proof is checked again under the actual write lock.
    """
    return bool(apply_replay(db, cmd, scope))


def _revert_read_prior(cmd, db, scope):
    """Check the original same-ledger audited revert through the shared read-only resolver.

    A currently live relation returns no prior result and still requires approval.
    Missing, conflicting, or mixed original evidence is rejected by revert_work.
    Dispatch rechecks the same evidence and authorization under the write lock.
    """
    _, logs = revert_work(db, cmd, scope)
    return bool(logs)


APPLY_IMPACT = ImpactDecl(_apply_plan, _apply_result, _observe, read_prior=_apply_read_prior)
REVERT_IMPACT = ImpactDecl(_revert_plan, _revert_result, _observe, read_prior=_revert_read_prior)
