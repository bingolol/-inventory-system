"""e2e（HTTP 集成型）共享基础设施（#124 候选 3）。

提供：工作区/数据库自举、账本身份基线、client fixture、account_id fixture。
此前 _ensure_account_identity 在两个 e2e 文件字节级重复（各 ~40 行），
本 conftest 收拢为单一来源。

账本身份必须在 **fixture 装配期按调用时解析**（`database.SessionLocal` 属性查找），
不能在 conftest 加载期快照：合并层 full 按 testpaths=tests 字母序遍历，
tests/integration/conftest.py 会在收集期把 `database.SessionLocal` 全局换到它的
临时库且不还原；先于它导入的 e2e 模块若快照了加载期的会话工厂/账户 ID，
跑用例时 app 写入（调用时解析→已换库）与断言直读（加载期绑定）就落在两个库上，
看板取数三用例在 full 下必红（#174 的并行假红，单跑/串行复现不出来）。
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
                           initial_effective_date=date(2025, 12, 1),
                           urban_tax_rate_tier="city")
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
            is_initial=False,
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


def current_account_id() -> int:
    """在「app 调用时所使用的同一份会话工厂」里确保账本身份并取其 ID。

    调用时属性查找 `database.SessionLocal` 与 `database.get_db()` 的解析规则一致，
    无论本 conftest 先于还是后于 integration conftest 的全局换库被加载，
    造数写入、身份基线与直读断言都落在同一个库。
    """
    set_maintenance_mode(True)
    try:
        ensure_account_identity()
    finally:
        set_maintenance_mode(False)
    _db = database.SessionLocal()
    try:
        account = _db.query(Account).first()
        assert account, "e2e 自举失败：当前测试库里没有任何账本"
        return account.id
    finally:
        _db.close()


@pytest.fixture(scope="module")
def account_id():
    return current_account_id()


@pytest.fixture(scope="module")
def client(account_id):
    """全 module 共享的 TestClient（user 身份）"""
    with IsolatedTestClient(app) as c:
        c.headers.update({"X-Operator": "user", "X-Account-ID": str(account_id)})
        yield c
