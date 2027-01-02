"""Test-only impact declaration for probes that perform no physical writes."""
from commands.impact_contract import ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation


def _read_only_plan(cmd, db, scope):
    return ImpactPlan(
        type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
        no_financial_effect_reason="隔离测试探针仅观察门卫顺序或明确拒绝，不改变业务数据",
    )


def _no_write_observer(db, records, scope):
    return (), tuple(
        ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", record.get("table") or "",
                        detail="read-only test probe attempted a physical write")
        for record in records
    )


READ_ONLY_PROBE_IMPACT = ImpactDecl(_read_only_plan, lambda cmd, db, result, scope: (), _no_write_observer)
