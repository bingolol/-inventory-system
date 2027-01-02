"""Actual original bank item, not the reconciliation difference, is the fee source."""
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import combinations

from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from models import BankTransaction
from models_bank import BankReconciliation, BankStatementLine, ReconciliationItem
from models_finance import AccountMove
from operation_result import EntityType
from services.bank_statement_source import require_reconciliation_statement
from services.bank_reconciliation_source import (ActualReconciliationBookBalance, assert_reconciliation_source_current)
from services.accounting_periods import is_period_closed, get_ledger
from utils.price import MONEY_TOLERANCE

KIND=EntityType.BANK_FEE_ENTRY.value


def _reject(detail):
    raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":detail})


def actual_fee_source(db, account_id, item_id):
    item=db.get(ReconciliationItem,item_id)
    rec=db.get(BankReconciliation,item.reconciliation_id) if item else None
    if not rec or rec.account_id!=account_id or not item.source_ids or len(item.source_ids)!=1:
        _reject("手续费缺少唯一同账调节原项与银行原件行")
    stmt=require_reconciliation_statement(db,rec)
    line=db.get(BankStatementLine,item.source_ids[0])
    if not line or line.statement_id!=stmt.id or line.transaction_date_l1 is None:
        _reject("手续费银行原件行、实际日期或类型待核")
    day=line.transaction_date_l1
    amount=abs(line.amount_l1); direction="out" if line.amount_l1<0 else "in"
    expected_kind="bank_fee" if direction=="out" else "interest_income"
    if (amount<=0 or item.fee_kind!=expected_kind or not (item.fee_basis or "").strip()
            or not (item.fee_confirmed_by or "").strip() or item.amount_l2!=amount
            or item.direction!=direction or item.action!="generate_entry"
            or item.item_type!=("bank_paid_not_book" if direction=="out" else "bank_received_not_book")
            or not stmt.period_start<=day<=stmt.period_end):
        _reject("原件实际金额、方向、类型或日期与手续费调节项不一致")
    return item,rec,line,day,amount,direction


def fee_receipt(db, account_id, item_id):
    item,rec,line,day,amount,direction=actual_fee_source(db,account_id,item_id)
    ledger=get_ledger(db,account_id)
    vouchers=db.query(AccountMove).filter_by(ledger_id=ledger.id,source_type=KIND,source_id=item.id).all() if ledger else []
    flows=db.query(BankTransaction).filter_by(account_id=account_id,source_type=KIND,source_id=item.id).all()
    matches=line.matched_tx_ids
    if rec.superseded_by_id:
        archived=[r for r in (rec.archived_matches or []) if r.get("line_id")==line.id]
        if len(archived)!=1:_reject("历史手续费原匹配快照缺失")
        matches=archived[0].get("matched_tx_ids")
    if not vouchers and not flows and not item.resolved and not item.generated_move_id and not matches:
        return None
    if len(vouchers)!=1 or len(flows)!=1:
        _reject("存在旧手续费凭证或资金流水但完整原件关系未核实，不能重复过账或补造")
    voucher,tx=vouchers[0],flows[0]
    if (voucher.state!="posted" or voucher.is_reversal or voucher.date_l1!=day or item.generated_move_id!=voucher.id
            or not item.resolved or matches!=[tx.id] or tx.is_reversed
            or tx.transaction_date_l1.date()!=day or tx.amount_l1!=amount or tx.bank_account_id!=rec.bank_account_id
            or tx.transaction_type!=("outflow" if direction=="out" else "inflow")
            or db.query(AccountMove.id).filter_by(ledger_id=ledger.id,reversed_entry_id=voucher.id,state=AccountMoveState.POSTED).first()):
        _reject("手续费原次凭证和真实银行流水不一致，待核")
    return item,rec,line,voucher,tx


def require_unposted_fee(db,account_id,item_id):
    facts=actual_fee_source(db,account_id,item_id)
    item,rec,line,day,amount,direction=facts
    if fee_receipt(db,account_id,item_id) is not None:
        _reject("原件手续费已登记")
    if rec.status=="confirmed" or rec.superseded_by_id: _reject("原调节表已确认或已更正，不在历史原件补写")
    if is_period_closed(db,account_id,day):
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={"period":day.strftime('%Y-%m'),"action":"生成真实银行原件手续费凭证"})
    # Direction and amount alone cannot establish ownership. Potential existing
    # singles or exact grouped flows are blockers, never a new source assignment.
    start=datetime.combine(day-timedelta(days=18),datetime.min.time())
    end=datetime.combine(day+timedelta(days=4),datetime.min.time())
    txs=db.query(BankTransaction).filter(BankTransaction.account_id==account_id,BankTransaction.bank_account_id==rec.bank_account_id,
        BankTransaction.transaction_type==("outflow" if direction=="out" else "inflow"),BankTransaction.transaction_date_l1>=start,
        BankTransaction.transaction_date_l1<end).all()
    remaining=[]
    for tx in txs:
        if tx.source_type==KIND and tx.source_id!=item.id:
            prior=fee_receipt(db,account_id,tx.source_id)
            if prior and prior[4].id==tx.id and prior[2].id!=line.id:
                continue  # established other original, not a duplicate candidate
        remaining.append(tx)
    txs=remaining
    if any(abs(tx.amount_l1-amount)<=MONEY_TOLERANCE and abs((tx.transaction_date_l1.date()-day).days)<=3 for tx in txs):
        _reject("已存在可能相同的银行资金流水，先核对原件匹配，不重复过账")
    pool=[tx for tx in txs if tx.amount_l1<=amount+MONEY_TOLERANCE and tx.transaction_date_l1.date()<=day]
    if len(pool)>10: _reject("原件附近资金来源较多，无法排除已登记组合，先核实")
    for n in range(2,len(pool)+1):
        for group in combinations(pool,n):
            dates=[tx.transaction_date_l1.date() for tx in group]
            if (day-max(dates)).days<=3 and (max(dates)-min(dates)).days<=15 and abs(sum((tx.amount_l1 for tx in group),Decimal(0))-amount)<=MONEY_TOLERANCE:
                _reject("原件可能与既有资金组合重复，先核对")
    return facts


def select_fee_confirmation(cmd, db):
    rec=db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id,account_id=cmd.account_id).one_or_none()
    item=db.get(ReconciliationItem,cmd.item_id)
    if not rec or not item or item.reconciliation_id!=rec.id or item.source_ids!=[cmd.statement_line_id]:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"须指定本调节表唯一原银行流水行和调节项"})
    return rec, item


def fee_confirmation_facts(cmd, db, *, rec, item, actual_book: ActualReconciliationBookBalance):
    stmt=assert_reconciliation_source_current(db,rec,actual_book=actual_book)
    line=db.get(BankStatementLine,cmd.statement_line_id)
    basis=(cmd.basis or "").strip()
    direction="out" if line and line.amount_l1<0 else "in"
    kind="bank_fee" if direction=="out" else "interest_income"
    if (not line or line.statement_id!=stmt.id or not line.transaction_date_l1
            or not stmt.period_start<=line.transaction_date_l1<=stmt.period_end or not line.amount_l1
            or item.amount_l2!=abs(line.amount_l1) or item.direction!=direction
            or item.item_type!=("bank_paid_not_book" if direction=="out" else "bank_received_not_book")
            or cmd.fee_kind!=kind or not basis or not (cmd.operator or "").strip()
            or basis.casefold()==(line.description or "").strip().casefold()
            or basis.casefold() in {"手续费","管理费","利息","结息","fee","interest","service charge","bank fee"}):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"逐行确认需银行原件事实、金额方向、明确银行手续费或利息性质及依据"})
    if item.fee_kind:
        if (item.fee_kind,item.fee_basis,item.fee_confirmed_by)==(kind,basis,cmd.operator):
            return rec,item,line,True
        raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"本原件已明确确认，不能改写原确认事实"})
    if rec.status=="confirmed" or item.resolved or item.generated_move_id or line.matched_tx_ids:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"已确认、已登记或已匹配的原行不可重新分类"})
    if is_period_closed(db,cmd.account_id,line.transaction_date_l1):
        raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={"period":rec.period,"action":"明确银行手续费或利息性质"})
    return rec,item,line,False


def select_fee_parent_sources(cmd,db):
    rec=db.query(BankReconciliation).filter_by(id=cmd.reconciliation_id,account_id=cmd.account_id).first()
    if rec is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,data={"order_type":"调节表","order_id":cmd.reconciliation_id})
    require_reconciliation_statement(db,rec)
    pending=[]; existing=[]
    for item in db.query(ReconciliationItem).filter_by(reconciliation_id=rec.id,action="generate_entry").filter(ReconciliationItem.fee_kind.is_not(None)).order_by(ReconciliationItem.id):
        if item.resolved and not item.generated_move_id:continue
        receipt=fee_receipt(db,cmd.account_id,item.id)
        if receipt:
            existing.append({"item_id":item.id,"voucher_id":receipt[3].id,"bank_transaction_id":receipt[4].id})
        else:
            pending.append(item)
    if rec.superseded_by_id and (pending or not existing):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史调节表只读；不得生成凭证"})
    return rec,pending,existing


def fee_parent_sources(cmd,db, *, rec, pending, existing, actual_book: ActualReconciliationBookBalance | None):
    if pending:
        assert_reconciliation_source_current(db,rec,actual_book=actual_book)
        for item in pending: require_unposted_fee(db,cmd.account_id,item.id)
    return rec,pending,existing
