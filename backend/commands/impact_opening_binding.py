"""Observe actual bank allocation facts of the original opening, without reposting."""
from operation_result import EntityType
from decimal import Decimal

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from services.opening_bank_allocations import binding_replay, load_opening, read_allocations, validate_binding


def _resolve(cmd, db, scope):
    prior = binding_replay(db, scope.account_id, cmd.opening_id, cmd.bank_items)
    opening = load_opening(db, scope.account_id, cmd.opening_id)
    root = RowRef("opening_balances", opening.id)
    day = opening.date_l1
    slots = frozenset({"opening"})
    if prior is not None:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), (), slots,
                          proven_replay_refs=(("opening", root),))
    _, facts = validate_binding(db, scope.account_id, cmd.opening_id, cmd.bank_items)
    permits = [WritePermit(
        "opening_allocation_state", root.table, Operation.UPDATE, WriteRole.FACT,
        row_refs=frozenset({root}), fields=frozenset({"bank_allocation_status", "updated_at"}),
        expected_attrs=(("prior_state", "pending"), ("bank_allocation_status", "allocated")),
        min_count=1, max_count=1,
    ), WritePermit(
        "binding_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_refs=frozenset({root}),
        expected_attrs=(("entity_type", EntityType.OPENING_BALANCE.value), ("operation", "bind_bank_allocations")),
        min_count=1, max_count=1,
    )]
    for fact in facts:
        bank = RowRef("bank_accounts", fact.bank_account_id)
        permits.extend((WritePermit(
            f"allocation_{bank.id}", "opening_balance_bank_allocations", Operation.INSERT, WriteRole.FACT,
            relation_refs=frozenset({root, bank}), expected_attrs=(("amount_l1", fact.amount),),
            min_count=1, max_count=1,
        ), WritePermit(
            f"first_bank_balance_{bank.id}", bank.table, Operation.UPDATE, WriteRole.DERIVED,
            row_refs=frozenset({bank}), relation_refs=frozenset({root}),
            fields=frozenset({"balance_l4"}),
            expected_attrs=(("prior_balance", Decimal("0")), ("balance_l4", fact.amount)),
            min_count=1, max_count=1,
        )))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), tuple(permits), slots)


def _read_result(cmd, db, result, scope):
    opening = load_opening(db, scope.account_id, cmd.opening_id)
    rows = read_allocations(db, opening)
    correct = (result["opening_id"] == opening.id and result["bank_allocation_status"] == "allocated"
               and [(r.id, r.bank_account_id, r.amount_l1) for r in rows] == [
                   (x["allocation_id"], x["bank_account_id"], Decimal(x["amount"])) for x in result["bank_items"]])
    return (ResultProof("opening", RowRef("opening_balances", opening.id), scope, True, verified=correct),)


def _observe(db, records, scope):
    from models import OpeningBalance, OpeningBalanceBankAllocation

    writes, errors = [], []
    for record in records:
        table, number, op = record.get("table"), record.get("row_id"), record.get("operation")
        if not table or type(number) is not int or number <= 0 or op not in ("insert", "update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE", table or "")); continue
        row = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        if after.get("account_id") != scope.account_id or (op == "update" and before.get("account_id") != scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        related, dates = set(), set()
        role = WriteRole.FACT
        if table == "opening_balances" and op == "update":
            opening_id = number
            attrs = (("prior_state", before.get("bank_allocation_status")),
                     ("bank_allocation_status", after.get("bank_allocation_status")))
        elif table == "opening_balance_bank_allocations" and op == "insert":
            opening_id = after.get("opening_balance_id")
            bank_id = after.get("bank_account_id")
            if type(bank_id) is not int or bank_id <= 0:
                errors.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            related.add(RowRef("bank_accounts", bank_id))
            attrs = (("amount_l1", after.get("amount_l1")),)
        elif table == "bank_accounts" and op == "update":
            role = WriteRole.DERIVED
            candidates = db.query(OpeningBalanceBankAllocation).filter_by(
                account_id=scope.account_id, bank_account_id=number).join(
                OpeningBalance, OpeningBalance.id == OpeningBalanceBankAllocation.opening_balance_id).filter(
                OpeningBalance.account_id == scope.account_id, OpeningBalance.is_reversed.is_(False)).all()
            if len(candidates) != 1:
                errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            opening_id = candidates[0].opening_balance_id
            attrs = (("prior_balance", before.get("balance_l4")), ("balance_l4", after.get("balance_l4")))
        elif table == "operation_logs" and op == "insert" and after.get("entity_type") == EntityType.OPENING_BALANCE.value:
            role = WriteRole.AUDIT
            opening_id = after.get("entity_id")
            attrs = (("entity_type", after.get("entity_type")), ("operation", after.get("operation")))
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
        opening = db.get(OpeningBalance, opening_id) if type(opening_id) is int and opening_id > 0 else None
        if opening is None or opening.account_id != scope.account_id:
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        related.add(RowRef("opening_balances", opening_id))
        if role is not WriteRole.AUDIT:
            dates.add(opening.date_l1)
        writes.append(ObservedWrite(table, row, Operation(op), role, scope, frozenset(dates),
                                    record["changed_fields"], frozenset(related), attributes=attrs))
    return tuple(writes), tuple(errors)


OPENING_BANK_BIND_IMPACT = ImpactDecl(_resolve, _read_result, _observe,
    read_prior=lambda cmd, db, scope: binding_replay(db, scope.account_id, cmd.opening_id, cmd.bank_items) is not None)
