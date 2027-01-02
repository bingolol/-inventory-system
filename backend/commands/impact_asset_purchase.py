"""New fixed asset purchase: actual card identity, posted payable and optional private advance."""
from decimal import Decimal

from enums import AccountMoveState
import models
from account_codes import FIXED_ASSETS, OTHER_PAYABLES
from commands.impact_journal import journal_day
from commands.impact_contract import ImpactDecl, ImpactKind, ImpactPlan, Operation, ResultProof, RowRef, WritePermit, WriteRole
from commands.impact_expense import journal_plan, linked_advance_permits, observe_linked_sources
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType

ASSET=models.FixedAsset.__tablename__
SOURCE=EntityType.FIXED_ASSET.value
ADVANCE=models.PersonalAdvance.__tablename__


def _resolve(cmd,db,scope):
    from services.fixed_asset_facts import asset_purchase_source
    from services.journal_layout import JournalLayoutBuilder
    source,name=asset_purchase_source(cmd,db)
    data=cmd.data
    day=journal_day(data.start_date)
    engine=JournalLayoutBuilder(db)
    layout=engine.asset_purchase_layout(source,FIXED_ASSETS)
    slots={"asset","voucher"}
    attrs=(("asset_code",data.asset_code),("name",data.name),("category",data.category),
        ("original_value_l1",data.original_value),("salvage_rate_l3",data.salvage_rate),
        ("useful_life_l3",data.useful_life),("depreciation_method_l3",data.depreciation_method),
        ("accumulated_depreciation_l4",Decimal("0")),("status",data.status))
    permits=[WritePermit("new_asset",ASSET,Operation.INSERT,WriteRole.FACT,result_slot="asset",
        expected_attrs=attrs,min_count=1,max_count=1),
        WritePermit("asset_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("asset",),expected_attrs=(("entity_type",ASSET),("action","create")),
            min_count=1,max_count=1),
        WritePermit("asset_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("asset",),expected_attrs=(("entity_type",SOURCE),("operation","create")),
            min_count=1,max_count=1)]
    permits.extend(journal_plan(db,scope,day,EntityType.FIXED_ASSET_PURCHASE,source,
        source_type=SOURCE,source_slot="asset",partner_slots={SOURCE:"asset"},built_layout=layout))
    if data.payment_method=="private_advance":
        slots.add("advance")
        # Actual journal layout's uniquely classified payable supplies the derived linked advance amount,
        # exactly the same source as create_linked_asset_advance. No extra tax or second posting.
        credits=[line["credit"] for line in layout[0] if line["account_code"]==OTHER_PAYABLES]
        if len(credits)!=1:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"私人垫付采购应付原凭证不唯一"})
        permits.extend(linked_advance_permits(db,scope,source_slot="asset",amount=credits[0],
            name=name,code=FIXED_ASSETS,link_type=SOURCE))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset(slots))


def _read_result(cmd,db,result,scope):
    from services.personal_advance_link import get_linked_asset_advance
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    asset=db.query(models.FixedAsset).filter_by(account_id=scope.account_id,id=result.id).first()
    proofs=[ResultProof("asset",RowRef(ASSET,result.id),scope,asset is not None)]
    if asset is None:return tuple(proofs)
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,
        source_id=asset.id,is_reversal=False,state=AccountMoveState.POSTED).all()
    if len(moves)!=1 or moves[0].date_l1!=journal_day(cmd.data.start_date):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"新资产缺少唯一同日同账采购凭证"})
    proofs.append(ResultProof("voucher",RowRef("account_moves",moves[0].id),scope,True))
    advance=get_linked_asset_advance(db,scope.account_id,asset.id)
    if advance is not None:
        proofs.append(ResultProof("advance",RowRef(ADVANCE,advance.id),scope,True,
            journal_day(advance.advance_date_l1)==asset.start_date_l1 and advance.advancer_name==cmd.advancer_name.strip()))
    return tuple(proofs)


def _observe(db,records,scope):
    return observe_linked_sources(db,records,scope,origin_table=ASSET,origin_model=models.FixedAsset,
        source_type=SOURCE,link_type=SOURCE,origin_date="start_date_l1",partner_type=SOURCE)


ASSET_PURCHASE_IMPACT=ImpactDecl(_resolve,_read_result,_observe)
