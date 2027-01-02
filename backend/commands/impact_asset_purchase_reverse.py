"""A full red invoice may unwind only a proven, still eligible asset acquisition."""
from decimal import Decimal

import models
from domain.ledger_sign import signed_by_side
from account_codes import FIXED_ASSETS, OTHER_PAYABLES
from commands.impact_journal import journal_layout_permits, journal_day as _day
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, Operation, ResultProof,
    RowRef, WritePermit, WriteRole,
)
from commands.impact_asset_disposal import observe_asset_status_change
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from enums import AccountMoveState, ACTIVE_ASSET_STATUSES
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType

ASSET = models.FixedAsset.__tablename__
SOURCES = (EntityType.FIXED_ASSET.value, EntityType.FIXED_ASSET_PURCHASE.value)


def _deny(detail):
    raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": detail})


def _prepare(cmd, db, scope, parent):
    from commands.impact_runtime import verify_gl_ownership
    from services.personal_advance_link import get_linked_asset_advance
    from services.reversal_status import reversed_ids
    target = RowRef(ASSET, cmd.asset_id)
    day = _day(cmd.reversal_date)
    if (parent is None or parent.plan.scope != scope or parent.plan.command_name != "ReverseInvoice"
            or ("ReverseFixedAssetPurchase", target) not in parent.plan.required_child_sources
            or day not in parent.plan.fact_dates):
        _deny("固定资产购置反向必须由真实完整红票同账父流程调用")
    invoice = db.query(models.Invoice).filter_by(account_id=scope.account_id, id=parent.cmd.original_invoice_id,
        related_order_type=EntityType.FIXED_ASSET.value, related_order_id=cmd.asset_id).first()
    red = db.query(models.Invoice).filter_by(account_id=scope.account_id, id=parent.cmd.red_invoice_id,
        is_red_invoice=True, related_original_invoice_id=parent.cmd.original_invoice_id).first()
    if (invoice is None or red is None or red.booked_date_l1 != day
            or any(getattr(invoice,key) + getattr(red,key)!=0 for key in
                ("amount_without_tax_l1","tax_amount_l1","amount_with_tax_l1"))):
        _deny("固定资产需真实同源完整红票，部分折让/旧证据不明请人工核实")
    asset = db.query(models.FixedAsset).filter_by(account_id=scope.account_id,id=cmd.asset_id).first()
    if asset is None or asset.status not in ACTIVE_ASSET_STATUSES or asset.start_date_l1 is None or day < asset.start_date_l1:
        _deny("资产已计提折旧、处置或状态日期不明；不能直接用购置红票撤销")
    from engine_fixed_asset import FixedAssetEngine
    if FixedAssetEngine(db,scope.account_id).current_depreciation_basis(asset,as_of=day) != 0:
        _deny("已有实际累计折旧，购置红票须走正式资产反向更正")
    if db.query(models.FixedAssetDepreciation.id).filter_by(account_id=scope.account_id,asset_id=asset.id).first():
        _deny("存在真实折旧历史，须先走正式资产反向更正")
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    moves = db.query(AccountMove).filter(AccountMove.ledger_id==scope.gl_ledger_id,
        AccountMove.source_type.in_(SOURCES),AccountMove.source_id==asset.id,
        AccountMove.is_reversal.is_(False),AccountMove.state=="posted").all()
    if len(moves)!=1 or day<moves[0].date_l1 or moves[0].date_l1!=asset.start_date_l1:
        raise BusinessError(code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={"details":"原固定资产购置凭证不唯一或日期不明"})
    original=moves[0]
    # The actual red invoice date is not a license to reopen the original
    # acquisition period. The command requires both resolved plan dates to be
    # open through the common dispatcher gate.
    if db.query(AccountMove.id).filter_by(ledger_id=scope.gl_ledger_id,reversed_entry_id=original.id,
            is_reversal=True,state=AccountMoveState.POSTED).first():
        _deny("该资产原凭证已有真实反向，状态需核对")
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
        LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(AccountMoveLine.move_id==original.id,
        LedgerAccount.ledger_id==scope.gl_ledger_id).all()
    capital=sum((signed_by_side(line.debit_l2, line.credit_l2, "net") for line,account in lines if account.code==FIXED_ASSETS),Decimal("0"))
    if capital!=asset.original_value_l1:
        _deny("原资产金额与实际固定资产凭证不吻合")
    payments=db.query(models.Payment).filter_by(account_id=scope.account_id,
        settled_entity_type=EntityType.FIXED_ASSET.value,settled_entity_id=asset.id).filter(models.Payment.amount_l1>0).all()
    if {row.id for row in payments}-reversed_ids(db,models.Payment,scope.account_id,[row.id for row in payments]):
        _deny("资产仍有实际付款，不得推测退款；请先核实资金处理")
    advance=get_linked_asset_advance(db,scope.account_id,asset.id)
    private=sum((signed_by_side(line.debit_l2, line.credit_l2, "credit_net") for line,account in lines if account.code==OTHER_PAYABLES),Decimal("0"))
    if private>0 and (advance is None or advance.is_reversed):
        _deny("私人垫付原购置缺少当前真实关联明细")
    if advance is not None and private<=0:
        _deny("固定资产垫付与原购置凭证不一致")
    return asset,original,advance,day


def _resolve(cmd,db,scope):
    asset,original,advance,day=_prepare(cmd,db,scope,db.info.get(IMPACT_FRAME_KEY))
    target=RowRef(ASSET,asset.id)
    permits=[WritePermit("reverse_asset",ASSET,Operation.UPDATE,WriteRole.FACT,
        row_refs=frozenset({target}),relation_slots=("voucher",),fields=frozenset({"status","updated_at"}),
        expected_attrs=(("status","已冲红"),),min_count=1,max_count=1),
        WritePermit("asset_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("asset",),expected_attrs=(("entity_type",ASSET),("action","update")),
            min_count=0,max_count=1),
        WritePermit("asset_reverse_log","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("asset",),expected_attrs=(("entity_type",EntityType.FIXED_ASSET.value),("operation","reverse")),
            min_count=1,max_count=1)]
    permits.extend(journal_layout_permits(db,scope,day,original=original,
        source_type=original.source_type,source_slot="asset"))
    permits.extend(reversal_settlement_permits(db,scope,original))
    children=() if advance is None else (("CloseLinkedAdvance",RowRef("personal_advances",advance.id)),)
    names=frozenset(name for name,_ in children)
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({original.date_l1, day}),tuple(permits),
        frozenset({"asset","voucher"}),source_refs=frozenset({target}),children=names,required_children=names,
        required_child_counts=tuple((name,1) for name in names),required_child_sources=children)


def _read(cmd,db,result,scope):
    asset=db.query(models.FixedAsset).filter_by(account_id=scope.account_id,id=cmd.asset_id,status="已冲红").first()
    voucher=db.query(AccountMove).filter(AccountMove.ledger_id==scope.gl_ledger_id,
        AccountMove.id==result["voucher_id"],AccountMove.source_id==cmd.asset_id,
        AccountMove.source_type.in_(SOURCES),AccountMove.is_reversal.is_(True),
        AccountMove.state=="posted",AccountMove.date_l1==_day(cmd.reversal_date)).first()
    return (ResultProof("asset",RowRef(ASSET,cmd.asset_id),scope,asset is not None and result["asset_id"]==cmd.asset_id),
        ResultProof("voucher",RowRef("account_moves",result["voucher_id"]),scope,voucher is not None))


def _observe(db,records,scope):
    fresh=[r for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    reversal=db.get(AccountMove,fresh[0]["row_id"]) if len(fresh)==1 else None
    original=db.get(AccountMove,reversal.reversed_entry_id) if reversal is not None else None
    if original is None or reversal.source_type not in SOURCES or not reversal.is_reversal:
        return (), (ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT","account_moves"),)
    common=tuple(r for r in records if r.get("table")!="account_partial_reconciles" and
        not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    observed,errors=observe_asset_status_change(db,common,scope,source_type=reversal.source_type)
    sw,se,_=observe_reversal_settlement(db,records,scope,original,reversal)
    return (*observed,*sw),(*errors,*se)


ASSET_PURCHASE_REVERSE_IMPACT=ImpactDecl(_resolve,_read,_observe)


def validate_actual_purchase_reversal(cmd,db):
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.parent is None or frame.plan.command_name!="ReverseFixedAssetPurchase":
        _deny("禁止脱离真实红票父流程直接撤销资产购置")
    return _prepare(cmd,db,frame.plan.scope,frame.parent)

def reverse_actual_purchase(cmd,db):
    from commands.base import dispatch
    from commands.personal_advance_commands import CloseLinkedAdvance
    from finance_integration import reverse_journal
    frame=db.info.get(IMPACT_FRAME_KEY)
    if frame is None or frame.parent is None or frame.plan.command_name!="ReverseFixedAssetPurchase":
        _deny("禁止脱离真实红票父流程直接撤销资产购置")
    asset,original,advance,day=_prepare(cmd,db,frame.plan.scope,frame.parent)
    reversal=reverse_journal(db,cmd.account_id,original.source_type,asset.id,reversal_date=day)
    if reversal is None:
        _deny("没有实际资产购置反向凭证")
    if advance is not None:
        dispatch(CloseLinkedAdvance(account_id=cmd.account_id,operator=cmd.operator,
            advance_id=advance.id,source_kind=EntityType.FIXED_ASSET.value,source_id=asset.id,effective_date=day),db)
    asset.status="已冲红"
    db.flush()
    return {"asset_id":asset.id,"voucher_id":reversal.id}
