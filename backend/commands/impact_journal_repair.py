"""Voucher-only repair is restricted to a verified already-reversed bank source."""
from datetime import datetime
from enums import AccountMoveState
from commands.impact_journal import journal_layout_permits, observe_journal_posting
from commands.impact_cash_reverse import reversal_settlement_permits, observe_reversal_settlement
from commands.impact_contract import ImpactDecl,ImpactKind,ImpactPlan,ImpactViolation,Operation,ResultProof,RowRef,WritePermit,WriteRole
from errors import BusinessError,ErrorCode
from models import BankTransaction,Receipt,Payment
from models_finance import AccountMove,AccountMoveLine,LedgerAccount
from services.accounting_periods import get_ledger
from services.bank_reversal_evidence import require_bank_voucher_reversal_evidence
from account_codes import BANK_DEPOSITS

MODELS={"bank_entry":(BankTransaction,"bank_transactions"),"receipt":(Receipt,"receipts"),"payment":(Payment,"payments")}


def _reject():
    raise BusinessError(code=ErrorCode.JOURNAL_REVERSAL_INVALID,data={"details":"只有完整原银行业务资金已冲销且漏冲原凭证才可补冲；其他来源须正式业务更正，不单独改变账务。"})


def original_repair_source(cmd,db):
    if cmd.source_type not in MODELS: _reject()
    ledger=get_ledger(db,cmd.account_id)
    model,table=MODELS[cmd.source_type]
    source=db.query(model).filter_by(account_id=cmd.account_id,id=cmd.source_id).first()
    if not ledger or not source:_reject()
    originals=db.query(AccountMove).filter_by(ledger_id=ledger.id,source_type=cmd.source_type,source_id=source.id,state=AccountMoveState.POSTED,is_reversal=False).all()
    if not originals:_reject()
    reversals=db.query(AccountMove).filter(AccountMove.ledger_id==ledger.id,AccountMove.state=="posted",AccountMove.reversed_entry_id.in_([row.id for row in originals])).all()
    active=[row for row in originals if row.id not in {m.reversed_entry_id for m in reversals}]
    if len(active)!=1:_reject()
    original=active[0]
    if any(r.source_type!=cmd.source_type or r.source_id!=source.id or not r.is_reversal for r in reversals):_reject()
    if reversals and not cmd.force:_reject()
    try:day=datetime.strptime(cmd.reversal_date,"%Y-%m-%d").date() if cmd.reversal_date else original.date_l1
    except (ValueError,TypeError) as exc:raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"红冲日期不是有效实际日期"}) from exc
    if day<original.date_l1:_reject()
    if not db.query(AccountMoveLine.id).join(LedgerAccount).filter(AccountMoveLine.move_id==original.id,LedgerAccount.ledger_id==ledger.id,LedgerAccount.code.like(BANK_DEPOSITS+"%")).first():_reject()
    require_bank_voucher_reversal_evidence(db,cmd.account_id,cmd.source_type,source.id,original,day)
    return source,table,original,day


def _plan(cmd,db,scope):
    source,table,original,day=original_repair_source(cmd,db)
    root=RowRef(table,source.id)
    permits=list(journal_layout_permits(db,scope,day,original=original,source_type=cmd.source_type,source_slot="source"))
    permits.extend(reversal_settlement_permits(db,scope,original))
    permits.append(WritePermit("original_repair_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
        relation_refs=frozenset({root}),relation_slots=("source",),min_count=1,max_count=1))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),frozenset({"source","voucher"}))


def _result(cmd,db,result,scope):
    model,table=MODELS[cmd.source_type];source=db.query(model).filter_by(account_id=scope.account_id,id=cmd.source_id).first()
    voucher=db.get(AccountMove,result["reversal_move_id"])
    original=db.get(AccountMove,voucher.reversed_entry_id) if voucher else None
    valid=bool(source and voucher and original and voucher.ledger_id==original.ledger_id==scope.gl_ledger_id and voucher.source_type==original.source_type==cmd.source_type
        and voucher.source_id==original.source_id==source.id and voucher.is_reversal and voucher.state==original.state=="posted" and not original.is_reversal)
    if valid:require_bank_voucher_reversal_evidence(db,scope.account_id,cmd.source_type,source.id,original,voucher.date_l1)
    return (ResultProof("source",RowRef(table,cmd.source_id),scope,True,verified=valid),ResultProof("voucher",RowRef("account_moves",result["reversal_move_id"]),scope,True,verified=valid))


def _observe(db,records,scope):
    vouchers=[db.get(AccountMove,r["row_id"]) for r in records if r.get("table")=="account_moves" and r.get("operation")=="insert"]
    if len(vouchers)!=1 or not vouchers[0] or not vouchers[0].is_reversal:
        return (), (ImpactViolation("UNOBSERVED_WRITE",detail="exact historical original reversal missing"),)
    voucher=vouchers[0];original=db.get(AccountMove,voucher.reversed_entry_id)
    if not original or voucher.source_type not in MODELS:
        return (), (ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",detail="original repair unknown"),)
    shared=tuple(r for r in records if r.get("table")!="account_partial_reconciles" and not(r.get("table")=="account_move_lines" and r.get("operation")=="update"))
    writes,errors=observe_journal_posting(db,shared,scope,source_models=MODELS,audit_targets={k:v[1] for k,v in MODELS.items()})
    sw,se,_=observe_reversal_settlement(db,records,scope,original,voucher)
    return (*writes,*sw),(*errors,*se)


JOURNAL_REPAIR_IMPACT=ImpactDecl(_plan,_result,_observe)
