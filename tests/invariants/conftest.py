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
    """建账本+总账+标准科目（一般纳税人）"""
    from models import Account
    if db.query(Account).filter(Account.id == 1).first():
        return
    account = Account(name="不变量测试账本", type="company", code="invariants", taxpayer_type_l3="general")
    db.add(account)
    db.flush()
    from factories import add_confirmed_identity_baseline
    add_confirmed_identity_baseline(db, account.id, "general")
    from finance_integration import get_or_create_ledger_id
    ledger_id = get_or_create_ledger_id(db, account.id)
    # get_or_create_ledger_id 已自动建好标准科目（1001/1002/1405/2202/222102 等）
    db.commit()
