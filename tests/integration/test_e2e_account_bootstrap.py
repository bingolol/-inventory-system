"""E2E 初始化只建真正的新账；历史身份错误仍由真实门卫拒绝。"""
import pytest

import database
from errors import BusinessError, ErrorCode
from finance_integration import CHART_OF_ACCOUNTS
from models import Account, BankAccount, OperationLog, TaxpayerTypeHistory
from models_finance import Ledger, LedgerAccount
from test_support.accounts import ensure_account_identity
from tests.integration.test_ledger_identity import _default, _physical_snapshot, _scoped


def test_e2e_bootstrap_is_read_only_for_existing_bound_account(client, db):
    book = _default(client)
    account = db.get(Account, book["id"])
    ledger = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one()
    assert account.gl_ownership_verified
    assert {code for code, _, _ in CHART_OF_ACCOUNTS} <= {
        row.code for row in db.query(LedgerAccount.code).filter_by(ledger_id=ledger.id)
    }
    before = _physical_snapshot(db.get_bind())
    ensure_account_identity()
    ensure_account_identity()
    assert _physical_snapshot(db.get_bind()) == before

    bank = _scoped(client, "POST", "/api/bank-accounts", book, json={
        "bank_name": "合成已绑定账本合法零开户",
        "account_number": "SYNTH-E2E-BOUND-BANK", "balance": "0.00",
    })
    assert bank.status_code == 200, bank.text
    saved = db.get(BankAccount, bank.json()["id"])
    assert saved.account_id == account.id and saved.balance_l4 == 0
    assert db.query(Ledger).filter_by(account_uid=account.ledger_uid).one().id == ledger.id


@pytest.mark.parametrize("verified_flag", [True, False])
def test_e2e_bootstrap_never_claims_old_ledger_by_display_code(client, db, verified_flag):
    book = _default(client)
    account = db.get(Account, book["id"])
    ledger = db.query(Ledger).filter_by(account_uid=account.ledger_uid).one()
    original_engine = db.get_bind()
    original = _physical_snapshot(original_engine)
    account_id = account.id
    # 合成历史副本直接复现旧同 code 无 UID，不修改源库，不解除正式保护。
    db.load_history((ledger, {"account_uid": None}),
                    (account, {"gl_ownership_verified": verified_flag}))
    assert db.query(Ledger).filter_by(code=book["code"]).one().account_uid is None
    # 提前签发这一副本的真实登录，授权日志不混入拒绝的业务快照。
    assert client.get("/api/accounts").status_code == 200
    before = _physical_snapshot(db.get_bind())
    database.set_maintenance_mode(True)
    try:
        with pytest.raises(BusinessError) as refusal:
            ensure_account_identity()
        assert refusal.value.code == ErrorCode.LEDGER_OWNERSHIP_UNRESOLVED
    finally:
        database.set_maintenance_mode(False)
    assert _physical_snapshot(db.get_bind()) == before

    prior_log_ids = {row.id for row in db.query(OperationLog.id)}
    before_business = _physical_snapshot(db.get_bind(), omit=("operation_logs",))
    denied = _scoped(client, "POST", "/api/bank-accounts", book, json={
        "bank_name": "合成未核实旧账不准开户", "account_number": "SYNTH-E2E-UNBOUND", "balance": 0,
    })
    error = denied.json()["error"]
    if verified_flag:
        # 历史误标为 verified 才能到达 pre_commit；它仍必须完全回滚，留唯一拒绝审计。
        assert denied.status_code == 422, denied.text
        assert error["code"] == "RULE_VIOLATION"
        assert error["data"]["stage"] == "pre_commit"
        assert [item["rule_id"] for item in error["data"]["violations"]] == ["PRE_COMMIT"]
        assert _physical_snapshot(db.get_bind(), omit=("operation_logs",)) == before_business
        db.expire_all()
        failed = [row for row in db.query(OperationLog).all() if row.id not in prior_log_ids]
        assert len(failed) == 1
        assert (failed[0].account_id, failed[0].operation, failed[0].entity_type, failed[0].entity_id) == (
            account_id, "failed", "pre_commit_check", 0)
    else:
        # 明确未核实的账由更早的物理授权门拒绝；命令/审计及全表均不得新增。
        assert denied.status_code == 409, denied.text
        assert error["code"] == "LEDGER_OWNERSHIP_UNRESOLVED"
        assert "stage" not in error["data"]
        assert _physical_snapshot(db.get_bind()) == before
    assert _physical_snapshot(original_engine) == original


@pytest.mark.parametrize("fields, reason", [
    (None, "no_record"),
    ({"confirmation_status": "unconfirmed", "confirmed_at": None}, "unconfirmed"),
])
def test_e2e_bootstrap_never_invents_initial_taxpayer_identity(client, db, fields, reason):
    book = _default(client)
    history = db.query(TaxpayerTypeHistory).filter_by(
        account_id=book["id"], is_initial=True, superseded_by_id=None,
    ).one()
    assert history.confirmation_status == "confirmed"
    positive = _scoped(client, "GET", "/api/tax-report", book, params={"year": 2026, "quarter": 3})
    assert positive.status_code == 200, positive.text
    original_engine = db.get_bind()
    original = _physical_snapshot(original_engine)
    db.load_history((history, fields))
    assert client.get("/api/accounts").status_code == 200
    before = _physical_snapshot(db.get_bind())

    database.set_maintenance_mode(True)
    try:
        with pytest.raises(BusinessError) as refusal:
            ensure_account_identity()
        assert refusal.value.code == ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert refusal.value.data["reason"] == reason
    finally:
        database.set_maintenance_mode(False)
    assert _physical_snapshot(db.get_bind()) == before

    denied = _scoped(client, "GET", "/api/tax-report", book, params={"year": 2026, "quarter": 3})
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
    assert denied.json()["error"]["data"]["reason"] == reason
    assert _physical_snapshot(db.get_bind()) == before
    assert _physical_snapshot(original_engine) == original
