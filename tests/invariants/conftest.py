"""不变量测试共享基础设施 — 每个文件独立 temp DB"""
import pytest
from test_support.db_builder import make_temp_file_db


@pytest.fixture(scope="function")
def db():
    _engine, Session, cleanup = make_temp_file_db("inv_")
    session = Session()
    yield session
    session.close()
    cleanup()


@pytest.fixture(scope="function")
def bootstrap_db(db):
    """建账本+总账+标准科目（一般纳税人，#124 参数化调用）"""
    from factories import ensure_default_account
    from finance_integration import get_or_create_ledger_id
    ensure_default_account(db, name="不变量测试账本", code="invariants",
                           taxpayer_type="general", identity="confirmed")
    get_or_create_ledger_id(db, 1)
    db.commit()
