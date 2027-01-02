"""Golden HTTP harness itself must use the actual observed database boundary.

The financial expectations in other golden files still come entirely from the
independent calculation engine. This separate infrastructure test verifies that
their public business requests really execute against the production session,
rather than bypassing or accidentally omitting physical DML observation.
"""
from decimal import Decimal

import pytest

import database
import models
from errors import BusinessError, ErrorCode
from factories import ensure_default_account
from golden_helpers import make_engine, _get_id
from ledger_identity import LEDGER_UID_HEADER
from main import app
from tests.integration.test_ledger_identity import _physical_snapshot

pytestmark = pytest.mark.golden
_engine, _SessionLocal = make_engine()
HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
PAYLOAD = {"bank_name": "合成开户观察验证", "account_number": "GOLDEN-BOUNDARY-001", "balance": 0}


@pytest.fixture(autouse=True)
def _synthetic_setup(monkeypatch):
    monkeypatch.setattr(database, "_engine", _engine)
    monkeypatch.setattr(database, "SessionLocal", _SessionLocal)
    database.Base.metadata.create_all(bind=_engine)
    database.init_db()
    with _SessionLocal() as db:
        ensure_default_account(db)
    def fixture_get_db():
        with _SessionLocal() as db:
            yield db
    app.dependency_overrides[database.get_db] = fixture_get_db
    try:
        yield
    finally:
        app.dependency_overrides.pop(database.get_db, None)
        database.Base.metadata.drop_all(bind=_engine)


def _business_snapshot():
    return _physical_snapshot(_engine, omit=("operation_logs", "auth_audit_logs", "user_tokens"))


def test_golden_bank_http_uses_observed_secure_session_and_rejects_bypass(client):
    # This first real request reproduces the old harness' UNOBSERVED_WRITE on
    # the actual bank endpoint, before any assertion about the new test wiring.
    created = client.post("/api/bank-accounts", headers=HEADERS, json=PAYLOAD)
    assert created.status_code == 200, created.text
    bank_id = _get_id(created, "bank_account")
    assert database.get_engine() is not _engine
    assert str(database.get_engine().url) == str(_engine.url)
    with database.SessionLocal() as actual:
        assert isinstance(actual, database.SecureSession)
        bank = actual.get(models.BankAccount, bank_id)
        assert bank.account_id == 1 and bank.balance_l4 == Decimal("0")
        assert actual.query(models.OperationLog).filter_by(
            account_id=1, entity_type="bank_account", entity_id=bank_id, operation="create").count() == 1

    baseline = _business_snapshot()
    denied = client.post("/api/bank-accounts", headers={**HEADERS, "Authorization": "Bearer invalid"},
                         json={**PAYLOAD, "account_number": "GOLDEN-AUTH-NEGATIVE"})
    assert denied.status_code == 401, denied.text
    assert _business_snapshot() == baseline
    wrong_uid = client.post("/api/bank-accounts", headers={**HEADERS, LEDGER_UID_HEADER: "0"*32},
                            json={**PAYLOAD, "account_number": "GOLDEN-UID-NEGATIVE"})
    assert wrong_uid.status_code == 409, wrong_uid.text
    assert wrong_uid.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"
    assert _business_snapshot() == baseline

    # Even through the same factory that served the legitimate HTTP call,
    # unauthenticated direct ORM writes are not a test-only bypass.
    with database.SessionLocal() as actual:
        actual.add(models.BankAccount(account_id=1, bank_name="拒绝直接写入",
                                      account_number="GOLDEN-DIRECT-NEGATIVE", balance_l4=Decimal("0")))
        with pytest.raises(BusinessError) as rejected:
            actual.flush()
        assert rejected.value.code == ErrorCode.SECURITY_VIOLATION
        actual.rollback()
    assert _business_snapshot() == baseline
