"""测试数据库构造器（#124 候选 3）：统一 temp-file SQLite 的引擎/会话拼装。

此前 transaction/invariants 两个 conftest 各自手写 create_engine + tempfile +
uuid + teardown 样板（仅库名前缀与 scope 不同）。本 module 收拢该 seam：

    from test_support.db_builder import make_temp_file_db

    _engine, Session, cleanup = make_temp_file_db("tx_")   # prefix 标识来源目录

调用方负责 session 生命周期与 cleanup() 调用（通常放在 fixture teardown）。
内存库形态（unit 的 StaticPool 用法）暂不入此构造器——unit 隔离语义不同。
"""
import contextlib
import os
import tempfile
import uuid

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, attach_impact_observers


def make_temp_file_db(prefix="t_", models_modules=("models", "models_finance")):
    """创建独立 temp 文件库，返回 (engine, sessionmaker, cleanup)。

    models_modules：需先导入以注册到 Base.metadata 的模型模块名。
    cleanup() 释放引擎并删除临时文件，供 fixture teardown 调用。
    """
    for mod in models_modules:
        __import__(mod)
    db_path = os.path.join(tempfile.gettempdir(), f"{prefix}{uuid.uuid4().hex[:12]}.db")
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    # 命令事务测试也必须观察真实 SQL，否则实际写入无法提供物理证据。
    attach_impact_observers(engine)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def cleanup():
        engine.dispose()
        with contextlib.suppress(OSError):
            os.unlink(db_path)

    return engine, Session, cleanup
