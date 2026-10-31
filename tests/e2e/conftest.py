"""e2e（HTTP 集成型）共享基础设施（#124 候选 3）。

提供：工作区/数据库自举、账本身份基线、client fixture、account_id fixture。
此前 _ensure_account_identity 在两个 e2e 文件字节级重复（各 ~40 行），
本 conftest 收拢为单一来源。
"""
import pytest
from test_support.http_client import IsolatedTestClient

# 初始化数据库和工作区（conftest 加载期执行一次，先于所有测试模块）
import workspace
workspace.ensure_workspace()

import database
from database import init_db, set_maintenance_mode
init_db()

# Ensure Account exists (self-bootstrap for e2e tests)
from datetime import date, datetime
from models import Account, TaxpayerTypeHistory
from crud.base import create_account


def ensure_account_identity():
    """确保第一个账本存在且带已确认的身份基线（幂等）。"""
    _db = database.SessionLocal()
    try:
        account = _db.query(Account).first()
        if not account:
            create_account(_db, name="测试账本", code="test", type="company",
                           initial_effective_date=date(2025, 12, 1))
            account = _db.query(Account).first()
        baseline = _db.query(TaxpayerTypeHistory).filter(
            TaxpayerTypeHistory.account_id == account.id,
            TaxpayerTypeHistory.effective_date <= date(2025, 12, 1),
            TaxpayerTypeHistory.confirmation_status == "confirmed",
        ).first()
        if not baseline:
            _db.add(TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3=account.taxpayer_type_l3 or "small_scale",
                effective_period="2025-12", effective_date=date(2025, 12, 1),
                basis="测试基线", confirmation_status="confirmed",
                confirmed_at=datetime(2026, 1, 1),
            ))
        _db.commit()
    finally:
        _db.close()


set_maintenance_mode(True)
try:
    ensure_account_identity()
finally:
    set_maintenance_mode(False)

from main import app

_db = database.SessionLocal()
_account = _db.query(Account).first()
ACCOUNT_ID = _account.id if _account else 1
_db.close()


@pytest.fixture(scope="module")
def client():
    """全 module 共享的 TestClient（user 身份）"""
    with IsolatedTestClient(app) as c:
        c.headers.update({"X-Operator": "user", "X-Account-ID": str(ACCOUNT_ID)})
        ensure_account_identity()
        yield c


@pytest.fixture(scope="module")
def account_id():
    return ACCOUNT_ID
