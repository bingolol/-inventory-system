"""Workspace-authorized creation of a new empty permanent ledger and chart.

No accounting amount is posted: every configuration object and zero balance
is anchored to the actual newly generated account and ledger identity.
"""
from sqlalchemy import func

import models
from account_codes import CHART_OF_ACCOUNTS
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from models_finance import Ledger, LedgerAccount, LedgerAccountBalance, AccountMove


def _resolve(cmd, db, scope):
    prior = db.get(models.AccountIdHighWater, 1)
    maximum = db.query(func.coalesce(func.max(models.Account.id),0)).scalar()
    next_bound = max((prior.max_account_id if prior else 0)+1, maximum+1)
    standard = tuple(CHART_OF_ACCOUNTS)  # Existing canonical product chart; not a financial posting rule.
    roots = {"account","ledger","initial_identity"} | {f"chart:{code}" for code,_,_ in standard}
    permits = [WritePermit("allocate_account_number","account_id_high_water",Operation.UPDATE if prior else Operation.INSERT,
        WriteRole.MASTER,row_refs=frozenset({RowRef("account_id_high_water",1)}),relation_slots=("account",),
        fields=frozenset({"max_account_id"}),expected_attrs=(("max_account_id",next_bound),),min_count=1,max_count=1),
        WritePermit("new_account","accounts",Operation.INSERT,WriteRole.MASTER,result_slot="account",
                    min_count=1,max_count=1),
        WritePermit("new_ledger","ledgers",Operation.INSERT,WriteRole.MASTER,result_slot="ledger",relation_slots=("account",),min_count=1,max_count=1),
        WritePermit("initial_identity","taxpayer_type_history",Operation.INSERT,WriteRole.MASTER,
                    result_slot="initial_identity",relation_slots=("account",),min_count=1,max_count=1),
        WritePermit("account_history","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("account",),
                    expected_attrs=(("entity_type","account"),("operation","create")),min_count=1,max_count=1),
        WritePermit("account_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("account",),
                    expected_attrs=(("entity_type","accounts"),("action","create")),min_count=1,max_count=1)]
    for code, name, kind in standard:
        slot=f"chart:{code}"
        permits.extend((WritePermit(f"chart_{code}","ledger_accounts",Operation.INSERT,WriteRole.MASTER,
            result_slot=slot,relation_slots=("ledger",),expected_attrs=(("code",code),("name",name),("account_type",kind)),min_count=1,max_count=1),
            WritePermit(f"empty_{code}","ledger_account_balances",Operation.INSERT,WriteRole.MASTER,
            relation_slots=(slot,), expected_attrs=(("balance_l4",0),("debit_total_l4",0),("credit_total_l4",0)),min_count=1,max_count=1)))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.MASTER_DATA,frozenset(),tuple(permits),frozenset(roots),
        no_financial_effect_reason="新账套管理员明确创建永久身份、标准空科目及零余额；不产生任何凭证或历史资金事实")


def _result(cmd, db, result, scope):
    from rules.ledger_cache_integrity import ledger_balance_caches_empty
    from services.taxpayer_history import recorded_taxpayer_type, resolve_identity_record
    account=db.get(models.Account,result.id); ledger=db.query(Ledger).filter_by(account_uid=account.ledger_uid).one_or_none()
    histories=db.query(models.TaxpayerTypeHistory).filter_by(account_id=account.id).all()
    initial_identity = None
    if len(histories) == 1 and histories[0].effective_date is not None:
        initial_identity = resolve_identity_record(db, account, histories[0].effective_date)
    valid = bool(account and ledger and account.gl_ownership_verified and account.lifecycle_state=="active" and account.lifecycle_revision==1
        and account.name==cmd.name and account.type==cmd.type and recorded_taxpayer_type(account)==cmd.taxpayer_type
        and account.urban_tax_rate_tier_l3==cmd.urban_tax_rate_tier and (not cmd.code or account.code==cmd.code)
        and account.income_tax_method_l3==cmd.income_tax_method and account.vat_filing_cycle_l3==cmd.vat_filing_cycle
        and account.employee_count_l3==cmd.employee_count and account.total_assets_l3==cmd.total_assets
        and len(histories)==1 and histories[0].is_initial and histories[0].confirmation_status=="confirmed"
        and (cmd.initial_effective_date is None or histories[0].effective_date==cmd.initial_effective_date)
        and initial_identity is not None and initial_identity["record_id"]==histories[0].id
        and initial_identity["taxpayer_type_l3"]==cmd.taxpayer_type and ledger.type==account.type
        and recorded_taxpayer_type(ledger)==recorded_taxpayer_type(account)
        and db.query(AccountMove.id).filter_by(ledger_id=ledger.id).first() is None)
    if not ledger or len(histories)!=1:
        return (ResultProof("account",RowRef("accounts",account.id),scope,True,verified=False),)
    proofs=[ResultProof("account",RowRef("accounts",account.id),scope,True,verified=valid),
            ResultProof("ledger",RowRef("ledgers",ledger.id),scope,True,verified=valid),
            ResultProof("initial_identity",RowRef("taxpayer_type_history",histories[0].id),scope,True,verified=valid)]
    chart=db.query(LedgerAccount).filter_by(ledger_id=ledger.id).all()
    standard={code:(name,kind) for code,name,kind in CHART_OF_ACCOUNTS}
    for la in chart:
        balance=db.query(LedgerAccountBalance).filter_by(ledger_account_id=la.id).one_or_none()
        exact=(len(chart)==len(standard) and standard.get(la.code)==(la.name,la.account_type) and la.is_leaf
               and balance is not None and ledger_balance_caches_empty((balance,)))
        proofs.append(ResultProof(f"chart:{la.code}",RowRef("ledger_accounts",la.id),scope,True,verified=exact))
    return tuple(proofs)


def _observe(db, records, scope):
    created=[r for r in records if r.get("table")=="accounts" and r.get("operation")=="insert"]
    if len(created)!=1 or type(created[0].get("row_id")) is not int:
        return (), (ImpactViolation("UNOBSERVED_WRITE", "accounts", detail="one actual new account required"),)
    account=db.get(models.Account,created[0]["row_id"])
    ledger=db.query(Ledger).filter_by(account_uid=account.ledger_uid).one_or_none() if account else None
    if account is None or ledger is None:
        return (), (ImpactViolation("WRONG_LEDGER_OR_IDENTITY", "ledgers"),)
    root=RowRef("accounts",account.id); gl=RowRef("ledgers",ledger.id)
    writes,errors=[],[]
    for rec in records:
        table,op,identity=rec.get("table"),rec.get("operation"),rec.get("row_id")
        if type(identity) is not int or identity<=0 or op not in ("insert","update"):
            errors.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        row=RowRef(table,identity);facts=rec.get("after",{});related=set();attrs=();role=WriteRole.MASTER
        if row==root and op=="insert":
            if facts.get("ledger_uid")!=account.ledger_uid:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        elif row==gl and op=="insert":
            if facts.get("account_uid")!=account.ledger_uid:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            related.add(root)
        elif table=="account_id_high_water" and identity==1:
            related.add(root);attrs=(("max_account_id",facts.get("max_account_id")),)
            if facts.get("max_account_id")!=account.id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
        elif table=="ledger_accounts" and op=="insert":
            la=db.get(LedgerAccount,identity)
            if la is None or facts.get("ledger_id")!=ledger.id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            related.add(gl);attrs=(("code",la.code),("name",la.name),("account_type",la.account_type))
        elif table=="ledger_account_balances" and op=="insert":
            balance=db.get(LedgerAccountBalance,identity);la=db.get(LedgerAccount,balance.ledger_account_id) if balance else None
            if la is None or la.ledger_id!=ledger.id:errors.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,row));continue
            related.add(RowRef("ledger_accounts",la.id));attrs=tuple((k,getattr(balance,k)) for k in ("balance_l4","debit_total_l4","credit_total_l4"))
        elif table=="taxpayer_type_history" and op=="insert" and facts.get("account_id")==account.id:
            related.add(root)
        elif table in ("operation_logs","audit_logs") and op=="insert" and facts.get("account_id")==account.id and facts.get("entity_id")==account.id:
            related.add(root);role=WriteRole.AUDIT;attrs=tuple((k,facts.get(k)) for k in ("entity_type","operation","action"))
        else:
            errors.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",table,row));continue
        writes.append(ObservedWrite(table,row,Operation(op),role,scope,related=frozenset(related),changed_fields=rec["changed_fields"],attributes=attrs))
    return tuple(writes),tuple(errors)


CREATE_ACCOUNT_IMPACT=ImpactDecl(_resolve,_result,_observe)
