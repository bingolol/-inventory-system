"""Real synthetic HTTP: bank opening allocation and exact reconciliation source authority."""
import pytest
from decimal import Decimal
from sqlalchemy import inspect, text
from helpers import make_headers, get_entity_id
from tests.integration.test_opening_correction_478 import reviewed_opening_payload
from factories import api_create_bank_account
from models import BankAccount, OpeningBalance, OpeningBalanceBankAllocation, BankTransaction
from models_bank import BankStatement, BankReconciliation
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers("user", account_id=1)
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def opening_payload(day, amount, *, items=None, force=False):
    value = str(amount)
    return {
        "date": day, "cash_balance": "0", "bank_balance": value,
        "accounts_receivable": "0", "inventory_value": "0", "fixed_assets_original": "0",
        "accumulated_depreciation": "0", "intangible_assets_original": "0",
        "accumulated_amortization": "0", "accounts_payable": "0", "tax_payable": "0",
        "long_term_borrowings": "0", "paid_in_capital": value, "retained_earnings": "0",
        "force": force, **({"bank_items": items} if items is not None else {}),
    }


def _ok(client, path, body=None, *, params=None):
    r = client.post(path, headers=H, json=body, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _snap(db):
    db.expire_all()
    tables = inspect(db.bind).get_table_names()
    skip = {"operation_logs", "audit_logs", "auth_audit_logs", "pending_confirmations",
            "pending_command_confirms", "pending_confirms"}
    values = {
        table: sorted(tuple(map(str, row)) for row in db.execute(text('SELECT * FROM "' + table + '"')).all())
        for table in tables if table not in skip and not table.startswith("sqlite_")
    }
    db.rollback()
    return values


def _net(db, code="1002"):
    db.expire_all()
    rows = db.query(AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMove, AccountMove.id == AccountMoveLine.move_id,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.state == "posted", LedgerAccount.code == code,
    ).all()
    return sum((Decimal(str(d or 0))-Decimal(str(c or 0)) for d,c in rows), Decimal("0.00"))


def _bank_balances(db):
    db.expire_all()
    return {b.id: b.balance_l4 for b in db.query(BankAccount).all()}


def _bind(client, opening_id, items):
    return _ok(client, f"/api/opening-balances/{opening_id}/bind-banks", {"bank_items": items})


def _rejected_unchanged(client, db, path, *, body=None, params=None):
    before = _snap(db)
    r = client.post(path, headers=H, json=body, params=params)
    assert r.status_code in (409, 422, 404, 403), r.text
    assert _snap(db) == before
    return r.json()["error"]


def test_pending_earlier_rebuild_zero_opening_then_explicit_split(client, db):
    first = get_entity_id(_ok(client, "/api/opening-balances", opening_payload("2026-07-01","100.00")))
    active = get_entity_id(_ok(client, "/api/opening-balances", reviewed_opening_payload(client, opening_payload("2026-01-01","200.00",force=True), headers=H)))
    assert db.get(OpeningBalance, first).is_reversed
    assert db.get(OpeningBalance, active).bank_allocation_status == "pending"
    assert _net(db) == Decimal("200.00")
    before = db.query(AccountMove).count()
    a,_ = api_create_bank_account(client,H,name="合成甲")
    b,_ = api_create_bank_account(client,H,name="合成乙")
    assert _bank_balances(db) == {a:Decimal("0.00"),b:Decimal("0.00")}
    _rejected_unchanged(client,db,"/api/bank-accounts",body={
        "bank_name":"另户","account_number":"SYNTH-THIRD","balance":0,"opening_balance_id":active,
    })
    _rejected_unchanged(client,db,f"/api/opening-balances/{first}/bind-banks",
                        body={"bank_items":[{"bank_account_id":a,"amount":"100.00"}]})
    _rejected_unchanged(client,db,f"/api/opening-balances/{active}/bind-banks",
                        body={"bank_items":[{"bank_account_id":a,"amount":"60.00"},{"bank_account_id":b,"amount":"139.99"}]})
    parts=[{"bank_account_id":a,"amount":"60.00"},{"bank_account_id":b,"amount":"140.00"}]
    result = _bind(client,active,parts)
    assert _bank_balances(db) == {a:Decimal("60.00"),b:Decimal("140.00")}
    assert _net(db)==Decimal("200.00") and db.query(AccountMove).count()==before
    assert db.query(BankTransaction).count()==0
    assert db.query(OpeningBalanceBankAllocation).count()==2
    old = _snap(db)
    replay = _bind(client,active,list(reversed(parts)))
    assert replay["idempotent_replay"] and replay["bank_items"] == result["bank_items"]
    assert _snap(db)==old
    _rejected_unchanged(client,db,f"/api/opening-balances/{active}/bind-banks",
                        body={"bank_items":[{"bank_account_id":a,"amount":"70.00"},{"bank_account_id":b,"amount":"130.00"}]})
    for bank in (a,b):
        bef=_snap(db)
        denied=client.delete(f"/api/bank-accounts/{bank}",headers=H)
        assert denied.status_code == 409 and _snap(db)==bef
    original=client.get(f"/api/opening-balances/{active}",headers=H)
    assert original.status_code==200
    assert original.json()["bank_items"]==result["bank_items"] and not original.json()["can_bind"]


def test_multi_bank_opening_rebuild_preserves_original_allocations(client, db):
    a,_=api_create_bank_account(client,H,name="合成甲")
    b,_=api_create_bank_account(client,H,name="合成乙")
    _rejected_unchanged(client,db,"/api/opening-balances",body=opening_payload("2026-01-01","300.00"))
    old=get_entity_id(_ok(client,"/api/opening-balances",opening_payload("2026-01-01","300.00",items=[
        {"bank_account_id":a,"amount":"100.00"},{"bank_account_id":b,"amount":"200.00"},
    ])))
    assert _bank_balances(db)=={a:Decimal("100.00"),b:Decimal("200.00")}
    payload=opening_payload("2026-02-01","300.00",force=True,items=[
        {"bank_account_id":a,"amount":"120.00"},{"bank_account_id":b,"amount":"180.00"},
    ])
    new=get_entity_id(_ok(client,"/api/opening-balances",reviewed_opening_payload(client,payload,headers=H)))
    assert db.get(OpeningBalance,old).is_reversed
    assert _bank_balances(db)=={a:Decimal("120.00"),b:Decimal("180.00")}
    assert _net(db)==Decimal("300.00") and db.query(AccountMove).count()==3
    assert db.query(OpeningBalanceBankAllocation).filter_by(opening_balance_id=old).count()==2
    assert db.query(OpeningBalanceBankAllocation).filter_by(opening_balance_id=new).count()==2


def _entry(client, bank, amount):
    return _ok(client, "/api/bank/entry", {
        "bank_account_id":bank, "entry_type":"interest_income", "amount":amount,
        "transaction_date":"2026-03-15","description":"合成银行利息",
    })


def _statement(client, bank, *, closing="0.00", end="2026-03-31", confirmed=True, detail="合成原件甲"):
    return _ok(client,"/api/bank/statement",{
        "bank_account_id":bank,"period_start":"2026-03-01","period_end":end,
        "closing_balance":closing,"basis_source_type":"screenshot","basis_source_detail":detail,
        "basis_confirmed":confirmed,"lines":[],
    })


def test_pending_binding_with_actual_later_bank_activity_rejects(client, db):
    ob=get_entity_id(_ok(client,"/api/opening-balances",opening_payload("2026-01-01","100.00")))
    bank,_=api_create_bank_account(client,H)
    _entry(client,bank,1)
    assert _bank_balances(db)=={bank:Decimal("1.00")}
    _rejected_unchanged(client,db,f"/api/opening-balances/{ob}/bind-banks",
                        body={"bank_items":[{"bank_account_id":bank,"amount":"100.00"}]})


def test_reconcile_exact_accounts_statements_and_actual_posted_balance(client, db):
    a,_=api_create_bank_account(client,H,name="合成甲")
    b,_=api_create_bank_account(client,H,name="合成乙")
    _entry(client,a,100)
    _entry(client,b,200)
    assert _net(db)==Decimal("300.00")
    sa=_statement(client,a,closing="100.00",detail="合成甲原件1")["id"]
    alt=_statement(client,a,closing="110.00",detail="合成甲原件2")["id"]
    sb=_statement(client,b,closing="200.00",detail="合成乙原件")["id"]
    _rejected_unchanged(client,db,"/api/bank/reconcile",params={"period":"2026-03"})
    _rejected_unchanged(client,db,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":a})
    _rejected_unchanged(client,db,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":a,"statement_id":sb})
    ra=_ok(client,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":a,"statement_id":sa})
    rb=_ok(client,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":b,"statement_id":sb})
    assert ra["bank_account_id"]==a and ra["statement_id"]==sa and ra["book_balance"]==100
    assert rb["bank_account_id"]==b and rb["statement_id"]==sb and rb["book_balance"]==200
    assert ra["book_balance"]+rb["book_balance"]==float(_net(db))
    assert db.query(BankReconciliation).count()==2
    before=_snap(db)
    replay=_ok(client,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":a,"statement_id":sa})
    assert replay["idempotent_replay"] and replay["id"]==ra["id"] and _snap(db)==before
    _rejected_unchanged(client,db,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":a,"statement_id":alt})
    read=client.get("/api/bank/reconciliation",params={"period":"2026-03","bank_account_id":b,"statement_id":sb},headers=H)
    assert read.status_code==200 and read.json()["statement_id"]==sb and read.json()["book_balance"]==200


@pytest.mark.parametrize("mode,expected", [("unconfirmed","statement_unconfirmed"),("partial","statement_period_incomplete")])
def test_ineligible_original_never_generates_reconciliation(client,db,mode,expected):
    bank,_=api_create_bank_account(client,H)
    stmt=_statement(client,bank,confirmed=mode!="unconfirmed",end="2026-03-15" if mode=="partial" else "2026-03-31")
    read=client.get("/api/bank/reconciliation",params={"period":"2026-03","bank_account_id":bank,"statement_id":stmt["id"]},headers=H)
    assert read.status_code==200 and read.json()["eligible_statement_ids"]==[]
    assert read.json()["statement_candidates"][0]["reason_code"]==expected
    assert not read.json()["can_reconcile"]
    _rejected_unchanged(client,db,"/api/bank/reconcile",params={"period":"2026-03","bank_account_id":bank,"statement_id":stmt["id"]})
    assert db.query(BankReconciliation).count()==0


def test_exact_statement_replay_and_nonidentical_source(client,db):
    bank,_=api_create_bank_account(client,H)
    first=_statement(client,bank,detail="同一原件")
    before=_snap(db)
    repeat=_statement(client,bank,detail="同一原件")
    assert repeat["id"]==first["id"] and repeat["idempotent_replay"] and _snap(db)==before
    different=_statement(client,bank,detail="另一原件")
    assert different["id"]!=first["id"] and db.query(BankStatement).count()==2


def test_shared_bank_source_read_replay_and_wrong_bank_are_physical_zero_write(client, db, monkeypatch):
    from database import SessionLocal
    from commands.bank_reconcile import ImportBankStatement, ReconcileBank, ConfirmBankReconciliation
    from errors import BusinessError, ErrorCode
    from helpers import get_account_id, guarded_test_engine
    from commands.bank_reconciliation_observations import (require_current_reconciliation, read_actual_reconciliation_book)
    from services.bank_reconciliation_source import assert_reconciliation_source_current, calculate_reconciliation_balances
    from services.bank_account_source import require_bank_account
    from services.bank_action_source import require_bank_entry_account
    from engine_bank import BankEngine
    from engine_bank_reconcile import BankReconcileEngine
    from dataclasses import replace
    from test_support.command_session import signed_in
    from tests.integration.test_ledger_identity import _physical_snapshot, _new, _scoped

    aid = get_account_id()
    a, _ = api_create_bank_account(client, H, name="合成源甲")
    b, _ = api_create_bank_account(client, H, name="合成源乙")
    _entry(client, a, 100)
    sa = _statement(client, a, closing="100.00", detail="合成同一源甲")["id"]
    sb = _statement(client, b, detail="合成另一银行源乙")["id"]
    result = _ok(client, "/api/bank/reconcile",
                 params={"period": "2026-03", "bank_account_id": a, "statement_id": sa})
    foreign = _new(client, "合成银行读源隔离他账")
    foreign_bank_result = _scoped(client, "POST", "/api/bank-accounts", foreign, json={
        "bank_name": "合成他账银行", "account_number": "FOREIGN-READ-SOURCE", "balance": 0,
    })
    assert foreign_bank_result.status_code == 200, foreign_bank_result.text
    foreign_bank = foreign_bank_result.json()["id"]
    engine = guarded_test_engine(db)

    def write_engine_forbidden(*_args, **_kwargs):
        raise AssertionError("纯银行来源读取不能构造写引擎")

    # All real original records above were created normally. Disallow write
    # engine construction only inside the actual read/validation boundary.
    with SessionLocal() as session, signed_in(session, aid), monkeypatch.context() as read_only:
        read_only.setattr(BankEngine, "__init__", write_engine_forbidden)
        read_only.setattr(BankReconcileEngine, "__init__", write_engine_forbidden)
        assert session.get_bind() is engine
        before = _physical_snapshot(engine)
        for lock in (False, True):
            owned = require_bank_account(session, aid, a, lock=lock)
            assert owned.id == a and owned.account_id == aid
            assert require_bank_entry_account(session, aid, a, lock=lock).id == a
            for inaccessible in (foreign_bank, foreign_bank + 1000000):
                with pytest.raises(BusinessError) as not_owned:
                    require_bank_account(session, aid, inaccessible, lock=lock)
                assert not_owned.value.code is ErrorCode.BANK_ACCOUNT_NOT_FOUND
                assert not_owned.value.data == {"bank_account_id": inaccessible}
        original = ImportBankStatement(account_id=aid, operator="user", bank_account_id=a,
                                       period_start="2026-03-01", period_end="2026-03-31",
                                       closing_balance=Decimal("100.00"),
                                       basis_source_type="screenshot", basis_source_detail="合成同一源甲",
                                       basis_confirmed=True, lines=[])
        assert original.replay_if_already_applied(session)["id"] == sa
        facts = original.contract.validation[0].run(original, session)
        assert facts[0].id == a and facts[-1].id == sa

        command = ReconcileBank(account_id=aid, operator="user", bank_account_id=a,
                                period="2026-03", statement_id=sa)
        source_bank, statement, reconciliation = command.contract.validation[0].run(command, session)
        assert source_bank.id == a and source_bank.account_id == aid
        assert statement.id == sa and reconciliation.id == result["id"]
        confirmation = ConfirmBankReconciliation(account_id=aid, operator="user",
                                                  reconciliation_id=reconciliation.id)
        rec, stmt = require_current_reconciliation(confirmation, session)
        assert rec.id == reconciliation.id and stmt.id == sa
        confirmation_bank, confirmed_statement, selected_rec = confirmation.contract.validation[0].run(confirmation, session)
        assert confirmation_bank.id == a and confirmation_bank.account_id == aid
        assert confirmed_statement.id == sa and selected_rec.id == rec.id
        adjusted = calculate_reconciliation_balances(session, rec)
        assert adjusted == (rec.adjusted_book_l4, rec.adjusted_statement_l4, rec.balanced)
        assert adjusted == (Decimal("100.00"), Decimal("200.00"), False)
        actual = read_actual_reconciliation_book(rec)
        assert actual.amount == Decimal("100.00")
        assert assert_reconciliation_source_current(session, rec, actual_book=actual).id == sa
        for wrong_observation in (replace(actual, bank_account_id=b),
                                  replace(actual, amount=Decimal("101.00"))):
            with pytest.raises(BusinessError) as wrong_value:
                assert_reconciliation_source_current(session, rec, actual_book=wrong_observation)
            assert wrong_value.value.code is ErrorCode.VALIDATION_ERROR
            assert wrong_value.value.data["reason_code"] == "bank_book_source_changed"
        # Exact original selection is scoped by both the book and bank. A
        # foreign-bank original is indistinguishable from an absent original
        # within that scope; only a visible original can fail eligibility checks.
        missing = max(sa, sb) + 1000000
        assert session.get(BankStatement, sb).bank_account_id == b
        assert session.get(BankStatement, missing) is None
        for inaccessible in (sb, missing):
            wrong = ReconcileBank(account_id=aid, operator="user", bank_account_id=a,
                                  period="2026-03", statement_id=inaccessible)
            with pytest.raises(BusinessError) as denied:
                wrong.contract.validation[0].run(wrong, session)
            assert denied.value.code is ErrorCode.ORDER_NOT_FOUND
            assert denied.value.data == {"order_type": "银行对账原件", "order_id": inaccessible}
        wrong_period = ReconcileBank(account_id=aid, operator="user", bank_account_id=a,
                                     period="2026-04", statement_id=sa)
        with pytest.raises(BusinessError) as denied:
            wrong_period.contract.validation[0].run(wrong_period, session)
        assert denied.value.code is ErrorCode.VALIDATION_ERROR
        assert denied.value.data["reason_code"] == "statement_period_incomplete"
        assert _physical_snapshot(engine) == before

    # The actual write endpoint must preserve the same non-disclosure contract,
    # including zero changes to ALL physical tables and audits on either rejection.
    for inaccessible in (sb, missing):
        denied = client.post("/api/bank/reconcile", headers=H, params={
            "period": "2026-03", "bank_account_id": a, "statement_id": inaccessible})
        assert denied.status_code == 404, denied.text
        error = denied.json()["error"]
        assert error["code"] == "ORDER_NOT_FOUND", error
        assert error["data"] == {"order_type": "银行对账原件", "order_id": inaccessible}
        assert _physical_snapshot(engine) == before
    denied = client.post("/api/bank/reconcile", headers=H, params={
        "period": "2026-04", "bank_account_id": a, "statement_id": sa})
    assert denied.status_code == 422, denied.text
    error = denied.json()["error"]
    assert error["code"] == "VALIDATION_ERROR" and error["data"]["reason_code"] == "statement_period_incomplete"
    assert _physical_snapshot(engine) == before
    replay = _ok(client, "/api/bank/reconcile", params={
        "period": "2026-03", "bank_account_id": a, "statement_id": sa})
    assert replay["idempotent_replay"] and replay["id"] == result["id"] and replay["statement_id"] == sa
    assert _physical_snapshot(engine) == before

    # A real subsequent posted bank fact makes the earlier observation stale.
    # Its original stored 100 remains unchanged; fresh independent book is 101.
    _entry(client, a, 1)
    with SessionLocal() as session, signed_in(session, aid):
        before = _physical_snapshot(engine)
        actual_rec = session.get(BankReconciliation, result["id"])
        assert read_actual_reconciliation_book(actual_rec).amount == Decimal("100.00")
        with pytest.raises(BusinessError) as stale:
            confirmation.contract.validation[0].run(confirmation, session)
        assert stale.value.code is ErrorCode.VALIDATION_ERROR
        assert stale.value.data["reason_code"] == "bank_book_source_changed"
        assert _physical_snapshot(engine) == before


def test_reconciliation_matching_does_not_overwrite_new_statement_snapshot(client, db, monkeypatch):
    """An inconsistent newly created L1 snapshot is rejected, not repaired by matching."""
    from engine_bank_reconcile import BankReconcileEngine
    from tests.integration.test_ledger_identity import _physical_snapshot

    bank, _ = api_create_bank_account(client, H, name="合成期末原件快照")
    tx = _entry(client, bank, 100)["entity_id"]
    original = _ok(client, "/api/bank/statement", {
        "bank_account_id": bank, "period_start": "2026-03-01", "period_end": "2026-03-31",
        "opening_balance": "0.00", "closing_balance": "100.00",
        "basis_source_type": "system_query", "basis_source_detail": "合成实际期末原件",
        "basis_confirmed": True, "lines": [{"transaction_date": "2026-03-15",
                                           "amount": "100.00", "description": "合成已登记结息"}],
    })["id"]
    params = {"period": "2026-03", "bank_account_id": bank, "statement_id": original}
    path = "/api/bank/reconcile"

    def snapshot():
        db.rollback()
        return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))

    before = snapshot()
    create = BankReconcileEngine.create_reconciliation

    def wrong_snapshot(self, *args, **kwargs):
        rec = create(self, *args, **kwargs)
        assert self.created_new_reconciliation and rec.statement_balance_l1 == Decimal("100.00")
        # Simulate an internal writer bug between the actual constructor and
        # matching. No prior bank original or committed financial row is edited.
        rec.statement_balance_l1 = Decimal("101.00")
        return rec

    with monkeypatch.context() as injecting_bad_snapshot:
        injecting_bad_snapshot.setattr(BankReconcileEngine, "create_reconciliation", wrong_snapshot)
        rejected = client.post(path, headers=H, params=params)
    assert rejected.status_code == 409, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "DATA_INTEGRITY_ERROR"
    assert error["data"]["statement_id"] == original
    assert "原件期末余额" in error["data"]["details"]
    assert snapshot() == before

    # The same real bank original and legitimate request remain usable.
    result = _ok(client, path, params=params)
    assert result["statement_id"] == original and result["bank_account_id"] == bank
    assert result["statement_balance"] == result["book_balance"] == 100
    assert result["balanced"] is True
    db.expire_all()
    saved, = db.query(BankReconciliation).filter_by(bank_account_id=bank).all()
    assert saved.id == result["id"] and saved.statement_balance_l1 == Decimal("100.00")
    source = client.get(f"/api/bank/statement/{original}", headers=H)
    assert source.status_code == 200, source.text
    assert source.json()["closing_balance"] == 100
    assert source.json()["lines"][0]["matched_tx_ids"] == [tx]
