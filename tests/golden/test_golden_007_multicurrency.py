"""
GOLDEN TEST 007 — 多币种：系统未实现，外币输入必须明确 422（BR-36）

不 skip、不双接受 200/422：USD 账户与 USD 费用必须被拒绝，CNY 账户仍可创建。
"""
import pytest

pytestmark = pytest.mark.golden

from main import app
from database import get_db, Base, init_db
import database
from test_support.db_builder import make_temp_file_db

H = {"X-Account-ID": "1", "X-Operator": "user"}


class TestGolden007MultiCurrency:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        _engine, _SessionLocal, _cleanup = make_temp_file_db("golden_007_currency_")
        monkeypatch.setattr(database, '_engine', _engine)
        monkeypatch.setattr(database, 'SessionLocal', _SessionLocal)
        init_db()
        from factories import ensure_default_account
        with _SessionLocal() as db:
            ensure_default_account(db, taxpayer_type="general")
        def _g():
            db = _SessionLocal()
            try:
                yield db
            finally:
                db.close()

        monkeypatch.setitem(app.dependency_overrides, get_db, _g)
        try:
            yield
        finally:
            Base.metadata.drop_all(bind=_engine)
            _cleanup()

    def test_unsupported_multi_currency_is_rejected(self, client):
        def snapshot():
            rows = {}
            for path in ("/api/bank-accounts", "/api/expenses", "/api/finance/journal/moves"):
                result = client.get(path, headers=H)
                assert result.status_code == 200, result.text
                rows[path] = (result.json()["total"], result.json()["items"])
            return rows

        before = snapshot()
        assert all(value == (0, []) for value in before.values())
        usd_bank = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "美元账户", "account_number": "62220200002",
            "currency": "USD",
        }, headers=H)
        assert usd_bank.status_code == 422, usd_bank.text
        assert "多币种" in usd_bank.text
        assert snapshot() == before

        usd_expense = client.post("/api/expenses", json={
            "payment_status": 'unpaid',
            "category": "国际运费", "functional_category": "管理费用",
            "amount": 100.0, "expense_date": "2026-01-10",
            "payment_method": "company", "currency": "USD",
        }, headers=H)
        assert usd_expense.status_code == 422, usd_expense.text
        assert "多币种" in usd_expense.text
        assert snapshot() == before

        cny_bank = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "人民币账户", "account_number": "62220200003",
            "currency": "CNY",
        }, headers=H)
        assert cny_bank.status_code == 200, cny_bank.text
        actual = cny_bank.json()
        assert actual["account_id"] == 1 and float(actual["balance"]) == 0
        assert actual["account_number"] == "62220200003"
        after = snapshot()
        assert after["/api/bank-accounts"] == (1, [actual])
        assert after["/api/expenses"] == before["/api/expenses"]
        assert after["/api/finance/journal/moves"] == before["/api/finance/journal/moves"]
