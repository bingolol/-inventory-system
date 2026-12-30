"""审计日志 — SQLAlchemy 事件监听器自动记录实体变更。

设计：
  - after_insert / before_delete：直接捕获当前状态
  - before_update / before_flush 配合：在 flush 前从 DB 查旧值，在 update 时写入审计
  - 审计上下文（account_id, operator）通过 session.info 传递

注意：
  在 flush 阶段（after_insert / after_flush / before_delete）不能使用 session.add()，
  否则触发 SAWarning: "Usage of the 'Session.add()' operation is not currently
  supported within the execution stage of the flush process"。
  解决方案：通过事件回调中的 connection 参数直接执行 INSERT。
"""
import json
from datetime import datetime, date
from decimal import Decimal
from threading import Lock
from sqlalchemy import event, insert, inspect
from sqlalchemy.orm import Session
from errors import BusinessError, ErrorCode
from models import (
    AuditLog, SaleOrder, PurchaseOrder, Product, Expense, Invoice, FixedAsset,
    Account, Payment, Receipt,
)

# 受审计的实体列表
_AUDIT_ENTITIES = [
    SaleOrder, PurchaseOrder, Product, Expense, Invoice, FixedAsset,
    Account, Payment, Receipt,
]


def _snapshot(connection, obj) -> dict:
    """Actual DB row on the same physical transaction, not the cached ORM object."""
    from domain.pre_commit_scope import mapped_row_values
    state = inspect(obj)
    actual = mapped_row_values(connection, state, state.mapper.column_attrs.keys())
    if actual is None:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR, data={
            "details": "审计对象的实际数据库原行无法核实，禁止缺少变更前后快照"})
    d = {}
    for key, v in actual.items():
        if isinstance(v, (datetime, date)):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = float(v)
        elif v is not None and not isinstance(v, (int, float, str, bool, list, dict)):
            v = str(v)
        d[key] = v
    return d


def _ctx(db) -> dict:
    c = db.info.get("audit", {})
    return {"account_id": c.get("account_id"), "operator": c.get("operator")}


def _write_via_conn(connection, db, action, entity_type, entity_id, before=None, after=None):
    """通过 connection 直接 INSERT 审计日志，避免 flush 阶段 session.add() 警告。"""
    ctx = _ctx(db)
    changed = [k for k in (before or {}) if before.get(k) != (after or {}).get(k)] if before and after else None
    account_id = ctx["account_id"] or (after or before or {}).get("account_id")
    if entity_type == "accounts" and action == "create":
        account_id = entity_id  # actual new identity instead of fake prior account
    from domain.pre_commit_scope import begin_core_audit, complete_core_audit
    observed = begin_core_audit(db, account_id=account_id, entity_type=entity_type,
                                entity_id=entity_id, action=action)
    result = connection.execute(insert(AuditLog.__table__).values(
        account_id=account_id,
        operator=ctx["operator"],
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_data=json.dumps(before, ensure_ascii=False) if before else None,
        after_data=json.dumps(after, ensure_ascii=False) if after else None,
        changed_fields=json.dumps(changed, ensure_ascii=False) if changed else None,
        created_at=datetime.now(),
    ))
    if observed:
        complete_core_audit(db, result.inserted_primary_key[0])


# ── 公共入口 ───────────────────────────────────────────────

def set_audit_context(db: Session, account_id: int = None, operator: str = None):
    """请求入口调用：设置审计上下文。

    operator 缺值即拒：审计快照记一个猜出来的操作人（旧默认 'system'），
    事后就分不清是谁做的（#243）。走 dispatch 的写入由 Command 带上操作人。
    """
    if not operator:
        raise BusinessError(code=ErrorCode.OPERATOR_NOT_IDENTIFIED)
    db.info.setdefault("audit", {}).update(account_id=account_id, operator=operator)


_registration_lock = Lock()
_listeners_registered = False


def register_listeners():
    """One process-wide registration for both HTTP and MCP startup/restart."""
    global _listeners_registered
    with _registration_lock:
        if _listeners_registered:
            return
        _register_listeners_once()
        _listeners_registered = True


def _register_listeners_once():
    for model in _AUDIT_ENTITIES:
        tbl = model.__tablename__

        @event.listens_for(model, 'after_insert')
        def on_insert(mapper, connection, target, _m=model, _t=tbl):
            db = Session.object_session(target)
            if db is None: return
            _write_via_conn(connection, db, "create", _t, target.id, after=_snapshot(connection, target))

        @event.listens_for(model, 'before_delete')
        def on_delete(mapper, connection, target, _m=model, _t=tbl):
            db = Session.object_session(target)
            if db is None: return
            _write_via_conn(connection, db, "delete", _t, target.id, before=_snapshot(connection, target))

    # before_update：在 UPDATE SQL 执行前触发，此时 DB 仍是旧值
    # 我们结合 before_flush 捕获待更新对象的 DB 快照
    @event.listens_for(Session, 'before_flush')
    def capture_old_values(session, flush_context, instances):
        """flush 前从数据库查询 dirty 对象的当前值（即将被覆盖）。"""
        olds = {}
        for obj in session.dirty:
            if not any(isinstance(obj, e) for e in _AUDIT_ENTITIES):
                continue
            if not session.is_modified(obj, include_collections=False):
                continue
            # ORM 查询会从 identity map 返回已被改过的对象，不能作为旧值。
            connection = session.connection(bind_arguments={"mapper": inspect(obj).mapper})
            olds[id(obj)] = _snapshot(connection, obj)
        session.info["_audit_old"] = olds

    @event.listens_for(Session, 'after_flush')
    def write_update_logs(session, flush_context):
        """flush 后，对比新旧值写入审计。"""
        olds = session.info.pop("_audit_old", {})
        if not olds:
            return
        for obj in session.dirty:
            if id(obj) not in olds:
                continue
            if not any(isinstance(obj, e) for e in _AUDIT_ENTITIES):
                continue
            before = olds[id(obj)]
            conn = session.connection(bind_arguments={"mapper": inspect(obj).mapper})
            after = _snapshot(conn, obj)
            if before != after:
                _write_via_conn(conn, session, "update", type(obj).__tablename__, obj.id,
                               before=before, after=after)
