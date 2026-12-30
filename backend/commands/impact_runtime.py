"""Actual source and effect gate for the shared authorized dispatcher and outer UoW."""
from dataclasses import dataclass, field
from copy import deepcopy
from typing import Any

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope, WorkspaceScope,
    ResultProof, check_actual_impact,
)
from domain.pre_commit_scope import IMPACT_ENVELOPE_KEY, IMPACT_FRAME_KEY, IMPACT_RECORDS_KEY, IMPACT_FRAMES_KEY
from errors import BusinessError, ErrorCode



@dataclass(eq=False)
class ImpactFrame:
    cmd: Any
    declaration: ImpactDecl
    plan: ImpactPlan
    parent: "ImpactFrame | None"
    transaction: Any
    in_batch: bool = False
    result: tuple[ResultProof, ...] = ()
    returned: Any = None
    children: set[str] = field(default_factory=set)
    replay: bool = False
    finished: bool = False
    approval_granted: bool = False
    open_dates_at_entry: frozenset = frozenset()


def _normalize_scope(authorized) -> LedgerScope:
    return LedgerScope(
        account_id=authorized.account_id,
        ledger_uid=str(authorized.ledger_uid) if authorized.ledger_uid is not None else "",
        workspace_id=str(authorized.workspace_id) if authorized.workspace_id is not None else "",
        instance_id=str(authorized.instance_id) if authorized.instance_id is not None else "",
        restore_epoch=str(authorized.restore_epoch) if authorized.restore_epoch is not None else "",
        authenticated_user_id=str(authorized.authenticated_user_id) if authorized.authenticated_user_id is not None else "",
        session_uid=str(authorized.session_uid) if authorized.session_uid is not None else "",
        gl_ledger_id=authorized.gl_ledger_id,
        lifecycle_revision=authorized.lifecycle_revision,
        session_kind=authorized.session_kind,
        membership_generation=authorized.membership_generation,
        parent_session_uid=authorized.parent_session_uid,
    )



def actual_auth_scope(db, account_id, *, write=True) -> LedgerScope:
    """Only consume the T1 server-authenticated scope, never caller identity."""
    from ledger_identity import require_authorized_ledger
    return _normalize_scope(require_authorized_ledger(db, account_id=account_id, authority=None, write=write))


def actual_workspace_scope(db, *, write=True):
    from ledger_authority import require_authorized_workspace
    a = require_authorized_workspace(db, write=write, admin_only=True)
    return WorkspaceScope(a.workspace_id, a.instance_id, a.restore_epoch,
                          str(a.authenticated_user_id), a.session_uid, a.role)


def _scope_for_command(db, cmd, *, write=True):
    from commands.account_commands import CreateAccount
    if type(cmd) is CreateAccount:
        return actual_workspace_scope(db, write=write)
    from commands.account_authority_commands import SetAccountLifecycle, RetireEmptyAccount
    if type(cmd) in (SetAccountLifecycle, RetireEmptyAccount):
        from ledger_authority import require_account_admin
        return _normalize_scope(require_account_admin(db, account_id=cmd.account_id, write=write))
    return actual_auth_scope(db, cmd.account_id, write=write)


def _scope_account(scope):
    return scope.account_id if isinstance(scope, LedgerScope) else None


def verify_gl_ownership(db, scope: LedgerScope, ledger_id):
    """Pass the real freshly authorized T1 object, not a self-asserted DTO."""
    from ledger_identity import require_authorized_ledger, require_gl_ledger_owner
    authority = require_authorized_ledger(db, account_id=scope.account_id, authority=None, write=True)
    if _normalize_scope(authority) != scope or ledger_id != scope.gl_ledger_id or ledger_id is None:
        raise _impact_error((ImpactViolation("WRONG_LEDGER_OR_IDENTITY"),), scope.account_id)
    return require_gl_ledger_owner(db, authority, ledger_id)

def _impact_error(failures, account_id):
    return BusinessError(
        ErrorCode.RULE_VIOLATION,
        data={
            "details": "命令实际影响与已验证契约不一致，整笔回滚。",
            "stage": "pre_commit",
            "affected_scope": {"account_id": account_id} if account_id else {"workspace_admin": True},
            "violations": [
                {"rule_id": error.code, "rule_name": "业务实际影响核验", "severity": "error",
                 "message": error.code, "field": error.table,
                 "detail": error.detail, "fix_hint": "核对授权、原单、会计期间及实际关联后再提交"}
                for error in failures
            ],
        },
    )


def reject_unregistered_child(db, cmd):
    if db.info.get(IMPACT_FRAME_KEY) is not None or db.info.get(IMPACT_ENVELOPE_KEY) is not None:
        raise _impact_error((ImpactViolation("UNDECLARED_CHILD", detail=type(cmd).__name__),), cmd.account_id)


def confirm_replay_probe(db, cmd, contract) -> bool:
    """No DML in pre-approval probing. Idempotent approved commands must declare a read adapter."""
    scope = _scope_for_command(db, cmd, write=False)
    if contract.idempotency is None:
        return False
    prior = contract.impact.read_prior
    if prior is None:
        raise _impact_error((ImpactViolation("UNVERIFIED_REPLAY_BEFORE_APPROVAL"),), cmd.account_id)
    return prior(cmd, db, scope)


def _month_close_ancestor(frame):
    ancestor = frame.parent
    while ancestor is not None:
        if type(ancestor.cmd).__name__ == "MonthEndClose" and type(ancestor.cmd).__module__ == "commands.month_end":
            return ancestor
        ancestor = ancestor.parent
    return None


def _formal_year_close_intermediate(db, frame, day, frames):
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


def _formal_reopen_intermediate(db,frame,day):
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

def command_frame_open_day(db,cmd,value):
    """Only the active actual child may use its already-recorded locked proof."""
    from policy.business_date import as_business_date
    frame=db.info.get(IMPACT_FRAME_KEY)
    return bool(frame is not None and type(frame.cmd) is type(cmd) and frame.cmd==cmd and as_business_date(value) in frame.open_dates_at_entry)


def _closed_by_later_formal_sibling(frame,day,frames):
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

def prepare_impact_frame(db, cmd, declaration: ImpactDecl, *, nested: bool) -> ImpactFrame:
    """Open only after real T1 authorized write lock, before replay or financial DML."""
    parent = db.info.get(IMPACT_FRAME_KEY)
    in_batch = db.info.get(IMPACT_ENVELOPE_KEY) is not None
    from commands.account_authority_commands import SetAccountLifecycle, RetireEmptyAccount
    if type(cmd) in (SetAccountLifecycle, RetireEmptyAccount) and (parent is not None or nested or in_batch):
        raise _impact_error((ImpactViolation("UNDECLARED_PARENT"),), cmd.account_id)
    if nested and parent is None and not in_batch:
        raise _impact_error((ImpactViolation("UNDECLARED_PARENT"),), cmd.account_id)
    if parent is not None:
        if type(cmd).__name__ not in parent.plan.children:
            raise _impact_error((ImpactViolation("UNDECLARED_CHILD"),), cmd.account_id)
        # Parent dirty rows must flush before changing attribution.
        db.flush()
        parent.children.add(type(cmd).__name__)
    scope = _scope_for_command(db, cmd)
    if parent is not None and scope != parent.plan.scope:
        raise _impact_error((ImpactViolation("WRONG_LEDGER_OR_IDENTITY"),), _scope_account(scope))
    plan = declaration.resolve(cmd, db, scope)
    if plan.scope != scope or plan.command_name != type(cmd).__name__:
        raise _impact_error((ImpactViolation("INVALID_IMPACT_PLAN"),), cmd.account_id)
    frame = ImpactFrame(deepcopy(cmd), declaration, plan, parent,
                        db.get_nested_transaction() or db.get_transaction(), in_batch)
    if plan.kind in (ImpactKind.POSTING,ImpactKind.REVERSAL):
        from services.accounting_periods import is_period_closed
        prior_frames=tuple(db.info.get(IMPACT_FRAMES_KEY,()))
        frame.open_dates_at_entry=frozenset(day for day in plan.fact_dates if not is_period_closed(db,scope.account_id,day)
            or _formal_year_close_intermediate(db,frame,day,prior_frames)
            or _formal_reopen_intermediate(db,frame,day))
    db.info.setdefault(IMPACT_FRAMES_KEY, []).append(frame)
    db.info[IMPACT_FRAME_KEY] = frame
    return frame


def finish_impact_frame(db, frame: ImpactFrame, result, *, replay=False):
    # Result and audit rows must be actual rows in the common transaction before
    # changing attribution and before the outer guard independently reads them.
    db.flush()
    frame.result = frame.declaration.read_result(frame.cmd, db, result, frame.plan.scope)
    frame.returned = deepcopy(result)
    frame.replay = replay or bool(frame.plan.proven_replay_refs)
    frame.finished = True
    # Keep the root attribution through the final UoW flush; a child alone
    # restores its parent before subsequent enclosing writes.
    if frame.parent is not None:
        db.info[IMPACT_FRAME_KEY] = frame.parent
    elif frame.in_batch:
        db.info.pop(IMPACT_FRAME_KEY, None)


def validate_impact_frames(db):
    """Called by the existing outer pre-commit guard even if legacy touched is empty."""
    frames = tuple(db.info.get(IMPACT_FRAMES_KEY, ()))
    records = tuple(db.info.get(IMPACT_RECORDS_KEY, ()))
    _validate_actual_frames(db, frames, records)


def validate_preview_impact_frames(db, actual_savepoint):
    """Validate only true frames created in this actual preview savepoint, before rollback.

    An enclosing parent can still be preparing, but any actual record written
    into this savepoint without a matching completed child fails closed.
    """
    if actual_savepoint is None or db.get_nested_transaction() is not actual_savepoint:
        raise _impact_error((ImpactViolation("INVALID_PREVIEW_TRANSACTION"),), None)
    def belongs(transaction):
        while transaction is not None:
            if transaction is actual_savepoint:
                return True
            transaction = transaction.parent
        return False
    db.flush()
    frames = tuple(f for f in db.info.get(IMPACT_FRAMES_KEY, ()) if belongs(f.transaction))
    records = tuple(r for r in db.info.get(IMPACT_RECORDS_KEY, ()) if belongs(r.get("transaction")))
    _validate_actual_frames(db, frames, records)


def _validate_actual_frames(db, frames, records):
    from services.accounting_periods import is_period_closed
    unframed = tuple(record for record in records if record.get("frame") not in frames)
    if unframed:
        # This is a real write observed between any declared batch children,
        # never presumed safe because the legacy touched set was empty.
        account_id = _scope_account(frames[0].plan.scope) if frames else None
        raise _impact_error((ImpactViolation("UNDECLARED_BATCH_EFFECT"),), account_id)
    if not frames:
        return
    for frame in frames:
        if not frame.finished:
            raise _impact_error((ImpactViolation("INCOMPLETE_IMPACT_FRAME"),), _scope_account(frame.plan.scope))
        from commands.account_authority_commands import SetAccountLifecycle, RetireEmptyAccount, recheck_lifecycle_transition, recheck_account_retirement
        if type(frame.cmd) in (SetAccountLifecycle, RetireEmptyAccount):
            if frame.parent is not None or frame.in_batch or any(child.parent is frame for child in frames):
                raise _impact_error((ImpactViolation("UNDECLARED_PARENT"),), _scope_account(frame.plan.scope))
            callback = recheck_lifecycle_transition if type(frame.cmd) is SetAccountLifecycle else recheck_account_retirement
            current = callback(db, frame.cmd, frame.plan.scope, frame.returned)
        else:
            current = _scope_for_command(db, frame.cmd)
        if current != frame.plan.scope:
            raise _impact_error((ImpactViolation("WRONG_LEDGER_OR_IDENTITY"),), _scope_account(frame.plan.scope))
        actual_records = tuple(record for record in records if record.get("frame") is frame)
        writes, adapter_errors = frame.declaration.observe(db, actual_records, current)
        # Independent actual-date gate: even if the front validation were removed,
        # a closed period cannot be posted into. A proven read-only replay is exempt.
        period_errors = []
        if not frame.replay and frame.plan.kind in (ImpactKind.POSTING, ImpactKind.REVERSAL):
            actual_dates = frozenset(day for write in writes for day in write.fact_dates)
            for day in actual_dates:
                if day not in frame.open_dates_at_entry or (is_period_closed(db, current.account_id, day) and not _closed_by_later_formal_sibling(frame,day,frames)):
                    period_errors.append(ImpactViolation("CLOSED_ACTUAL_PERIOD", detail=day.isoformat()))
        final_results = frame.declaration.read_result(frame.cmd, db, frame.returned, current)
        from collections import Counter
        # The immutable active frame collection is authority, not the handler's
        # set of names (which would collapse two successful same-name children).
        child_counts = Counter(child.plan.command_name for child in frames
                               if child.parent is frame and child.finished)
        failures = (*adapter_errors, *period_errors, *check_actual_impact(
            frame.plan, writes, final_results, observed_children=frozenset(child_counts), replay=frame.replay,
            observed_child_counts=tuple(sorted(child_counts.items())),
            observed_child_sources=tuple((child.plan.command_name, ref) for child in frames
                                        if child.parent is frame and child.finished for ref in child.plan.source_refs),
        ))
        if failures:
            raise _impact_error(failures, _scope_account(current))
