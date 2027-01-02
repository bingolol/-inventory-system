"""写入提交前检查的命令层接线：读 L4 快照、调用规则入口、失败留痕并注册到 uow。

分层：uow 在底层不能依赖 services/rules/crud；这里由命令层组合各下层能力，
导入本模块即完成注册（commands/base.py 导入，dispatch 与 API 进程均生效）。
"""
from typing import Optional
from sqlalchemy.orm import Session
from services.pre_commit_checks import TOUCHED_KEY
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


def run_pre_commit_checks(db: Session, snapshot: Optional[dict] = None) -> Optional[dict]:
    """读取受影响范围并交给规则入口；无写入对象则跳过。

    正常提交路径由命令层接线（commands/pre_commit_guard.py）读取 L4 快照后调用；
    直接调用时缺快照会由规则入口报违规（不静默放行）。
    """

    touched = db.info.get(TOUCHED_KEY)
    if not touched:
        return None
    affected = build_affected(db, touched)
    if not has_affected_objects(affected):
        return None
    enforce_pre_commit(db, affected, snapshot=snapshot)
    return affected
