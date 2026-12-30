"""Deletion is restricted to unused empty master data; retain real historical source links."""
from decimal import Decimal
import pytest
from sqlalchemy import inspect, text
from helpers import make_headers, get_entity_id
from factories import api_create_bank_account, api_create_product
def _opening_payload(opening_date, *, bank="0", inventory="0", paid="0", receivable="0", items=None, force=False):
    payload = {
        "date": opening_date,
        "cash_balance": "0",
        "bank_balance": bank,
        "accounts_receivable": receivable,
        "inventory_value": inventory,
        "fixed_assets_original": "0",
        "accumulated_depreciation": "0",
        "intangible_assets_original": "0",
        "accumulated_amortization": "0",
        "accounts_payable": "0",
        "tax_payable": "0",
        "long_term_borrowings": "0",
        "paid_in_capital": paid,
        "retained_earnings": "0",
        "force": bool(force),
    }
    if items is not None:
        payload["items"] = items
    return payload



from models import BankAccount, BankTransaction, Inventory, StockMove, Product
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="user", account_id=1)
pytestmark = pytest.mark.integration

@pytest.fixture(autouse=True)
def _isolate(fresh_tables):
    yield

def _post(client, path, body):
    r = client.post(path, headers=H, json=body)
    assert r.status_code == 200, r.text
    return r

def _ledger(db, code):
    return sum((Decimal(str(l.debit_l2))-Decimal(str(l.credit_l2)) for l in
        db.query(AccountMoveLine).join(AccountMove).join(LedgerAccount).filter(
            AccountMove.state=="posted", LedgerAccount.code==code)), Decimal("0")).quantize(Decimal("0.01"))

def _snap(db):
    db.expire_all()
    # exclude audit tables only, preserve all other tables and values, not only counts.
    excluded = {"operation_logs", "audit_logs", "auth_audit_logs", "pre_commit_check_logs", "pending_confirms", "pending_command_confirms"}
    data = {}
    for table in inspect(db.bind).get_table_names():
        if table not in excluded and not table.startswith("sqlite_"):
            rows = db.execute(text('SELECT * FROM "'+table.replace('"','""')+'"')).all()
            data[table] = sorted([tuple(map(str, row)) for row in rows])
    db.rollback()
    return data

def _changes(before, after):
    return {k: (len(rows), len(after[k])) for k, rows in before.items() if rows != after[k]}

@pytest.mark.parametrize("mode", [
    "opening_before_bank", "bank_before_opening", "protected_transaction",
    "opening_rebuilt_to_zero", "statement_zero", "transactions_to_zero",
    "second_unused_zero", "never_existed_during_old_opening", "unused_zero",
])
def test_delete_bank_account(client, db, mode):
    opening_id = None
    if mode in ("opening_before_bank", "never_existed_during_old_opening"):
        opening = _post(client, "/api/opening-balances", _opening_payload("2026-01-01", bank="100.00", paid="100.00"))
        opening_id = get_entity_id(opening.json())
    if mode == "never_existed_during_old_opening":
        _post(client, "/api/opening-balances", _opening_payload("2026-02-01", paid="100.00", receivable="100.00", force=True))
    bank_id, _ = api_create_bank_account(client, H, name="合成银行")
    if mode == "opening_before_bank":
        _post(client, f"/api/opening-balances/{opening_id}/bind-banks",
              {"bank_items": [{"bank_account_id": bank_id, "amount": "100.00"}]})
    if mode in ("bank_before_opening", "opening_rebuilt_to_zero", "second_unused_zero"):
        _post(client, "/api/opening-balances", _opening_payload("2026-01-01", bank="100.00", paid="100.00"))
    if mode == "opening_rebuilt_to_zero":
        _post(client, "/api/opening-balances", _opening_payload("2026-02-01", paid="100.00", receivable="100.00", force=True))
    if mode == "second_unused_zero":
        bank_id, _ = api_create_bank_account(client, H, name="未使用的第二户")
    if mode in ("protected_transaction", "transactions_to_zero"):
        _post(client, "/api/bank-transactions", {
            "bank_account_id": bank_id, "transaction_type": "inflow", "amount": "1.00",
            "transaction_date": "2026-02-01", "client_request_id_l1": "DELETION-CONTROL-1",
            "description": "隔离测试",
        })
    if mode == "transactions_to_zero":
        _post(client, "/api/bank-transactions", {
            "bank_account_id": bank_id, "transaction_type": "outflow", "amount": "1.00",
            "transaction_date": "2026-02-02", "client_request_id_l1": "DELETION-CONTROL-2",
            "description": "隔离测试",
        })
    if mode == "statement_zero":
        _post(client, "/api/bank/statement", {
            "bank_account_id": bank_id, "period_start": "2026-02-01", "period_end": "2026-02-28",
            "opening_balance": 0, "closing_balance": 0, "basis_source_type": "screenshot",
            "basis_source_detail": "合成银行原件编号 TEST", "basis_confirmed": True, "lines": [],
        })

    db.expire_all()
    before_balance = db.get(BankAccount, bank_id).balance_l4
    before_total = _ledger(db, "1002")
    if mode in ("opening_before_bank", "bank_before_opening"):
        assert before_balance == before_total == Decimal("100.00")
        assert db.query(BankTransaction).filter_by(bank_account_id=bank_id).count() == 0
    if mode in ("opening_rebuilt_to_zero", "statement_zero", "transactions_to_zero", "unused_zero", "second_unused_zero", "never_existed_during_old_opening"):
        assert before_balance == Decimal("0.00")
    if mode == "opening_rebuilt_to_zero":
        assert before_total == Decimal("0.00")
        assert _ledger(db, "1122") == Decimal("100.00")
    if mode == "second_unused_zero":
        assert before_total == Decimal("100.00")
    before = _snap(db)
    r = client.delete(f"/api/bank-accounts/{bank_id}", headers=H)
    db.expire_all()
    row = db.get(BankAccount, bank_id)
    after_total = _ledger(db, "1002")
    after = _snap(db)
    diffs = _changes(before, after)
    if mode in ("unused_zero", "second_unused_zero", "never_existed_during_old_opening"):
        assert r.status_code == 200, r.text
        assert row is None and before_total == after_total
        assert set(diffs) == {"bank_accounts"}
    else:
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "DUPLICATE_ENTRY"
        assert row is not None and row.balance_l4 == before_balance
        assert before_total == after_total and not diffs


@pytest.mark.parametrize("mode", [
    "opening_inventory", "opening_rebuilt_to_zero", "adjustment_to_zero", "unused_zero_cache", "unused_zero",
])
def test_delete_product(client, db, mode):
    product_id, _ = api_create_product(
        client, H, name="合成商品", sku="DELETION-SKU", purchase_price="30.00",
        sale_price="50.00", track_inventory=True, min_stock=0,
    )
    if mode in ("opening_inventory", "opening_rebuilt_to_zero"):
        _post(client, "/api/opening-balances", _opening_payload(
            "2026-01-01", inventory="300.00", paid="300.00",
            items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        ))
    if mode == "opening_rebuilt_to_zero":
        _post(client, "/api/opening-balances", _opening_payload("2026-02-01", paid="300.00", receivable="300.00", force=True))
    if mode == "adjustment_to_zero":
        for qty, day, disposition in ((2, "2026-02-01", "gain"), (0, "2026-02-02", "management")):
            r = client.put(f"/api/inventory/{product_id}", headers=H, json={
                "quantity": qty, "unit_cost": 30, "adjust_date": day,
                "reason": "真实合成盘点调整", "approved": True, "disposition": disposition,
            })
            assert r.status_code == 200, r.text
    if mode == "unused_zero_cache":
        r = client.put(f"/api/inventory/{product_id}", headers=H, json={
            "quantity": 0, "adjust_date": "2026-02-01", "reason": "核对空库存",
        })
        assert r.status_code == 200, r.text
    db.expire_all()
    inv = db.query(Inventory).filter_by(product_id=product_id).one_or_none()
    before_qty = inv.quantity_l4 if inv else None
    before_value = inv.total_value_l4 if inv else None
    before_total = _ledger(db, "1405")
    before_stock_moves = db.query(StockMove).filter_by(product_id=product_id).count()
    if mode == "opening_inventory":
        assert before_qty == 10 and before_value == before_total == Decimal("300.00")
        assert before_stock_moves == 1
    if mode in ("opening_rebuilt_to_zero", "adjustment_to_zero"):
        assert before_stock_moves >= 2
        assert before_qty == 0 and before_value == before_total == Decimal("0.00")
    if mode == "opening_rebuilt_to_zero":
        assert _ledger(db, "1122") == Decimal("300.00")
    if mode == "unused_zero_cache":
        assert before_qty == 0 and before_value == 0 and before_stock_moves == 0
    before = _snap(db)
    r = client.delete(f"/api/products/{product_id}", headers=H)
    db.expire_all()
    product = db.get(Product, product_id)
    inv = db.query(Inventory).filter_by(product_id=product_id).one_or_none()
    after_qty = inv.quantity_l4 if inv else None
    after_value = inv.total_value_l4 if inv else None
    after_total = _ledger(db, "1405")
    after_stock_moves = db.query(StockMove).filter_by(product_id=product_id).count()
    after = _snap(db)
    diffs = _changes(before, after)
    if mode in ("unused_zero", "unused_zero_cache"):
        assert r.status_code == 200, r.text
        assert product is None and after_total == before_total
        assert set(diffs) <= {"products", "inventory"}
    else:
        assert r.status_code == 409, r.text
        error = r.json()["error"]
        assert error["code"] == "PRODUCT_HAS_TRANSACTIONS"
        assert error["data"]["reason_code"] == "product_history_references"
        assert "库存流水、发票、退货、暂估或凭证" in error["message"]
        assert error["data"]["purchase_count"] == 0
        assert error["data"]["sale_count"] == 0
        assert product is not None
        assert before_qty == after_qty and before_value == after_value and before_total == after_total
        assert before_stock_moves == after_stock_moves and not diffs


def test_mcp_approved_product_delete_rechecks_real_source(client, db):
    """A pending approval for unused master data must not delete newly posted stock."""
    import asyncio
    import json
    from mcp import types
    from commands import confirmation
    from mcp_server import account_context, tools
    from mcp_server.server import server

    product_id, _ = api_create_product(
        client, H, name="合成审批商品", sku="DELETION-MCP",
        purchase_price="30.00", sale_price="50.00", track_inventory=True,
    )
    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": 1, "instance_id": identity["instance_id"]})
    handler = server.request_handlers[types.CallToolRequest]

    def call(arguments):
        raw = asyncio.run(handler(types.CallToolRequest(
            params=types.CallToolRequestParams(name="delete_product", arguments=arguments),
        )))
        result = getattr(raw, "root", raw)
        return result, json.loads(result.content[0].text)

    token_context = confirmation._auto_confirm.set(False)
    try:
        _, pending = call({"product_id": product_id})
        assert pending["status"] == "pending_confirmation", pending
        token = pending["confirm_token"]
        _post(client, "/api/opening-balances", _opening_payload(
            "2026-01-01", inventory="300.00", paid="300.00",
            items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        ))
        approved = client.post(f"/api/confirm/{token}", headers=H)
        assert approved.status_code == 200, approved.text
        assert _ledger(db, "1405") == Decimal("300.00")
        before = _snap(db)
        result, rejected = call({"product_id": product_id, "confirm_token": token})
        assert result.isError is True
        assert rejected["error"]["code"] == "PRODUCT_HAS_TRANSACTIONS", rejected
        assert db.get(Product, product_id) is not None
        assert _ledger(db, "1405") == Decimal("300.00")
        assert _snap(db) == before
    finally:
        confirmation._auto_confirm.reset(token_context)
        account_context._current_account_id = 0
