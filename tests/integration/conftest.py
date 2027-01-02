"""集成测试公共 fixture

所有集成测试统一使用独立临时 SQLite 数据库，绝不触碰生产数据库 backend/inventory.db。

应用的实际HTTP/MCP入口使用与真实软件一致的物理引擎和写入观察。
仅合成初始化、历史样本构造与独立断言使用明确分开的测试工具连接。
"""
import os
import sys
import uuid
import atexit
import contextlib
import tempfile

# ═══ 确保 backend 在 sys.path 中 ═══
_BACKEND = os.path.join(os.path.dirname(__file__), '..', '..', 'backend')
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import database
from database import Base, get_db, init_db

# ═══ 模块加载时：创建临时库 + monkeypatch database 模块 ═══
_TEMP_DB_PATH = os.path.join(tempfile.gettempdir(), f"test_integration_{uuid.uuid4().hex}.db")
_url = f"sqlite:///{_TEMP_DB_PATH}"
_temp_engine = database._make_engine(_url)
_fixture_engine = create_engine(_url, connect_args={"check_same_thread": False})
_TempSessionLocal = sessionmaker(bind=_temp_engine, class_=database.SecureSession, autoflush=False)

database._engine = _temp_engine
database.SessionLocal = _TempSessionLocal

Base.metadata.create_all(bind=_fixture_engine)
init_db()

# 测试结束后清理临时库文件
def _cleanup_temp_db():
    _temp_engine.dispose()
    _fixture_engine.dispose()
    with contextlib.suppress(OSError):
        os.unlink(_TEMP_DB_PATH)

atexit.register(_cleanup_temp_db)

# ═══ fixtures ═══
import pytest
from test_support.http_client import IsolatedTestClient
from test_support.auth import test_auth_headers
from main import app
from factories import ensure_default_account


@pytest.fixture(scope="class", autouse=True)
def _reset_db(_fresh_module_schema):
    """每个测试类前：清空所有表数据，重新初始化默认账本

    使用 class scope 允许同一类内的方法共享数据（如 test_01 创建 → test_02 查询）。
    不同类/独立函数各得独立 DB。
    """
    # 删除 + 重建所有表（相当于完整的数据库重置）
    Base.metadata.drop_all(bind=_fixture_engine)
    Base.metadata.create_all(bind=_fixture_engine)
    init_db()

    # 每个测试类都创建默认账本
    db = _fresh_module_schema()
    try:
        ensure_default_account(db)
    finally:
        db.close()

    # 每个测试类重新覆盖依赖注入
    def _get_db():
        db = database.SessionLocal()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _get_db

    yield

    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _confirmed_by_default():
    """测试默认视为「前端已确认」：不可逆操作不必每条用例都走两步。

    系统只接受前端与 MCP 两个操作入口，不可逆操作要人确认。测试里的大量用例
    验证的是红冲/退货/取消之后的账务结果，不是在验证确认流程本身——它们扮演的
    正是「用户点了确认」的那个前端。

    需要验证闸本身的用例（tests/integration/test_mcp_confirmation_gate.py）
    用 @pytest.mark.no_auto_confirm 关掉这个默认。
    """
    from commands import confirmation

    token = confirmation._auto_confirm.set(True)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


@pytest.fixture
def db(_fresh_module_schema):
    """合成前置事实或独立读取结果，不得作为实际应用的会话。"""
    session = _fresh_module_schema()
    with contextlib.ExitStack() as snapshots:
        def load_history(*documents):
            """在另一份全新测试库中导入指定历史行，正式安装约束后才能交给业务接口。

            只复制已提交的测试基线。历史错单作为初始数据插入，原库及其触发器始终不变。
            """
            from test_support.db_builder import make_temp_file_db
            from sqlalchemy import inspect

            assert database.SessionLocal is _TempSessionLocal
            assert not (session.new or session.dirty or session.deleted)
            changes = {}
            for row, fields in documents:
                table = row.__table__
                assert fields is None or fields.keys() <= set(table.columns.keys())
                changes[table.name, inspect(row).identity[0]] = fields
            session.rollback()
            target, _, cleanup = make_temp_file_db("legacy_documents_")
            snapshots.callback(cleanup)
            with session.bind.connect() as src, target.begin() as dest:
                for table in Base.metadata.tables.values():
                    rows = []
                    for source in src.execute(table.select()).mappings():
                        record = dict(source)
                        key = table.name, record.get("id")
                        if key in changes:
                            values = changes.pop(key)
                            if values is None:
                                continue  # 本份历史账本从未包含该行
                            record.update(values)
                        rows.append(record)
                    if rows:
                        dest.execute(table.insert(), rows)
            assert not changes, changes
            database.run_schema_migrations(target)
            database.verify_schema_matches_models(target)
            guarded = database._make_engine(str(target.url))
            previous, previous_fixture = database._engine, session.bind

            def restore():
                _TempSessionLocal.configure(bind=previous)
                _fresh_module_schema.configure(bind=previous_fixture)
                database._engine = previous
                guarded.dispose()

            snapshots.callback(restore)
            _TempSessionLocal.configure(bind=guarded)
            _fresh_module_schema.configure(bind=target)
            database._engine = guarded
            session.bind = target
            session.expire_all()

        session.load_history = load_history
        try:
            yield session
        finally:
            session.close()


@pytest.fixture
def empty_workspace(_fresh_module_schema):
    """真正的空工作区：首启安全测试不能使用已预建的默认账本。"""
    bind = _fresh_module_schema.kw["bind"]
    Base.metadata.drop_all(bind=bind)
    Base.metadata.create_all(bind=bind)
    init_db()


@pytest.fixture
def fresh_tables(_fresh_module_schema):
    """函数级整表重建：给类内各用例互不共享数据的模块用。

    dispatch 自带事务后，测试内直接调 dispatch 的写入会真实提交并在类内
    存活（类级 _reset_db 只在类前清一次）；需要「每个用例从干净账本开始」
    的模块显式请求本夹具，在本文件里以 autouse 转发即可全模块生效。
    """
    Base.metadata.drop_all(bind=_fixture_engine)
    Base.metadata.create_all(bind=_fixture_engine)
    init_db()
    db = _fresh_module_schema()
    try:
        ensure_default_account(db)
    finally:
        db.close()
    yield


@pytest.fixture(scope="module", autouse=True)
def _fresh_module_schema():
    """在类级账本初始化前隔离上一模块的旧账，首次请求客户端时保留本类数据。"""
    Base.metadata.drop_all(bind=_fixture_engine)
    Base.metadata.create_all(bind=_fixture_engine)
    # The actual fixture-session factory is created only when this module runs.
    # Collection prepares a private schema but does not open fixture sessions or create accounts.
    return sessionmaker(bind=_fixture_engine, autoflush=False)


@pytest.fixture(scope="module")
def client(_fresh_module_schema):
    def real_test_token(**kwargs):
        return test_auth_headers(session_factory=_fresh_module_schema, **kwargs)

    with IsolatedTestClient(app, token_provider=real_test_token) as c:
        c.headers.update({"X-Operator": "user"})
        yield c
