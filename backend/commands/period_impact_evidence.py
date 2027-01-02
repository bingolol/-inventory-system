"""Actual period-control evidence used by the central posting gate.

These read-only domain checks do not authorize commands, write facts, open a
transaction, or waive dates. They prove only the specific intermediate states
of formal month close/reopen within the current already-authorized frames.
"""
from commands.impact_contract import ImpactKind


def _month_close_ancestor(frame):
    ancestor = frame.parent
    while ancestor is not None:
        if type(ancestor.cmd).__name__ == "MonthEndClose" and type(ancestor.cmd).__module__ == "commands.month_end":
            return ancestor
        ancestor = ancestor.parent
    return None


def formal_year_close_intermediate(db, frame, day, frames):
    from models_finance import AccountPeriod
    from services.accounting_periods import effective_close_moves
    from utils.period import period_bounds
    ancestor = _month_close_ancestor(frame)
    if (ancestor is None or type(frame.cmd).__name__ != "PostMonthYearClose"
            or getattr(ancestor.cmd, "period", None) != day.strftime("%Y-%m") or frame.plan.scope != ancestor.plan.scope):
        return False
    period=day.strftime("%Y-%m")
    actual=db.query(AccountPeriod).filter_by(ledger_id=frame.plan.scope.gl_ledger_id,name=period).one_or_none()
    if actual is None or actual.state != "open" or actual.cost_closed or actual.profit_closed:
        return False
    preceding=[f for f in frames if f.finished and _month_close_ancestor(f) is ancestor and f.plan.scope==frame.plan.scope
               and type(f.cmd).__name__=="PostMonthProfitClose"]
    if len(preceding)!=1:return False
    voucher_ids={proof.ref.id for proof in preceding[0].result if proof.verified and proof.exists and proof.slot=="voucher" and proof.ref.table=="account_moves"}
    start,end=period_bounds(period)
    from datetime import timedelta
    effective=effective_close_moves(db,frame.plan.scope.gl_ledger_id,start,end+timedelta(days=1))
    return len(voucher_ids)==1 and {m.id for m in effective}==voucher_ids


def formal_reopen_intermediate(db,frame,day):
    from models_finance import AccountMove,AccountPeriod
    from operation_result import EntityType
    parent=frame.parent
    if (parent is None or type(frame.cmd).__name__!="ReverseMonthEndVoucher" or type(parent.cmd).__name__ not in ("ReopenPeriod","ReopenPeriodForRecalculation")
            or parent.plan.scope!=frame.plan.scope or parent.plan.kind is not ImpactKind.PERIOD_CONTROL):return False
    period=day.strftime("%Y-%m");transition=parent.plan.period_transition
    if transition is None or (transition.period,transition.before_state,transition.after_state)!=(period,"closed","open"):
        return False
    actual=db.query(AccountPeriod).filter_by(ledger_id=frame.plan.scope.gl_ledger_id,name=period).one_or_none()
    if actual is None or actual.state!="open" or actual.cost_closed or actual.profit_closed:return False
    refs=frame.plan.source_refs
    if len(refs)!=1:return False
    original=next(iter(refs))
    if original.table!="account_moves" or ("ReverseMonthEndVoucher",original) not in parent.plan.required_child_sources:return False
    move=db.get(AccountMove,original.id)
    return bool(move and move.ledger_id==frame.plan.scope.gl_ledger_id and move.state=="posted" and not move.is_reversal and move.date_l1==day
                and move.source_type in (EntityType.PERIOD_CLOSE.value,EntityType.YEAR_CLOSE.value,EntityType.VAT_EXEMPTION.value))

def closed_by_later_formal_sibling(frame,day,frames):
    ancestor=_month_close_ancestor(frame)
    if ancestor is None or day not in frame.open_dates_at_entry or ancestor.plan.scope!=frame.plan.scope:
        return False
    period=day.strftime("%Y-%m")
    if getattr(ancestor.cmd,"period",None)!=period:return False
    order=frames.index(frame)
    matches=[f for f in frames[order+1:] if f.finished and f.parent is ancestor and f.plan.scope==frame.plan.scope
             and type(f.cmd).__name__=="CloseOpenPeriod" and f.plan.kind is ImpactKind.PERIOD_CONTROL
             and f.plan.period_transition is not None and f.plan.period_transition.period==period
             and f.plan.period_transition.before_state=="open" and f.plan.period_transition.after_state=="closed"]
    return len(matches)==1
