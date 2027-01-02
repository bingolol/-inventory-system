"""Golden Tests 公共辅助函数

仅保留黄金测试的隔离、HTTP 运行接线与响应 ID 工具；独立计算引擎不依赖 backend。
- make_engine: 创建独立临时 fixture 数据库，供合成初始化
- golden_http_runtime: 在同一测试文件上启用实际生产观察与授权会话
- _get_id: 从 API 响应中提取 entity ID

注意：不再提供任何直接查询 AccountMoveLine / LedgerAccount 的辅助函数，
黄金测试的 L3 验证必须通过报表 API 完成。
"""
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _owned_test_file(path):
    from workspace import get_test_run_id, get_workspace_root
    if not get_test_run_id():
        raise RuntimeError("黄金测试必须使用已核验所有权的独立合成工作区")
    root = Path(get_workspace_root()).resolve()
    file = Path(path).resolve()
    if not file.is_relative_to(root) or file == root / "inventory.db":
        raise RuntimeError("黄金测试只允许访问显式独立的合成测试库")
    return file


def make_engine():
    """创建独立 fixture 库；这个会话只用于合成初始化，不接业务 HTTP。"""
    TEST_DB = _owned_test_file(os.path.join(tempfile.gettempdir(), f"test_golden_{uuid.uuid4().hex[:8]}.db"))
    _engine = create_engine(
        f"sqlite:///{TEST_DB}",
        connect_args={"check_same_thread": False},
    )
    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    return _engine, _SessionLocal


@contextmanager
def golden_http_runtime():
    """Only the actual business runtime receives a production-guarded session.

    Existing per-file fixtures prepare the synthetic database before this
    context enters. An explicit second engine on the same owned SQLite file
    installs the real write guards/physical observers. Neither the fixture
    engine nor its session factory is used for HTTP business handlers.
    """
    import database
    from main import app

    fixture_engine = database.get_engine()
    fixture_sessions = database.SessionLocal
    if fixture_engine.url.get_backend_name() != "sqlite" or not fixture_engine.url.database:
        raise RuntimeError("黄金测试必须使用独立 SQLite 文件库")
    _owned_test_file(fixture_engine.url.database)
    if database._is_write_permitted():
        raise RuntimeError("黄金测试启动 HTTP 前不得保留初始化写入权限")
    runtime_engine = database._make_engine(str(fixture_engine.url))
    runtime_sessions = sessionmaker(bind=runtime_engine, class_=database.SecureSession, autoflush=False)
    key = database.get_db
    missing = object()
    previous_override = app.dependency_overrides.get(key, missing)

    def get_runtime_db():
        with runtime_sessions() as db:
            yield db

    database._engine = runtime_engine
    database.SessionLocal = runtime_sessions
    app.dependency_overrides[key] = get_runtime_db
    try:
        # Authentication fixtures establish real test users/tokens in the
        # same database outside business dispatch; actual HTTP still validates
        # those credentials and acquires its own production permissions.
        yield fixture_sessions
    finally:
        if previous_override is missing:
            app.dependency_overrides.pop(key, None)
        else:
            app.dependency_overrides[key] = previous_override
        database.SessionLocal = fixture_sessions
        database._engine = fixture_engine
        runtime_engine.dispose()


def _get_id(resp, label=""):
    """从各种响应格式中提取 entity ID"""
    data = resp.json()
    eid = data.get("entity_id") or data.get("id")
    if eid is None and "entity" in data:
        eid = data["entity"].get("entity_id") or data["entity"].get("id")
    if eid is None and "data" in data:
        if isinstance(data["data"], dict):
            eid = data["data"].get("id") or data["data"].get("entity_id")
    if eid is None and isinstance(data.get("data"), dict) and "advance" in data["data"]:
        eid = data["data"]["advance"].get("id")
    assert eid is not None, f"No entity id in {label} response: {data}"
    return int(eid)
