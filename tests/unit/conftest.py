"""单元测试公共 fixture — 共享测试数据库"""
import pytest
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
