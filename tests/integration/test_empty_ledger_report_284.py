"""#284 空账套读报表显式业务缺口测试

复现路径：账套已建（Account）但总账未初始化（无 Ledger）时读财务报表。
预期：显式业务错误 LEDGER_NOT_INITIALIZED（409），不是 500，也不是全 0 报表。
LedgerSnapshot 是报表族共享组件，资产负债表与利润表必须同形态报错。
"""

import sys, os, pytest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'backend'))

from test_support.http_client import IsolatedTestClient as TestClient

from main import app
from database import get_db, Base
import database
import models

from test_support.db_builder import make_temp_file_db
_engine, _SessionLocal, _db_cleanup = make_temp_file_db("empty_ledger_284_")


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    monkeypatch.setattr(database, '_engine', _engine)
    monkeypatch.setattr(database, 'SessionLocal', _SessionLocal)
    Base.metadata.create_all(bind=_engine)

    def _get_db():
        db = _SessionLocal()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _get_db
    yield
    Base.metadata.drop_all(bind=_engine)
    app.dependency_overrides.clear()


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers.update({"X-Operator": "user"})
        yield c


def _create_account_without_ledger(code="empty_284", name="空账套284"):
    """只建 Account 不建 Ledger，对应票面复现路径（写链懒建是 #213 拍板的非缺陷）。"""
    db = _SessionLocal()
    try:
        acc = models.Account(id=1, name=name, code=code, type="company",
                             taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
        db.add(acc)
        db.commit()
        return acc.id, acc.code, acc.name
    finally:
        db.close()


HEADERS = {"X-Account-ID": "1"}
TODAY = "2026-06-24"


def _assert_ledger_gap_error(resp, account_id=1, account_code="empty_284"):
    """断言响应是显式业务缺口错误：409 + LEDGER_NOT_INITIALIZED + 定位数据。"""
    assert resp.status_code == 409, f"预期 409 显式业务错误，实际 {resp.status_code}: {resp.text}"
    body = resp.json()
    err = body["error"]
    assert err["code"] == "LEDGER_NOT_INITIALIZED", err
    assert "还没有建立账本" in err["message"], err["message"]
    # data 带定位字段，便于从响应直接对回账套
    assert err["data"]["account_id"] == account_id, err["data"]
    assert err["data"]["account_code"] == account_code, err["data"]
    # 用户指令存在且不引导返回全 0 报表
    assert err["ai_instruction"].startswith("STOP_RETRYING"), err["ai_instruction"]


class TestEmptyLedgerReport284:

    @pytest.mark.parametrize("extra_query", ["", "&trace=true", "&reconcile=true"],
                             ids=["plain", "trace", "reconcile"])
    def test_balance_sheet_explicit_error(self, client, extra_query):
        """① 无 ledger 账套读资产负债表：显式业务错误，不是 500、不是全 0 报表

        trace/reconcile 变体对应票面 500（AttributeError）的触发形态；
        plain 变体对应静默全 0 假报表形态（实测旧行为返回 200 + balanced=true）。
        """
        account_id, account_code, _ = _create_account_without_ledger()
        resp = client.get(
            f"/api/financial-reports/balance-sheet?date={TODAY}{extra_query}", headers=HEADERS)
        assert resp.status_code != 500, resp.text
        assert resp.status_code != 200, resp.text
        _assert_ledger_gap_error(resp, account_id, account_code)

    def test_income_statement_explicit_error(self, client):
        """② 同形态读利润表（LedgerSnapshot 共享组件）：一致的显式业务错误"""
        account_id, account_code, _ = _create_account_without_ledger()
        resp = client.get(
            f"/api/financial-reports/income-statement?start_date={TODAY}&end_date={TODAY}",
            headers=HEADERS)
        assert resp.status_code != 500, resp.text
        assert resp.status_code != 200, resp.text
        _assert_ledger_gap_error(resp, account_id, account_code)

    def test_normal_ledger_regression(self, client):
        """③ 正常账套（Ledger 已建）读资产负债表回归：仍 200，不受新校验影响"""
        from factories import ensure_default_account
        db = _SessionLocal()
        try:
            ensure_default_account(db)
        finally:
            db.close()
        resp = client.get(f"/api/financial-reports/balance-sheet?date={TODAY}", headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body.get("balanced") is True, body.get("balanced")

    @pytest.mark.parametrize("trace", ["false", "true"])
    def test_unposted_opening_names_missing_entry_instead_of_returning_zero(self, client, trace):
        from datetime import date
        from decimal import Decimal
        from factories import ensure_default_account

        with _SessionLocal() as db:
            account = ensure_default_account(db)
            db.add(models.OpeningBalance(
                account_id=account.id, date_l1=date(2026, 1, 1),
                accounts_receivable_l1=Decimal("100"), paid_in_capital_l1=Decimal("100"),
            ))
            db.commit()

        response = client.get(
            f"/api/financial-reports/balance-sheet?date={TODAY}&trace={trace}", headers=HEADERS)
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING"
        assert all(text in error["message"] for text in ("2026-01-01", "期初", "应收账款", "实收资本"))
