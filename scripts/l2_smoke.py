# -*- coding: utf-8 -*-
"""L2 冒烟：隔离临时库上启动应用，逐个 GET 17 个列表端点并断言 200。

Shell 无关（替代含中文、在 Git Bash 下按 ANSI 误解析的 test-router-smoke.ps1）。
用法：python scripts/l2_smoke.py   （退出码 0 = 全部 200）
"""
import os
import sys
import tempfile
import uuid

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))
os.chdir(os.path.join(ROOT, "backend"))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import database  # noqa: E402
from database import Base, init_db  # noqa: E402

DB_PATH = os.path.join(tempfile.gettempdir(), f"l2_{uuid.uuid4().hex}.db")
engine = create_engine(f"sqlite:///{DB_PATH}", connect_args={"check_same_thread": False})
database._engine = engine
database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine)
init_db()

db = database.SessionLocal()
from tests.factories import ensure_default_account  # noqa: E402
from test_support.auth import ensure_test_admin, test_auth_headers  # noqa: E402

book = ensure_default_account(db)
ACCOUNT_ID = book.id
LEDGER_UID = book.ledger_uid
ensure_test_admin(db, account_id=ACCOUNT_ID)
db.close()
# 认证启用后列表接口要带真实令牌；这里按测试夹具同一路径签发，不走登录限流
AUTH_HEADERS = test_auth_headers()

from fastapi.testclient import TestClient  # noqa: E402
from main import app  # noqa: E402

ENDPOINTS = [
    "/api/products", "/api/suppliers", "/api/customers", "/api/purchases",
    "/api/sales", "/api/invoices", "/api/inventory", "/api/expenses",
    "/api/logs", "/api/personal", "/api/personal-advances",
    "/api/opening-balances", "/api/bank-accounts",
    "/api/bank-transactions?bank_account_id=1", "/api/fixed-assets",
    "/api/payments", "/api/receipts",
]


def main() -> int:
    ok = 0
    try:
        with TestClient(app) as client:
            for ep in ENDPOINTS:
                r = client.get(ep, headers={"X-Account-ID": str(ACCOUNT_ID), "X-Ledger-UID": LEDGER_UID,
                                            "X-Operator": "user", **AUTH_HEADERS})
                passed = r.status_code == 200
                ok += passed
                print(f"{'OK ' if passed else '!!!'} {r.status_code} {ep}")
    finally:
        # Windows 下文件被打开时无法删除，必须先释放引擎再清理临时库
        engine.dispose()
        try:
            os.unlink(DB_PATH)
        except OSError:
            pass
    print(f"\nL2: {ok}/{len(ENDPOINTS)} endpoints 200")
    return 0 if ok == len(ENDPOINTS) else 1


if __name__ == "__main__":
    sys.exit(main())
