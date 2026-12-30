"""会计期间状态：月结/关账判断与期间状态维护的唯一入口。"""
from datetime import date, datetime
from typing import Iterable, List, Set, Tuple

from sqlalchemy.orm import Session

import models
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountPeriod
from operation_result import EntityType
from utils.period import next_month_start, period_bounds, period_hash, validate_period


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value)
    if len(text) == 7:
        text = f"{text}-01"
    return datetime.strptime(text[:10], "%Y-%m-%d").date()


def period_label(value) -> str:
    return _as_date(value).strftime("%Y-%m")


def _month_range(value: date) -> Tuple[date, date]:
    start = value.replace(day=1)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1, day=1)
    else:
        end = start.replace(month=start.month + 1, day=1)
    return start, end


def get_ledger(db: Session, account_id: int):
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if not account:
        return None
    from finance_integration import get_existing_ledger
    return get_existing_ledger(db, account_id)


def _reversed_move_ids(db: Session, ledger_id: int, move_ids: Iterable[int]) -> Set[int]:
    """已被已过账反向凭证指向的原凭证 id 集合（冲红后原凭证不再生效）。"""
    ids = list(move_ids)
    if not ids:
        return set()
    rows = db.query(AccountMove.reversed_entry_id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.is_reversal == True,
        AccountMove.state == "posted",
        AccountMove.reversed_entry_id.in_(ids),
    ).all()
    return {row[0] for row in rows if row[0] is not None}


def effective_close_moves(
    db: Session,
    ledger_id: int,
    start: date,
    end_exclusive: date,
    source_type: str = EntityType.PERIOD_CLOSE.value,
) -> List[AccountMove]:
    """期间 [start, end_exclusive) 内仍生效（未被反向凭证冲红）的正向结转凭证。"""
    moves = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.state == "posted",
        AccountMove.is_reversal == False,
        AccountMove.date_l1 >= start,
        AccountMove.date_l1 < end_exclusive,
    ).all()
    if not moves:
        return []
    reversed_ids = _reversed_move_ids(db, ledger_id, [move.id for move in moves])
    return [move for move in moves if move.id not in reversed_ids]


def is_period_closed(db: Session, account_id: int, value) -> bool:
    """期间是否已月结：期间表关闭标记或期间内存在未冲红的 period_close 凭证。"""
    if value is None:
        return False
    value = _as_date(value)
    ledger = get_ledger(db, account_id)
    if not ledger:
        return False

    period = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger.id,
        AccountPeriod.date_start <= value,
        AccountPeriod.date_end >= value,
    ).first()
    if period and (
        (period.state or "").lower() in ("closed", "closing")
        or period.cost_closed
        or period.profit_closed
    ):
        return True

    start, end = _month_range(value)
    return bool(effective_close_moves(db, ledger.id, start, end) or
                (start.month==12 and effective_close_moves(db,ledger.id,start,end,EntityType.YEAR_CLOSE.value)))


def mark_period_closed(db: Session, ledger_id: int, period: str) -> AccountPeriod:
    """月结完成后写入期间关闭状态。

    没有损益可结转的月份不会生成 period_close 凭证，必须由这条状态表达「已月结」；
    否则预览与写拦截都看不到关闭标记，同月业务仍可写入。
    """
    start, end = period_bounds(period)
    row = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger_id,
        AccountPeriod.name == period,
    ).first()
    if row is None:
        row = AccountPeriod(ledger_id=ledger_id, name=period)
        db.add(row)
    row.date_start = start
    row.date_end = end
    row.state = "closed"
    row.profit_closed = True
    db.flush()
    return row


def get_period_row(db,ledger_id,period):
    start,end=period_bounds(period)
    rows=db.query(AccountPeriod).filter(AccountPeriod.ledger_id==ledger_id,
        AccountPeriod.date_start<=end,AccountPeriod.date_end>=start).all()
    exact=[row for row in rows if row.name==period and row.date_start==start and row.date_end==end]
    named=db.query(AccountPeriod).filter_by(ledger_id=ledger_id,name=period).all()
    if len(exact)>1 or any(row not in exact for row in rows+named):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'会计期间重叠或起止日不一致，禁止猜原期间'})
    return exact[0] if exact else None


def ensure_open_period(db,ledger_id,period):
    start,end=period_bounds(period)
    row=get_period_row(db,ledger_id,period)
    if row is None:
        row=AccountPeriod(ledger_id=ledger_id,name=period,date_start=start,date_end=end,state='open',
                          cost_closed=False,profit_closed=False)
        db.add(row)
    elif row.state not in ('draft','open') or row.cost_closed or row.profit_closed:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'期间尚未由正式流程重开'})
    else:row.state='open'
    db.flush()
    return row


def declaration_evidence_in_period(db,account_id,period):
    """Actual persisted filing evidence; force cannot silently recompute any such historic month."""
    from models_finance import VATDeclaration,SurchargeDeclaration,IncomeTaxDeclaration
    from models_tax_evidence import HistoricalTaxEvidence
    from utils.period import quarter_of_month
    start,end=period_bounds(period)
    annual=str(start.year);quarter=f"{annual}-Q{quarter_of_month(start.month)}"
    if db.query(VATDeclaration.id).filter(VATDeclaration.account_id==account_id,
          VATDeclaration.period_start<=end,VATDeclaration.period_end>=start).first():return True
    if db.query(SurchargeDeclaration.id).filter(SurchargeDeclaration.account_id==account_id,
          SurchargeDeclaration.period.in_((period,quarter,annual))).first():return True
    if db.query(IncomeTaxDeclaration.id).filter(IncomeTaxDeclaration.account_id==account_id,
          IncomeTaxDeclaration.period.in_((quarter,annual))).first():return True
    return db.query(HistoricalTaxEvidence.id).filter(HistoricalTaxEvidence.account_id==account_id,
        HistoricalTaxEvidence.record_type=='declaration',
        ((HistoricalTaxEvidence.period_start<=end)|(HistoricalTaxEvidence.period_start.is_(None))),
        ((HistoricalTaxEvidence.period_end>=start)|(HistoricalTaxEvidence.period_end.is_(None)))).first() is not None


def prepare_reopen_targets(db,account_id,period,*,include_monthly_exemption=True):
    """Exact unique effective originals, locked recheck by caller, no grouping by latest hash."""
    from services.period_voucher_source import validate_reopen_original,invalid
    from models_finance import VATDeclaration
    validate_period(period)
    ledger=get_ledger(db,account_id)
    if ledger is None:
        raise BusinessError(code=ErrorCode.LEDGER_NOT_INITIALIZED,data={'account_id':account_id})
    start,end=period_bounds(period)
    row=get_period_row(db,ledger.id,period)
    if not is_period_closed(db,account_id,start):
        raise BusinessError(code=ErrorCode.PERIOD_NOT_CLOSED,data={'period':period,'details':f'{period} 未月结，无需反月结'})
    kinds=[EntityType.YEAR_CLOSE.value,EntityType.PERIOD_CLOSE.value]
    filed=db.query(VATDeclaration.id).filter(VATDeclaration.account_id==account_id,
        VATDeclaration.period_start<=end,VATDeclaration.period_end>=start).first()
    from models_tax_evidence import HistoricalTaxEvidence
    external=db.query(HistoricalTaxEvidence.id).filter(HistoricalTaxEvidence.account_id==account_id,
        HistoricalTaxEvidence.record_type=='declaration',
        ((HistoricalTaxEvidence.period_start<=end)|(HistoricalTaxEvidence.period_start.is_(None))),
        ((HistoricalTaxEvidence.period_end>=start)|(HistoricalTaxEvidence.period_end.is_(None)))).first()
    if include_monthly_exemption and not filed and not external:kinds.append(EntityType.VAT_EXEMPTION.value)
    result=[]
    for kind in kinds:
        moves=effective_close_moves(db,ledger.id,start,next_month_start(start),kind)
        if kind==EntityType.VAT_EXEMPTION.value:
            moves=[move for move in moves if move.source_id==period_hash(period,'monthly_exemption')]
        if len(moves)>1:
            raise invalid('该期存在同类型多份有效结转，不能按最新编号猜原券')
        for move in moves:
            validate_reopen_original(db,ledger.id,period,move,row.id if row else None)
            result.append(move)
    if row is None and not result:
        raise invalid('旧关闭状态缺唯一有效原结转凭证或真实期间记录')
    return ledger,row,result


def force_review(db,account_id,period):
    """Read-only exact original period/posted original review for formal force."""
    base={'can_force':False,'reason_code':None,'reason':None,'period':period,
          'account_period_id':None,'original_move_ids':[],'original_moves':[]}
    try:
        ledger=get_ledger(db,account_id)
        if ledger is None: return {**base,'reason_code':'ledger_missing','reason':'真实总账尚未核实'}
        row=get_period_row(db,ledger.id,period)
        base['account_period_id']=row.id if row else None
        start,_=period_bounds(period)
        if not is_period_closed(db,account_id,start):
            return {**base,'reason_code':'not_closed','reason':'未月结，请走正常月结'}
        _ledger,_row,moves=prepare_reopen_targets(db,account_id,period,include_monthly_exemption=False)
        base['original_moves']=[{'id':move.id,'source_type':move.source_type,'date':move.date_l1.isoformat(),
                                 'amount':format(sum(line.debit_l2 for line in move.line_ids),'.2f')} for move in moves]
        base['original_move_ids']=[move.id for move in moves]
        if row is not None and row.state=='closing':
            return {**base,'reason_code':'state_unverified','reason':'期间状态待核，请先核对既有结账流程'}
        if declaration_evidence_in_period(db,account_id,period):
            return {**base,'reason_code':'filed_history','reason':'本期有关的原申报事实已保存，不能自动强制重开；请走正式反月结和订正流程'}
        return {**base,'can_force':True}
    except BusinessError as error:
        return {**base,'reason_code':error.code.value,'reason':error.data.get('details',error.message)}


def reopen_period(db: Session, account_id: int, period: str, *, include_monthly_exemption=True,
                  expected_move_ids=None,reverse_one=None) -> dict:
    """Open actual period and reverse each approved exact original in one outer dispatch."""
    from finance_integration import reverse_journal
    ledger,prior,targets=prepare_reopen_targets(db,account_id,period,include_monthly_exemption=include_monthly_exemption)
    if expected_move_ids is not None and sorted(expected_move_ids)!=sorted(move.id for move in targets):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'批准的原期间凭证集合已变化，禁止沿旧确认重开'})
    start,end=period_bounds(period)
    row=prior or AccountPeriod(ledger_id=ledger.id,name=period,date_start=start,date_end=end)
    if prior is None:db.add(row)
    row.state='open';row.cost_closed=False;row.profit_closed=False
    db.flush()
    reversed_vouchers=[]
    for original in targets:
        if reverse_one is None:
            reversal=reverse_journal(db,account_id,original.source_type,original.source_id,reversal_date=end,force=True,
                account_period_id=row.id,exact_original_move_id=original.id)
            if reversal is None or reversal.reversed_entry_id!=original.id:
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'原期间凭证未实际按原ID冲销'})
            reversal_id=reversal.id
        else:
            reversal_id=reverse_one(original,row)
        reversed_vouchers.append({'source_type':original.source_type,'original_id':original.id,'reversal_id':reversal_id})
    if is_period_closed(db,account_id,start):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'正式反月结后仍有有效原结转，已回滚'})
    return {'status':'reopened','period':period,'closed':False,'account_period_id':row.id,'reversed_vouchers':reversed_vouchers}
