"""Deletion is restricted to unused empty master data; retain real historical source links."""
from decimal import Decimal
from tests.integration.test_opening_correction_478 import reviewed_opening_payload
import pytest
from sqlalchemy import inspect, text
from helpers import make_headers, get_entity_id
from factories import api_create_bank_account, api_create_product
from tests.integration.test_purchase_invoice_linked_advance_result import _physical

def _opening_payload(opening_date, *, bank="0", inventory="0", paid="0", receivable="0", items=None, bank_items=None, force=False):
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
    if bank_items is not None:
        payload["bank_items"] = bank_items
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
        _post(client, "/api/opening-balances", reviewed_opening_payload(client, _opening_payload("2026-02-01", paid="100.00", receivable="100.00", force=True), headers=H))
    bank_id, _ = api_create_bank_account(client, H, name="合成银行")
    if mode == "opening_before_bank":
        _post(client, f"/api/opening-balances/{opening_id}/bind-banks",
              {"bank_items": [{"bank_account_id": bank_id, "amount": "100.00"}]})
    if mode in ("bank_before_opening", "opening_rebuilt_to_zero", "second_unused_zero"):
        _post(client, "/api/opening-balances", _opening_payload(
            "2026-01-01", bank="100.00", paid="100.00",
            bank_items=[{"bank_account_id": bank_id, "amount": "100.00"}],
        ))
    if mode == "opening_rebuilt_to_zero":
        _post(client, "/api/opening-balances", reviewed_opening_payload(client, _opening_payload("2026-02-01", paid="100.00", receivable="100.00", force=True), headers=H))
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
    # Verify each actual scenario, not conditional checks that can silently
    # bypass a prerequisite. A cleared balance and an unreferenced row differ.
    bank_balance, ledger_balance, receivable, movements = {
        "opening_before_bank": (100, 100, 0, 0),
        "bank_before_opening": (100, 100, 0, 0),
        "protected_transaction": (1, 0, 0, 1),
        "opening_rebuilt_to_zero": (0, 0, 100, 0),
        "statement_zero": (0, 0, 0, 0),
        "transactions_to_zero": (0, 0, 0, 2),
        "second_unused_zero": (0, 100, 0, 0),
        "never_existed_during_old_opening": (0, 0, 100, 0),
        "unused_zero": (0, 0, 0, 0),
    }[mode]
    assert before_balance == Decimal(bank_balance)
    assert before_total == Decimal(ledger_balance)
    assert _ledger(db, "1122") == Decimal(receivable)
    assert db.query(BankTransaction).filter_by(bank_account_id=bank_id).count() == movements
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
        # The ordinary zero-account CRUD case previously repeated this
        # deletion in test_accrual_accounting; preserve its HTTP list readback.
        listed = client.get("/api/bank-accounts", headers=H)
        assert listed.status_code == 200, listed.text
        assert len(listed.json()["items"]) == {
            "unused_zero": 0, "second_unused_zero": 1, "never_existed_during_old_opening": 0,
        }[mode]
        assert {item["id"] for item in listed.json()["items"]} == {
            bank.id for bank in db.query(BankAccount).filter_by(account_id=1)}
        assert bank_id not in {item["id"] for item in listed.json()["items"]}
        assert _snap(db) == after
    else:
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "DUPLICATE_ENTRY"
        assert row is not None and row.balance_l4 == before_balance
        assert before_total == after_total and not diffs


def _legacy_zero_cache(client, db, product_id):
    # The current API correctly rejects a 0 -> 0 count; it must not invent
    # stock movement or a journal merely to produce a derived cache.
    before = _snap(db)
    rejected = client.put(f"/api/inventory/{product_id}", headers=H, json={
        "quantity": 0, "adjust_date": "2026-02-01", "reason": "真实核对空库存",
        "idempotency_key": "DELETE-EMPTY-COUNT",
    })
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert "实际盘点与当前库存相同，无库存或凭证调整" in error["data"]["details"]
    assert _snap(db) == before
    original = db.get_bind()
    original_rows = _physical(original)
    # The old unused cache is historical derived data, not a synthetic posted
    # zero adjustment. Keep the original guarded store physically unchanged.
    db.load_history()
    assert db.get_bind() is not original
    db.add(Inventory(account_id=1, product_id=product_id, quantity_l4=0,
                     average_cost_l4=Decimal("0"), total_value_l4=Decimal("0")))
    db.commit()
    # A copied database has its own real test session. Authenticate and read
    # the actual product before the deletion snapshot; token issuance is a
    # fixture prerequisite and must not be confused with a delete mutation.
    copied_product = client.get(f"/api/products/{product_id}", headers=H)
    assert copied_product.status_code == 200, copied_product.text
    assert copied_product.json()["id"] == product_id
    assert _physical(original) == original_rows
    return original, original_rows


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
        _post(client, "/api/opening-balances", reviewed_opening_payload(client, _opening_payload("2026-02-01", paid="300.00", receivable="300.00", force=True), headers=H))
    if mode == "adjustment_to_zero":
        gain = client.put(f"/api/inventory/{product_id}", headers=H, json={
            "quantity": 2, "unit_cost": 30, "adjust_date": "2026-02-01",
            "reason": "真实合成盘盈", "approved": True, "disposition": "gain",
            "idempotency_key": "DELETE-GAIN-TWO",
        })
        assert gain.status_code == 200, gain.text
        gained = db.query(Inventory).filter_by(account_id=1, product_id=product_id).one()
        assert gained.quantity_l4 == 2 and gained.total_value_l4 == Decimal("60.00")
        loss = client.put(f"/api/inventory/{product_id}", headers=H, json={
            "quantity": 0, "adjust_date": "2026-02-02",
            "reason": "真实合成盘亏", "approved": True, "disposition": "management",
            "idempotency_key": "DELETE-LOSS-TWO",
        })
        assert loss.status_code == 200, loss.text
    else:
        assert db.query(StockMove).filter(
            StockMove.product_id == product_id,
            StockMove.adjustment_request_key.in_(("DELETE-GAIN-TWO", "DELETE-LOSS-TWO")),
        ).count() == 0
    initial_engine = db.get_bind()
    legacy_origin = _legacy_zero_cache(client, db, product_id) if mode == "unused_zero_cache" else None
    db.expire_all()
    inv = db.query(Inventory).filter_by(product_id=product_id).one_or_none()
    before_qty = inv.quantity_l4 if inv else None
    before_value = inv.total_value_l4 if inv else None
    before_total = _ledger(db, "1405")
    before_stock_moves = db.query(StockMove).filter_by(product_id=product_id).count()
    quantity, value, posted_value, moves, receivable = {
        "opening_inventory": (10, 300, 300, 1, 0),
        "opening_rebuilt_to_zero": (0, 0, 0, 2, 300),
        "adjustment_to_zero": (0, 0, 0, 2, 0),
        "unused_zero_cache": (0, 0, 0, 0, 0),
        "unused_zero": (None, None, 0, 0, 0),
    }[mode]
    assert before_qty == quantity
    assert before_value == value
    assert before_total == Decimal(posted_value)
    assert before_stock_moves == moves
    assert _ledger(db, "1122") == Decimal(receivable)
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
        assert product is None and inv is None and after_total == before_total
        assert before_stock_moves == after_stock_moves
        expected_tables = {"products", "inventory"} if mode == "unused_zero_cache" else {"products"}
        assert set(diffs) == expected_tables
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
    if legacy_origin:
        original, original_rows = legacy_origin
        assert db.get_bind() is not original
        assert _physical(original) == original_rows
    else:
        assert db.get_bind() is initial_engine


def test_mcp_approved_product_delete_rechecks_real_source(client, db, monkeypatch):
    """A pending approval for unused master data must not delete newly posted stock."""
    import asyncio
    import json
    from mcp import types
    from commands import confirmation
    from mcp_server import account_context, tools
    from mcp_server.server import server
    from test_support.auth import test_auth_headers as authenticated_test_headers

    headers = {**H, **authenticated_test_headers(account_id=1, db=db)}
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", headers["Authorization"].removeprefix("Bearer "))
    monkeypatch.setattr(account_context, "_current_account_id", 0)
    monkeypatch.setattr(account_context, "_current_ledger_uid", None)
    monkeypatch.setattr(account_context, "_current_lifecycle_revision", None)
    product_id, _ = api_create_product(
        client, headers, name="合成审批商品", sku="DELETION-MCP",
        purchase_price="30.00", sale_price="50.00", track_inventory=True,
    )
    ctx = tools.get_connection_context({})
    assert ctx["current_account"] is None
    uid = next(book["ledger_uid"] for book in ctx["accounts"] if book["id"] == 1)
    selected = tools.set_current_account({
        "account_id": 1, "instance_id": ctx["identity"]["instance_id"], "ledger_uid": uid,
    })
    assert selected["current_account"]["id"] == 1
    assert selected["current_account"]["ledger_uid"] == uid
    handler = server.request_handlers[types.CallToolRequest]

    def call(arguments):
        raw = asyncio.run(handler(types.CallToolRequest(
            params=types.CallToolRequestParams(name="delete_product", arguments=arguments),
        )))
        result = getattr(raw, "root", raw)
        return result, json.loads(result.content[0].text)

    token_context = confirmation._auto_confirm.set(False)
    try:
        before_pending = _snap(db)
        _, pending = call({"product_id": product_id})
        assert pending["status"] == "pending_confirmation", pending
        assert _snap(db) == before_pending
        token = pending["confirm_token"]
        opening = client.post("/api/opening-balances", headers=headers, json=_opening_payload(
            "2026-01-01", inventory="300.00", paid="300.00",
            items=[{"product_id": product_id, "quantity": 10, "unit_cost": "30.00"}],
        ))
        assert opening.status_code == 200, opening.text
        approved = client.post(f"/api/confirm/{token}", headers=headers)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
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
