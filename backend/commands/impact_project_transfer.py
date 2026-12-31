"""Project cost transfer/reversal: immutable original entries, exact batch and real voucher."""
from decimal import Decimal

import models
from account_codes import PRODUCTION_COST, MAIN_BUSINESS_COST
from commands.impact_bank import _bank_journal_permits, observe_bank_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import journal_plan
from enums import ProjectCostTransferStatus
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType

TABLE=models.ProjectCostTransfer.__tablename__
ITEM=models.ProjectCostTransferItem.__tablename__
ENTRY=models.ProjectCostEntry.__tablename__
SOURCE=EntityType.PROJECT_TRANSFER.value


def _deny(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def _is_reverse(cmd):return type(cmd).__name__=="ReverseProjectCostTransfer"


def validate_entry_sources(db,account_id,entries,transfer_date):
    """Every selected original date and 4001 amount comes from its actual owned source."""
    from services.project_reads import project_vouchers
    vouchers=project_vouchers(db,account_id,entries)
    for entry in entries:
        move=vouchers.get(entry.voucher_ref)
        if move is None or move.state!="posted" or move.is_reversal:
            _deny(f"归集行 #{entry.id} 缺少有效原凭证，不能结转")
        if entry.source_type==EntityType.PERSONAL_ADVANCE.value:
            source_type=EntityType.PERSONAL_ADVANCE.value; source_id=entry.source_id
            advance=db.query(models.PersonalAdvance).filter_by(account_id=account_id,id=source_id,is_reversed=False).first()
            if advance is None:_deny(f"归集行 #{entry.id} 原垫付不存在或已冲红")
        elif entry.entry_type=="issue_materials":
            source_type=EntityType.PROJECT_ISSUE.value;source_id=entry.id
            stock=db.query(models.StockMove).filter_by(account_id=account_id,id=entry.source_id,
                source_type=source_type,source_id=entry.id).first()
            if stock is None or stock.total_cost_l2!=entry.amount_l1:
                _deny(f"归集行 #{entry.id} 缺少实际领用出库来源")
        else:
            source_type=EntityType.PROJECT_COST_ENTRY.value;source_id=entry.id
        if move.source_type!=source_type or move.source_id!=source_id or move.date_l1 is None:
            _deny(f"归集行 #{entry.id} 原凭证同账但并非该笔真实来源")
        if db.query(AccountMove.id).filter_by(ledger_id=move.ledger_id,reversed_entry_id=move.id,
            is_reversal=True,state="posted").first() is not None:
            _deny(f"归集行 #{entry.id} 原凭证已冲红，不能结转")
        if move.date_l1>transfer_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":
                f"归集行 #{entry.id} 在 {move.date_l1}，晚于实际结转日 {transfer_date}，请核对批次"})
        lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
            LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(
            AccountMoveLine.move_id==move.id,LedgerAccount.ledger_id==move.ledger_id,
            LedgerAccount.code==PRODUCTION_COST).all()
        amount=sum((line.debit_l2-line.credit_l2 for line,_ in lines),Decimal("0"))
        if amount!=entry.amount_l1:
            _deny(f"归集行 #{entry.id} 原凭证4001成本金额与实际归集金额不一致")


def _batch(db,scope,batch_id):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    batch=db.query(models.ProjectCostTransfer).filter_by(account_id=scope.account_id,id=batch_id).first()
    if batch is None:
        raise BusinessError(code=ErrorCode.PROJECT_TRANSFER_NOT_FOUND,data={"transfer_id":batch_id})
    project=db.query(models.Project).filter_by(account_id=scope.account_id,id=batch.project_id).first()
    if project is None:_deny("结转批次项目不属于当前账本")
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,source_id=batch.id,
        is_reversal=False,state="posted").all()
    if len(moves)!=1 or moves[0].id!=batch.voucher_ref or moves[0].date_l1!=batch.transfer_date:
        _deny("结转批次原凭证缺失、重复或属期/来源不一致")
    original=moves[0]
    matches=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,source_id=batch.id,
        reversed_entry_id=original.id,is_reversal=True,state="posted").all()
    if len(matches)>1 or bool(matches)!=(batch.status==ProjectCostTransferStatus.REVERSED):
        _deny("结转批次状态与实际冲销凭证不一致")
    items=db.query(models.ProjectCostTransferItem).filter_by(account_id=scope.account_id,transfer_id=batch.id).all()
    if len(items)!=batch.entry_count or len({item.project_cost_entry_id for item in items})!=len(items):
        _deny("结转批次明细不全或重复")
    for item in items:
        entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,project_id=batch.project_id,
            id=item.project_cost_entry_id).first()
        if entry is None or entry.amount_l1!=item.amount_l1:_deny("结转明细原归集金额或项目归属不一致")
    if sum((item.amount_l1 for item in items),Decimal("0"))!=batch.amount_l1:
        _deny("结转批次与原明细金额不一致")
    lines=db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
        LedgerAccount.id==AccountMoveLine.ledger_account_id).filter(AccountMoveLine.move_id==original.id,
        LedgerAccount.ledger_id==scope.gl_ledger_id).all()
    prod=sum((line.credit_l2-line.debit_l2 for line,acct in lines if acct.code==PRODUCTION_COST),Decimal("0"))
    cost=sum((line.debit_l2-line.credit_l2 for line,acct in lines if acct.code==MAIN_BUSINESS_COST),Decimal("0"))
    if prod!=batch.amount_l1 or cost!=batch.amount_l1:
        _deny("结转批次金额与原凭证4001/6401不一致")
    return batch,project,original,matches[0] if matches else None,items


def _prior(cmd,db,scope):
    return cmd.replay_if_already_applied(db)


def _resolve(cmd,db,scope):
    name=type(cmd).__name__
    if _is_reverse(cmd):
        batch,project,original,reversal,items=_batch(db,scope,cmd.data.transfer_id)
        target=RowRef(TABLE,batch.id)
        slots=frozenset({"batch","voucher","original"})
        if reversal is not None:
            if cmd.data.reversal_date is not None and cmd.data.reversal_date!=reversal.date_l1:
                _deny("同一原结转已有不同实际红冲日期，不得伪造重复成功")
            return ImpactPlan(name,scope,ImpactKind.REVERSAL,frozenset({reversal.date_l1}),(),slots,
                proven_replay_refs=(("batch",target),("voucher",RowRef("account_moves",reversal.id)),
                                    ("original",RowRef("account_moves",original.id))),
                source_refs=frozenset({target}))
        day=cmd.data.reversal_date or batch.transfer_date
        if day<batch.transfer_date:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"红冲日期不得早于原结转实际日期"})
        permits=[WritePermit("reverse_batch",TABLE,Operation.UPDATE,WriteRole.FACT,
            row_refs=frozenset({target}),relation_slots=("voucher",),fields=frozenset({"status"}),
            expected_attrs=(("amount_l1",batch.amount_l1),("entry_count",len(items)),
                            ("status","reversed")),min_count=1,max_count=1),
            WritePermit("reverse_batch_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
                relation_slots=("batch",),expected_attrs=(("entity_type",SOURCE),("operation","reverse")),min_count=1,max_count=1)]
        permits.extend(_bank_journal_permits(db,scope,day,original=original,source_type=SOURCE,source_slot="batch"))
        return ImpactPlan(name,scope,ImpactKind.REVERSAL,frozenset({day}),tuple(permits),slots,source_refs=frozenset({target}))
    prior=_prior(cmd,db,scope)
    if prior is not None:
        batch,project,original,_,items=_batch(db,scope,prior["entity_id"])
        if cmd.data.expected_amount is not None and cmd.data.expected_amount!=batch.amount_l1:
            _deny("同一原次结转主张金额不同，请核对原批次")
        refs=[("batch",RowRef(TABLE,batch.id)),("voucher",RowRef("account_moves",original.id))]
        refs.extend((f"entry:{item.project_cost_entry_id}",RowRef(ITEM,item.id)) for item in items)
        return ImpactPlan(name,scope,ImpactKind.POSTING,frozenset({batch.transfer_date}),(),
            frozenset(k for k,_ in refs),proven_replay_refs=tuple(refs))
    from commands.project_transfer_commands import TransferProjectCostHandler
    prepared=TransferProjectCostHandler.select(cmd,db)
    project,entries,amount=prepared.project,prepared.entries,prepared.amount
    day=cmd.data.transfer_date
    project_ref=RowRef("projects",project.id)
    slots={"batch","voucher"}
    permits=[WritePermit("new_batch",TABLE,Operation.INSERT,WriteRole.FACT,result_slot="batch",
        relation_refs=frozenset({project_ref}),expected_attrs=(("amount_l1",amount),("entry_count",len(entries)),
            ("status","posted")),min_count=1,max_count=1),
        WritePermit("bind_transfer_voucher",TABLE,Operation.UPDATE,WriteRole.FACT,row_slot="batch",
            relation_slots=("voucher",),fields=frozenset({"voucher_ref"}),
            expected_attrs=(("amount_l1",amount),("entry_count",len(entries)),
                            ("status","posted")),min_count=1,max_count=1),
        WritePermit("transfer_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,
            relation_slots=("batch",),expected_attrs=(("entity_type",SOURCE),("operation","create")),min_count=1,max_count=1)]
    for entry in entries:
        slot=f"entry:{entry.id}";slots.add(slot)
        permits.append(WritePermit(slot,ITEM,Operation.INSERT,WriteRole.FACT,result_slot=slot,
            relation_refs=frozenset({RowRef(ENTRY,entry.id)}),relation_slots=("batch",),
            expected_attrs=(("amount_l1",entry.amount_l1),),min_count=1,max_count=1))
    permits.extend(journal_plan(db,scope,day,EntityType.PROJECT_TRANSFER,
        {"amount":amount,"date":day.isoformat(),"source_model":SOURCE},source_type=SOURCE,source_slot="batch"))
    return ImpactPlan(name,scope,ImpactKind.POSTING,frozenset({day}),tuple(permits),frozenset(slots))


def _read_result(cmd,db,result,scope):
    batch,_,original,reversal,items=_batch(db,scope,result["entity_id"])
    proofs=[ResultProof("batch",RowRef(TABLE,batch.id),scope,True,Decimal(str(result["data"]["amount"]))==batch.amount_l1)]
    if _is_reverse(cmd):
        proofs.append(ResultProof("original",RowRef("account_moves",original.id),scope,True))
        if reversal is not None:proofs.append(ResultProof("voucher",RowRef("account_moves",reversal.id),scope,True))
    else:
        proofs.append(ResultProof("voucher",RowRef("account_moves",original.id),scope,True))
        proofs.extend(ResultProof(f"entry:{item.project_cost_entry_id}",RowRef(ITEM,item.id),scope,True)
                      for item in items)
    return tuple(proofs)


def _observe(db,records,scope):
    common=tuple(r for r in records if r.get("table") not in (TABLE,ITEM))
    writes,failures=observe_bank_posting(db,common,scope,
        source_models={SOURCE:(models.ProjectCostTransfer,TABLE)},audit_targets={SOURCE:TABLE})
    writes,failures=list(writes),list(failures)
    for record in records:
        table,identity,operation=record.get("table"),record.get("row_id"),record.get("operation")
        if table not in (TABLE,ITEM):continue
        if type(identity) is not int or identity<=0 or operation not in ("insert","update"):
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table));continue
        ref=RowRef(table,identity);facts=record.get("after",{});before=record.get("before",{})
        if facts.get("account_id")!=scope.account_id or (operation=="update" and before.get("account_id")!=scope.account_id):
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        batch_id=identity if table==TABLE else facts.get("transfer_id")
        batch,project,original,reversal,_=_batch(db,scope,batch_id)
        day=reversal.date_l1 if reversal is not None else original.date_l1
        voucher=reversal if reversal is not None else original
        if table==TABLE:
            related={RowRef("projects",project.id)}
            if operation=="update":related.add(RowRef("account_moves",voucher.id))
            # 新建、补上凭证引用和冲红均须取得持久化批次的完整快照。
            if any(facts.get(key) is None for key in ("amount_l1", "entry_count", "status")):
                failures.append(ImpactViolation("UNOBSERVED_WRITE", table, ref))
                continue
            attrs=(("amount_l1",Decimal(str(facts["amount_l1"]))),("entry_count",facts["entry_count"]),
                   ("status",facts["status"]))
        else:
            entry=db.query(models.ProjectCostEntry).filter_by(account_id=scope.account_id,
                project_id=batch.project_id,id=facts.get("project_cost_entry_id")).first()
            if entry is None:
                failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
            related={RowRef(TABLE,batch.id),RowRef(ENTRY,entry.id)}
            attrs=(("amount_l1",Decimal(str(facts["amount_l1"]))),)
        writes.append(ObservedWrite(table,ref,Operation(operation),WriteRole.FACT,scope,frozenset({day}),
            record["changed_fields"],frozenset(related),attributes=attrs))
    return tuple(writes),tuple(failures)


PROJECT_TRANSFER_IMPACT=ImpactDecl(_resolve,_read_result,_observe,read_prior=lambda cmd,db,scope:_prior(cmd,db,scope) is not None)
