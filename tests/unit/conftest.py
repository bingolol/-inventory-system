"""单元测试公共 fixture — 共享测试数据库"""
import pytest
from test_support.command_session import command_session as command_session, signed_db as signed_db
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from database import Base
import models  # noqa: F401  注册 ORM 元数据
import models_finance  # noqa: F401
import models_knowledge  # noqa: F401


@pytest.fixture
def db():
    """提供内存 SQLite session，测试后自动关闭"""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="session")
def catalog():
    """默认知识目录：全 quick 层共享一次加载（只读对象）。

    load_default_catalog 单次 ~1.2s，function 级 fixture 让 knowledge 域
    60+ 条用例重复加载 70-90s（#121 quick 瘦身）。
    """
    from knowledge.catalog import load_default_catalog

    return load_default_catalog()
