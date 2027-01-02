"""New personal advance vs source reconstruction of a previously posted liability."""
from datetime import datetime
from decimal import Decimal

import models
from account_codes import ACCOUNTS_PAYABLE, TAX_LATE_FEE_EXPENSE
from commands.impact_journal import journal_day as _day, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import journal_plan
from commands.impact_posting_settlement import posting_settlement_permits, observe_posting_settlement
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.personal_advance_link import (
    prepare_existing_payment, prepare_linked_purchase_advance, posted_original_move,
)
from utils import Q2, _d
from utils.price import ROUND_HALF_UP

TABLE=models.PersonalAdvance.__tablename__
SOURCE=EntityType.PERSONAL_ADVANCE.value
REASON="历史原源补建：原始已过账事实不变，仅恢复派生逐人垫付明细、序列、状态缓存及审计"


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _target(db,account_id,kind,identity):
    if kind is None and identity is None:return None
    candidates={EntityType.EXPENSE.value:models.Expense,EntityType.PURCHASE_ORDER.value:models.PurchaseOrder,
        EntityType.FIXED_ASSET.value:models.FixedAsset,EntityType.PAYMENT.value:models.Payment}
    model=candidates.get(kind)
    if model is None or type(identity) is not int or identity<=0:_deny("垫付结算来源缺少真实单据归属")
    row=db.query(model).filter_by(account_id=account_id,id=identity).first()
    if row is None:_deny("垫付结算原单不属于当前账套或不存在")
    return row


def prepare_advance(cmd,db):
    data=cmd.data;account_id=cmd.account_id
    if data.payment_id is not None and data.purchase_order_id is not None:
        _deny("一笔垫付不能重复认领付款和采购两种原源")
    if data.payment_id is not None:
        row=_target(db,account_id,EntityType.PAYMENT.value,data.payment_id)
        code,move=prepare_existing_payment(db,account_id,row,advancer_name=data.advancer_name,
            amount=data.amount,advance_date=data.advance_date,description=data.description)
        cache=_target(db,account_id,row.settled_entity_type,row.settled_entity_id) if row.settled_entity_type in (
            EntityType.EXPENSE.value,EntityType.PURCHASE_ORDER.value) else None
        return dict(reconstruction=True,origin=row,move=move,cache=cache,kind=EntityType.PAYMENT.value,
                    code=code,amount=row.amount_l1,name=data.advancer_name.strip(),day=data.advance_date)
    if data.purchase_order_id is not None:
        row=_target(db,account_id,EntityType.PURCHASE_ORDER.value,data.purchase_order_id)
        from enums import OrderStatus
        if row.status==OrderStatus.CANCELLED:_deny("原采购已取消，不得补建垫付")
        if _d(row.total_price_l1).quantize(Q2,rounding=ROUND_HALF_UP)!=_d(data.amount).quantize(Q2,rounding=ROUND_HALF_UP):
            _deny("补建金额与原采购实际价税合计不一致")
        name,day,code,move=prepare_linked_purchase_advance(db,account_id,row,advancer_name=data.advancer_name,
            advance_date=data.advance_date,description=data.description)
        return dict(reconstruction=True,origin=row,move=move,cache=row,kind=EntityType.PURCHASE_ORDER.value,
                    code=code,amount=row.total_price_l1,name=name,day=day.date())
    if data.debit_account_code.startswith("222"):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"税款垫付请通过缴税付款登记税种及所属期"})
    origin=_target(db,account_id,cmd.settled_entity_type,cmd.settled_entity_id)
    partner_id,partner_type=None,"advancer"
    if data.debit_account_code==ACCOUNTS_PAYABLE:
        from crud.business_settlement import payable_partner
        partner_id,partner_type=payable_partner(db,account_id,cmd.settled_entity_type,cmd.settled_entity_id)
    late_fee=data.debit_account_code==TAX_LATE_FEE_EXPENSE and data.business_nature=="tax_late_fee"
    kind="tax_late_fee" if late_fee else cmd.settled_entity_type
    cache=origin if cmd.settled_entity_type in (EntityType.EXPENSE.value,EntityType.PURCHASE_ORDER.value) else None
    amount=_d(data.amount).quantize(Q2,rounding=ROUND_HALF_UP)
    return dict(reconstruction=False,origin=origin,cache=cache,kind=kind,amount=amount,day=data.advance_date,
        name=data.advancer_name.strip(),code=data.debit_account_code,partner_id=partner_id,partner_type=partner_type)


def advance_journal_source(prepared,asset_id=None):
    return {"amount":prepared["amount"],"debit_account_code":prepared["code"],
        "date":prepared["day"].isoformat(),"partner_id":None,"partner_type":"advancer",
        "debit_partner_id":prepared["partner_id"],"debit_partner_type":prepared["partner_type"],
        "source_model":SOURCE,"source_id":asset_id}


def _resolve(cmd,db,scope):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    prep=prepare_advance(cmd,db)
    actual=prep["reconstruction"]; origin,cache=prep["origin"],prep["cache"];day=prep["day"]
    role=WriteRole.RECONSTRUCTED if actual else WriteRole.FACT
    refs=set()
    if origin is not None:refs.add(RowRef(origin.__tablename__,origin.id))
    if actual:
        refs.add(RowRef("account_moves",prep["move"].id))
    slots={"advance","voucher"}
    amount_field="amount_l2" if actual else "amount_l1"
    attrs=((amount_field,prep["amount"]),("amount_l1" if actual else "amount_l2",None),
        ("advancer_name",prep["name"]),("debit_account_code",prep["code"]),("settled_entity_type",prep["kind"]),
        ("settled_entity_id",origin.id if origin is not None else None),("repayment_status","unpaid"),
        ("paid_amount_l4",Decimal("0")),("is_reversed",False))
    permits=[WritePermit("advance",TABLE,Operation.INSERT,role,result_slot="advance",
        relation_refs=frozenset(refs),expected_attrs=attrs,min_count=1,max_count=1),
        WritePermit("advance_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("advance",),expected_attrs=(("entity_type",SOURCE),("operation","create")),
            min_count=1,max_count=1)]
    period=str(datetime.now().year)
    seq=db.query(models.DocumentSequence).filter_by(account_id=scope.account_id,doc_type="PA",period_key=period).one_or_none()
    permits.append(WritePermit("advance_sequence","document_sequences",Operation.UPDATE if seq else Operation.INSERT,
        WriteRole.RECONSTRUCTED if actual else WriteRole.DERIVED,row_refs=frozenset({RowRef("document_sequences",seq.id)}) if seq else frozenset(),
        relation_slots=("advance",),fields=frozenset({"last_number","updated_at"}),
        expected_attrs=(("doc_type","PA"),("period_key",period)),min_count=1,max_count=1))
    if cache is not None:
        ref=RowRef(cache.__tablename__,cache.id)
        fields=frozenset({"payment_status","payment_id"}) if ref.table=="expenses" else frozenset({"payment_status","updated_at"})
        permits.extend((
            WritePermit("payable_cache",ref.table,Operation.UPDATE,WriteRole.RECONSTRUCTED if actual else WriteRole.SETTLEMENT,
                row_refs=frozenset({ref}),relation_slots=("advance",),fields=fields,min_count=0,max_count=2),
            WritePermit("cache_audit","audit_logs",Operation.INSERT,WriteRole.AUDIT,
                relation_refs=frozenset({ref}),expected_attrs=(("entity_type",ref.table),("action","update")),
                min_count=0,max_count=2)))
    if not actual:
        journal=advance_journal_source(prep)
        permits.extend(journal_plan(db,scope,day,EntityType.PERSONAL_ADVANCE,journal,
            source_type=SOURCE,source_slot="advance"))
        if origin is not None and prep["code"]==ACCOUNTS_PAYABLE:
            permits.extend(posting_settlement_permits(db,scope,EntityType.PERSONAL_ADVANCE,journal,
                {(prep["kind"],origin.id)}))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.SOURCE_RECONSTRUCTION if actual else ImpactKind.POSTING,
        frozenset({day}),tuple(permits),frozenset(slots),
        no_financial_effect_reason=REASON if actual else "",source_refs=frozenset(refs))


def _read_result(cmd,db,result,scope):
    advance=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=result["entity_id"]).first()
    if advance is None:return ()
    source_type,source_id=(advance.settled_entity_type,advance.settled_entity_id) if advance.amount_l2 is not None else (SOURCE,advance.id)
    move=posted_original_move(db,scope.account_id,source_type,source_id)
    if move is None:_deny("垫付实际回执缺少原源凭证")
    return (ResultProof("advance",RowRef(TABLE,advance.id),scope,True,
                        advance.amount==Decimal(str(result["data"]["amount"]))),
        ResultProof("voucher",RowRef("account_moves",move.id),scope,True))


def _observe(db,records,scope):
    advances=[r for r in records if r.get("table")==TABLE and r.get("operation")=="insert"]
    if len(advances)!=1:return (), (ImpactViolation("UNOBSERVED_WRITE",TABLE,detail="advance not unique"),)
    rec=advances[0]; advance=db.query(models.PersonalAdvance).filter_by(account_id=scope.account_id,id=rec["row_id"]).first()
    if advance is None:return (), (ImpactViolation("WRONG_LEDGER_OR_IDENTITY",TABLE),)
    root=RowRef(TABLE,advance.id); actual=advance.amount_l2 is not None
    source=_target(db,scope.account_id,advance.settled_entity_type,advance.settled_entity_id) if advance.settled_entity_id is not None else None
    related={RowRef(source.__tablename__,source.id)} if source is not None else set()
    if actual:
        move=posted_original_move(db,scope.account_id,advance.settled_entity_type,advance.settled_entity_id)
        if move is None:_deny("缺少真实补建原凭证")
        related.add(RowRef("account_moves",move.id))
    cache=source
    if source is not None and source.__tablename__=="payments":
        cache=_target(db,scope.account_id,source.settled_entity_type,source.settled_entity_id) if source.settled_entity_type in (
            EntityType.EXPENSE.value,EntityType.PURCHASE_ORDER.value) else None
    cache_ref=RowRef(cache.__tablename__,cache.id) if cache is not None and cache.__tablename__ in ("expenses","purchase_orders") else None
    day=_day(advance.advance_date_l1)
    own={TABLE,"document_sequences","expenses","purchase_orders","audit_logs"}
    common=tuple(r for r in records if r.get("table") not in own and (actual or (
        r.get("table")!="account_partial_reconciles" and not (r.get("table")=="account_move_lines" and r.get("operation")=="update"))))
    writes,failures=observe_journal_posting(db,common,scope,source_models={SOURCE:(models.PersonalAdvance,TABLE)},
        audit_targets={SOURCE:TABLE},partner_models={"supplier":(models.Supplier,"suppliers"),
            "expense":(models.Expense,"expenses"),"fixed_asset":(models.FixedAsset,"fixed_assets")})
    writes,failures=list(writes),list(failures)
    if not actual:
        move=posted_original_move(db,scope.account_id,SOURCE,advance.id)
        if move is None:_deny("真实新增垫付缺少实际凭证")
        settlement_writes,settlement_failures,_=observe_posting_settlement(db,records,scope,move)
        writes.extend(settlement_writes);failures.extend(settlement_failures)
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if table not in own:continue
        if type(identity) is not int or identity<=0:
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity);before,after=record.get("before",{}),record.get("after",{});facts=after or before
        if facts.get("account_id")!=scope.account_id or (operation!="insert" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        role=WriteRole.RECONSTRUCTED if actual else WriteRole.FACT; relations=set();attrs=()
        if table==TABLE and ref==root and operation=="insert":
            relations=related
            attrs=tuple((k,facts.get(k)) for k in ("advancer_name","debit_account_code","settled_entity_type",
                "settled_entity_id","repayment_status","is_reversed"))
            attrs+=tuple((k,Decimal(str(facts[k])) if facts.get(k) is not None else None) for k in ("amount_l1","amount_l2","paid_amount_l4"))
        elif table=="document_sequences" and operation in ("insert","update"):
            if facts.get("doc_type")!="PA" or advance.advance_no!=f"PA-{facts.get('period_key')}-{facts.get('last_number',0):04d}":
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
            relations.add(root);attrs=(("doc_type","PA"),("period_key",facts["period_key"]))
            if not actual:role=WriteRole.DERIVED
        elif ref==cache_ref and operation=="update":
            relations.add(root)
            from services.payable_status import snapshot
            snap=snapshot(db,scope.account_id,EntityType.EXPENSE.value if table=="expenses" else EntityType.PURCHASE_ORDER.value,identity)
            if snap is None or snap["status"]!=facts.get("payment_status"):
                failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
            if not actual:role=WriteRole.SETTLEMENT
        elif table=="audit_logs" and operation=="insert" and cache_ref is not None and (
            facts.get("entity_type"),facts.get("entity_id"))==(cache_ref.table,cache_ref.id):
            relations.add(cache_ref);attrs=(("entity_type",cache_ref.table),("action",facts.get("action")));role=WriteRole.AUDIT
        else:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,ref));continue
        writes.append(ObservedWrite(table,ref,Operation(operation),role,scope,
            frozenset() if role is WriteRole.AUDIT else frozenset({day}),record["changed_fields"],
            frozenset(relations),attributes=attrs))
    return tuple(writes),tuple(failures)


ADVANCE_CREATE_IMPACT=ImpactDecl(_resolve,_read_result,_observe)
