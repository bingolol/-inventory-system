"""Dated fixed-asset depreciation fact and exact per-asset child orchestration."""
from decimal import Decimal

from enums import AccountMoveState
import models
from commands.impact_journal import journal_layout_permits, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from engine_fixed_asset import FixedAssetEngine
from engine_intangible_asset import IntangibleAssetEngine
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType
from utils.period import period_end_date

ASSET = models.FixedAsset.__tablename__
DEP = models.FixedAssetDepreciation.__tablename__
SOURCE = EntityType.FIXED_ASSET_DEPRECIATION.value


def _original_voucher(db, scope, dep, day, engine_type=FixedAssetEngine):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db, scope, scope.gl_ledger_id)
    rows = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id, source_type=engine_type.depreciation_source_model,
        source_id=dep.id, is_reversal=False, state=AccountMoveState.POSTED).all()
    if len(rows) != 1 or rows[0].date_l1 != day:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "原折旧记录缺少唯一同账套同期间凭证，不得显示重复成功"})
    if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id, reversed_entry_id=rows[0].id,
                                         is_reversal=True, state=AccountMoveState.POSTED).first() is not None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                            data={"details": "原折旧已存在冲红历史，现有折旧事实状态不足以自动重放"})
    return rows[0]


def _resolve(cmd,db,scope,engine_type=FixedAssetEngine):
    ASSET=engine_type.asset_model.__tablename__
    DEP=engine_type.depreciation_model.__tablename__
    SOURCE=engine_type.depreciation_source_model
    accumulated=engine_type.accumulated_attr
    if engine_type is IntangibleAssetEngine:
        from domain.pre_commit_scope import IMPACT_FRAME_KEY
        from services.period_voucher_source import invalid
        parent=db.info.get(IMPACT_FRAME_KEY)
        if parent is None or type(parent.cmd).__name__!='MonthEndClose' or parent.plan.scope!=scope or parent.cmd.period!=cmd.period or cmd.asset_id not in parent.cmd._month_asset_targets[1]:
            raise invalid('无形资产摊销只能由正式同账同属期的月结实际资产子命令执行')
    from services.fixed_asset_facts import _validate_depreciation_period
    _validate_depreciation_period(cmd.period)
    day = period_end_date(cmd.period)
    eng = engine_type(db, scope.account_id)
    asset, existing, amount = eng.prepare_depreciation(cmd.asset_id, cmd.period)
    target = RowRef(ASSET, asset.id)
    if existing is None and amount <= 0:
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
            frozenset({"asset"}), no_financial_effect_reason="现有资产状态、期间或剩余值无需计提")
    slots = frozenset({"asset", EntityType.DEPRECIATION.value, "voucher"})
    if existing is not None:
        if existing.account_id != scope.account_id:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details":"原折旧记录账套不一致"})
        move = _original_voucher(db, scope, existing, day,engine_type)
        return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), (), slots,
            proven_replay_refs=(("asset", target), (EntityType.DEPRECIATION.value, RowRef(DEP, existing.id)),
                              ("voucher", RowRef("account_moves", move.id))),
            source_refs=frozenset({target}))
    before = Decimal(str(getattr(asset,accumulated) or 0))
    after = before + amount
    permits = [
        WritePermit("new_depreciation", DEP, Operation.INSERT, WriteRole.FACT, result_slot="depreciation",
            relation_refs=frozenset({target}), expected_attrs=(("period", cmd.period), ("amount_l2", amount),
                ("accumulated_before_l2", before), ("accumulated_after_l2", after)), min_count=1, max_count=1),
        WritePermit("asset_depreciation_cache", ASSET, Operation.UPDATE, WriteRole.DERIVED,
            row_refs=frozenset({target}), relation_slots=(EntityType.DEPRECIATION.value,),
            fields=frozenset({accumulated,"updated_at"}),
            expected_attrs=((accumulated,after),), min_count=1, max_count=1),
        WritePermit("asset_snapshot", "audit_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=("asset",), expected_attrs=(("entity_type", ASSET), ("action", "update")),
            min_count=0, max_count=1),
        WritePermit("depreciation_audit", "operation_logs", Operation.INSERT, WriteRole.AUDIT,
            relation_slots=(EntityType.DEPRECIATION.value,), expected_attrs=(("entity_type", EntityType.DEPRECIATION.value),
            ("operation", "create")), min_count=1, max_count=1),
    ]
    permits.extend(journal_layout_permits(db, scope, day, financial_type=EntityType.DEPRECIATION,
        source_type=SOURCE, source_slot="depreciation",
        source_payload=eng.depreciation_source(asset, cmd.period, amount)))
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({day}), tuple(permits), slots,
                      source_refs=frozenset({target}))


def _read_result(cmd,db,result,scope,engine_type=FixedAssetEngine):
    ASSET=engine_type.asset_model.__tablename__
    DEP=engine_type.depreciation_model.__tablename__
    asset = db.query(engine_type.asset_model).filter_by(account_id=scope.account_id, id=cmd.asset_id).first()
    proofs = [ResultProof("asset", RowRef(ASSET, cmd.asset_id), scope, asset is not None)]
    dep_id = result["depreciation_id"]
    if dep_id is None:
        eng = engine_type(db, scope.account_id)
        _, existing, amount = eng.prepare_depreciation(cmd.asset_id, cmd.period)
        proofs[0] = ResultProof("asset", proofs[0].ref, scope, True, existing is None and amount <= 0)
        return tuple(proofs)
    row = db.query(engine_type.depreciation_model).filter_by(account_id=scope.account_id,
        id=dep_id, asset_id=cmd.asset_id, period=cmd.period).first()
    if row is None:
        return tuple(proofs)
    move = _original_voucher(db,scope,row,period_end_date(cmd.period),engine_type)
    proofs.extend((ResultProof(EntityType.DEPRECIATION.value, RowRef(DEP, row.id), scope, True,
                               Decimal(str(result["amount"])) == row.amount_l2),
                   ResultProof("voucher", RowRef("account_moves", move.id), scope, True)))
    return tuple(proofs)


def _observe(db,records,scope,engine_type=FixedAssetEngine):
    ASSET=engine_type.asset_model.__tablename__
    DEP=engine_type.depreciation_model.__tablename__
    SOURCE=engine_type.depreciation_source_model
    accumulated=engine_type.accumulated_attr
    common = tuple(r for r in records if r.get("table") not in (ASSET, DEP, "audit_logs"))
    writes, violations = observe_journal_posting(db, common, scope,
        source_models={SOURCE:(engine_type.depreciation_model,DEP)},
        audit_targets={EntityType.DEPRECIATION.value:DEP})
    writes, violations = list(writes), list(violations)
    dep_facts = [r for r in records if r.get("table") == DEP and r.get("operation") == "insert"]
    for record in records:
        table, number, operation = record.get("table"), record.get("row_id"), record.get("operation")
        if table not in (ASSET, DEP, "audit_logs"):
            continue
        if type(number) is not int or number <= 0:
            violations.append(ImpactViolation("UNOBSERVED_WRITE", table)); continue
        ref = RowRef(table, number)
        before, after = record.get("before", {}), record.get("after", {})
        facts = after or before
        if facts.get("account_id") != scope.account_id or (
                operation != "insert" and before.get("account_id") != scope.account_id):
            violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref)); continue
        if table == DEP and operation == "insert":
            owner = db.query(engine_type.asset_model).filter_by(account_id=scope.account_id, id=facts.get("asset_id")).first()
            if owner is None:
                violations.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", table, ref)); continue
            attrs = (("period", facts["period"]),) + tuple((k, Decimal(str(facts[k]))) for k in
                ("amount_l2", "accumulated_before_l2", "accumulated_after_l2"))
            writes.append(ObservedWrite(table, ref, Operation.INSERT, WriteRole.FACT, scope,
                frozenset({period_end_date(facts["period"])}), record["changed_fields"],
                frozenset({RowRef(ASSET, owner.id)}), attributes=attrs))
        elif table == ASSET and operation == "update":
            parents = [r for r in dep_facts if r.get("after", {}).get("asset_id") == number
                       and r.get("after", {}).get("account_id") == scope.account_id]
            if len(parents) != 1:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, ref)); continue
            parent = parents[0]
            writes.append(ObservedWrite(table, ref, Operation.UPDATE, WriteRole.DERIVED, scope,
                frozenset({period_end_date(parent["after"]["period"])}), record["changed_fields"],
                frozenset({RowRef(DEP, parent["row_id"])}),
                attributes=((accumulated,Decimal(str(facts[accumulated]))),)))
        elif table == "audit_logs" and operation == "insert" and facts.get("entity_type") == ASSET:
            target = facts.get("entity_id")
            if type(target) is not int or target <= 0:
                violations.append(ImpactViolation("UNOBSERVED_WRITE", table, ref)); continue
            writes.append(ObservedWrite(table, ref, Operation.INSERT, WriteRole.AUDIT, scope,
                related=frozenset({RowRef(ASSET, target)}),
                attributes=(("entity_type", ASSET), ("action", facts.get("action")))))
        else:
            violations.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", table, ref))
    return tuple(writes), tuple(violations)


DEPRECIATION_IMPACT = ImpactDecl(_resolve, _read_result, _observe)
INTANGIBLE_AMORTIZATION_IMPACT=ImpactDecl(
    lambda cmd,db,scope:_resolve(cmd,db,scope,IntangibleAssetEngine),
    lambda cmd,db,result,scope:_read_result(cmd,db,result,scope,IntangibleAssetEngine),
    lambda db,records,scope:_observe(db,records,scope,IntangibleAssetEngine))


def batch_targets(db, account_id, period):
    from services.fixed_asset_facts import _validate_depreciation_period
    _validate_depreciation_period(period)
    eng = FixedAssetEngine(db, account_id)
    return [entry["asset_id"] for entry in eng.preview_batch_depreciate(period)
            if entry["replayed"] or entry["amount"] > 0]


def _batch_resolve(cmd, db, scope):
    target_ids = batch_targets(db, scope.account_id, cmd.period)
    child = "DepreciateFixedAsset"
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.POSTING, frozenset({period_end_date(cmd.period)}), (),
        children=frozenset({child}) if target_ids else frozenset(),
        required_children=frozenset({child}) if target_ids else frozenset(),
        required_child_counts=((child, len(target_ids)),) if target_ids else (),
        required_child_sources=tuple((child, RowRef(ASSET, target)) for target in target_ids))


def _batch_read(cmd, db, result, scope):
    ids = [detail["asset_id"] for detail in result["details"]]
    targets = batch_targets(db, scope.account_id, cmd.period)
    actual = db.query(models.FixedAssetDepreciation).filter(
        models.FixedAssetDepreciation.account_id == scope.account_id,
        models.FixedAssetDepreciation.asset_id.in_(targets),
        models.FixedAssetDepreciation.period == cmd.period).all()
    if len(ids) != len(set(ids)) or len(ids) != result["count"] or set(ids) != {row.asset_id for row in actual}:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details":"批量折旧回执重复或缺少原资产"})
    for detail in result["details"]:
        row = db.query(models.FixedAssetDepreciation).filter_by(account_id=scope.account_id,
            asset_id=detail["asset_id"], period=cmd.period).first()
        if row is None or row.amount_l2 != Decimal(str(detail["amount"])):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={"details":"批量折旧回执不对应实际同账原记录"})
    return ()


def _batch_observe(db, records, scope):
    return (), tuple(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", record.get("table") or "",
        detail="batch may not post directly outside its actual asset child") for record in records)


BATCH_DEPRECIATION_IMPACT = ImpactDecl(_batch_resolve, _batch_read, _batch_observe)
