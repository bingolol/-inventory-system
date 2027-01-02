"""Exact evidence-only writes for the VAT self-reported business information."""
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)
from models_finance import VatBusinessInfo


TABLE = VatBusinessInfo.__tablename__
ENTITY = TABLE


def _resolve(cmd, db, scope):
    from crud.vat_business_info import (
        VAT_INFO_WRITABLE_FIELDS, get_business_info, prepare_business_info_payload,
    )
    payload = prepare_business_info_payload(cmd.period, cmd.body)
    row = get_business_info(db, scope.account_id, cmd.period)
    # Preserve every unmentioned field. The only model-defined non-null
    # default here is the original display note, not a business label.
    expected = {name: getattr(row, name) if row is not None else None
                for name in VAT_INFO_WRITABLE_FIELDS}
    expected.update(payload)
    if row is None and expected["notes"] is None:
        expected["notes"] = VatBusinessInfo.__table__.c.notes.default.arg
    expected.update(account_id=scope.account_id, period=cmd.period)
    cmd._expected_vat_info = expected
    cmd._original_vat_info_id = row.id if row is not None else None

    if row is None:
        root = WritePermit("vat_business_info", TABLE, Operation.INSERT, WriteRole.EVIDENCE,
                           result_slot="info", expected_attrs=tuple(expected.items()),
                           fields=frozenset(expected) | {"id", "created_at", "updated_at"},
                           min_count=1, max_count=1)
    else:
        changed = any(getattr(row, name) != value for name, value in payload.items())
        root = WritePermit("vat_business_info", TABLE, Operation.UPDATE, WriteRole.EVIDENCE,
                           row_refs=frozenset({RowRef(TABLE, row.id)}),
                           expected_attrs=tuple(expected.items()),
                           fields=frozenset(payload) | {"updated_at"},
                           min_count=int(changed), max_count=int(changed))
    audit = WritePermit("vat_business_info_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                        relation_slots=("info",), min_count=1, max_count=1,
                        expected_attrs=(("entity_type", ENTITY), ("operation", "upsert"),
                                        ("operator", cmd.operator),
                                        ("business_source", {"period": cmd.period, "fields": sorted(payload)})))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.EVIDENCE, frozenset(),
                      (root, audit), frozenset({"info"}),
                      no_financial_effect_reason="仅维护实际VAT业务信息标签，不修改申报金额、凭证或会计期间。")


def _result(cmd, db, result, scope):
    from crud.vat_business_info import get_business_info
    identity = getattr(result, "id", None)
    if type(identity) is not int or identity <= 0:
        return ()
    row = get_business_info(db, scope.account_id, cmd.period)
    verified = bool(row is not None and row.id == identity
                    and (cmd._original_vat_info_id is None or row.id == cmd._original_vat_info_id)
                    and all(getattr(row, key) == value for key, value in cmd._expected_vat_info.items()))
    return (ResultProof("info", RowRef(TABLE, identity), scope, row is not None, verified=verified),)


def _observe(db, records, scope):
    writes, errors = [], []
    for record in records:
        table, identity, operation = record.get("table"), record.get("row_id"), record.get("operation")
        if not table or type(identity) is not int or identity <= 0 or operation not in ("insert", "update", "delete"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or ""))
            continue
        ref = RowRef(table, identity)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        if facts.get("account_id") != scope.account_id or (before and before.get("account_id") != scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref))
            continue
        related = frozenset()
        if table == TABLE and operation in ("insert", "update"):
            actual = db.get(VatBusinessInfo, identity)
            if actual is None or actual.account_id != scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref))
                continue
            role = WriteRole.EVIDENCE
        elif table == "operation_logs" and operation == "insert" and facts.get("entity_type") == ENTITY:
            target = facts.get("entity_id")
            actual = db.get(VatBusinessInfo, target) if type(target) is int else None
            if actual is None or actual.account_id != scope.account_id:
                errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref))
                continue
            role = WriteRole.AUDIT
            related = frozenset({RowRef(TABLE, target)})
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref))
            continue
        writes.append(ObservedWrite(table, ref, Operation(operation), role, scope,
                                    changed_fields=record["changed_fields"], related=related,
                                    attributes=tuple(facts.items())))
    return tuple(writes), tuple(errors)


VAT_BUSINESS_INFO_IMPACT = ImpactDecl(_resolve, _result, _observe)
