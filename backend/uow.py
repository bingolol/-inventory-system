"""Unit of Work — 统一事务边界上下文管理器

写操作的事务边界默认由 dispatch() 开启：一次 dispatch 一个事务，成功提交、
失败回滚。直接调本上下文的调用方（脚本、main、测试、路由的复合写入作用域）
自行负责提交。CRUD 函数只做 db.flush()，不调 commit()/rollback()。

最外层提交前调用已注册的提交前检查（命令层接线注册）：本次事务内 flush 过的
受影响单据、库存、资金、往来与凭证核对通过才提交；不通过整笔回滚并单独记录
拒绝原因。嵌套作用域沿用最外层提交点，只在最外层检查完整结果。
"""

from contextlib import contextmanager
from sqlalchemy import event, text
from sqlalchemy.orm import Session
import contextvars
import logging

from errors import BusinessError
from domain.pre_commit_scope import (
    TOUCHED_KEY, note_flush, observe_before_flush, observe_after_flush,
    discard_rolled_back_observations, clear_impact_observations,
    IMPACT_ENVELOPE_KEY,
)

logger = logging.getLogger("inventory")

# unit_of_work 的重入标记：dispatch 自带事务后，复合写入会在外层作用域内
# 多次 dispatch，内层必须沿用最外层的提交点，不能中途 commit。
# 用 ContextVar 而不是模块布尔量：sync 路由跑在线程池 worker 里，worker 线程
# 会被复用，token 级 reset 保证不跨请求泄漏。
_in_uow = contextvars.ContextVar("in_unit_of_work", default=False)
_active_session = contextvars.ContextVar("active_unit_of_work_session", default=None)
_ROLLBACK_ONLY = "_uow_rollback_only_error"

# 提交前检查由上层（命令层）注册，uow 不依赖 services/rules/crud/commands。
_commit_guard = None
_rejection_recorder = None


def register_commit_guard(guard, rejection_recorder=None) -> None:
    """注册最外层提交前检查与拒绝留痕回调（命令层接线时调用）。"""
    global _commit_guard, _rejection_recorder
    _commit_guard = guard
    if rejection_recorder is not None:
        _rejection_recorder = rejection_recorder


def mark_rollback_only(db: Session, error: Exception) -> None:
    """当前事务已不能安全提交；由最外层 UoW 回滚，保留第一条失败原因。"""
    db.info.setdefault(_ROLLBACK_ONLY, error)


def _raise_if_rollback_only(db: Session) -> None:
    error = db.info.get(_ROLLBACK_ONLY)
    if error is not None:
        raise error


def begin_immediate(db: Session) -> None:
    """把接下来“先读后判再写”的操作并入同一个 SQLite 写事务。

    pysqlite 的 legacy 事务模式只在 DML 前隐式 BEGIN，SELECT 落在自动提交里；
    两个管理员并发互停/互撤时，双方都能在对方提交前读到旧计数，
    “最后一个管理员”这类守卫会双双放行。BEGIN IMMEDIATE 先拿写锁，
    后到者排队，读到的必然是最新已提交状态。

    已在事务里（例如同一请求内先做过写操作）则不动。
    """
    connection = db.connection()
    dbapi = connection.connection.dbapi_connection
    if _active_session.get() is db:
        db.info["_uow_physical_connection"] = dbapi
    if dbapi is None or not hasattr(dbapi, "in_transaction"):
        return
    if dbapi.in_transaction:
        return
    db.execute(text("BEGIN IMMEDIATE"))


@event.listens_for(Session, "before_flush")
def _observe_impact_before_flush(session, flush_context, instances):
    observe_before_flush(session)


@event.listens_for(Session, "after_soft_rollback")
def _discard_rolled_back_impact(session, previous_transaction):
    discard_rolled_back_observations(session, previous_transaction)


@event.listens_for(Session, "after_flush")
def _note_touched_objects(session, flush_context):
    """事务内受管写入对象登记；只有最外层 uow 开启收集时生效。"""
    note_flush(session)
    observe_after_flush(session)


def in_unit_of_work() -> bool:
    return _in_uow.get()


@contextmanager
def command_batch_scope(db: Session):
    """A trusted existing transport batch, not a license for direct writes.

    Must be entered inside the one outer UoW. Leave marker active until outer
    commit/rollback cleanup so unframed SQL between dispatched children cannot
    escape observation. Savepoint rollback removes its actual frames/effects.
    """
    if not _in_uow.get():
        raise RuntimeError("command batch must use the existing outer UoW")
    db.info.setdefault(IMPACT_ENVELOPE_KEY, object())
    db.info["_uow_physical_connection"] = db.connection().connection.dbapi_connection
    yield db


@contextmanager
def unit_of_work(db: Session):
    """写操作上下文：with 块内所有操作原子生效，全部成功或全部回滚

    规则：
    1. CRUD 函数只做 db.flush()，不调 commit()/rollback()；命令层唯一特许
       出口是 commit_audit_side_record()（拒绝留痕）
    2. log_op() 也只做 flush()，日志与业务数据在同一事务中
    3. HTTPException/BusinessError 在 uow 内抛出也会触发 rollback
    4. handler 内的 db.refresh() 合法：refresh 重读本事务 flush 后的状态；
       路由层在 dispatch 返回后再读 ORM 对象，拿到的是已提交状态
    5. 可重入：嵌套调用（复合写入在外层作用域内多次 dispatch）沿用最外层
       提交点，内层不 commit 也不 rollback，也不做提交前检查
    6. 最外层提交前核对受影响对象（提交前检查）；失败整笔回滚并记录拒绝原因
    """
    if _in_uow.get():
        if _active_session.get() is not db:
            from errors import ErrorCode
            raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                                data={"message": "嵌套业务命令不得在另外的数据库Session写入"})
        _raise_if_rollback_only(db)
        yield db
        return
    token = _in_uow.set(True)
    session_token = _active_session.set(db)
    db.info[TOUCHED_KEY] = {}
    try:
        yield db
        # 外层即使捕获了须终止事务的错误，也不能把随后的操作另开事务后提交。
        _raise_if_rollback_only(db)
        db.flush()
        guard = _commit_guard
        if guard is not None:
            try:
                guard(db, db.info.get(TOUCHED_KEY) or {})
            except BusinessError as error:
                if error.data.get("stage") == "pre_commit":
                    db.rollback()
                    # The rejected financial transaction is gone. Explicit
                    # refusal audit is the only sanctioned separate write,
                    # and is not counted as a successful command effect.
                    clear_impact_observations(db)
                    db.info.pop("_uow_physical_connection", None)
                    recorder = _rejection_recorder
                    if recorder is not None:
                        try:
                            recorder(db, error)
                        except Exception:  # noqa: BLE001 - 拒绝留痕失败不得掩盖原始业务错误
                            db.rollback()
                            logger.exception("写入提交前检查拒绝审计写入失败")
                raise
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.info.pop(TOUCHED_KEY, None)
        clear_impact_observations(db)
        db.info.pop(_ROLLBACK_ONLY, None)
        db.info.pop("_uow_physical_connection", None)
        _active_session.reset(session_token)
        _in_uow.reset(token)


def commit_audit_side_record(db: Session) -> None:
    """拒绝留痕的唯一特许出口：业务事务回滚后单独提交审计记录。

    命令层不得自行 db.commit()；拒绝路径在 dispatch 的事务已回滚之后调用这里，
    把「拦下的尝试」作为审计事实落库，写不进去不顶替原始业务错误。
    """
    db.commit()


@contextmanager
def read_only(db: Session):
    """只读操作上下文：自动关闭 session，不 commit"""
    try:
        yield db
    finally:
        db.close()



def active_impact_session(connection):
    """Link an actual SQL execution to the same active Session/physical connection."""
    from domain.pre_commit_scope import IMPACT_FRAME_KEY, IMPACT_ENVELOPE_KEY
    db = _active_session.get()
    if db is None or (db.info.get(IMPACT_FRAME_KEY) is None and db.info.get(IMPACT_ENVELOPE_KEY) is None):
        return None
    bound = db.info.get("_uow_physical_connection")
    actual = connection.connection.dbapi_connection
    return db if bound is not None and bound is actual else None



def reject_foreign_impact_connection(connection):
    """Before actual DML: another connection cannot share the active contract."""
    from domain.pre_commit_scope import IMPACT_FRAME_KEY, IMPACT_ENVELOPE_KEY
    from errors import ErrorCode
    db = _active_session.get()
    if db is None or (db.info.get(IMPACT_FRAME_KEY) is None and db.info.get(IMPACT_ENVELOPE_KEY) is None):
        return
    if active_impact_session(connection) is None:
        raise BusinessError(code=ErrorCode.SECURITY_VIOLATION,
                            data={"message": "当前命令不能从另一物理连接写账"})
