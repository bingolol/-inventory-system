"""Unit of Work — 统一事务边界上下文管理器

写操作的事务边界默认由 dispatch() 开启：一次 dispatch 一个事务，成功提交、
失败回滚。直接调本上下文的调用方（脚本、main、测试、路由的复合写入作用域）
自行负责提交。CRUD 函数只做 db.flush()，不调 commit()/rollback()。
"""

from contextlib import contextmanager
from sqlalchemy import text
from sqlalchemy.orm import Session
import contextvars
import logging

logger = logging.getLogger("inventory")

# unit_of_work 的重入标记：dispatch 自带事务后，复合写入会在外层作用域内
# 多次 dispatch，内层必须沿用最外层的提交点，不能中途 commit。
# 用 ContextVar 而不是模块布尔量：sync 路由跑在线程池 worker 里，worker 线程
# 会被复用，token 级 reset 保证不跨请求泄漏。
_in_uow = contextvars.ContextVar("in_unit_of_work", default=False)
_ROLLBACK_ONLY = "_uow_rollback_only_error"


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
    dbapi = db.connection().connection.dbapi_connection
    if dbapi is None or not hasattr(dbapi, "in_transaction"):
        return
    if dbapi.in_transaction:
        return
    db.execute(text("BEGIN IMMEDIATE"))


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
       提交点，内层不 commit 也不 rollback
    """
    if _in_uow.get():
        _raise_if_rollback_only(db)
        yield db
        return
    token = _in_uow.set(True)
    try:
        yield db
        # 外层即使捕获了须终止事务的错误，也不能把随后的操作另开事务后提交。
        _raise_if_rollback_only(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.info.pop(_ROLLBACK_ONLY, None)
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
