"""Exact project/card master-data effects at the existing physical UoW boundary.

This adapter deliberately cannot authorize purchase, depreciation, stock, project
cost, payment, or ledger writes. Those require their own dated source contracts.
"""
from operation_result import EntityType
from commands.impact_contract import (
    ImpactContractError, ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)


def _subject(cmd):
    import models
    name = type(cmd).__name__
    if name in ("CreateProject", "UpdateProject"):
        return models.Project, EntityType.PROJECT.value, "project_id"
    if name == "UpdateFixedAsset":
        return models.FixedAsset, EntityType.FIXED_ASSET.value, "asset_id"
    raise ImpactContractError("unknown project/card master command", "项目或资产主数据影响声明调用了未识别的命令")


def _resolve(cmd, db, scope: LedgerScope):
    model, entity, id_field = _subject(cmd)
    table = model.__tablename__
    create = type(cmd).__name__ == "CreateProject"
    row_id = None if create else getattr(cmd, id_field)
    if not create and (type(row_id) is not int or row_id <= 0):
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="invalid master identity cannot write")
    ref = None if create else RowRef(table, row_id)
    existing = None if create else db.query(model).filter_by(
        account_id=scope.account_id, id=ref.id).first()
    if not create and existing is None:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="missing authorized master cannot write")
    permits = []
    if create:
        permits.append(WritePermit(
            "project_create", table, Operation.INSERT, WriteRole.MASTER,
            result_slot="master", expected_attrs=(("name", cmd.data.name), ("status", cmd.data.status)),
            min_count=1, max_count=1))
        audit_count = 1
    else:
        if entity == EntityType.PROJECT.value:
            expected = {name: getattr(cmd, name) for name in ("name", "status")
                        if getattr(cmd, name) is not None}
            audit_count = 1
        else:
            from commands.fixed_asset_commands import CARD_FIELD_COLUMNS
            allowed = {"asset_code", "name", "category", "salvage_rate", "useful_life", "depreciation_method"}
            expected = {CARD_FIELD_COLUMNS[name]: value for name, value in (cmd.changes or {}).items()
                        if name in allowed}
            # Existing handler uses this comparison to decide whether it records a change.
            audit_count = int(any(str(getattr(existing, key)) != str(value)
                                  for key, value in expected.items()))
        expected = {k: v for k, v in expected.items() if str(getattr(existing, k)) != str(v)}
        if expected:
            fields = frozenset(expected)
            if entity == EntityType.FIXED_ASSET.value:
                fields |= {"updated_at"}  # mapper's onupdate field
            permits.append(WritePermit("master_update", table, Operation.UPDATE, WriteRole.MASTER,
                row_refs=frozenset({ref}), fields=fields, min_count=0, max_count=1))
    if audit_count:
        permits.append(WritePermit("audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("master",), expected_attrs=(("entity_type", entity),
            ("operation", "create" if create else "update")), min_count=1, max_count=1))
    if entity == EntityType.FIXED_ASSET.value and audit_count:
        permits.append(WritePermit("automatic_card_snapshot", "audit_logs", Operation.INSERT,
            WriteRole.AUDIT, relation_slots=("master",),
            expected_attrs=(("entity_type", table), ("action", "update")),
            min_count=0, max_count=1))
    actual_asset = entity == EntityType.FIXED_ASSET.value and ref is not None
    proven_noop = (("master", ref),) if actual_asset and not permits else ()
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.MASTER_DATA, frozenset(), tuple(permits),
                      frozenset({"master"}), proven_replay_refs=proven_noop,
                      source_refs=frozenset({ref}) if actual_asset else frozenset(),
                      no_financial_effect_reason=
                      "仅项目主档及资产卡片描述与后续折旧参数；不得改变账面金额、原始日期、来源或历史凭证")


def _read_result(cmd, db, result, scope):
    model, entity, id_field = _subject(cmd)
    data = result["data"] if entity == EntityType.PROJECT.value else result
    row_id = data["id"] if entity == EntityType.PROJECT.value else data["asset_id"]
    row = db.get(model, row_id)
    verified = row is not None and row.account_id == scope.account_id
    if type(cmd).__name__ == "CreateProject":
        verified = verified and row.name == cmd.data.name and row.status == cmd.data.status
    else:
        verified = verified and row_id == getattr(cmd, id_field)
        if entity == EntityType.PROJECT.value:
            verified = verified and all(getattr(cmd, key) is None or
                getattr(row, key) == getattr(cmd, key) for key in ("name", "status"))
        elif verified:
            from commands.fixed_asset_commands import CARD_FIELD_COLUMNS
            from decimal import Decimal
            for key, value in (cmd.changes or {}).items():
                if key not in CARD_FIELD_COLUMNS:
                    verified = False
                    break
                actual = getattr(row, CARD_FIELD_COLUMNS[key])
                if isinstance(actual, Decimal):
                    verified = verified and actual == Decimal(str(value))
                else:
                    verified = verified and actual == value
    return (ResultProof("master", RowRef(model.__tablename__, row_id), scope,
                        row is not None, bool(verified)),)


def _observe(db, records, scope):
    writes, violations = [], []
    kinds = {"project": "projects", "fixed_asset": "fixed_assets"}
    for record in records:
        table, number, operation = record.get("table"), record.get("row_id"), record.get("operation")
        if not table or type(number) is not int or number <= 0 or operation not in ("insert", "update", "delete"):
            violations.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        ref = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        if facts.get("account_id") != scope.account_id or (
                operation != "insert" and before.get("account_id") != scope.account_id):
            violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref)); continue
        related, attributes = frozenset(), ()
        role = WriteRole.MASTER
        if table == "projects":
            attributes = tuple((field, facts.get(field)) for field in ("name", "status"))
        elif table == "fixed_assets":
            pass
        elif table in ("operation_logs", "audit_logs") and operation == "insert":
            role = WriteRole.AUDIT
            entity, target_id = facts.get("entity_type"), facts.get("entity_id")
            target = kinds.get(entity) if table == "operation_logs" else entity
            if target not in kinds.values() or type(target_id) is not int or target_id <= 0:
                violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
            related = frozenset({RowRef(target, target_id)})
            attributes = tuple((field, facts.get(field)) for field in ("entity_type", "operation", "action"))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
        writes.append(ObservedWrite(table, ref, Operation(operation), role, scope,
            changed_fields=record["changed_fields"], related=related, attributes=attributes))
    return tuple(writes), tuple(violations)


BATCH4_MASTER_IMPACT = ImpactDecl(_resolve, _read_result, _observe)
