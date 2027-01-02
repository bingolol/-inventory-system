"""Fixed asset disposal is a dated original source with one actual GL/bank receipt."""
from dataclasses import replace
from decimal import Decimal

import models
from commands.impact_journal import journal_layout_permits, journal_day as _day
from commands.impact_bank import observe_bank_and_journal_posting
from commands.impact_contract import (
    ImpactContractError, ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from engine_fixed_asset import FixedAssetEngine
from operation_result import EntityType
from services.fixed_asset_disposal_evidence import read_fixed_asset_disposal_receipt

SOURCE = EntityType.FIXED_ASSET_DISPOSAL.value
ASSET = models.FixedAsset.__tablename__


def validate_disposal(cmd, db):
    return FixedAssetEngine(db, cmd.account_id).prepare_disposal(
        cmd.asset_id, cmd.disposal_price, cmd.disposal_date, cmd.bank_account_id)


def _resolve(cmd, db, scope):
    asset, amount, day, previous = validate_disposal(cmd, db)
    target = RowRef(ASSET, asset.id)
    slots = {"asset", "voucher"}
    if amount > 0:
        slots.add("bank")
    if previous:
        refs = [("asset", target), ("voucher", RowRef("account_moves", previous["voucher_id"]))]
        if amount > 0:
            refs.append(("bank", RowRef("bank_transactions", previous["bank_transaction_id"])))
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), (),
                          frozenset(slots), proven_replay_refs=tuple(refs))
    # A genuinely new disposal must pass the shared date gate before reading
    # its as-of depreciation chain. Otherwise the just-closed month's normal
    # month-end depreciation can be misreported as corrupt history. Actual
    # scope/asset/funding and any established original receipt were checked
    # above; the dispatcher still performs its normal locked gate as well.
    from commands.base import _assert_period_open
    _assert_period_open(cmd, db)
    permits = [WritePermit("retire_asset", ASSET, Operation.UPDATE, WriteRole.FACT,
        row_refs=frozenset({target}), relation_slots=("voucher",), fields=frozenset({"status", "updated_at"}),
        expected_attrs=(("status", "报废"),), min_count=1, max_count=1)]
    permits.append(WritePermit("asset_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=("asset",), expected_attrs=(("entity_type", ASSET), ("action", "update")),
        min_count=0, max_count=1))
    permits.extend(journal_layout_permits(db, scope, day, financial_type=EntityType.ASSET_DISPOSAL,
        source_type=SOURCE, source_slot="asset",
        source_payload=FixedAssetEngine(db, scope.account_id).disposal_source(asset, amount, day)))
    if amount > 0:
        bank_ref = RowRef("bank_accounts", cmd.bank_account_id)
        permits.extend((
            WritePermit("bank_receipt", "bank_transactions", Operation.INSERT, WriteRole.FACT,
                result_slot="bank", relation_refs=frozenset({bank_ref, target}),
                expected_attrs=(("source_type", SOURCE), ("source_id", asset.id),
                    ("transaction_type", "inflow"), ("amount_l1", amount)), min_count=1, max_count=1),
            WritePermit("bank_balance", "bank_accounts", Operation.UPDATE, WriteRole.DERIVED,
                row_refs=frozenset({bank_ref}), relation_slots=("bank",),
                fields=frozenset({"balance_l4"}), min_count=1, max_count=1),
        ))
    permits.append(WritePermit("source_receipt", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
        relation_slots=("asset",), expected_attrs=(("entity_type", EntityType.FIXED_ASSET.value), ("operation", "dispose")),
        min_count=1, max_count=1))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}),
                      tuple(permits), frozenset(slots))


def _read_result(cmd, db, result, scope):
    asset = db.query(models.FixedAsset).filter_by(account_id=scope.account_id, id=cmd.asset_id).first()
    proofs = [ResultProof("asset", RowRef(ASSET, cmd.asset_id), scope, asset is not None,
                          asset is not None and asset.status == "报废" and result["asset_id"] == asset.id)]
    from domain.fixed_asset_disposal import parse_disposal_date, validate_disposal_funding
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    amount = validate_disposal_funding(cmd.disposal_price, cmd.bank_account_id)
    exact = read_fixed_asset_disposal_receipt(
        db, scope.account_id, cmd.asset_id, amount, parse_disposal_date(cmd.disposal_date), cmd.bank_account_id)
    proofs.append(ResultProof("voucher", RowRef("account_moves", result["voucher_id"]), scope,
        exact is not None, exact is not None and exact["voucher_id"] == result["voucher_id"]))
    if amount > 0:
        proofs.append(ResultProof("bank", RowRef("bank_transactions", result["bank_transaction_id"]), scope,
            exact is not None, exact is not None and exact["bank_transaction_id"] == result["bank_transaction_id"]))
    elif result["bank_transaction_id"] is not None:
        raise ImpactContractError("zero-disposal cannot report a bank receipt", "无价资产处置不能产生银行到账回执")
    return tuple(proofs)


def observe_asset_status_change(db, records, scope, *, source_type):
    common = tuple(r for r in records if r.get("table") not in (ASSET, "audit_logs"))
    writes, failures = observe_bank_and_journal_posting(db, common, scope,
        source_models={source_type: (models.FixedAsset, ASSET)},
        audit_targets={"fixed_asset": ASSET, source_type: ASSET},
        partner_models={"fixed_asset": (models.FixedAsset, ASSET)})
    writes, failures = list(writes), list(failures)
    by_row = {r.get("row_id"): r for r in records if r.get("table") == "bank_transactions"}
    moves = [r for r in records if r.get("table") == "account_moves" and r.get("operation") == "insert"]
    for index, write in enumerate(writes):
        if write.table != "bank_transactions":
            continue
        facts = by_row[write.row.id]["after"]
        asset_id = facts.get("source_id")
        if type(asset_id) is not int or facts.get("source_type") != source_type:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", write.table, write.row)); continue
        owner = db.query(models.FixedAsset).filter_by(account_id=scope.account_id, id=asset_id).first()
        if owner is None:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", write.table, write.row)); continue
        attrs = tuple((key, facts.get(key)) for key in ("source_type", "source_id", "transaction_type"))
        attrs += (("amount_l1", Decimal(str(facts["amount_l1"]))),)
        writes[index] = replace(write, related=write.related | {RowRef(ASSET, asset_id)}, attributes=attrs)
    for record in records:
        table, number, operation = record.get("table"), record.get("row_id"), record.get("operation")
        if table not in (ASSET, "audit_logs"):
            continue
        if type(number) is not int or number <= 0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table)); continue
        row = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        if facts.get("account_id") != scope.account_id or (
                operation != "insert" and before.get("account_id") != scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, row)); continue
        if table == ASSET and operation == "update":
            related_moves = [m for m in moves if m.get("after", {}).get("source_type") == source_type
                and m.get("after", {}).get("source_id") == number]
            if len(related_moves) != 1:
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row)); continue
            move = related_moves[0]
            writes.append(ObservedWrite(table, row, Operation.UPDATE, WriteRole.FACT, scope,
                frozenset({_day(move["after"]["date_l1"])}), record["changed_fields"],
                frozenset({RowRef("account_moves", move["row_id"])}), attributes=(("status", facts["status"]),)))
        elif table == "audit_logs" and operation == "insert" and facts.get("entity_type") == ASSET:
            target = facts.get("entity_id")
            if type(target) is not int or target <= 0:
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, row)); continue
            writes.append(ObservedWrite(table, row, Operation.INSERT, WriteRole.AUDIT, scope,
                related=frozenset({RowRef(ASSET, target)}),
                attributes=(("entity_type", ASSET), ("action", facts.get("action")))))
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, row))
    return tuple(writes), tuple(failures)


def _observe(db, records, scope):
    return observe_asset_status_change(db,records,scope,source_type=SOURCE)

ASSET_DISPOSAL_IMPACT = ImpactDecl(_resolve, _read_result, _observe)
