"""Golden Tests 共享配置

- 在 conftest.py 中统一处理 sys.path.insert（消除 AP-1 反模式）
- 提供 client fixture（消除 AP-2 反模式）
- 暴露 helpers 模块中的公共辅助函数
"""
import sys
import os

# ═══ AP-1 修复：仅在此处做一次 sys.path.insert ═══
_BACKEND = os.path.join(os.path.dirname(__file__), '..', '..', 'backend')
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

_GOLDEN = os.path.dirname(os.path.abspath(__file__))
if _GOLDEN not in sys.path:
    sys.path.insert(0, _GOLDEN)

import pytest
from test_support.http_client import IsolatedTestClient as TestClient
from main import app

# ═══ 共享 client fixture ═══
@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c
