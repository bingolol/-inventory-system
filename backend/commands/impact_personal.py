"""Personal auxiliary money is a dated fact, but never a company GL posting."""
from datetime import datetime
from decimal import Decimal

import models
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from errors import BusinessError, ErrorCode

TABLE = models.PersonalTransaction.__tablename__


def _date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                            data={"details": "个人流水必须提供真实 YYYY-MM-DD 交易日期"}) from exc


def _kind(cmd):
    return type(cmd).__name__.removesuffix("PersonalTransaction").lower()


def _resolve(cmd, db, scope):
    kind = _kind(cmd)
    old = None
    if kind != "create":
        old = db.query(models.PersonalTransaction).filter_by(
            account_id=scope.account_id, id=cmd.tx_id, is_reversed=False).first()
        if old is None:
            return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                              no_financial_effect_reason="未找到授权的有效个人流水；不得写任何记录")
    dates, permits, slots = set(), [], set()
    if old is not None:
        dates.add(old.date_l1.date())
        slots.add("old")
        permits.append(WritePermit("void_original", TABLE, Operation.UPDATE, WriteRole.AUXILIARY,
            row_refs=frozenset({RowRef(TABLE, old.id)}), fields=frozenset({"is_reversed"}),
            expected_attrs=(("is_reversed", True),), min_count=1, max_count=1))
    if kind != "delete":
        new_day = _date(cmd.date) if cmd.date is not None or old is None else old.date_l1.date()
        dates.add(new_day)
        slots.add("new")
        effective = {}
        for attr in ("type", "category", "description", "image_url"):
            value = getattr(cmd, attr)
            effective[attr] = getattr(old, attr) if value is None and old is not None else value
        amount = getattr(cmd, "amount")
        effective["amount_l1"] = old.amount_l1 if amount is None and old is not None else Decimal(str(amount))
        effective["day"] = new_day
        effective["is_reversed"] = False
        permits.append(WritePermit("new_auxiliary_fact", TABLE, Operation.INSERT, WriteRole.AUXILIARY,
            result_slot="new", expected_attrs=tuple(effective.items()), min_count=1, max_count=1))
    permits.append(WritePermit("auxiliary_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=("old" if kind == "delete" else "new",),
        expected_attrs=(("entity_type", "personal"), ("operation", kind)), min_count=1, max_count=1))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.AUXILIARY, frozenset(dates),
                      tuple(permits), frozenset(slots),
                      no_financial_effect_reason="个人独立流水，仅个人收支原始事实，不产生公司总账或资金变更")


def _read_result(cmd, db, result, scope):
    kind = _kind(cmd)
    proofs = []
    if kind != "create":
        old = db.get(models.PersonalTransaction, cmd.tx_id)
        proofs.append(ResultProof("old", RowRef(TABLE, cmd.tx_id), scope, old is not None,
            old is not None and old.account_id == scope.account_id and bool(old.is_reversed)))
    if kind != "delete":
        row = db.get(models.PersonalTransaction, result.id)
        proofs.append(ResultProof("new", RowRef(TABLE, result.id), scope, row is not None,
            row is not None and row.account_id == scope.account_id and not row.is_reversed
            and (kind == "create" or row.id != cmd.tx_id)))
    return tuple(proofs)


def _observe(db, records, scope):
    writes, violations = [], []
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
        related, dates = frozenset(), frozenset()
        if table == TABLE:
            role = WriteRole.AUXILIARY
            actual_date = facts.get("date_l1")
            if not isinstance(actual_date, datetime):
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, ref)); continue
            dates = frozenset({actual_date.date()})
            attrs = tuple((field, facts.get(field)) for field in
                ("type", "category", "description", "image_url", "is_reversed"))
            if facts.get("amount_l1") is None:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, ref)); continue
            attrs += (("day", actual_date.date()), ("amount_l1", Decimal(str(facts["amount_l1"]))))
        elif table == "operation_logs" and operation == "insert":
            role = WriteRole.AUDIT
            kind, target_id = facts.get("entity_type"), facts.get("entity_id")
            if kind != "personal" or type(target_id) is not int or target_id <= 0:
                violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
            related = frozenset({RowRef(TABLE, target_id)})
            attrs = (("entity_type", kind), ("operation", facts.get("operation")))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
        writes.append(ObservedWrite(table, ref, Operation(operation), role, scope,
            fact_dates=dates, changed_fields=record["changed_fields"], related=related, attributes=attrs))
    return tuple(writes), tuple(violations)


PERSONAL_AUXILIARY_IMPACT = ImpactDecl(_resolve, _read_result, _observe)
