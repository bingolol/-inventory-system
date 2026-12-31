"""Opening new facts and original corrections share exact stock, bank and GL sources."""
from decimal import Decimal
from datetime import date
from commands.impact_bank import _bank_journal_permits, _day, observe_bank_posting
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,ObservedWrite,Operation,ResultProof,RowRef,WritePermit,WriteRole
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from errors import BusinessError,ErrorCode
from models import OpeningBalance,StockMove,Inventory,Product
from models_finance import AccountMove,AccountMoveLine,LedgerAccount
from operation_result import EntityType
from services.accounting_periods import get_ledger
from services.opening_balance_rebuild import list_active_opening_balances,resolve_opening_items
from services.opening_bank_allocations import resolve_bank_items,read_allocations,load_opening
from crud.finance.opening_balances import opening_ledger_entries
from utils import to_decimal
from utils.price import line_amount_from

KIND=EntityType.OPENING_BALANCE.value;STOCK_KIND=EntityType.PRODUCT_OPENING.value
CHILD="ReverseOpeningSource"
FIELDS=("cash_balance","bank_balance","accounts_receivable","inventory_value","fixed_assets_original","accumulated_depreciation","intangible_assets_original","accumulated_amortization","accounts_payable",EntityType.TAX_PAYABLE.value,"long_term_borrowings","paid_in_capital","retained_earnings")


def _bad(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def opening_inputs(cmd,db):
    day=date.fromisoformat(cmd.date)
    items=resolve_opening_items(db,cmd.account_id,cmd.items,cmd.inventory_value)
    banks=resolve_bank_items(db,cmd.account_id,cmd.bank_balance,cmd.bank_items,allow_unique=True,allow_pending=True)
    return day,items,banks,list_active_opening_balances(db,cmd.account_id)


def opening_dates(cmd,db):
    day,_,_,olds=opening_inputs(cmd,db)
    return (day,*(o.date_l1 for o in olds))


def opening_lines(cmd):
    return [{"account_code":entry["account_code"],"debit":entry["amount"] if entry["side"]=="debit" else Decimal(0),
             "credit":entry["amount"] if entry["side"]=="credit" else Decimal(0)} for entry in opening_ledger_entries(cmd)]


def _voucher(db,account_id,opening,reverse=False):
    ledger=get_ledger(db,account_id)
    if not ledger:_bad("期初尚无明确总账")
    moves=db.query(AccountMove).filter_by(ledger_id=ledger.id,source_type=KIND,source_id=opening.id,state="posted",is_reversal=reverse).all()
    if len(moves)!=1 or moves[0].date_l1!=opening.date_l1:_bad("期初实际凭证关系不唯一")
    return moves[0]


def _stock_rows(db,opening,reverse=False):
    rows=db.query(StockMove).filter_by(account_id=opening.account_id,source_type=STOCK_KIND+("_reversal" if reverse else ""),source_id=opening.id).all()
    if len({r.product_id for r in rows})!=len(rows):_bad("同一期初库存原件存在重复来源")
    for r in rows:
        product=db.get(Product,r.product_id)
        if not product or product.account_id!=opening.account_id or _day(r.move_date_l1)!=opening.date_l1:_bad("期初库存来源日期/商品归属不一致")
    return rows


def _same_original(cmd,db,opening,items,banks):
    if opening.is_reversed or opening.date_l1!=date.fromisoformat(cmd.date):return False
    if any(to_decimal(getattr(cmd,k))!=getattr(opening,k+"_l1") for k in FIELDS):return False
    actual_banks=read_allocations(db,opening)
    expected_status="allocated" if banks else "pending" if to_decimal(cmd.bank_balance)>0 else "not_applicable"
    if opening.bank_allocation_status!=expected_status or {(a.bank_account_id,a.amount_l1) for a in actual_banks}!={(a.bank_account_id,a.amount) for a in banks}:return False
    move=_voucher(db,cmd.account_id,opening)
    actual=db.query(AccountMoveLine,LedgerAccount.code).join(LedgerAccount,AccountMoveLine.ledger_account_id==LedgerAccount.id).filter(AccountMoveLine.move_id==move.id,LedgerAccount.ledger_id==move.ledger_id).all()
    from collections import Counter
    if Counter((code,to_decimal(line.debit_l2),to_decimal(line.credit_l2)) for line,code in actual)!=Counter((row["account_code"],row["debit"],row["credit"]) for row in opening_lines(cmd)):
        _bad("原期初实际入账分录与当前原始依据不一致；待核，不重复过账")
    stock=_stock_rows(db,opening)
    return {(r.product_id,r.quantity_l1,r.total_cost_l2) for r in stock}=={(pid,qty,line_amount_from(Decimal(str(qty)),cost)) for pid,qty,cost in items}


def opening_exact_prior(cmd,db):
    if to_decimal(cmd.cash_balance):return None
    day,items,banks,olds=opening_inputs(cmd,db)
    if len(olds)==1 and _same_original(cmd,db,olds[0],items,banks):
        _voucher(db,cmd.account_id,olds[0]);return olds[0]
    return None


def _stock_permits(db,scope,product_id,quantity,cost,*,reverse=False):
    product=RowRef("products",product_id)
    rows=db.query(Inventory).filter_by(account_id=scope.account_id,product_id=product_id).all()
    if len(rows)>1:_bad("同账商品库存记录不唯一")
    permits=[WritePermit(f"stock_{product_id}","stock_moves",Operation.INSERT,WriteRole.FACT,relation_refs=frozenset({product}),relation_slots=("opening",),
        expected_attrs=(("quantity",quantity),("cost",cost),("source_type",STOCK_KIND+("_reversal" if reverse else ""))),min_count=1,max_count=1)]
    if not rows:
        if reverse:_bad("原期初库存缓存不存在")
        permits.append(WritePermit(f"inventory_new_{product_id}","inventory",Operation.INSERT,WriteRole.DERIVED,relation_refs=frozenset({product}),relation_slots=("opening",),max_count=1))
    permits.append(WritePermit(f"inventory_{product_id}","inventory",Operation.UPDATE,WriteRole.DERIVED,
        row_refs=frozenset({RowRef("inventory",rows[0].id)}) if rows else frozenset(),relation_refs=frozenset({product}),relation_slots=("opening",),
        fields=frozenset({"quantity_l4","average_cost_l4","total_value_l4"}),min_count=1,max_count=1))
    return permits


def _parent_plan(cmd,db,scope):
    day,items,banks,olds=opening_inputs(cmd,db);prior=opening_exact_prior(cmd,db); slots=frozenset({"opening","voucher"})
    if prior:
        v=_voucher(db,scope.account_id,prior)
        return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),(),slots,
            proven_replay_refs=(("opening",RowRef("opening_balances",prior.id)),("voucher",RowRef("account_moves",v.id))))
    permits=[WritePermit("opening_fact","opening_balances",Operation.INSERT,WriteRole.FACT,result_slot="opening",min_count=1,max_count=1),
        WritePermit("opening_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("opening",),min_count=1,max_count=1)]
    for fact in banks:
        bank=RowRef("bank_accounts",fact.bank_account_id)
        permits.extend((WritePermit(f"bank_allocation_{bank.id}","opening_balance_bank_allocations",Operation.INSERT,WriteRole.FACT,
            relation_slots=("opening",),relation_refs=frozenset({bank}),expected_attrs=(("amount",fact.amount),),min_count=1,max_count=1),
            WritePermit(f"bank_cache_{bank.id}",bank.table,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({bank}),relation_slots=("opening",),
                expected_attrs=(("delta",fact.amount),),fields=frozenset({"balance_l4"}),min_count=1,max_count=1)))
    for pid,qty,cost in items:permits.extend(_stock_permits(db,scope,pid,qty,line_amount_from(Decimal(str(qty)),cost)))
    permits.extend(_bank_journal_permits(db,scope,day,financial_type=EntityType.OPENING_BALANCE,source_type=KIND,source_slot="opening",source_payload={"lines":opening_lines(cmd)}))
    children=frozenset({CHILD}) if olds else frozenset()
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),slots,children=children,
        required_child_counts=((CHILD,len(olds)),) if olds else (),required_child_sources=tuple((CHILD,RowRef("opening_balances",o.id)) for o in olds))


def _parent_result(cmd,db,result,scope):
    opening=load_opening(db,scope.account_id,result.id)
    _day0,items,banks,_olds=opening_inputs(cmd,db);v=_voucher(db,scope.account_id,opening)
    valid=_same_original(cmd,db,opening,items,banks)
    return (ResultProof("opening",RowRef("opening_balances",opening.id),scope,True,verified=valid),ResultProof("voucher",RowRef("account_moves",v.id),scope,True,verified=valid))


def old_opening_source(cmd,db):
    old=load_opening(db,cmd.account_id,cmd.opening_id)
    if old.is_reversed:_bad("旧期初已冲红")
    if to_decimal(old.cash_balance_l1):_bad("现金期初写入仍禁用")
    v=_voucher(db,cmd.account_id,old)
    if db.query(AccountMove.id).filter_by(ledger_id=v.ledger_id,reversed_entry_id=v.id,state="posted").first():_bad("旧期初凭证已冲红")
    return old,v,_stock_rows(db,old),read_allocations(db,old)


def _child_plan(cmd,db,scope):
    parent=db.info.get(IMPACT_FRAME_KEY);old,move,stock,banks=old_opening_source(cmd,db);root=RowRef("opening_balances",old.id)
    if parent is None or type(parent.cmd).__name__!="CreateOpeningBalance" or (CHILD,root) not in parent.plan.required_child_sources or not parent.cmd.force:
        _bad("旧期初只能经明确已核的更正父命令反向")
    permits=[WritePermit("mark_original",root.table,Operation.UPDATE,WriteRole.FACT,row_refs=frozenset({root}),fields=frozenset({"is_reversed"}),expected_attrs=(("is_reversed",True),),min_count=1,max_count=1),
        WritePermit("original_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("opening",),min_count=1,max_count=1)]
    for fact in banks:
        bank=RowRef("bank_accounts",fact.bank_account_id)
        permits.append(WritePermit(f"reverse_bank_{bank.id}",bank.table,Operation.UPDATE,WriteRole.DERIVED,row_refs=frozenset({bank}),relation_slots=("opening",),
            expected_attrs=(("delta",-fact.amount_l1),),fields=frozenset({"balance_l4"}),min_count=1,max_count=1))
    for row in stock:permits.extend(_stock_permits(db,scope,row.product_id,-row.quantity_l1,row.total_cost_l2,reverse=True))
    permits.extend(_bank_journal_permits(db,scope,old.date_l1,original=move,source_type=KIND,source_slot="opening"));permits.extend(reversal_settlement_permits(db,scope,move))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({old.date_l1}),tuple(permits),frozenset({"opening","voucher"}),source_refs=frozenset({root}))


def _child_result(cmd,db,result,scope):
    old=load_opening(db,scope.account_id,cmd.opening_id);original=_voucher(db,scope.account_id,old);v=_voucher(db,scope.account_id,old,reverse=True)
    ox=_stock_rows(db,old);rx=_stock_rows(db,old,reverse=True)
    valid=(old.is_reversed and v.reversed_entry_id==original.id and result["voucher_id"]==v.id
           and {(r.product_id,-r.quantity_l1,r.total_cost_l2) for r in ox}=={(r.product_id,r.quantity_l1,r.total_cost_l2) for r in rx})
    return (ResultProof("opening",RowRef("opening_balances",old.id),scope,True,verified=valid),ResultProof("voucher",RowRef("account_moves",v.id),scope,True,verified=valid))


def _observe(db,records,scope,reverse=False):
    if not records:return (),()
    roots=[r["row_id"] for r in records if r.get("table")=="opening_balances" and r.get("operation")==("update" if reverse else "insert")]
    if len(roots)!=1:return (), (ImpactViolation("UNOBSERVED_WRITE",detail="opening root missing"),)
    opening=load_opening(db,scope.account_id,roots[0]);root=RowRef("opening_balances",opening.id);day=opening.date_l1
    dedicated={"opening_balances","opening_balance_bank_allocations","bank_accounts","inventory","stock_moves"}
    shared=tuple(r for r in records if r.get("table") not in dedicated and not(r.get("table")=="account_partial_reconciles" or r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,errors=map(list,observe_bank_posting(db,shared,scope,source_models={KIND:(OpeningBalance,"opening_balances")},audit_targets={KIND:"opening_balances"}))
    if reverse:
        old=_voucher(db,scope.account_id,opening);v=_voucher(db,scope.account_id,opening,reverse=True)
        sw,se,_=observe_reversal_settlement(db,records,scope,old,v);writes.extend(sw);errors.extend(se)
    elif any(r.get("table")=="account_partial_reconciles" or r.get("table")=="account_move_lines" and r.get("operation")=="update" for r in records):
        errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",detail="opening has unexpected settlement"))
    bank_rows={r.bank_account_id:r for r in read_allocations(db,opening)};stock={r.product_id:r for r in _stock_rows(db,opening,reverse)}
    for rec in records:
        table,rid,op=rec.get("table"),rec.get("row_id"),rec.get("operation")
        if table not in dedicated:continue
        if type(rid) is not int or rid<=0 or op not in ("insert","update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        row=RowRef(table,rid);after=rec.get("after",{});before=rec.get("before",{});related={root};attrs=();role=WriteRole.FACT
        if after.get("account_id")!=scope.account_id or (op=="update" and before.get("account_id")!=scope.account_id):
            errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        if row==root:
            attrs=(("is_reversed",after.get("is_reversed")),)
        elif table=="opening_balance_bank_allocations" and after.get("opening_balance_id")==opening.id and after.get("bank_account_id") in bank_rows:
            related.add(RowRef("bank_accounts",after["bank_account_id"]));attrs=(("amount",after.get("amount_l1")),)
        elif table=="bank_accounts" and rid in bank_rows and op=="update":
            from decimal import Decimal
            role=WriteRole.DERIVED;attrs=(("delta",Decimal(str(after.get("balance_l4")))-Decimal(str(before.get("balance_l4")))),)
        elif table=="stock_moves" and after.get("source_id")==opening.id and after.get("product_id") in stock and stock[after["product_id"]].id==rid:
            product=RowRef("products",after["product_id"]);related.add(product);attrs=(("quantity",after.get("quantity_l1")),("cost",after.get("total_cost_l2")),("source_type",after.get("source_type")))
        elif table=="inventory" and after.get("product_id") in stock:
            role=WriteRole.DERIVED;pid=after["product_id"];related.add(RowRef("products",pid));source=stock[pid]
            if op=="update" and (after.get("quantity_l4")-before.get("quantity_l4")!=source.quantity_l1 or after.get("total_value_l4")-before.get("total_value_l4")!=source.total_cost_l2*(-1 if reverse else 1)):
                errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row,detail="inventory cache not exact original source delta"));continue
        else:errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,frozenset({day}),rec["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(errors)


OPENING_CREATE_IMPACT=ImpactDecl(_parent_plan,_parent_result,_observe,read_prior=lambda cmd,db,scope:opening_exact_prior(cmd,db) is not None)
OPENING_REVERSE_IMPACT=ImpactDecl(_child_plan,_child_result,lambda db,r,s:_observe(db,r,s,True))
