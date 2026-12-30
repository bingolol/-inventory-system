"""Physical effect adapters for internal notes and choices, not accounting actions."""
import models
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from models_facts import BusinessFactRecord
from models_todos import TodoDecision
from schemas.business_fact import FactRecordInput
from schemas.business_todo import TodoDecisionInput
from services.business_facts import recorded_fact, validate_fact_input


def bind_actual_evidence_operator(cmd, db):
    """助手渠道标签不能替代真实用户；按同事务验证的授权填入原操作审计。"""
    from errors import BusinessError, ErrorCode
    from ledger_authority import require_authorized_ledger

    actual = require_authorized_ledger(db, account_id=cmd.account_id, write=True)
    actor = db.get(models.User, actual.authenticated_user_id)
    if actor is None or not actor.username:
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    cmd.operator = actor.username


def fact_input(cmd, db, account_id):
    data = FactRecordInput.model_validate(cmd.data)
    subject, status, basis = validate_fact_input(db, account_id, subject_type=data.subject_type,
        subject_id=data.subject_id, fact_kind=data.fact_kind, value=data.value,
        source_type=data.source_type, source_detail=data.source_detail)
    return data, subject, status, basis


def _fact_record(db, scope, data):
    return recorded_fact(db, scope.account_id, data.subject_type, data.subject_id, data.fact_kind)


def _evidence_plan(cmd, scope, permits, slots):
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.EVIDENCE, frozenset(), tuple(permits),
                      frozenset(slots),
                      no_financial_effect_reason="只记录确切原对象的人工依据、处理意图和可追溯审计，不调整账面")


def _fact_plan(cmd, db, scope):
    data, subject, value, basis = fact_input(cmd, db, scope.account_id)
    existing = _fact_record(db, scope, data)
    subject_ref = RowRef(subject.__tablename__, subject.id)
    references = frozenset({subject_ref})
    attrs = (("fact_kind", data.fact_kind), ("value", value), ("source_type", data.source_type),
             ("source_detail", basis), ("confirmed", data.confirmed))
    if existing:
        permit = WritePermit("correct_existing_fact", "business_fact_records", Operation.UPDATE, WriteRole.EVIDENCE,
            row_refs=frozenset({RowRef("business_fact_records", existing.id)}), relation_refs=references,
            expected_attrs=attrs, fields=frozenset({"value", "source_type", "source_detail", "confirmed", "operator", "updated_at"}),
            min_count=1, max_count=1)
    else:
        permit = WritePermit("record_one_new_fact", "business_fact_records", Operation.INSERT, WriteRole.EVIDENCE,
            result_slot="fact", relation_refs=references, expected_attrs=attrs,
            min_count=1, max_count=1)
    audit = WritePermit("one_fact_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT, relation_refs=references,
                        expected_attrs=(("action", "update"), ("entity", "business_fact")), min_count=1, max_count=1)
    return _evidence_plan(cmd, scope, (permit, audit), ("fact",))


def _facts_attributes(row):
    return tuple((key, getattr(row, key)) for key in ("fact_kind", "value", "source_type", "source_detail", "confirmed"))


def _actor(db, scope):
    return db.get(models.User, int(scope.authenticated_user_id))


def _fact_result(cmd, db, result, scope):
    data, _, value, basis = fact_input(cmd, db, scope.account_id)
    row = _fact_record(db, scope, data)
    if row is None:
        return ()
    surfaced = result.get("fact") or {}
    displayed = surfaced.get("recorded") or {}
    valid = bool(result.get("ok") is True and surfaced.get("subject_type") == row.subject_type
                 and surfaced.get("subject_id") == row.subject_id and surfaced.get("fact_kind") == row.fact_kind
                 and displayed.get("value") == row.value == value
                 and displayed.get("source_type") == row.source_type == data.source_type
                 and displayed.get("source_detail") == row.source_detail == basis
                 and displayed.get("confirmed") is row.confirmed is data.confirmed
                 and row.operator == _actor(db, scope).username)
    return (ResultProof("fact", RowRef("business_fact_records", row.id), scope, True, verified=valid),)


def actual_todo_decision(db, account_id, data):
    return db.query(TodoDecision).filter_by(account_id=account_id, task_key=data.key,
        revision=data.expected_revision + 1, fingerprint=data.expected_fingerprint).one_or_none()


def _decision_attributes(row):
    return (("task_key", row.task_key), ("revision", row.revision), ("fingerprint", row.fingerprint))


def _todo_plan(cmd, db, scope):
    from commands.business_todo_commands import checked_todo
    data, checked, linked = checked_todo(cmd, db)
    account = RowRef("accounts", scope.account_id)
    slots = {"decision"}
    permits = [
        WritePermit("append_actual_todo_revision", "todo_decisions", Operation.INSERT, WriteRole.EVIDENCE,
            result_slot="decision", relation_refs=frozenset({account}),
            expected_attrs=(("task_key", data.key), ("revision", data.expected_revision + 1),
                            ("fingerprint", checked["fingerprint"])), min_count=1, max_count=1),
        WritePermit("actual_todo_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("decision",),
            expected_attrs=(("action", "create"), ("entity", "todo_decision")), min_count=1, max_count=1),
    ]
    if linked is not None:
        refs = frozenset({RowRef("purchase_invoice_discrepancies", linked.id)})
        permits.extend((
            WritePermit("mark_only_actual_difference", "purchase_invoice_discrepancies", Operation.UPDATE,
                WriteRole.EVIDENCE, row_refs=refs, fields=frozenset({"status", "resolved_by", "resolved_at"}),
                expected_attrs=(("before_status", "pending"), ("status", "resolved")), min_count=1, max_count=1),
            WritePermit("actual_difference_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                relation_refs=refs, expected_attrs=(("action", "update"), ("entity", "purchase_invoice_discrepancy")),
                min_count=1, max_count=1),
        ))
        slots.add("difference")
    return _evidence_plan(cmd, scope, permits, slots)


def _actual_discrepancy_for_decision(db, scope, data):
    from commands.business_todo_commands import _discrepancy
    original_key, _, suffix = data.key.partition(":")
    if original_key != "invoice_discrepancy" or not suffix.isascii() or not suffix.isdigit():
        return None
    return _discrepancy(db, scope.account_id, int(suffix))


def _todo_result(cmd, db, result, scope):
    data = TodoDecisionInput.model_validate(cmd.data)
    row = actual_todo_decision(db, scope.account_id, data)
    if row is None:
        return ()
    surfaced = next((item for item in result["items"] if item["key"] == data.key), None)
    expected_payload = data.model_dump(mode="json", include={"action", "reason", "deadline"})
    valid = row.payload == expected_payload and row.operator == _actor(db, scope).username
    resolved = data.action == "resolve_invoice_discrepancy"
    proof = [ResultProof("decision", RowRef("todo_decisions", row.id), scope, True,
             verified=valid and ((surfaced is None) if resolved else bool(surfaced and
             surfaced.get("decision_revision") == row.revision and surfaced.get("fingerprint") == row.fingerprint)))]
    if resolved:
        linked = _actual_discrepancy_for_decision(db, scope, data)
        if linked is not None:
            proof.append(ResultProof("difference", RowRef("purchase_invoice_discrepancies", linked.id), scope, True,
                         verified=linked.status == "resolved" and linked.resolved_by == row.operator
                         and linked.resolved_at is not None))
    return tuple(proof)


def _log_write(db, op, identity, scope, record):
    if op != "insert":
        return None
    log = db.get(models.OperationLog, identity)
    if (log is None or log.account_id != scope.account_id or log.operator != _actor(db, scope).username
            or log.business_source is not None):
        return None
    origin = record["frame"].cmd
    if log.entity_type == "business_fact":
        _, subject, _, _ = fact_input(origin, db, scope.account_id)
        linked = RowRef(subject.__tablename__, subject.id)
    else:
        data = TodoDecisionInput.model_validate(origin.data)
        if log.entity_type == "todo_decision":
            row = actual_todo_decision(db, scope.account_id, data)
            linked = RowRef("todo_decisions", row.id) if row is not None else None
        elif log.entity_type == "purchase_invoice_discrepancy":
            row = _actual_discrepancy_for_decision(db, scope, data)
            linked = RowRef("purchase_invoice_discrepancies", row.id) if row is not None else None
        else:
            return None
    if linked is None or log.entity_id != linked.id:
        return None
    return ((("action", log.operation), ("entity", log.entity_type)), frozenset({linked}))


def _physical_evidence(db, records, scope):
    writes, failures = [], []
    for observed in records:
        table, op, ident = observed.get("table"), observed.get("operation"), observed.get("row_id")
        if type(ident) is not int or ident <= 0 or op not in ("insert", "update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        row = RowRef(table, ident)
        facts, prior = observed.get("after", {}), observed.get("before", {})
        role, expected, link = WriteRole.EVIDENCE, (), frozenset()
        if table == "operation_logs":
            resolved = _log_write(db, op, ident, scope, observed)
            if resolved is not None:
                expected, link = resolved
                role = WriteRole.AUDIT
        elif table == "business_fact_records":
            data, checked, _, _ = fact_input(observed["frame"].cmd, db, scope.account_id)
            source = db.get(BusinessFactRecord, ident)
            if (source is not None and source.account_id == facts.get("account_id") == scope.account_id
                    and source.subject_type == data.subject_type and source.subject_id == checked.id
                    and source.operator == _actor(db, scope).username):
                expected = _facts_attributes(source)
                link = frozenset({RowRef(checked.__tablename__, checked.id)})
        elif table == "todo_decisions" and op == "insert":
            source = db.get(TodoDecision, ident)
            if source is not None and source.account_id == facts.get("account_id") == scope.account_id:
                expected = _decision_attributes(source)
                link = frozenset({RowRef("accounts", source.account_id)})
        elif table == "purchase_invoice_discrepancies" and op == "update":
            actual = db.get(models.PurchaseInvoiceDiscrepancy, ident)
            if (actual is not None and actual.account_id == prior.get("account_id") == facts.get("account_id") == scope.account_id
                    and actual.resolved_by == _actor(db, scope).username and actual.resolved_at is not None):
                expected = (("before_status", prior.get("status")), ("status", actual.status))
                link = frozenset({row})
        if not link:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row))
            continue
        writes.append(ObservedWrite(table, row, Operation(op), role, scope,
                                    changed_fields=observed["changed_fields"], related=link, attributes=expected))
    return tuple(writes), tuple(failures)


BUSINESS_FACT_IMPACT = ImpactDecl(_fact_plan, _fact_result, _physical_evidence)
TODO_DECISION_IMPACT = ImpactDecl(_todo_plan, _todo_result, _physical_evidence)
