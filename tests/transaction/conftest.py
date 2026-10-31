"""事务测试共享基础设施 — 每个文件独立 temp DB"""
import pytest
from test_support.http_client import IsolatedTestClient
from test_support.db_builder import make_temp_file_db
from database import get_db


@pytest.fixture(scope="module")
def db():
    _engine, Session, cleanup = make_temp_file_db("tx_")
    session = Session()
    yield session
    session.close()
    cleanup()


@pytest.fixture(scope="module")
def bootstrap_db(db):
    """Ensure Account+Ledger exist for all tests in module（#124 参数化调用）"""
    from factories import ensure_default_account
    from finance_integration import get_or_create_ledger_id
    ensure_default_account(db, name="测试账本", code="company", taxpayer_type="small_scale")
    get_or_create_ledger_id(db, 1)
    db.commit()


@pytest.fixture(scope="module")
def client(db):
    from main import app
    app.dependency_overrides[get_db] = lambda: db
    with IsolatedTestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c
    app.dependency_overrides.clear()
