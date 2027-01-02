"""事务测试共享基础设施 — 每个文件独立 temp DB"""
import pytest
from sqlalchemy.orm import sessionmaker
from test_support.http_client import IsolatedTestClient
from test_support.auth import test_auth_headers
from test_support.db_builder import make_temp_file_db
from database import get_db


@pytest.fixture(scope="module")
def db():
    _engine, Session, cleanup = make_temp_file_db("tx_")
    session = Session()
    yield session
    session.close()
    cleanup()


@pytest.fixture(scope="module", autouse=True)
def _bind_global_session(db):
    """AuthGuard 直接读 database.SessionLocal / get_engine；事务层必须把它们指向
    本模块临时库，否则中间件在另一个库校验令牌，合法令牌会被当成 AUTH_TOKEN_INVALID，
    整表复位也会作用到别的库上。"""
    import database
    from sqlalchemy.orm import sessionmaker
    original_session = database.SessionLocal
    original_engine = database._engine
    database._engine = db.get_bind()
    database.SessionLocal = sessionmaker(bind=db.get_bind())
    yield
    database.SessionLocal = original_session
    database._engine = original_engine


@pytest.fixture(scope="module")
def bootstrap_db(db):
    """Ensure Account+Ledger exist for all tests in module（#124 参数化调用）"""
    from factories import ensure_default_account
    from finance_integration import get_or_create_ledger_id
    ensure_default_account(db, name="测试账本", code="company", taxpayer_type="small_scale")
    get_or_create_ledger_id(db, 1)
    db.commit()


@pytest.fixture(scope="module")
def signed_transaction_ledger(db, bootstrap_db):
    """命令事务测试使用真实测试登录，不以 operator 字符串冒充授权。"""
    from test_support.command_session import signed_in
    with signed_in(db, 1):
        yield db


@pytest.fixture(scope="module")
def client(db):
    from main import app
    app.dependency_overrides[get_db] = lambda: db
    # 事务层的库不在全局 SessionLocal 上，令牌必须签到同一个临时库的独立会话里
    sessions = sessionmaker(bind=db.get_bind())
    with IsolatedTestClient(app, token_provider=lambda: test_auth_headers(session_factory=sessions)) as c:
        c.headers.update({"X-Operator": "user"})
        yield c
    app.dependency_overrides.clear()
