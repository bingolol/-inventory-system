"""Unit of Work — 统一事务边界上下文管理器

所有业务写操作必须在 unit_of_work(db) 内执行，保证单一 commit 点。
CRUD 函数只做 db.flush()，不调 commit()/rollback()。
"""

from contextlib import contextmanager
from sqlalchemy import text
from sqlalchemy.orm import Session
import logging

logger = logging.getLogger("inventory")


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
    1. CRUD 函数只做 db.flush()，不调 commit()/rollback()
    2. log_op() 也只做 flush()，日志与业务数据在同一事务中
    3. HTTPException 在 uow 内抛出也会触发 rollback
    4. db.refresh() 需要在 uow 块外执行（commit 后才能 refresh）
    """
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise


@contextmanager
def read_only(db: Session):
    """只读操作上下文：自动关闭 session，不 commit"""
    try:
        yield db
    finally:
        db.close()