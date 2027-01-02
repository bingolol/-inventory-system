"""会计期间状态：月结/关账判断与期间状态维护的唯一入口。"""
from datetime import date, datetime
from typing import Iterable, List, Optional, Set, Tuple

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
    from services.general_ledger_identity import get_existing_ledger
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
    end_exclusive: Optional[date],
    source_type: str = EntityType.PERIOD_CLOSE.value,
) -> List[AccountMove]:
    """期间 [start, end_exclusive) 内仍生效（未被反向凭证冲红）的正向结转凭证；None 表示不设上界。"""
    query = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.state == "posted",
        AccountMove.is_reversal == False,
        AccountMove.date_l1 >= start,
    )
    if end_exclusive is not None:
        query = query.filter(AccountMove.date_l1 < end_exclusive)
    moves = query.all()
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

    # Use the same exact-period authority as close/reopen. Selecting an
    # arbitrary covering row could allow posting into overlapping historical
    # periods, even if a different covering row is actually closed.
    period = get_period_row(db, ledger.id, period_label(value))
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


def later_closed_dependencies(db: Session, ledger_id: int, period: str) -> list[dict]:
    """Real later closure witnesses, not a calendar guess or the latest voucher number.

    Closing an empty month still leaves a control row. Legacy books may have
    only an effective close voucher. Both are downstream of earlier results,
    including across years; a posted reversal removes only its own original.
    """
    start, end = period_bounds(period)
    rows = db.query(AccountPeriod).filter(
        AccountPeriod.ledger_id == ledger_id,
        AccountPeriod.date_start > end,
    ).populate_existing().order_by(AccountPeriod.date_start, AccountPeriod.id).all()
    dependencies = [
        {"kind": "period_state", "period": period_label(row.date_start),
         "account_period_id": row.id, "date_start": row.date_start.isoformat(),
         "date_end": row.date_end.isoformat(), "state": row.state,
         "cost_closed": row.cost_closed, "profit_closed": row.profit_closed}
        for row in rows
        if (row.state or "").lower() in ("closed", "closing") or row.cost_closed or row.profit_closed
    ]
    for kind in (EntityType.PERIOD_CLOSE.value, EntityType.YEAR_CLOSE.value):
        moves = effective_close_moves(db, ledger_id, next_month_start(start), None, kind)
        dependencies.extend(
            {"kind": "voucher", "period": period_label(move.date_l1),
             "voucher_id": move.id, "source_type": move.source_type,
             "account_period_id": move.account_period_id, "date": move.date_l1.isoformat()}
            for move in sorted(moves, key=lambda move: (move.date_l1, move.id))
        )
    return sorted(dependencies, key=lambda item: (item["period"], item["kind"]))


def later_declaration_evidence(db: Session, account_id: int, period: str) -> list[dict]:
    """Saved later filing versions (or unknown scope); no change to any filing.

    Use tax period boundaries, never filing date or current active-version
    alone. Expose the actual references for formal review. A missing scope
    cannot establish that a saved record does not depend on this month.
    """
    from models_finance import VATDeclaration, SurchargeDeclaration, IncomeTaxDeclaration
    from models_tax_evidence import HistoricalTaxEvidence
    from utils.period import tax_period_bounds

    _, end = period_bounds(period)
    evidence = []
    for model in (VATDeclaration, IncomeTaxDeclaration):
        rows = db.query(model.id, model.period, model.period_end).filter(
            model.account_id == account_id, model.period_end > end).all()
        evidence.extend({"source": model.__tablename__, "id": identity,
                         "period": label, "period_end": day.isoformat()}
                        for identity, label, day in rows)
    for identity, label in db.query(SurchargeDeclaration.id, SurchargeDeclaration.period).filter(
            SurchargeDeclaration.account_id == account_id).all():
        bounds = tax_period_bounds(label)
        if bounds is None or bounds[1] > end:
            evidence.append({"source": SurchargeDeclaration.__tablename__, "id": identity,
                             "period": label, "period_end": bounds[1].isoformat() if bounds else None})
    for identity, start, day in db.query(HistoricalTaxEvidence.id, HistoricalTaxEvidence.period_start,
            HistoricalTaxEvidence.period_end).filter(
            HistoricalTaxEvidence.account_id == account_id,
            HistoricalTaxEvidence.record_type == "declaration",
            ((HistoricalTaxEvidence.period_end > end) | (HistoricalTaxEvidence.period_end.is_(None)))).all():
        evidence.append({"source": HistoricalTaxEvidence.__tablename__, "id": identity,
                         "period_start": start.isoformat() if start is not None else None,
                         "period_end": day.isoformat() if day is not None else None})
    return sorted(evidence, key=lambda item: (item["source"], item["id"]))


def read_close_originals(db,account_id,period,*,include_monthly_exemption=True):
    """Read exact unique effective originals, also for a read-only close replay."""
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


def assert_no_later_closed(db: Session, ledger_id: int, period: str) -> None:
    """Reject witnessed downstream closure; do not amend any downstream facts."""
    dependencies = later_closed_dependencies(db, ledger_id, period)
    if dependencies:
        labels = "、".join(sorted({item["period"] for item in dependencies}, reverse=True))
        raise BusinessError(code=ErrorCode.PERIOD_REOPEN_DEPENDENCY, data={
            "period": period, "later_closed_dependencies": dependencies,
            "details": f"{period} 的后续期间 {labels} 已有关闭状态或有效结转/年结，"
                       "请从最新期间向前按正式流程处理，不能直接重开前期。"})


def prepare_reopen_targets(db, account_id, period, *, include_monthly_exemption=True):
    """Shared eligibility for confirmation, impact planning and locked execution."""
    ledger, row, originals = read_close_originals(
        db, account_id, period, include_monthly_exemption=include_monthly_exemption)
    assert_no_later_closed(db, ledger.id, period)
    return ledger, row, originals


def force_review(db,account_id,period):
    """Read-only exact original period/posted original review for formal force."""
    base={'can_force':False,'reason_code':None,'reason':None,'period':period,
          'account_period_id':None,'original_move_ids':[],'original_moves':[],
          'later_closed_dependencies':[], 'later_declaration_evidence':[]}
    try:
        ledger=get_ledger(db,account_id)
        if ledger is None: return {**base,'reason_code':'ledger_missing','reason':'真实总账尚未核实'}
        row=get_period_row(db,ledger.id,period)
        base['account_period_id']=row.id if row else None
        start,_=period_bounds(period)
        if not is_period_closed(db,account_id,start):
            return {**base,'reason_code':'not_closed','reason':'未月结，请走正常月结'}
        base['later_declaration_evidence']=later_declaration_evidence(db,account_id,period)
        _ledger,_row,moves=read_close_originals(db,account_id,period,include_monthly_exemption=False)
        base['original_moves']=[{'id':move.id,'source_type':move.source_type,'date':move.date_l1.isoformat(),
                                 'amount':format(sum(line.debit_l2 for line in move.line_ids),'.2f')} for move in moves]
        base['original_move_ids']=[move.id for move in moves]
        assert_no_later_closed(db,ledger.id,period)
        if row is not None and row.state=='closing':
            return {**base,'reason_code':'state_unverified','reason':'期间状态待核，请先核对既有结账流程'}
        if declaration_evidence_in_period(db,account_id,period):
            return {**base,'reason_code':'filed_history','reason':'本期有关的原申报事实已保存，不能自动强制重开；请走正式反月结和订正流程'}
        if base['later_declaration_evidence']:
            return {**base,'reason_code':'later_filed_history','reason':'存在后续或属期待核的申报证据；不能强制自动重算，请正式反月结并核对订正影响'}
        return {**base,'can_force':True}
    except BusinessError as error:
        if error.code is ErrorCode.PERIOD_REOPEN_DEPENDENCY:
            base['later_closed_dependencies']=error.data['later_closed_dependencies']
        return {**base,'reason_code':error.code.value,'reason':error.data.get('details',error.message)}


def reopen_period(db: Session, account_id: int, period: str, *, include_monthly_exemption=True,
                  expected_move_ids=None,reverse_one=None) -> dict:
    """Open actual period and reverse each approved exact original in one outer dispatch."""
    ledger,prior,targets=prepare_reopen_targets(db,account_id,period,include_monthly_exemption=include_monthly_exemption)
    later_filing = later_declaration_evidence(db, account_id, period)
    if expected_move_ids is not None and sorted(expected_move_ids)!=sorted(move.id for move in targets):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'批准的原期间凭证集合已变化，禁止沿旧确认重开'})
    if reverse_one is None:
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={'details':'反月结必须通过正式命令逐张冲销已确认原券'})
    start,end=period_bounds(period)
    row=prior or AccountPeriod(ledger_id=ledger.id,name=period,date_start=start,date_end=end)
    if prior is None:db.add(row)
    row.state='open';row.cost_closed=False;row.profit_closed=False
    db.flush()
    reversed_vouchers=[]
    for original in targets:
        reversal_id=reverse_one(original,row)
        reversal=db.get(AccountMove,reversal_id) if type(reversal_id) is int else None
        if (reversal is None or reversal.ledger_id!=ledger.id or not reversal.is_reversal
                or reversal.state!='posted' or reversal.reversed_entry_id!=original.id
                or reversal.source_type!=original.source_type or reversal.source_id!=original.source_id
                or reversal.date_l1!=end):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'原期间凭证未实际按原ID冲销'})
        reversed_vouchers.append({'source_type':original.source_type,'original_id':original.id,'reversal_id':reversal_id})
    if is_period_closed(db,account_id,start):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={'details':'正式反月结后仍有有效原结转，已回滚'})
    return {'status':'reopened','period':period,'closed':False,'account_period_id':row.id,'reversed_vouchers':reversed_vouchers,
            'later_declaration_evidence':later_filing}
