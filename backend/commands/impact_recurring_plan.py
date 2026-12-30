"""Recurring plans are reminders and explicit allocation evidence, not postings."""
from decimal import Decimal, ROUND_HALF_UP

import models
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite,
    Operation, ResultProof, RowRef, WritePermit, WriteRole,
)

PLAN = models.RecurringExpensePlan.__tablename__
PERIOD = models.RecurringExpensePlanPeriod.__tablename__
DECISION_FIELDS = frozenset({"state", "expense_id", "amount_l1", "decided_by",
    "decided_at", "notes", "request_id", "payload_fingerprint", "cancelled_by", "cancelled_at"})
REASON = "费用计划与已发生单据分离，仅登记计划和原属期证据，不调整原费用、付款或凭证"


def _rows(db, scope, plan_id):
    return db.query(models.RecurringExpensePlanPeriod).filter_by(
        account_id=scope.account_id, plan_id=plan_id)


def _creating(cmd):
    return type(cmd).__name__ == "CreateRecurringPlan"


def _linking(cmd):
    return type(cmd).__name__ == "LinkRecurringPlanExpense"


def _unlinking(cmd):
    return type(cmd).__name__ == "UnlinkRecurringPlanPeriod"


def _periods(cmd):
    from commands.recurring_expense_commands import _validate_period
    if _linking(cmd):
        return [_validate_period(row.get("period") if isinstance(row, dict) else None, "属期")
                for row in cmd.items]
    return [_validate_period(cmd.period, "属期")]


def _replay(cmd, db, scope):
    from commands.recurring_expense_commands import _plan_replay, link_replay
    if _creating(cmd):
        request_id = (cmd.request_id or "").strip() or None
        return _plan_replay(db, scope.account_id, request_id, cmd.payload_fingerprint)
    if _linking(cmd):
        return link_replay(db, scope.account_id, plan_id=cmd.plan_id, expense_id=cmd.expense_id,
            items=cmd.items, request_id=cmd.request_id, payload_fingerprint=cmd.payload_fingerprint)
    return None


def _resolve(cmd, db, scope):
    name = type(cmd).__name__
    replay = _replay(cmd, db, scope)
    if _creating(cmd):
        if replay:
            ref = RowRef(PLAN, replay["id"])
            return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), (),
                frozenset({"plan"}), no_financial_effect_reason=REASON,
                proven_replay_refs=(("plan", ref),))
        from commands.recurring_expense_commands import prepare_recurring_plan
        _, expected_amount = prepare_recurring_plan(
            db, scope.account_id, category=cmd.category, functional_category=cmd.functional_category,
            period_start=cmd.period_start, period_end=cmd.period_end, amount_kind=cmd.amount_kind,
            amount=cmd.amount, fact_source=cmd.fact_source, request_id=(cmd.request_id or "").strip() or None,
            payload_fingerprint=cmd.payload_fingerprint)
        permits = (
            WritePermit("create_plan", PLAN, Operation.INSERT, WriteRole.EVIDENCE,
                result_slot="plan", expected_attrs=(("category", cmd.category),
                ("functional_category", cmd.functional_category), ("period_start", cmd.period_start),
                ("period_end", cmd.period_end), ("amount_kind", cmd.amount_kind),
                ("is_active", True), ("amount_l1", expected_amount),
                ("fact_source", cmd.fact_source.strip()), ("notes", cmd.notes or ""),
                ("request_id", (cmd.request_id or "").strip() or None),
                ("payload_fingerprint", cmd.payload_fingerprint)), min_count=1, max_count=1),
            WritePermit("plan_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
                relation_slots=("plan",), expected_attrs=(("entity_type", "recurring_expense_plan"),
                ("operation", "create")), min_count=1, max_count=1),
        )
        return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), permits, frozenset({"plan"}),
                          no_financial_effect_reason=REASON)
    plan = db.query(models.RecurringExpensePlan).filter_by(
        account_id=scope.account_id, id=cmd.plan_id).first()
    if plan is None:
        return ImpactPlan(name, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="未找到授权的计划")
    plan_ref = RowRef(PLAN, plan.id)
    rows = {row.period: row for row in _rows(db, scope, plan.id).all()}
    periods = _periods(cmd)
    if len(periods) != len(set(periods)) or not periods:
        return ImpactPlan(name, scope, ImpactKind.READ_ONLY, frozenset(), (),
                          no_financial_effect_reason="空或重复属期不得写入")
    slots = frozenset({"plan", *(f"period:{period}" for period in periods)})
    if replay:
        refs = [("plan", plan_ref)]
        refs += [(f"period:{period}", RowRef(PERIOD, rows[period].id)) for period in periods]
        return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), (), slots,
                          no_financial_effect_reason=REASON, proven_replay_refs=tuple(refs))
    if _unlinking(cmd):
        row = rows.get(cmd.period)
        if row is None:
            return ImpactPlan(name, scope, ImpactKind.READ_ONLY, frozenset(), (),
                              no_financial_effect_reason="原关联不存在不得写入")
        if row.cancelled_at is not None:
            return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), (), slots,
                              no_financial_effect_reason=REASON)
    if _linking(cmd):
        from commands.recurring_expense_commands import _quantize_amount
        expense = db.query(models.Expense).filter_by(account_id=scope.account_id, id=cmd.expense_id).first()
        if expense is None:
            return ImpactPlan(name, scope, ImpactKind.READ_ONLY, frozenset(), (),
                              no_financial_effect_reason="未找到授权的费用原单")
        amounts = {str(item["period"]): _quantize_amount(item.get("amount"), f"属期 {item['period']} 的分摊金额")
                   for item in cmd.items}
    permits = []
    for period in periods:
        row = rows.get(period)
        slot = f"period:{period}"
        expected = (("period", period), ("plan_id", plan.id))
        related = frozenset({plan_ref})
        if _unlinking(cmd):
            fields = frozenset({"cancelled_by", "cancelled_at", "notes"})
            expected += (("state", row.state), ("expense_id", row.expense_id),
                         ("amount_l1", row.amount_l1), ("cancelled", True))
        elif _linking(cmd):
            fields = DECISION_FIELDS
            expected += (("state", "expense_linked"), ("expense_id", expense.id),
                         ("amount_l1", amounts[period]), ("cancelled", False))
            related |= {RowRef("expenses", expense.id)}
        else:
            fields = DECISION_FIELDS
            expected += (("state", cmd.state), ("expense_id", None), ("amount_l1", None),
                         ("cancelled", False))
        permits.append(WritePermit(slot, PERIOD, Operation.INSERT if row is None else Operation.UPDATE,
            WriteRole.EVIDENCE, row_refs=frozenset({RowRef(PERIOD, row.id)}) if row else frozenset(),
            result_slot=slot if row is None else None, relation_refs=related,
            fields=fields if row else frozenset(), expected_attrs=expected,
            min_count=int(row is None or _unlinking(cmd)), max_count=1))
    permits.append(WritePermit("plan_period_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=("plan",), expected_attrs=(("entity_type", "recurring_expense_plan_period"),
        ("operation", "update")), min_count=1, max_count=1))
    return ImpactPlan(name, scope, ImpactKind.EVIDENCE, frozenset(), tuple(permits), slots,
                      no_financial_effect_reason=REASON)


def _read_result(cmd, db, result, scope):
    plan_id = result["id"] if _creating(cmd) else cmd.plan_id
    plan = db.query(models.RecurringExpensePlan).filter_by(account_id=scope.account_id, id=plan_id).first()
    proofs = [ResultProof("plan", RowRef(PLAN, plan_id), scope, plan is not None)]
    if not _creating(cmd):
        rows = {row.period: row for row in _rows(db, scope, plan_id).all()}
        for period in _periods(cmd):
            row = rows.get(period)
            if row is None:
                continue
            if _linking(cmd):
                amount = next(Decimal(str(item["amount"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                              for item in cmd.items if str(item["period"]) == period)
                valid = row.expense_id == cmd.expense_id and row.amount_l1 == amount
            elif _unlinking(cmd):
                valid = row.cancelled_at is not None
            else:
                valid = row.state == cmd.state and row.expense_id is None and row.amount_l1 is None
            proofs.append(ResultProof(f"period:{period}", RowRef(PERIOD, row.id), scope, True, valid))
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
        role, related = WriteRole.EVIDENCE, set()
        if table == PLAN:
            attrs = tuple((key, facts.get(key)) for key in
                          ("category", "functional_category", "period_start", "period_end", "amount_kind", "is_active",
                           "amount_l1", "fact_source", "notes", "request_id", "payload_fingerprint"))
        elif table == PERIOD:
            plan = db.query(models.RecurringExpensePlan).filter_by(
                account_id=scope.account_id, id=facts.get("plan_id")).first()
            if plan is None:
                violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref)); continue
            related.add(RowRef(PLAN, plan.id))
            expense_id = facts.get("expense_id")
            if expense_id is not None:
                expense = db.query(models.Expense).filter_by(account_id=scope.account_id, id=expense_id).first()
                if expense is None:
                    violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref)); continue
                related.add(RowRef("expenses", expense_id))
            attrs = tuple((key, facts.get(key)) for key in
                ("period", "plan_id", "state", "expense_id", "amount_l1"))
            attrs += (("cancelled", facts.get("cancelled_at") is not None),)
        elif table == "operation_logs" and operation == "insert":
            role = WriteRole.AUDIT
            entity, identity = facts.get("entity_type"), facts.get("entity_id")
            if entity not in ("recurring_expense_plan", "recurring_expense_plan_period") or type(identity) is not int or identity <= 0:
                violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
            # Existing event audit entity_id is the plan ID, never a guessed period-row ID.
            related.add(RowRef(PLAN, identity))
            attrs = (("entity_type", entity), ("operation", facts.get("operation")))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref)); continue
        writes.append(ObservedWrite(table, ref, Operation(operation), role, scope,
            changed_fields=record["changed_fields"], related=frozenset(related), attributes=attrs))
    return tuple(writes), tuple(violations)


RECURRING_PLAN_IMPACT = ImpactDecl(_resolve, _read_result, _observe,
    read_prior=lambda cmd, db, scope: _replay(cmd, db, scope) is not None)
