"""Actual source and effect gate for the shared authorized dispatcher and outer UoW."""
from dataclasses import dataclass, field
from copy import deepcopy
from datetime import date
from typing import Any

from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, LedgerScope,
    ResultProof, RowRef, check_actual_impact,
)
from domain.pre_commit_scope import IMPACT_ENVELOPE_KEY, IMPACT_FRAME_KEY, IMPACT_RECORDS_KEY, IMPACT_FRAMES_KEY
from domain.workspace_scope import ImpactContractError
from errors import BusinessError, ErrorCode
from ledger_authority import actual_auth_scope, actual_workspace_scope, normalize_ledger_scope
from commands.period_impact_evidence import (
    formal_year_close_intermediate, formal_reopen_intermediate, closed_by_later_formal_sibling,
)



@dataclass(eq=False)
class ImpactFrame:
    cmd: Any
    # Original invocation identity; cmd above remains the independent factual snapshot.
    dispatch_cmd: Any = field(repr=False)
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


def _scope_for_command(db, cmd, *, write=True):
    from commands.account_commands import CreateAccount
    if type(cmd) is CreateAccount:
        return actual_workspace_scope(db, write=write)
    from commands.account_authority_commands import SetAccountLifecycle, RetireEmptyAccount
    if type(cmd) in (SetAccountLifecycle, RetireEmptyAccount):
        from ledger_authority import require_account_admin
        return normalize_ledger_scope(require_account_admin(db, account_id=cmd.account_id, write=write))
    return actual_auth_scope(db, cmd.account_id, write=write)


def _scope_account(scope):
    return scope.account_id if isinstance(scope, LedgerScope) else None


def verify_gl_ownership(db, scope: LedgerScope, ledger_id, *, preconfirmation=False):
    """Pass the real freshly authorized T1 object, not a self-asserted DTO.

    A confirmation preview must revalidate write intent and permanent GL ownership
    without taking BEGIN IMMEDIATE: the durable pending card uses a separate
    SQLite connection. Formal plan/observation/execution use the default locked
    check, and dispatch re-authorizes under the write lock after approval.
    """
    from ledger_authority import require_authorized_ledger, require_gl_ledger_owner
    authority = require_authorized_ledger(db, account_id=scope.account_id, authority=None,
                                          write=not preconfirmation,
                                          check_write_intent=preconfirmation)
    if normalize_ledger_scope(authority) != scope or ledger_id != scope.gl_ledger_id or ledger_id is None:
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


def confirm_replay_probe(db, cmd, contract) -> bool:
    """No DML in pre-approval probing. Idempotent approved commands must declare a read adapter."""
    scope = _scope_for_command(db, cmd, write=False)
    if contract.idempotency is None:
        return False
    prior = contract.impact.read_prior
    if prior is None:
        raise _impact_error((ImpactViolation("UNVERIFIED_REPLAY_BEFORE_APPROVAL"),), cmd.account_id)
    return prior(cmd, db, scope)


def resolved_plan_fact_dates(cmd, db):
    """Date declaration for a command whose *entire* resolved plan must be open.

    Use only for commands that reach the date gate after their exact authorized
    and locked impact plan was resolved. Do not borrow a parent/sibling frame,
    re-resolve business facts, or fall back to dates supplied by the caller.
    """
    frame = db.info.get(IMPACT_FRAME_KEY)
    if (frame is None or frame.finished or frame.dispatch_cmd is not cmd
            or type(frame.cmd) is not type(cmd) or frame.cmd != cmd or frame.plan.command_name != type(cmd).__name__
            or frame.plan.kind not in (ImpactKind.POSTING, ImpactKind.REVERSAL)
            or not frame.plan.fact_dates
            or any(type(day) is not date for day in frame.plan.fact_dates)):
        raise _impact_error((ImpactViolation("INVALID_IMPACT_PLAN"),), cmd.account_id)
    return tuple(sorted(frame.plan.fact_dates))


def command_frame_open_day(db,cmd,value):
    """Only the active actual child may use its already-recorded locked proof."""
    from policy.business_date import as_business_date
    frame=db.info.get(IMPACT_FRAME_KEY)
    return bool(frame is not None and type(frame.cmd) is type(cmd) and frame.cmd==cmd and as_business_date(value) in frame.open_dates_at_entry)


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
    frame = ImpactFrame(deepcopy(cmd), cmd, declaration, plan, parent,
                        db.get_nested_transaction() or db.get_transaction(), in_batch)
    if plan.kind in (ImpactKind.POSTING,ImpactKind.REVERSAL):
        from services.accounting_periods import is_period_closed
        prior_frames=tuple(db.info.get(IMPACT_FRAMES_KEY,()))
        frame.open_dates_at_entry=frozenset(day for day in plan.fact_dates if not is_period_closed(db,scope.account_id,day)
            or formal_year_close_intermediate(db,frame,day,prior_frames)
            or formal_reopen_intermediate(db,frame,day))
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


def unverified_observation_violations(records):
    """Every adapter requires a real, identified physical row; never infer or discard one."""
    failures = []
    for record in records:
        table = record["table"] if isinstance(record.get("table"), str) else ""
        try:
            RowRef(table, record.get("row_id"))
            identity_verified = True
        except ImpactContractError:
            identity_verified = False
        if (not identity_verified or record.get("operation") not in ("insert", "update", "delete")
                or not isinstance(record.get("before"), dict) or not isinstance(record.get("after"), dict)
                or "changed_fields" not in record):
            failures.append(ImpactViolation("UNOBSERVED_WRITE", table,
                detail=record.get("reason") or "physical_row_evidence_incomplete"))
    return tuple(failures)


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
        unverified = unverified_observation_violations(actual_records)
        if unverified:
            raise _impact_error(unverified, _scope_account(current))
        writes, adapter_errors = frame.declaration.observe(db, actual_records, current)
        # Independent actual-date gate: even if the front validation were removed,
        # a closed period cannot be posted into. A proven read-only replay is exempt.
        period_errors = []
        if not frame.replay and frame.plan.kind in (ImpactKind.POSTING, ImpactKind.REVERSAL):
            actual_dates = frozenset(day for write in writes for day in write.fact_dates)
            for day in actual_dates:
                if day not in frame.open_dates_at_entry or (is_period_closed(db, current.account_id, day) and not closed_by_later_formal_sibling(frame,day,frames)):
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
