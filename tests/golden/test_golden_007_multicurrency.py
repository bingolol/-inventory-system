"""
GOLDEN TEST 007 — 多币种：系统未实现，外币输入必须明确 422（BR-36）

不 skip、不双接受 200/422：USD 账户与 USD 费用必须被拒绝，CNY 账户仍可创建。
"""
import pytest

pytestmark = pytest.mark.golden

from main import app
from database import get_db, Base, init_db
import database, models
from golden_helpers import make_engine

_engine, _SessionLocal = make_engine()
H = {"X-Account-ID": "1", "X-Operator": "golden_test"}


class TestGolden007MultiCurrency:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch):
        monkeypatch.setattr(database, '_engine', _engine)
        monkeypatch.setattr(database, 'SessionLocal', _SessionLocal)
        Base.metadata.create_all(bind=_engine)
        init_db()
        from factories import add_confirmed_identity_baseline, ensure_default_account
        db = _SessionLocal()
        try:
            ensure_default_account(db)
            acc = db.query(models.Account).first()
            acc.taxpayer_type_l3 = "general"
            acc.enable_vat_deduction = True
            add_confirmed_identity_baseline(db, acc.id, "general")
            db.commit()
        finally:
            db.close()

        def _g():
            db = _SessionLocal()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = _g
        yield
        Base.metadata.drop_all(bind=_engine)
        app.dependency_overrides.clear()

    def test_unsupported_multi_currency_is_rejected(self, client):
        usd_bank = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "美元账户", "account_number": "62220200002",
            "currency": "USD",
        }, headers=H)
        assert usd_bank.status_code == 422, usd_bank.text
        assert "多币种" in usd_bank.text

        usd_expense = client.post("/api/expenses", json={
            "payment_status": 'unpaid',
            "category": "国际运费", "functional_category": "管理费用",
            "amount": 100.0, "expense_date": "2026-01-10",
            "payment_method": "company", "currency": "USD",
        }, headers=H)
        assert usd_expense.status_code == 422, usd_expense.text
        assert "多币种" in usd_expense.text

        cny_bank = client.post("/api/bank-accounts", json={
            "balance": 0,
            "bank_name": "人民币账户", "account_number": "62220200003",
        }, headers=H)
        assert cny_bank.status_code == 200, cny_bank.text
