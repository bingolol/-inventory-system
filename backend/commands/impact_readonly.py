"""Explicitly unsupported direct writes must remain objectively write-free."""
from commands.impact_contract import ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation


def _resolve(cmd, db, scope):
    return ImpactPlan(type(cmd).__name__, scope, ImpactKind.READ_ONLY, frozenset(), (),
                      no_financial_effect_reason="该入口不是正式业务写路径；只允许明确拒绝，不得改变任何事实或留下伪成功")


def _observe(db, records, scope):
    return (), tuple(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT", row.get("table") or "",
                                    detail="disabled mutation attempted physical write") for row in records)


READONLY_MUTATION_IMPACT = ImpactDecl(_resolve, lambda cmd, db, result, scope: (), _observe)
