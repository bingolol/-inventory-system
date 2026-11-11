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
from test_support.auth import test_auth_headers

# 工作区与建库不在这里的导入期做：e2e 的库自举放进夹具（_bootstrap_workspace），
# 由 pytest 在收集完成后、用例执行前装配。导入期建库会与同进程其它层的类级整表重建
# 错位，表现为单跑绿、合跑红。
import workspace

import database
from database import init_db, set_maintenance_mode

# 账本身份基线的唯一实现在 test_support.accounts（e2e 与其它层共用一份）。
from test_support.accounts import current_account_id, ensure_account_identity


@pytest.fixture(scope="session", autouse=True)
def _bootstrap_workspace():
    """本进程的工作区与库只建一次：目录、表结构、账本身份基线。

    放在 session 级夹具里而不是导入期：夹具在收集完成后才执行，此时
    integration 层的全局换库已经就位，建库与建账落在同一个库上。
    """
    workspace.ensure_workspace()
    init_db()  # init_db 自带 maintenance 窗口，返回时已复位
    set_maintenance_mode(True)
    try:
        ensure_account_identity()
    finally:
        set_maintenance_mode(False)
    yield


from main import app


@pytest.fixture(scope="module")
def account_id():
    return current_account_id()


@pytest.fixture(scope="module")
def client(account_id):
    """全 module 共享的 TestClient（user 身份）"""
    with IsolatedTestClient(app, token_provider=lambda: test_auth_headers(account_id=account_id)) as c:
        c.headers.update({"X-Operator": "user", "X-Account-ID": str(account_id)})
        yield c
