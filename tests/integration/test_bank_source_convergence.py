"""Real synthetic HTTP: bank opening allocation and exact reconciliation source authority."""
import pytest
from decimal import Decimal
from sqlalchemy import inspect, text
from helpers import make_headers, get_entity_id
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
    active = get_entity_id(_ok(client, "/api/opening-balances", opening_payload("2026-01-01","200.00",force=True)))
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
    new=get_entity_id(_ok(client,"/api/opening-balances",opening_payload("2026-02-01","300.00",force=True,items=[
        {"bank_account_id":a,"amount":"120.00"},{"bank_account_id":b,"amount":"180.00"},
    ])))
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
