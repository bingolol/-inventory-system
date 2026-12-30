"""Financial write scope declaration; no accounting formula or alternate dispatcher.

Draft additive seam for CommandContract. Runtime adapters must resolve scope from the
authenticated entry, and observations from persisted ORM/SQL effects, never caller JSON.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import Enum
import re
from typing import Any, Callable


class ImpactKind(str, Enum):
    POSTING = "posting"
    REVERSAL = "reversal"
    PERIOD_CONTROL = "period_control"
    EVIDENCE = "evidence"
    MASTER_DATA = "master_data"
    READ_ONLY = "read_only"
    AUXILIARY = "auxiliary"
    SOURCE_RECONSTRUCTION = "source_reconstruction"


class WriteRole(str, Enum):
    FACT = "fact"
    DERIVED = "derived"
    CONTROL = "control"
    EVIDENCE = "evidence"
    AUDIT = "audit"
    RECEIPT = "receipt"
    MASTER = "master"
    SETTLEMENT = "settlement"
    AUXILIARY = "auxiliary"
    RECONSTRUCTED = "reconstructed"


class Operation(str, Enum):
    INSERT = "insert"
    UPDATE = "update"
    DELETE = "delete"


@dataclass(frozen=True, order=True)
class RowRef:
    """Physical ORM table + persisted primary key; never a business-source vocabulary.

    Existing source_ref.SourceRef remains the single business reference type;
    the observed relationship adapter resolves it to a concrete scoped RowRef.
    """

    table: str
    id: int | str

    def __post_init__(self):
        # Only the pre-existing durable operation-attempt table has an opaque
        # UUID primary key. All financial/business row references remain exact
        # positive integers; no caller-provided string can impersonate them.
        if self.table in {"pending_no_invoice_attempts", "mcp_device_grants", "user_view_contexts", "deleted_ledger_identities", "business_pdf_originals"}:
            if not isinstance(self.id, str) or re.fullmatch(r"[0-9a-f]{32}", self.id) is None:
                raise ValueError("invalid opaque control reference")
        elif not self.table or type(self.id) is not int or self.id <= 0:
            raise ValueError("invalid row reference")


@dataclass(frozen=True)
class LedgerScope:
    """Adapter DTO; T1 supplies authenticated facts. This is not an authorizer."""

    account_id: int
    ledger_uid: str
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: str
    session_uid: str
    gl_ledger_id: int | None = None
    lifecycle_revision: int | None = None
    session_kind: str | None = None
    membership_generation: str | None = None
    parent_session_uid: str | None = None

    def __post_init__(self):
        if type(self.account_id) is not int or self.account_id <= 0:
            raise ValueError("invalid account scope")
        if self.session_kind not in ("browser", "mcp_device") or not self.membership_generation:
            raise ValueError("missing real session kind or membership generation")
        if self.session_kind == "mcp_device" and not self.parent_session_uid:
            raise ValueError("device must have its real parent authority")
        if type(self.lifecycle_revision) is not int or self.lifecycle_revision <= 0:
            raise ValueError("missing verified ledger lifecycle revision")
        if self.gl_ledger_id is not None and (type(self.gl_ledger_id) is not int or self.gl_ledger_id <= 0):
            raise ValueError("invalid GL owner identity")
        if any(
            not item
            for item in (
                self.ledger_uid,
                self.workspace_id,
                self.instance_id,
                self.restore_epoch,
                self.authenticated_user_id,
                self.session_uid,
            )
        ):
            raise ValueError("missing authenticated scope")


@dataclass(frozen=True)
class WorkspaceScope:
    """Real authenticated workspace administrator, not a fake ledger zero/first account."""
    workspace_id: str
    instance_id: str
    restore_epoch: str
    authenticated_user_id: str
    session_uid: str
    role: str

    def __post_init__(self):
        if not all((self.workspace_id, self.instance_id, self.restore_epoch,
                    self.authenticated_user_id, self.session_uid)) or self.role != "admin":
            raise ValueError("missing authenticated workspace administrator")


@dataclass(frozen=True)
class PeriodTransition:
    period: str
    before_state: str
    after_state: str

    def __post_init__(self):
        if len(self.period) != 7 or self.before_state == self.after_state:
            raise ValueError("invalid period transition")
        date.fromisoformat(self.period + "-01")


@dataclass(frozen=True)
class WritePermit:
    """One named effect, not a global whitelist.

    For known rows use exact references; for roots created during this command use
    named result slots; for child/derived rows require proven durable relations to
    those roots or already scoped source references. A count may be bounded when
    its cardinality is known from the original input. Roles/changed-field sets
    are assigned by the observation adapter, not reported by execution code.
    """

    name: str
    table: str
    operation: Operation
    role: WriteRole
    row_refs: frozenset[RowRef] = frozenset()
    relation_refs: frozenset[RowRef] = frozenset()
    result_slot: str | None = None
    # A physical row previously inserted by the same command may be updated
    # during draft→posted; the exact persisted slot is still the identity.
    row_slot: str | None = None
    relation_slots: tuple[str, ...] = ()
    fields: frozenset[str] = frozenset()
    expected_attrs: tuple[tuple[str, Any], ...] = ()
    min_count: int = 0
    max_count: int | None = None

    def __post_init__(self):
        if not self.name or not self.table or self.min_count < 0:
            raise ValueError("invalid write permit")
        if self.max_count is not None and self.max_count < self.min_count:
            raise ValueError("contradictory effect cardinality")
        if not (self.row_refs or self.relation_refs or self.result_slot or self.row_slot or self.relation_slots):
            raise ValueError("write permit needs exact identity or relationship evidence")
        if self.operation is Operation.UPDATE and not self.fields:
            raise ValueError("updates must declare the columns they are allowed to change")
        if len(dict(self.expected_attrs)) != len(self.expected_attrs):
            raise ValueError("duplicate expected factual attribute")
        if self.result_slot and self.operation is not Operation.INSERT:
            raise ValueError("new result slot only applies to inserts")
        if self.row_slot and self.operation is Operation.INSERT:
            raise ValueError("existing row slot only applies to observed mutations")


@dataclass(frozen=True)
class ImpactPlan:
    command_name: str
    scope: LedgerScope | WorkspaceScope
    kind: ImpactKind
    fact_dates: frozenset[date]
    permits: tuple[WritePermit, ...]
    result_slots: frozenset[str] = frozenset()
    children: frozenset[str] = frozenset()
    period_transition: PeriodTransition | None = None
    no_financial_effect_reason: str = ""
    proven_replay_refs: tuple[tuple[str, RowRef], ...] = ()
    absent_slots: frozenset[str] = frozenset()
    # Certain atomic parent operations must realize every declared required child.
    required_children: frozenset[str] = frozenset()
    required_child_counts: tuple[tuple[str, int], ...] = ()
    source_refs: frozenset[RowRef] = frozenset()
    required_child_sources: tuple[tuple[str, RowRef], ...] = ()
    required_child_source_slots: tuple[tuple[str, str], ...] = ()

    def __post_init__(self):
        if not self.required_children <= self.children:
            raise ValueError("required child must be declared")
        required_counts = dict(self.required_child_counts)
        if (len(required_counts) != len(self.required_child_counts)
                or not set(required_counts) <= self.children
                or any(type(count) is not int or count <= 0 for count in required_counts.values())):
            raise ValueError("invalid required actual child cardinality")
        if any(name not in self.children for name, ref in self.required_child_sources):
            raise ValueError("required child source must belong to a declared child")
        if len(set(self.required_child_sources)) != len(self.required_child_sources):
            raise ValueError("duplicate required child source")
        if (len(set(self.required_child_source_slots)) != len(self.required_child_source_slots)
                or any(name not in self.children or slot not in self.result_slots or slot in self.absent_slots
                       for name, slot in self.required_child_source_slots)):
            raise ValueError("required actual child source slot must name a real present parent result")
        explicit_sources = frozenset(ref for permit in self.permits for ref in (permit.row_refs | permit.relation_refs))
        explicit_sources |= frozenset(ref for _, ref in self.proven_replay_refs)
        explicit_sources |= frozenset(ref for _, ref in self.required_child_sources)
        if self.source_refs and not self.source_refs <= explicit_sources:
            raise ValueError("declared child source lacks actual plan relation or proven replay")
        if isinstance(self.scope, WorkspaceScope) and self.kind not in (ImpactKind.MASTER_DATA, ImpactKind.EVIDENCE, ImpactKind.READ_ONLY):
            raise ValueError("workspace authorization is not an authority for financial posting")
        if not self.command_name:
            raise ValueError("impact command name required")
        if self.kind in (ImpactKind.POSTING, ImpactKind.REVERSAL):
            if not self.fact_dates:
                raise ValueError("financial posting requires actual fact dates")
            if self.no_financial_effect_reason or self.period_transition:
                raise ValueError("posting cannot waive financial scope")
        elif self.kind is ImpactKind.AUXILIARY:
            if not self.fact_dates or not self.no_financial_effect_reason.strip() or self.period_transition or self.children:
                raise ValueError("auxiliary action requires its actual dates, explicit isolated non-company reason, and no child posting")
            if any(p.role not in (WriteRole.AUXILIARY, WriteRole.AUDIT, WriteRole.RECEIPT) for p in self.permits):
                raise ValueError("auxiliary action cannot permit company ledger effects")
            if any(p.role is WriteRole.AUXILIARY and p.table != "personal_transactions" for p in self.permits):
                raise ValueError("auxiliary role is only permitted on the explicitly isolated personal fact table")
        elif self.kind is ImpactKind.SOURCE_RECONSTRUCTION:
            if (self.command_name != "CreatePersonalAdvance" or not self.fact_dates or not self.source_refs
                    or not self.no_financial_effect_reason.strip() or self.period_transition or self.children):
                raise ValueError("only verified personal advance original reconstruction may use this scope")
            for p in self.permits:
                if p.role is WriteRole.AUDIT and p.table in {"audit_logs", "operation_logs"} and p.operation is Operation.INSERT:
                    continue
                if p.role is not WriteRole.RECONSTRUCTED:
                    raise ValueError("source reconstruction cannot post financial effects")
                if ((p.table == "personal_advances" and p.operation is Operation.INSERT)
                        or (p.table == "document_sequences" and p.operation in (Operation.INSERT, Operation.UPDATE))):
                    continue
                caches = {"purchase_orders": {"payment_status", "updated_at"}, "expenses": {"payment_status", "payment_id", "updated_at"}}
                if p.operation is Operation.UPDATE and p.table in caches and p.fields and p.fields <= caches[p.table] and p.row_refs:
                    continue
                raise ValueError("source reconstruction cannot change original vouchers, bank or source facts")
        elif self.kind is ImpactKind.PERIOD_CONTROL:
            if self.period_transition is None or self.fact_dates:
                raise ValueError("period control declares exactly one actual transition")
        else:
            if not self.no_financial_effect_reason.strip() or self.fact_dates or self.period_transition:
                raise ValueError("non-financial action needs an explicit reason, not posting dates")
            if any(p.role in (WriteRole.FACT, WriteRole.DERIVED, WriteRole.CONTROL, WriteRole.SETTLEMENT) for p in self.permits):
                raise ValueError("non-financial action cannot permit financial writes")
            if self.kind is not ImpactKind.MASTER_DATA and any(p.role is WriteRole.MASTER for p in self.permits):
                raise ValueError("master data effects require explicit master-data classification")
        if self.kind is not ImpactKind.AUXILIARY and any(p.role is WriteRole.AUXILIARY for p in self.permits):
            raise ValueError("auxiliary facts need their own isolated scope")
        if self.kind is not ImpactKind.SOURCE_RECONSTRUCTION and any(p.role is WriteRole.RECONSTRUCTED for p in self.permits):
            raise ValueError("reconstruction role requires explicit source reconstruction scope")
        if len({p.name for p in self.permits}) != len(self.permits):
            raise ValueError("duplicate write permit name")
        if self.kind is ImpactKind.READ_ONLY and self.permits:
            raise ValueError("read-only plans cannot permit writes")
        if not self.absent_slots <= self.result_slots:
            raise ValueError("unplanned absent result proof")
        if len(dict(self.proven_replay_refs)) != len(self.proven_replay_refs) or not set(dict(self.proven_replay_refs)) <= self.result_slots:
            raise ValueError("invalid prior result references")
        for permit in self.permits:
            slots = set(permit.relation_slots)
            if permit.result_slot:
                slots.add(permit.result_slot)
            if permit.row_slot:
                slots.add(permit.row_slot)
            if not slots <= self.result_slots:
                raise ValueError("unknown result slot")


@dataclass(frozen=True)
class ObservedWrite:
    """A fact resolved from an actually persisted effect in the active command frame."""

    table: str
    row: RowRef
    operation: Operation
    role: WriteRole
    scope: LedgerScope | WorkspaceScope | None
    fact_dates: frozenset[date] = frozenset()
    changed_fields: frozenset[str] = frozenset()
    related: frozenset[RowRef] = frozenset()
    period_transition: PeriodTransition | None = None
    attributes: tuple[tuple[str, Any], ...] = ()
    # True only if all before/after/parent/source facts were observed. Unknown is not
    # empty: direct SQL without a verified affected-row adapter must report False.
    complete: bool = True


@dataclass(frozen=True)
class ResultProof:
    """Readback from the same transaction, never trusted solely from handler output."""

    slot: str
    ref: RowRef
    scope: LedgerScope | WorkspaceScope
    exists: bool
    verified: bool = True


@dataclass(frozen=True)
class ImpactViolation:
    code: str
    table: str = ""
    row: RowRef | None = None
    detail: str = ""


@dataclass(frozen=True)
class ImpactDecl:
    """Opt-in additive member of the existing CommandContract, not a new registry.

    A resolver builds the plan from current validated facts. A result reader checks the
    durable original business result and successful audit/receipt references in this tx.
    Both receive the existing Session; neither starts/commits a transaction.
    """

    resolve: Callable[[Any, Any, LedgerScope], ImpactPlan]
    read_result: Callable[[Any, Any, Any, LedgerScope], tuple[ResultProof, ...]]
    observe: Callable[[Any, tuple[dict, ...], LedgerScope], tuple[tuple[ObservedWrite, ...], tuple[ImpactViolation, ...]]]
    # Read-only existence proof for a prior successful result before an approval
    # gate. Actual replay still runs only after the real authorized write lock.
    read_prior: Callable[[Any, Any, LedgerScope], bool] | None = None

    def __post_init__(self):
        if not callable(self.resolve) or not callable(self.read_result) or not callable(self.observe):
            raise ValueError("impact declaration requires callable plan, receipt, and observation resolvers")


def check_actual_impact(
    plan: ImpactPlan,
    writes: tuple[ObservedWrite, ...],
    results: tuple[ResultProof, ...],
    *,
    observed_children: frozenset[str] = frozenset(),
    replay: bool = False,
    observed_child_counts: tuple[tuple[str, int], ...] = (),
    observed_child_sources: tuple[tuple[str, RowRef], ...] = (),
) -> tuple[ImpactViolation, ...]:
    """Pure comparison. Production adapter must convert violations to existing pre_commit error.

    No financial arithmetic: these checks establish identity, coverage, effect roles and
    permitted dates. Independent accounting amount checks still use the existing engine.
    """
    failures: list[ImpactViolation] = []
    counts_actual = dict(observed_child_counts)
    if not replay:
        for name, expected in plan.required_child_counts:
            if counts_actual.get(name, 0) != expected:
                failures.append(ImpactViolation(
                    "CHILD_CARDINALITY", detail=f"{name}: expected {expected}, actual {counts_actual.get(name, 0)}"))
    elif counts_actual:
        failures.append(ImpactViolation("REPLAY_CHILD_WRITE", detail=",".join(sorted(counts_actual))))
    if not replay and not plan.required_children <= observed_children:
        failures.append(ImpactViolation("MISSING_REQUIRED_CHILD", detail=",".join(sorted(plan.required_children - observed_children))))
    if replay and observed_children and not counts_actual:
        failures.append(ImpactViolation("REPLAY_CHILD_WRITE", detail=",".join(sorted(observed_children))))
    if not observed_children <= plan.children:
        failures.append(ImpactViolation("UNDECLARED_CHILD", detail=",".join(sorted(observed_children - plan.children))))
    result_by_slot: dict[str, RowRef] = {}
    for result in results:
        if (
            result.slot in result_by_slot
            or result.slot not in plan.result_slots
            or result.scope != plan.scope
            or not result.verified
            or result.exists != (result.slot not in plan.absent_slots)
        ):
            failures.append(ImpactViolation("BAD_RESULT_REFERENCE", row=result.ref, detail=result.slot))
        else:
            result_by_slot[result.slot] = result.ref
    if result_by_slot.keys() != plan.result_slots:
        failures.append(ImpactViolation("MISSING_RESULT_REFERENCE"))
    if (plan.required_child_sources or plan.required_child_source_slots) and not replay:
        from collections import Counter
        required = Counter(plan.required_child_sources)
        named = {name for name, _ in plan.required_child_sources + plan.required_child_source_slots}
        for name, slot in plan.required_child_source_slots:
            ref = result_by_slot.get(slot)
            if ref is None:
                failures.append(ImpactViolation("CHILD_SOURCE_MISMATCH", detail=slot))
            else:
                required[(name, ref)] += 1
        actual = Counter((name, ref) for name, ref in observed_child_sources if name in named)
        if actual != required:
            failures.append(ImpactViolation("CHILD_SOURCE_MISMATCH"))
    if plan.proven_replay_refs and not replay:
        failures.append(ImpactViolation("REPLAY_EXPECTED"))
    if replay:
        for slot, expected in plan.proven_replay_refs:
            if result_by_slot.get(slot) != expected:
                failures.append(ImpactViolation("REPLAY_WRONG_ORIGINAL", row=expected, detail=slot))
    counts: dict[str, int] = {p.name: 0 for p in plan.permits}
    for write in writes:
        if not write.complete or write.scope is None or write.row.table != write.table:
            failures.append(ImpactViolation("UNOBSERVED_WRITE", write.table, write.row))
            continue
        if write.scope != plan.scope:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY", write.table, write.row))
            continue
        if replay and write.role not in (WriteRole.AUDIT, WriteRole.RECEIPT):
            failures.append(ImpactViolation("REPLAY_CHANGED_BUSINESS", write.table, write.row))
            continue
        if write.role in (WriteRole.FACT, WriteRole.DERIVED, WriteRole.SETTLEMENT, WriteRole.AUXILIARY, WriteRole.RECONSTRUCTED):
            if not write.fact_dates:
                failures.append(ImpactViolation("MISSING_ACTUAL_DATE", write.table, write.row))
                continue
            permitted = (
                all(day.strftime("%Y-%m") == plan.period_transition.period for day in write.fact_dates)
                if plan.period_transition
                else write.fact_dates <= plan.fact_dates
            )
            if not permitted:
                failures.append(ImpactViolation("UNPLANNED_ACTUAL_DATE", write.table, write.row))
                continue
        if write.role is WriteRole.CONTROL and (
            plan.period_transition is None or write.period_transition != plan.period_transition
        ):
            failures.append(ImpactViolation("UNPLANNED_PERIOD_TRANSITION", write.table, write.row))
            continue
        matches = []
        for permit in plan.permits:
            if (write.table, write.operation, write.role) != (permit.table, permit.operation, permit.role):
                continue
            if permit.fields and not write.changed_fields <= permit.fields:
                continue
            actual_attrs = dict(write.attributes)
            if any(key not in actual_attrs or actual_attrs[key] != value for key, value in permit.expected_attrs):
                continue
            if permit.row_refs and write.row not in permit.row_refs:
                continue
            if permit.result_slot and result_by_slot.get(permit.result_slot) != write.row:
                continue
            if permit.row_slot and result_by_slot.get(permit.row_slot) != write.row:
                continue
            needed = permit.relation_refs | frozenset(
                result_by_slot[slot] for slot in permit.relation_slots if slot in result_by_slot
            )
            if any(slot not in result_by_slot for slot in permit.relation_slots) or not needed <= write.related:
                continue
            matches.append(permit)
        if len(matches) != 1:
            failures.append(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", write.table, write.row))
        else:
            counts[matches[0].name] += 1
    if not replay:
        for permit in plan.permits:
            number = counts[permit.name]
            if number < permit.min_count or (permit.max_count is not None and number > permit.max_count):
                failures.append(ImpactViolation("EFFECT_CARDINALITY", permit.table, detail=permit.name))
    return tuple(failures)
