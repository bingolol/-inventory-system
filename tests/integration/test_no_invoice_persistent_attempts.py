
"""持久原次只在独立测试库写；账套代际由真实账套模型提供。"""
from concurrent.futures import ThreadPoolExecutor

import pytest

import models
from models_facts import PendingNoInvoiceAttempt
from models_finance import AccountMove
from test_support.auth import ensure_test_user, issue_test_token
from tests.factories import api_create_customer, api_create_product, api_create_supplier
from tests.helpers import get_account_id, make_headers

pytestmark = pytest.mark.integration


def _obj(response, code=200):
    assert response.status_code == code, response.text
    return response.json()


def _setup(client, db, entry):
    account = db.get(models.Account, get_account_id())
    token = issue_test_token(db, ensure_test_user(db=db, account_id=account.id))
    headers = {
        **make_headers(account_id=account.id), "X-Ledger-UID": account.ledger_uid,
        "Authorization": f"Bearer {token}",
    }
    sale = entry == "sales"
    product_id, _ = api_create_product(client, headers, track_inventory=not sale)
    create_partner = api_create_customer if sale else api_create_supplier
    partner_id, _ = create_partner(client, headers)
    data = {
        "business_date": "2026-06-10", "payment_status": "unpaid",
        "idempotency_key": "not-a-server-attempt-key", "notes": "合成原备注",
        "evidence": "合成原凭据",
        ("customer_id" if sale else "supplier_id"): partner_id,
        "items": [
            {"product_id": product_id, "quantity": 1,
             ("gross_unit_price" if sale else "unit_price"): "174.50"}
        ],
    }
    if not sale:
        data.update(purpose="resale", payment_method="company")
    return account, headers, data


def _orders(db, entry, account_id):
    model = models.SaleOrder if entry == "sales" else models.PurchaseOrder
    db.expire_all()
    return db.query(model).filter_by(account_id=account_id).order_by(model.id).all()


@pytest.mark.parametrize("entry", ["sales", "purchases"])
def test_durable_reserve_execute_replay_ack_and_legitimate_second(
        client, db, fresh_tables, entry):
    account, headers, data = _setup(client, db, entry)
    base = f"/api/{entry}/no-invoice/attempt"
    initial = _obj(client.get(base, headers=headers))
    assert initial["attempt"] is None
    different = {**data, "notes": "并发另一窗口的草稿，不能覆盖"}
    def reserve_raw(body):
        return client.post(base, json=body, headers=headers)
    def reserve(body):
        return _obj(reserve_raw(body))
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(reserve_raw, (data, different)))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner_index = next(i for i, response in enumerate(responses) if response.status_code == 200)
    winner = responses[winner_index].json()
    rejected = responses[1 - winner_index].json()["error"]
    assert winner["created"] is True and rejected["code"] == "DUPLICATE_ENTRY"
    key = winner["attempt"]["attempt_id"]
    assert rejected["data"]["attempt_id"] == key
    winning_body = (data, different)[winner_index]
    same = reserve(winning_body)
    assert same["created"] is False and same["attempt"]["attempt_id"] == key
    assert _orders(db, entry, account.id) == []
    assert db.query(AccountMove).count() == 0
    assert "合成原凭据" not in str(winner)
    assert "合成原备注" not in str(winner)
    reserved = db.get(PendingNoInvoiceAttempt, key)
    assert reserved.request_key != data["idempotency_key"]
    reserved_key = reserved.request_key
    for token in ("f" * 32, ""):
        response = client.get(base, headers={**headers, "X-Ledger-UID": token})
        assert response.status_code == 409, response.text
        assert "合成原凭据" not in response.text
    assert _obj(client.get(base, headers=headers))["attempt"]["state"] == "reserved"

    def execute():
        return _obj(client.post(f"{base}/{key}/execute", headers=headers))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: execute(), range(2)))
    assert sorted(result["replay"] for result in results) == [False, True]
    assert results[0]["attempt"]["receipt"] == results[1]["attempt"]["receipt"]
    new_read = _obj(client.get(base, headers=headers))["attempt"]
    assert new_read["state"] == "committed" and new_read["attempt_id"] == key
    assert len(_orders(db, entry, account.id)) == 1
    order = _orders(db, entry, account.id)[0]
    assert order.notes == winning_body["notes"]
    assert order.idempotency_key == reserved_key
    stored = db.get(PendingNoInvoiceAttempt, key)
    assert stored.request_json is None
    assert db.query(AccountMove).count() == 1

    stale = reserve(data)
    assert stale["created"] is False and stale["attempt"]["attempt_id"] == key
    assert client.delete(f"{base}/{key}", params={"disposition": "discard_not_recorded"},
                         headers=headers).status_code in (400, 422)
    _obj(client.delete(f"{base}/{key}", params={"disposition": "acknowledge_recorded"},
                       headers=headers))
    assert client.post(f"{base}/{key}/execute", headers=headers).status_code == 404

    created = reserve(data)
    assert created["created"] is True and created["attempt"]["attempt_id"] != key
    _obj(client.post(f"{base}/{created['attempt']['attempt_id']}/execute", headers=headers))
    assert len(_orders(db, entry, account.id)) == 2
    assert db.query(AccountMove).count() == 2


def test_no_leak_or_write_for_second_user_and_wrong_generation(client, db, fresh_tables):
    account, headers, data = _setup(client, db, "sales")
    base = "/api/sales/no-invoice/attempt"
    reserved = _obj(client.post(base, json=data, headers=headers))["attempt"]
    attempt = reserved["attempt_id"]
    other = ensure_test_user(db=db, account_id=account.id, username="second-human-no-invoice")
    other_headers = {**headers, "Authorization": f"Bearer {issue_test_token(db, other)}"}
    assert _obj(client.get(base, headers=other_headers))["attempt"] is None
    denied = client.post(f"{base}/{attempt}/execute", headers=other_headers)
    assert denied.status_code == 404 and reserved["attempt_id"] not in denied.text
    diff_generation = client.post(f"{base}/{attempt}/execute",
                                  headers={**headers, "X-Ledger-UID": "e" * 32})
    assert diff_generation.status_code == 409, diff_generation.text
    assert len(_orders(db, "sales", account.id)) == 0
    assert db.query(AccountMove).count() == 0


def test_rejected_and_proven_unposted_intent_can_be_discarded(client, db, fresh_tables):
    account, headers, data = _setup(client, db, "sales")
    base = "/api/sales/no-invoice/attempt"
    data["items"][0]["product_id"] = 999999
    attempt = _obj(client.post(base, json=data, headers=headers))["attempt"]["attempt_id"]
    rejected = client.post(f"{base}/{attempt}/execute", headers=headers)
    assert rejected.status_code == 404, rejected.text
    assert _obj(client.get(base, headers=headers))["attempt"]["state"] == "reserved"
    assert len(_orders(db, "sales", account.id)) == 0
    assert db.query(AccountMove).count() == 0
    _obj(client.delete(f"{base}/{attempt}", params={"disposition": "discard_not_recorded"},
                       headers=headers))
    assert _obj(client.get(base, headers=headers))["attempt"] is None


def test_receipt_and_order_have_one_commit_point(client, db, fresh_tables, monkeypatch):
    import uow

    account, headers, body = _setup(client, db, "sales")
    base = "/api/sales/no-invoice/attempt"
    attempt = _obj(client.post(base, headers=headers, json=body))["attempt"]["attempt_id"]
    old_guard = uow._commit_guard
    fired = []

    def fail_after_order_and_receipt_were_staged(session, touched):
        if old_guard:
            old_guard(session, touched)
        row = session.get(PendingNoInvoiceAttempt, attempt)
        if row is not None and row.result_order_id is not None:
            assert session.get(models.SaleOrder, row.result_order_id) is not None
            fired.append(row.result_order_id)
            raise RuntimeError("fixture-only forced rollback at the commit boundary")

    with monkeypatch.context() as m:
        m.setattr(uow, "_commit_guard", fail_after_order_and_receipt_were_staged)
        with pytest.raises(RuntimeError, match="fixture-only forced rollback"):
            client.post(f"{base}/{attempt}/execute", headers=headers)
    assert len(fired) == 1
    assert _orders(db, "sales", account.id) == []
    assert db.query(AccountMove).count() == 0
    assert _obj(client.get(base, headers=headers))["attempt"]["state"] == "reserved"

    saved = _obj(client.post(f"{base}/{attempt}/execute", headers=headers))
    assert saved["attempt"]["state"] == "committed"
    assert len(_orders(db, "sales", account.id)) == 1
    assert db.query(AccountMove).count() == 1
    assert _obj(client.get(base, headers=headers))["attempt"]["receipt"] == saved["attempt"]["receipt"]


def test_empty_ledger_with_unresolved_attempt_cannot_be_deleted(client, db, fresh_tables):
    account, headers, data = _setup(client, db, "sales")
    created = _obj(client.post("/api/accounts", headers=headers, json={
        "code": "qa-unresolved-delete", "name": "合成未决原次删除保护",
        "type": "company", "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    }))
    target = {**headers, "X-Account-ID": str(created["id"]), "X-Ledger-UID": created["ledger_uid"]}
    data["customer_id"] = None
    attempt = _obj(client.post("/api/sales/no-invoice/attempt", headers=target,
                               json=data))["attempt"]["attempt_id"]
    scope = {**target, "X-Ledger-Revision": str(created["lifecycle_revision"])}
    retirement = {"confirm_retirement": True, "reason": "测试未决原次的空账保护"}
    blocked = client.request("DELETE", f"/api/accounts/{created['id']}", headers=scope, json=retirement)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "ACCOUNT_HAS_BUSINESS_DATA"
    assert _obj(client.get("/api/sales/no-invoice/attempt", headers=target))["attempt"]["attempt_id"] == attempt
    assert _orders(db, "sales", created["id"]) == []
    _obj(client.delete(f"/api/sales/no-invoice/attempt/{attempt}", headers=target,
                       params={"disposition": "discard_not_recorded"}))
    # Discarding the draft does not erase the actual audited control history.
    after_discard = client.request("DELETE", f"/api/accounts/{created['id']}", headers=scope, json=retirement)
    assert after_discard.status_code == 409, after_discard.text
    assert after_discard.json()["error"]["code"] == "ACCOUNT_HAS_BUSINESS_DATA"
    assert db.get(models.Account, created["id"]).lifecycle_state == "active"
    assert _obj(client.get("/api/sales/no-invoice/attempt", headers=target))["attempt"] is None


def test_missing_instance_or_copied_workspace_cannot_recover_old_attempt(client, db, fresh_tables, monkeypatch):
    import ledger_authority
    from instance_identity import get_runtime_identity

    account, headers, data = _setup(client, db, "sales")
    base = "/api/sales/no-invoice/attempt"
    reserved = _obj(client.post(base, headers=headers, json=data))["attempt"]
    attempt = reserved["attempt_id"]
    response = client.post(f"{base}/{attempt}/execute", headers={**headers, "X-Instance-ID": "fictional-instance"})
    assert response.status_code == 409, response.text
    assert attempt not in response.text
    # A same-generation DB copy must not claim another physical workspace's unresolved original.
    with monkeypatch.context() as m:
        m.setattr(ledger_authority, "get_runtime_identity",
                  lambda: {**get_runtime_identity(), "workspace_id": "copied-isolated-workspace"})
        for call in (lambda: client.get(base, headers=headers),
                     lambda: client.post(base, headers=headers, json=data)):
            denied = call()
            assert denied.status_code == 409, denied.text
            assert attempt not in denied.text
        denied = client.post(f"{base}/{attempt}/execute", headers=headers)
        assert denied.status_code == 404, denied.text
    assert _obj(client.get(base, headers=headers))["attempt"]["attempt_id"] == attempt
    assert _orders(db, "sales", account.id) == []
    assert db.query(AccountMove).count() == 0


@pytest.mark.parametrize("entry", ["sales", "purchases"])
def test_committed_receipt_replays_original_and_current_reversal(client, db, fresh_tables, entry):
    account, headers, data = _setup(client, db, entry)
    base = f"/api/{entry}/no-invoice/attempt"
    token = _obj(client.post(base, json=data, headers=headers))["attempt"]["attempt_id"]
    first = _obj(client.post(f"{base}/{token}/execute", headers=headers))["attempt"]["receipt"]
    order_id = first["order_id"]
    db.expire_all()
    committed = db.get(PendingNoInvoiceAttempt, token)
    original_key = committed.request_key
    assert db.query(AccountMove).count() == 1
    _obj(client.post(f"/api/{entry}/{order_id}/cancel", headers=headers))
    db.expire_all()
    all_moves = db.query(AccountMove).order_by(AccountMove.id).all()
    assert len(all_moves) == 2 and all_moves[1].is_reversal
    assert all_moves[1].reversed_entry_id == all_moves[0].id
    assert len(_orders(db, entry, account.id)) == 1
    assert _orders(db, entry, account.id)[0].status == "cancelled"
    state = _obj(client.get(base, headers=headers))["attempt"]
    replay = _obj(client.post(f"{base}/{token}/execute", headers=headers))
    assert state["state"] == "committed" and replay["replay"]
    receipt = replay["attempt"]["receipt"]
    for field in ("order_no", "order_id", "total_price", "tax_amount"):
        assert receipt[field] == first[field], field
    assert receipt["current"]["order_status"] == "cancelled"
    assert receipt["current"]["posting_status"] == "reversed"
    assert receipt["current"]["reversal_move_ids"] == [all_moves[1].id]
    assert state["receipt"] == receipt
    direct = _obj(client.post(f"/api/{entry}/no-invoice", headers=headers,
                             json={**data, "idempotency_key": original_key}))
    assert direct["data"]["idempotent_replay"] is True
    assert direct["data"]["current"] == receipt["current"]
    assert direct["data"]["original_receipt"]["order_id"] == order_id
    assert db.query(AccountMove).count() == 2
    assert len(_orders(db, entry, account.id)) == 1


def test_real_hot_backup_contains_unexecuted_and_committed_original_controls(
        client, db, fresh_tables, tmp_path, monkeypatch):
    import json
    import sqlite3
    from contextlib import closing
    from io import BytesIO
    from zipfile import ZipFile
    from routers import backup as backup_router

    # IsolatedTestClient uses a dedicated engine, not the process workspace file.
    # Bind archive reads to that same synthetic engine, as in backup-integrity tests.
    monkeypatch.setattr(backup_router, "DB_PATH", db.bind.url.database)
    for key in ("BACKUP_ROOT", "UPLOADS_DIR", "PDFS_DIR"):
        monkeypatch.setattr(backup_router, key, str(tmp_path / key))
    account, headers, sale_data = _setup(client, db, "sales")
    _, _, purchase_data = _setup(client, db, "purchases")
    sale = "/api/sales/no-invoice/attempt"
    purchase = "/api/purchases/no-invoice/attempt"
    waiting = _obj(client.post(sale, headers=headers, json=sale_data))["attempt"]
    done = _obj(client.post(purchase, headers=headers, json=purchase_data))["attempt"]
    receipt = _obj(client.post(f"{purchase}/{done['attempt_id']}/execute", headers=headers))["attempt"]["receipt"]
    assert _orders(db, "sales", account.id) == []
    assert len(_orders(db, "purchases", account.id)) == 1
    assert db.query(PendingNoInvoiceAttempt).count() == 2
    backup = _obj(client.post("/api/backup/hot", headers=headers, json={}))
    fetched = client.get("/api/backup/download/" + backup["backup_file"], headers=headers)
    assert fetched.status_code == 200, fetched.text if fetched.status_code != 200 else ""
    restore = tmp_path / "isolated-control-slot-backup"
    restore.mkdir()
    with ZipFile(BytesIO(fetched.content)) as archive:
        assert archive.testzip() is None
        for name in archive.namelist():
            if name.endswith("/") or name != "inventory.db":
                continue
            (restore / name).write_bytes(archive.read(name))
    with closing(sqlite3.connect((restore / "inventory.db").as_uri()+"?mode=ro&immutable=1",uri=True)) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
        assert copy.execute("PRAGMA foreign_key_check").fetchall()==[]
        slots = dict((row[0], row[1:]) for row in copy.execute(
            "SELECT attempt_id,ledger_uid,request_key,request_json,result_order_id FROM pending_no_invoice_attempts"))
        assert set(slots) == {waiting["attempt_id"], done["attempt_id"]}
        wait_uid, wait_key, wait_json, wait_result = slots[waiting["attempt_id"]]
        done_uid, done_key, done_json, done_result = slots[done["attempt_id"]]
        assert wait_uid == done_uid == account.ledger_uid
        assert wait_json and json.loads(wait_json)["idempotency_key"] == wait_key and wait_result is None
        assert done_json is None and done_result == receipt["order_id"] and done_key != wait_key
        assert copy.execute("SELECT COUNT(*) FROM sale_orders WHERE account_id=?", (account.id,)).fetchone() == (0,)
        assert copy.execute("SELECT COUNT(*) FROM purchase_orders WHERE account_id=?", (account.id,)).fetchone() == (1,)
        audit = copy.execute("SELECT business_source FROM operation_logs WHERE account_id=? AND entity_type='purchase_order' AND entity_id=? AND operation='record_request'",
                             (account.id, receipt["order_id"])).fetchall()
        assert len(audit) == 1
        original = json.loads(audit[0][0])["original_receipt"]
        assert original["order_id"] == receipt["order_id"] and original["total_price"] == receipt["total_price"]
        assert "合成原凭据" not in json.dumps(original,ensure_ascii=False)
    assert _obj(client.get(purchase, headers=headers))["attempt"]["receipt"] == receipt
    assert _obj(client.get(sale, headers=headers))["attempt"]["attempt_id"] == waiting["attempt_id"]
