"""同账本并发收付款与跨账本隔离。通过业务接口验证最终余额、流水、凭证。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers
from models import BankAccount, BankTransaction, Payment, PurchaseOrder, Receipt, SaleOrder
from models_finance import AccountMove
from test_support.reconciliation_fixtures import _h, _no_invoice_sale
from tests.integration.test_cash_idempotency import _payment_payload
from tests.integration.test_independent_reconciliation_475 import _no_invoice_purchase
from tests.integration.test_payment_installments import _seed_bank
from tests.integration.test_sale_items_edit import _seed_stock

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _setup(client):
    bank = _seed_bank(client)
    supplier, _ = api_create_supplier(client, _h())
    product, _ = api_create_product(client, _h())
    order = _no_invoice_purchase(client, supplier, product, 2, "50.00")
    return bank, order


def _parallel(client, path, bodies):
    start = Barrier(len(bodies))

    def submit(body):
        start.wait(timeout=10)
        return client.post(path, headers=_h(), json=body)

    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        return list(pool.map(submit, bodies))


@pytest.mark.parametrize("retry", [False, True], ids=["last_payment", "same_request"])
def test_only_one_payment_for_last_balance(client, db, retry):
    bank, order = _setup(client)
    response = client.post("/api/payments", headers=_h(),
                           json=_payment_payload(order, "60.00", bank, key="first"))
    assert response.status_code == 200, response.text
    bodies = [_payment_payload(order, "40.00", bank, key=key)
              for key in ("last", "last" if retry else "last-b")]
    responses = _parallel(client, "/api/payments", bodies)
    db.expire_all()
    rows = db.query(Payment).filter_by(settled_entity_type="purchase_order",
                                       settled_entity_id=order).all()
    amounts = sorted(row.amount_l1 for row in rows)
    assert amounts == [40, 60], [(r.status_code, r.text) for r in responses]
    assert db.get(BankAccount, bank).balance_l4 == 900
    assert db.query(BankTransaction).filter_by(source_type="payment").count() == 2
    assert db.query(AccountMove).filter_by(source_type="payment", state="posted").count() == 2
    codes = sorted(r.status_code for r in responses)
    if retry:
        assert codes == [200, 200], [r.text for r in responses]
        assert len({get_entity_id(r.json()) for r in responses}) == 1
    else:
        assert codes == [200, 422], [r.text for r in responses]


def _receipt_payload(client, bank):
    product = _seed_stock(client)
    partner, _ = api_create_customer(client, _h())
    sale = _no_invoice_sale(client, product, 2, "101.00", customer_id=partner)
    return {
        "sale_order_id": sale, "amount": "50.00", "receipt_date": "2026-06-20T00:00:00",
        "receipt_method": "company", "bank_account_id": bank, "idempotency_key": "receipt-one",
    }


def test_concurrent_receipt_replay(client, db):
    bank = _seed_bank(client)
    payload = _receipt_payload(client, bank)
    responses = _parallel(client, "/api/receipts", [payload, payload])
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert len({get_entity_id(r.json()) for r in responses}) == 1
    db.expire_all()
    assert db.query(Receipt).count() == 1
    assert db.get(BankAccount, bank).balance_l4 == 1050
    assert db.query(BankTransaction).filter_by(source_type="receipt").count() == 1
    assert db.query(AccountMove).filter_by(source_type="receipt", state="posted").count() == 1


@pytest.mark.parametrize("kind", ["payment", "receipt"])
def test_concurrent_reversal_has_one_mirror(client, db, kind):
    bank, order = _setup(client)
    payload = (_payment_payload(order, "50.00", bank) if kind == "payment"
               else _receipt_payload(client, bank))
    path = f"/api/{kind}s"
    response = client.post(path, headers=_h(), json=payload)
    assert response.status_code == 200, response.text
    ident = get_entity_id(response.json())
    responses = _parallel(client, f"{path}/{ident}/reverse", [None, None])
    model = Payment if kind == "payment" else Receipt
    db.expire_all()
    assert db.query(model).filter(model.amount_l1 < 0).count() == 1
    assert db.get(BankAccount, bank).balance_l4 == 1000
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    assert len({r.json()["reversal_id"] for r in responses}) == 1
    original = db.query(AccountMove).filter_by(
        source_type=kind, source_id=ident, is_reversal=False).one()
    assert db.query(AccountMove).filter_by(reversed_entry_id=original.id).count() == 1


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_other_account_cannot_read_reverse_or_reuse_cash(client, db, kind):
    bank, order = _setup(client)
    payload = (_payment_payload(order, "50.00", bank, key="isolated") if kind == "payment"
               else _receipt_payload(client, bank))
    path = f"/api/{kind}s"
    created = client.post(path, headers=_h(), json=payload)
    assert created.status_code == 200, created.text
    ident = get_entity_id(created.json())
    other = client.post("/api/accounts", headers=_h(), json={
        "name": "虚构隔离账本", "code": "SYN-CASH-ISO", "type": "company",
        "taxpayer_type": "general", "urban_tax_rate_tier": "city",
    })
    assert other.status_code == 200, other.text
    headers = make_headers(account_id=other.json()["id"])
    assert headers["X-Account-ID"] != _h()["X-Account-ID"]
    listing = client.get(path, headers=headers)
    assert listing.status_code == 200 and listing.json()["total"] == 0, listing.text
    assert client.get(f"{path}/{ident}", headers=headers).status_code == 404
    assert client.post(f"{path}/{ident}/reverse", headers=headers).status_code == 404
    attempt = client.post(path, headers=headers, json=payload)
    assert attempt.status_code in (404, 422), attempt.text
    db.expire_all()
    model = Payment if kind == "payment" else Receipt
    assert db.query(model).count() == 1
    assert db.get(BankAccount, bank).balance_l4 == (950 if kind == "payment" else 1050)
    assert db.query(BankTransaction).filter_by(source_type=kind).count() == 1
    assert db.query(AccountMove).filter_by(source_type=kind, state="posted").count() == 1
    assert db.query(AccountMove).filter_by(is_reversal=True).count() == 0


@pytest.mark.parametrize("kind", ["payment", "receipt"])
@pytest.mark.parametrize("first", ["simultaneous", "cash", "cancel"])
def test_no_unrefunded_cash_on_concurrently_cancelled_order(client, db, kind, first):
    bank, order = _setup(client)
    if kind == "payment":
        payload = _payment_payload(order, "50.00", bank)
        cancel = f"/api/purchases/{order}/cancel"
        entity = PurchaseOrder
        model = Payment
    else:
        payload = _receipt_payload(client, bank)
        order = payload["sale_order_id"]
        cancel = f"/api/sales/{order}/cancel"
        entity = SaleOrder
        model = Receipt
    start = Barrier(2)

    def perform(url, body):
        start.wait(timeout=10)
        return client.post(url, headers=_h(), json=body)

    path = f"/api/{kind}s"
    if first == "cash":
        with _wait_for_writer(client, cancel, None) as pending:
            cash = client.post(path, headers=_h(), json=payload)
        cancelled = pending.result()
    elif first == "cancel":
        with _wait_for_writer(client, path, payload) as pending:
            cancelled = client.post(cancel, headers=_h())
        cash = pending.result()
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:
            posted = pool.submit(perform, path, payload)
            second = pool.submit(perform, cancel, None)
            cash, cancelled = posted.result(), second.result()
    assert sorted([cash.status_code, cancelled.status_code])[0] == 200
    assert sorted([cash.status_code, cancelled.status_code])[1] in (409, 422), (
        cash.text, cancelled.text)
    db.expire_all()
    cash_won = cash.status_code == 200
    assert first == "simultaneous" or cash_won == (first == "cash")
    assert db.get(entity, order).status == ("completed" if cash_won else "cancelled")
    assert db.query(model).count() == int(cash_won)
    assert db.query(BankTransaction).filter_by(source_type=kind).count() == int(cash_won)
    assert db.query(AccountMove).filter_by(source_type=kind, state="posted").count() == int(cash_won)
    change = 50 if kind == "receipt" else -50
    assert db.get(BankAccount, bank).balance_l4 == 1000 + (change if cash_won else 0)


@contextmanager
def _wait_for_writer(client, path, body):
    """让第一个请求在取得写锁之前等待，另一请求先提交。所有业务检查照常执行。"""
    ready, proceed = Event(), Event()

    def pause(conn, cursor, statement, parameters, context, many):
        sql = statement.strip().upper()
        first_write = not cursor.connection.in_transaction and sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
        if not ready.is_set() and (sql == "BEGIN IMMEDIATE" or first_write):
            ready.set()
            if not proceed.wait(timeout=45):
                raise TimeoutError("等待另一请求完成超时")

    event.listen(Engine, "before_cursor_execute", pause)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, path, headers=_h(), json=body)
            assert ready.wait(timeout=15), "请求未进入写入事务"
            try:
                yield pending
            finally:
                proceed.set()
    finally:
        event.remove(Engine, "before_cursor_execute", pause)


@pytest.mark.parametrize("action", ["payment", "receipt", "cancel", "reverse"])
def test_month_closed_while_waiting_for_write(client, db, action):
    from tests.integration.test_period_lock_464 import _close, _error, _snapshot

    bank, order = _setup(client)
    path, body = "/api/payments", _payment_payload(order, "50.00", bank)
    if action == "receipt":
        path, body = "/api/receipts", _receipt_payload(client, bank)
        assert db.get(SaleOrder, body["sale_order_id"]).status == "completed"
        assert db.query(Receipt).count() == 0
    elif action == "cancel":
        path, body = f"/api/purchases/{order}/cancel", None
        assert db.get(PurchaseOrder, order).status == "completed"
    elif action == "reverse":
        created = client.post(path, headers=_h(), json=body)
        assert created.status_code == 200, created.text
        path, body = f"/api/payments/{get_entity_id(created.json())}/reverse", None
        assert db.get(BankAccount, bank).balance_l4 == 950
    else:
        assert action == "payment" and db.query(Payment).count() == 0
    with _wait_for_writer(client, path, body) as pending:
        _close(client, "2026-06")
        closed = _snapshot(db)
    response = pending.result()
    assert response.status_code == 409, response.text
    assert _error(response)["code"] == "PERIOD_CLOSED"
    assert _snapshot(db) == closed


def test_queued_retry_after_success_and_close_returns_original(client, db):
    from tests.integration.test_period_lock_464 import _close, _snapshot

    bank, order = _setup(client)
    body = _payment_payload(order, "50.00", bank, key="retry-after-close")
    with _wait_for_writer(client, "/api/payments", body) as pending:
        first = client.post("/api/payments", headers=_h(), json=body)
        assert first.status_code == 200, first.text
        _close(client, "2026-06")
        closed = _snapshot(db)
    replay = pending.result()
    assert replay.status_code == 200, replay.text
    assert get_entity_id(replay.json()) == get_entity_id(first.json())
    assert _snapshot(db) == closed
    assert db.get(BankAccount, bank).balance_l4 == 950


def test_two_close_requests_post_profit_only_once(client, db):
    from tests.integration.test_month_end_shared_check_485 import _clean_sale_receipt
    from models_finance import AccountPeriod

    _clean_sale_receipt(client)
    body = {"period": "2026-06", "require_confirm": True}
    results = _parallel(client, "/api/finance/month-close", [body, body])
    assert [r.status_code for r in results] == [200, 200], [r.text for r in results]
    assert sum(r.json()["period_close"]["status"] == "skipped" for r in results) == 1
    db.expire_all()
    assert db.query(AccountPeriod).filter_by(name="2026-06", state="closed").count() == 1
    assert db.query(AccountMove).filter_by(source_type="period_close", state="posted").count() == 1
