"""隔离命令用例显式选用的真实登录、选账与写入观察环境。"""
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import sessionmaker

import database
from instance_identity import get_runtime_identity
from ledger_authority import bind_ledger_authority, ledger_authority_scope, require_authorized_ledger
from models import Account
from test_support.auth import ensure_test_user, issue_test_token
from workspace import get_test_run_id


@contextmanager
def signed_in(db, account_id):
    """只在所有权明确的测试工作区中签发真实令牌，不代替生产校验。"""
    assert get_test_run_id()
    account = db.get(Account, account_id)
    assert account is not None
    user = ensure_test_user(db, account_id=account_id)
    token = issue_test_token(db, user)
    identity = get_runtime_identity()
    scope = bind_ledger_authority(
        account_id, account.ledger_uid, identity["instance_id"], token,
        lifecycle_revision=account.lifecycle_revision,
    )
    with ledger_authority_scope(scope):
        require_authorized_ledger(db, account_id=account_id, write=True)
        yield db


@pytest.fixture
def command_session():
    """每例独立内存库，使用与应用相同的写入检查和事务观察。"""
    assert get_test_run_id()
    engine = database._make_engine("sqlite:///:memory:")
    permission = database._request_write_perm.set(True)
    try:
        # 仅创建空库结构。签发登录和运行命令前恢复正常权限。
        previous = database._maintenance_mode
        database.set_maintenance_mode(True)
        try:
            database.Base.metadata.create_all(bind=engine)
        finally:
            database.set_maintenance_mode(previous)
        session = sessionmaker(bind=engine, class_=database.SecureSession)
        with session() as db:
            yield db
    finally:
        database._request_write_perm.reset(permission)
        engine.dispose()


@pytest.fixture
def signed_db(command_session):
    from tests.factories import ensure_default_account

    ensure_default_account(command_session, account_id=1)
    with signed_in(command_session, 1) as db:
        yield db
