"""写入提交前检查的命令层接线：读 L4 快照、调用规则入口、失败留痕并注册到 uow。

分层：uow 在底层不能依赖 services/rules/crud；这里由命令层组合各下层能力，
导入本模块即完成注册（commands/base.py 导入，dispatch 与 API 进程均生效）。
"""
from crud.base import log_op
import uow
from commands.pre_commit_snapshot import read_affected_l4_snapshot
from rules.runtime_checks import enforce_pre_commit
from services.pre_commit_checks import build_affected, has_affected_objects


def _guard(db, touched) -> None:
    from commands.impact_runtime import validate_impact_frames
    validate_impact_frames(db)
    if not touched:
        return
    affected = build_affected(db, touched)
    if not has_affected_objects(affected):
        return
    snapshot = read_affected_l4_snapshot(db, affected)
    enforce_pre_commit(db, affected, snapshot=snapshot)


def _record_rejection(db, error) -> None:
    audit = db.info.get("audit") or {}
    account_id = audit.get("account_id")
    operator = audit.get("operator")
    if not account_id or not operator:
        return
    details = str(error.data.get("details") or error.message)
    scope = error.data.get("affected_scope") or {}
    scope_text = "，".join(
        f"{key}={value}"
        for key, value in scope.items()
        if key != "account_id" and value
    )
    if len(scope_text) > 1000:
        scope_text = scope_text[:1000] + "…"
    log_op(
        db, int(account_id), "failed", "pre_commit_check", 0,
        f"写入提交前检查被拒绝：{error.code.value}；{details}；受影响范围：{scope_text}",
        operator=operator,
    )
    uow.commit_audit_side_record(db)


uow.register_commit_guard(_guard, _record_rejection)
