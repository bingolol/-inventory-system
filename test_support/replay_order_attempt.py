"""#378: actual authorized order attempts, certificate, invoice reversal and return.

The caller owns an isolated fresh company ledger, authenticates once and provides
its real checked-dispatch and exact closing fixture callbacks. These recipes
never seed orders, invoices, attempts, stocks or vouchers by ORM, and never
mint fake confirmation tokens or replace the real command dispatcher.

Each function accepts (db, dispatch_checked, close_period). dispatch_checked
takes (cmd, db) and uses the authenticated application's actual SecureSession;
close_period takes (db, YYYY-MM) and establishes the test-only closed state.
The result is the verified durable identity (attempt UUID / invoice / return ID).
"""
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
from uuid import uuid4

import pytest

import models
from account_codes import (
    ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, INVENTORY_GOODS,
    MAIN_BUSINESS_INCOME, VAT_INPUT, VAT_SMALL_SCALE,
)
from commands.attempt_commands import ExecuteBusinessAttempt, PrepareBusinessAttempt
from commands.orders import CreateInvoice, CreateNoInvoicePurchase, ReverseInvoice, ReturnOrder
from commands.orders._invoice import CertifyInvoice, UpdateInvoice
from commands.partner_commands import CreatePartner
from commands.product_commands import CreateProduct
from commands.taxpayer_commands import SwitchTaxpayerType
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger
from models_facts import PendingNoInvoiceAttempt
from models_finance import (
    AccountJournal, AccountMove, AccountMoveLine, AccountPartialReconcile, AccountPeriod, Ledger,
    LedgerAccount, LedgerAccountBalance, PurchaseReturn, SaleReturn, SaleReturnItem,
)
from schemas.order import NoInvoicePurchaseCreate
from services.accounting_periods import is_period_closed
from services.taxpayer_history import resolve_identity_record
from workspace import get_test_run_id

D = Decimal
DAY = date(2026, 6, 15)
PURCHASE_DAY = date(2026, 6, 10)
INVOICE_DAY = date(2026, 6, 12)
RETURN_DAY = date(2026, 6, 18)

# Physical rows, including their amounts, keys, dates, source links and logs.
# The closed period is included in replay snapshots, taken after the closing fixture.
# A replay must not mutate even an unrelated row in this isolated database.
TRACKED = (
    models.Account, models.TaxpayerTypeHistory, models.Product, models.Customer, models.Supplier,
    models.SaleOrder, models.SaleItem, models.PurchaseOrder, models.PurchaseItem,
    models.Invoice, models.InvoiceItem, models.PurchaseInvoiceDiscrepancy,
    models.Inventory, models.StockMove, models.ReturnAllocation,
    PurchaseReturn, SaleReturn, SaleReturnItem,
    models.Receipt, models.Payment, models.BankAccount, models.BankTransaction,
    models.PersonalAdvance, models.PersonalAdvanceRepayment, models.PersonalAdvanceRepaymentAllocation,
    Ledger, LedgerAccount, LedgerAccountBalance, AccountJournal, AccountPeriod,
    AccountMove, AccountMoveLine, AccountPartialReconcile,
    models.DocumentSequence, models.OperationLog, models.AuditLog, PendingNoInvoiceAttempt,
)
CONTROL_TABLES = {
    PendingNoInvoiceAttempt.__tablename__, models.OperationLog.__tablename__, models.AuditLog.__tablename__,
}
MONEY_TABLES = {
    models.Receipt.__tablename__, models.Payment.__tablename__,
    models.BankAccount.__tablename__, models.BankTransaction.__tablename__,
    models.PersonalAdvance.__tablename__, models.PersonalAdvanceRepayment.__tablename__,
    models.PersonalAdvanceRepaymentAllocation.__tablename__,
}


def _fresh(db):
    assert not (db.new or db.dirty or db.deleted), "fixture has uncommitted writes"
    db.rollback()
    db.expire_all()


def _snapshot(db):
    _fresh(db)
    return {
        model.__tablename__: tuple(tuple(row) for row in db.execute(
            model.__table__.select().order_by(*model.__table__.primary_key.columns)
        ))
        for model in TRACKED
    }


def _unchanged(before, after, names):
    assert {name: after[name] for name in names} == {name: before[name] for name in names}


def _context(db):
    assert get_test_run_id()
    # Existing #378 fixture selects book 1 with a signed synthetic administrator.
    # Resolve the actual authenticated principal and GL association, rather than
    # accepting a command caller's actor string as authority.
    scope = require_authorized_ledger(db, account_id=1)
    account = db.get(models.Account, scope.account_id)
    user = db.get(models.User, scope.authenticated_user_id)
    assert account.ledger_uid == scope.ledger_uid and scope.gl_ledger_id is not None
    assert user is not None and user.is_active and user.username
    return scope, {"account_id": scope.account_id, "operator": user.username}


def _set_identity(db, run, actor, taxpayer):
    """Explicit historical identity of the isolated company, via its real command."""
    account = db.get(models.Account, actor["account_id"])
    if resolve_identity_record(db, account, DAY)["taxpayer_type_l3"] != taxpayer:
        run(SwitchTaxpayerType(
            **actor, taxpayer_type=taxpayer, effective_date="2026-01-01",
            basis="合成验收原身份通知书 2026-01-01",
        ), db)
    _fresh(db)
    assert resolve_identity_record(db, db.get(models.Account, actor["account_id"]), DAY)[
        "taxpayer_type_l3"] == taxpayer


def _masters(db, run, actor, *, tracked, kind):
    tag = uuid4().hex[:12]
    product = run(CreateProduct(
        **actor, name=f"合成原商品-{tag}", sku=f"REPLAY-{tag.upper()}",
        category="测试商品" if tracked else "服务", unit="件" if tracked else "次",
        track_inventory=tracked, purchase_price=50 if tracked else 0,
        sale_price=113 if tracked else 101, min_stock=0, initial_stock=0,
    ), db)
    pid = product.id
    name = f"合成原往来-{kind}-{tag}"
    partner = run(CreatePartner(**actor, partner_type=kind, name=name,
                                confirm_duplicate_name=False), db)
    partner_id = partner.id
    _fresh(db)
    p = db.get(models.Product, pid)
    row = db.get(models.Customer if kind == "customer" else models.Supplier, partner_id)
    assert p.account_id == row.account_id == actor["account_id"]
    assert row.name == name and p.track_inventory_l3 is tracked
    return pid, partner_id, name


def _one_move(db, scope, kind, identity):
    return db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id, source_type=kind, source_id=identity,
        state="posted", is_reversal=False,
    ).one()


def _lines(db, scope, move_id):
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(LedgerAccount.ledger_id == scope.gl_ledger_id, AccountMoveLine.move_id == move_id).all()
    actual = {}
    for code, debit, credit in rows:
        actual[code] = actual.get(code, D(0)) + debit - credit
    assert rows and sum(actual.values(), D(0)) == 0
    return actual


def _closed(db, close_period, actor, day):
    close_period(db, f"{day.year:04d}-{day.month:02d}")
    _fresh(db)
    assert is_period_closed(db, actor["account_id"], day)


def _assert_error_unchanged(db, run, cmd, code, before):
    with pytest.raises(BusinessError) as failure:
        run(cmd, db)
    assert failure.value.code is code
    assert _snapshot(db) == before


def _control_logs(db, actor, identity, operation):
    logs = db.query(models.OperationLog).filter_by(
        account_id=actor["account_id"], entity_type="account", entity_id=actor["account_id"],
        operation=operation,
    ).all()
    matching = [row for row in logs if (row.business_source or {}).get("attempt_id") == identity]
    assert len(matching) == 1 and matching[0].operator == actor["operator"]
    assert matching[0].business_source["entry"] == "sale"


def _attempt_setup(db, run, actor):
    _set_identity(db, run, actor, "small_scale")
    product, customer, _ = _masters(db, run, actor, tracked=False, kind="customer")
    payload = {
        "customer_id": customer, "business_date": DAY.isoformat(), "payment_status": "unpaid",
        "items": [{"product_id": product, "quantity": 1, "gross_unit_price": "101.00"}],
        "idempotency_key": "client-" + uuid4().hex, "notes": "合成真实维修服务原次",
    }
    return payload


def _prepare(db, run, actor, scope, payload):
    before = _snapshot(db)
    first = run(PrepareBusinessAttempt(**actor, entry="sale", payload=deepcopy(payload)), db)
    assert first["created"] is True and first["replay"] is False
    info = first["attempt"]
    identity = info["attempt_id"]
    assert info["state"] == "reserved" and info["scope_state"] == "current"
    _fresh(db)
    row = db.get(PendingNoInvoiceAttempt, identity)
    assert row is not None and row.entry == "sale"
    assert (row.account_id, row.user_id, row.ledger_uid, row.workspace_id, row.restore_epoch,
            row.instance_id, row.session_uid, row.lifecycle_revision, row.membership_generation) == (
        scope.account_id, scope.authenticated_user_id, scope.ledger_uid, scope.workspace_id,
        scope.restore_epoch, scope.instance_id, scope.session_uid, scope.lifecycle_revision,
        scope.membership_generation,
    )
    assert row.business_date == DAY and row.request_key != payload["idempotency_key"]
    assert row.result_order_id is None and row.result_entity_id is None and row.result_fingerprint is None
    persisted = json.loads(row.request_json)
    assert sha256(row.request_json.encode()).hexdigest() == row.request_fingerprint
    assert persisted["idempotency_key"] == row.request_key
    assert persisted["customer_id"] == payload["customer_id"]
    assert persisted["business_date"] == DAY.isoformat() and persisted["payment_status"] == "unpaid"
    assert len(persisted["items"]) == 1
    item = persisted["items"][0]
    assert (item["product_id"], item["quantity"], D(item["gross_unit_price"])) == (
        payload["items"][0]["product_id"], 1, D("101.00"),
    )
    key = row.request_key
    _control_logs(db, actor, identity, "prepare_business_attempt")
    after = _snapshot(db)
    _unchanged(before, after, before.keys() - CONTROL_TABLES)
    assert len(after[PendingNoInvoiceAttempt.__tablename__]) == len(before[PendingNoInvoiceAttempt.__tablename__]) + 1
    assert len(after[models.OperationLog.__tablename__]) == len(before[models.OperationLog.__tablename__]) + 1
    return identity, key, info


def replay_prepare_business_attempt(db, dispatch_checked, close_period):
    """No-business-date evidence command: a closed business month is not a new posting right."""
    run = dispatch_checked
    scope, actor = _context(db)
    payload = _attempt_setup(db, run, actor)
    identity, key, first = _prepare(db, run, actor, scope, payload)
    _closed(db, close_period, actor, DAY)
    closed = _snapshot(db)
    second = run(PrepareBusinessAttempt(**actor, entry="sale", payload=deepcopy(payload)), db)
    assert second["created"] is False and second["replay"] is True
    assert second["attempt"] == first
    assert db.get(PendingNoInvoiceAttempt, identity).request_key == key
    assert _snapshot(db) == closed
    changed = deepcopy(payload)
    changed["items"][0]["gross_unit_price"] = "102.00"
    _assert_error_unchanged(db, run, PrepareBusinessAttempt(**actor, entry="sale", payload=changed),
                            ErrorCode.DUPLICATE_ENTRY, closed)
    # Strong negative control: the same reserved attempt is NOT a posted sale.
    # Once its actual business month is closed, a first execution must reject.
    _assert_error_unchanged(db, run, ExecuteBusinessAttempt(**actor, entry="sale", attempt_id=identity),
                            ErrorCode.PERIOD_CLOSED, closed)
    _control_logs(db, actor, identity, "prepare_business_attempt")
    return identity


def replay_execute_business_attempt(db, dispatch_checked, close_period):
    run = dispatch_checked
    scope, actor = _context(db)
    payload = _attempt_setup(db, run, actor)
    identity, key, _ = _prepare(db, run, actor, scope, payload)
    before = _snapshot(db)
    first = run(ExecuteBusinessAttempt(**actor, entry="sale", attempt_id=identity), db)
    assert first["replay"] is False and first["attempt"]["state"] == "committed"
    receipt = first["attempt"]["receipt"]
    _fresh(db)
    row = db.get(PendingNoInvoiceAttempt, identity)
    sale = db.query(models.SaleOrder).filter_by(account_id=scope.account_id, idempotency_key=key).one()
    sale_id = sale.id
    assert row.result_order_id == row.result_entity_id == sale_id and row.request_json is None
    assert row.result_fingerprint and row.request_key == key
    assert receipt["order_id"] == sale_id and receipt["original_facts_available"] is True
    assert D(receipt["total_price"]) == sale.total_price_l1 == D("101.00")
    assert D(receipt["tax_amount"]) == sale.tax_amount_l1 == D("1.00")
    assert (sale.customer_id, sale.status, sale.payment_status, sale.source_type) == (
        payload["customer_id"], "completed", "unpaid", "no_invoice",
    )
    assert len(sale.items) == 1 and sale.items[0].product_id == payload["items"][0]["product_id"]
    assert sale.items[0].quantity_l1 == 1 and sale.items[0].gross_unit_price_l1 == D("101.00")
    move = _one_move(db, scope, "sale_order", sale_id)
    assert move.date_l1 == DAY and move.amount_total_l2 == D("101.00")
    assert _lines(db, scope, move.id) == {
        ACCOUNTS_RECEIVABLE: D(101), MAIN_BUSINESS_INCOME: D(-100), VAT_SMALL_SCALE: D(-1),
    }
    assert receipt["current"]["posting_status"] == "posted"
    assert receipt["current"]["effective_move_ids"] == [move.id]
    _control_logs(db, actor, identity, "prepare_business_attempt")
    _control_logs(db, actor, identity, "execute_business_attempt")
    after = _snapshot(db)
    _unchanged(before, after, MONEY_TABLES | {models.StockMove.__tablename__, models.Inventory.__tablename__})
    assert len(after[models.SaleOrder.__tablename__]) == len(before[models.SaleOrder.__tablename__]) + 1
    assert len(after[AccountMove.__tablename__]) == len(before[AccountMove.__tablename__]) + 1

    _closed(db, close_period, actor, DAY)
    closed = _snapshot(db)
    second = run(ExecuteBusinessAttempt(**actor, entry="sale", attempt_id=identity), db)
    assert second["replay"] is True and second["attempt"]["attempt_id"] == identity
    assert second["attempt"]["receipt"] == receipt
    assert _snapshot(db) == closed
    _assert_error_unchanged(db, run, ExecuteBusinessAttempt(**actor, entry="sale", attempt_id=uuid4().hex),
                            ErrorCode.ORDER_NOT_FOUND, closed)
    return identity


def _purchase(db, run, actor, *, count, unit_price):
    pid, sid, name = _masters(db, run, actor, tracked=True, kind="supplier")
    result = run(CreateNoInvoicePurchase(
        **actor, data=NoInvoicePurchaseCreate(
            supplier_id=sid, business_date=PURCHASE_DAY, payment_method="company", payment_status="unpaid",
            purpose="resale", items=[{"product_id": pid, "quantity": count, "unit_price": unit_price}],
            evidence="合成实际采购验收收据", idempotency_key="replay-purchase-" + uuid4().hex,
        ),
    ), db)
    assert result["success"] is True
    order_id = result["data"]["purchase_id"]
    _fresh(db)
    order = db.query(models.PurchaseOrder).filter_by(account_id=actor["account_id"], id=order_id).one()
    assert order.total_price_l1 == D(unit_price) * count and order.tax_amount_l1 == 0
    assert order.status == "completed" and order.payment_status == "unpaid" and order.supplier_id == sid
    stock = db.query(models.Inventory).filter_by(account_id=actor["account_id"], product_id=pid).one()
    assert (stock.quantity_l4, stock.total_value_l4) == (count, D(unit_price) * count)
    return order_id, pid, sid, name


def replay_certify_invoice(db, dispatch_checked, close_period):
    """Actual 1130 no-invoice purchase, matching special invoice and one 130 VAT supplement."""
    run = dispatch_checked
    scope, actor = _context(db)
    _set_identity(db, run, actor, "general")
    order_id, pid, sid, name = _purchase(db, run, actor, count=10, unit_price="113.00")
    original = _one_move(db, scope, "purchase_order", order_id)
    original_move_id = original.id
    assert _lines(db, scope, original_move_id) == {INVENTORY_GOODS: D(1130), ACCOUNTS_PAYABLE: D(-1130)}

    invoice = run(CreateInvoice(
        **actor, invoice_no="REPLAY-CERT-" + uuid4().hex.upper(), direction="in", invoice_type="special",
        tax_rate=D(".13"), amount_without_tax=D(1000), tax_amount=D(130), amount_with_tax=D(1130),
        counterparty_name=name, seller_name=name, buyer_name="合成账公司",
        issue_date=INVOICE_DAY, business_date=PURCHASE_DAY, certification_status="pending",
        purchase_order_action="link_existing", related_order_type="purchase_order", related_order_id=order_id,
        partner_id=sid, payment_method="company",
        items=[{"product_id": pid, "quantity": 10, "unit_price": "100.00", "tax_rate": "0.13",
                "tax_amount": "130.00", "amount_with_tax": "1130.00"}],
    ), db)
    iid = invoice.id
    _fresh(db)
    row = db.get(models.Invoice, iid)
    assert row.related_order_id == order_id and row.certification_date_l3 is None
    assert row.certification_status_l3 == "pending"
    assert db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,
        source_type="purchase_invoice_supplement", source_id=iid).count() == 0
    before = _snapshot(db)

    cmd = CertifyInvoice(**actor, invoice_id=iid, certification_date=DAY)
    first = run(cmd, db)
    assert first.id == iid
    _fresh(db)
    row = db.get(models.Invoice, iid)
    assert row.certification_status_l3 == "certified" and row.certification_date_l3.date() == DAY
    assert row.amount_with_tax_l1 == D(1130) and row.tax_amount_l1 == D(130)
    assert db.get(models.PurchaseOrder, order_id).total_price_l1 == D(1130)
    stock = db.query(models.Inventory).filter_by(account_id=scope.account_id, product_id=pid).one()
    assert (stock.quantity_l4, stock.total_value_l4) == (10, D(1000))
    adjusted = db.query(models.StockMove).filter_by(account_id=scope.account_id, product_id=pid,
        source_type="purchase_invoice_supplement", source_id=iid).one()
    assert (adjusted.quantity_l1, adjusted.total_cost_l2, adjusted.move_date_l1.date()) == (
        D(0), D(-130), INVOICE_DAY,
    )
    supplement = _one_move(db, scope, "purchase_invoice_supplement", iid)
    assert supplement.purchase_order_ref == order_id and supplement.date_l1 == INVOICE_DAY
    assert _lines(db, scope, supplement.id) == {VAT_INPUT: D(130), INVENTORY_GOODS: D(-130)}
    assert _lines(db, scope, original_move_id) == {INVENTORY_GOODS: D(1130), ACCOUNTS_PAYABLE: D(-1130)}
    after = _snapshot(db)
    _unchanged(before, after, MONEY_TABLES)
    assert len(after[AccountMove.__tablename__]) == len(before[AccountMove.__tablename__]) + 1

    _closed(db, close_period, actor, DAY)
    assert is_period_closed(db, scope.account_id, INVOICE_DAY)
    closed = _snapshot(db)
    second = run(replace(cmd, confirm_token=None), db)
    assert second.id == iid and second.certification_date_l3.date() == DAY
    assert _snapshot(db) == closed
    _assert_error_unchanged(db, run, replace(cmd, certification_date=RETURN_DAY, confirm_token=None),
                            ErrorCode.READONLY_DATA, closed)
    return iid


def replay_reverse_invoice(db, dispatch_checked, close_period):
    """Actual 101 service invoice, actual matched full red correction: mirror the original voucher once."""
    run = dispatch_checked
    scope, actor = _context(db)
    _set_identity(db, run, actor, "small_scale")
    pid, cid, name = _masters(db, run, actor, tracked=False, kind="customer")
    blue = run(CreateInvoice(
        **actor, invoice_no="REPLAY-BLUE-" + uuid4().hex.upper(), direction="out", invoice_type="ordinary",
        tax_rate=D("0.01"), amount_without_tax=D(100), tax_amount=D(1), amount_with_tax=D(101),
        counterparty_name=name, seller_name="合成账公司", buyer_name=name,
        issue_date=DAY, business_date=DAY, certification_status="n_a", sale_order_action="auto_create",
        partner_id=cid, payment_method="company",
        items=[{"product_id": pid, "quantity": 1, "unit_price": "100.00", "tax_rate": "0.01",
                "tax_amount": "1.00", "amount_with_tax": "101.00"}],
    ), db)
    blue_id, order_id = blue.id, blue.related_order_id
    _fresh(db)
    sale = db.query(models.SaleOrder).filter_by(account_id=scope.account_id, id=order_id).one()
    assert sale.status == "completed" and sale.payment_status == "unpaid"
    assert sale.source_invoice_id == blue_id and sale.total_price_l1 == D(101)
    original = _one_move(db, scope, "sale_order", order_id)
    original_id = original.id
    expected = {ACCOUNTS_RECEIVABLE: D(101), MAIN_BUSINESS_INCOME: D(-100), VAT_SMALL_SCALE: D(-1)}
    assert original.date_l1 == DAY and _lines(db, scope, original_id) == expected

    before_red = _snapshot(db)
    red = run(CreateInvoice(
        **actor, invoice_no="REPLAY-RED-" + uuid4().hex.upper(), direction="out", invoice_type="ordinary",
        tax_rate=D("0.01"), amount_without_tax=D(-100), tax_amount=D(-1), amount_with_tax=D(-101),
        counterparty_name=name, seller_name="合成账公司", buyer_name=name,
        issue_date=DAY, certification_status="n_a", payment_method="company",
        is_red_invoice=True, related_original_invoice_id=blue_id, change_type="correction",
        original_business_date=DAY, change_date=DAY, items=[],
    ), db)
    red_id = red.id
    _fresh(db)
    row = db.get(models.Invoice, red_id)
    assert row.related_original_invoice_id == blue_id and row.review_status_l1 == "confirmed"
    assert row.booked_date_l1 is None and row.amount_with_tax_l1 == D(-101)
    after_red = _snapshot(db)
    _unchanged(before_red, after_red, MONEY_TABLES | {
        models.StockMove.__tablename__, models.Inventory.__tablename__,
        AccountMove.__tablename__, AccountMoveLine.__tablename__,
    })
    cmd = ReverseInvoice(**actor, original_invoice_id=blue_id, red_invoice_id=red_id,
                         reason="合成同日完整错票更正，不发生退款")
    first = run(cmd, db)
    assert (first["original_invoice"].id, first["red_invoice"].id) == (blue_id, red_id)
    _fresh(db)
    assert db.get(models.Invoice, blue_id).is_reversed is True
    assert db.get(models.Invoice, red_id).booked_date_l1 == DAY
    assert db.get(models.SaleOrder, order_id).status == "cancelled"
    mirror = db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id, reversed_entry_id=original_id,
                                             is_reversal=True, state="posted").one()
    assert mirror.date_l1 == DAY and _lines(db, scope, mirror.id) == {code: -amount for code, amount in expected.items()}
    assert _lines(db, scope, original_id) == expected
    after = _snapshot(db)
    _unchanged(after_red, after, MONEY_TABLES | {models.StockMove.__tablename__, models.Inventory.__tablename__})
    assert len(after[AccountMove.__tablename__]) == len(after_red[AccountMove.__tablename__]) + 1

    _closed(db, close_period, actor, DAY)
    closed = _snapshot(db)
    second = run(replace(cmd, confirm_token=None), db)
    assert (second["original_invoice"].id, second["red_invoice"].id) == (blue_id, red_id)
    assert second["red_invoice"].booked_date_l1 == DAY
    assert _snapshot(db) == closed
    _assert_error_unchanged(db, run, replace(cmd, reason="合成不同更正事实", confirm_token=None),
                            ErrorCode.DUPLICATE_ENTRY, closed)
    return red_id


def replay_return_order(db, dispatch_checked, close_period):
    """Actual purchase 2×50, return one: same original receipt cannot move stock or payable twice."""
    run = dispatch_checked
    scope, actor = _context(db)
    _set_identity(db, run, actor, "small_scale")
    oid, pid, sid, _ = _purchase(db, run, actor, count=2, unit_price="50.00")
    original = _one_move(db, scope, "purchase_order", oid)
    original_id = original.id
    assert _lines(db, scope, original_id) == {INVENTORY_GOODS: D(100), ACCOUNTS_PAYABLE: D(-100)}
    before = _snapshot(db)
    key = "replay-return-" + uuid4().hex
    cmd = ReturnOrder(**actor, order_type="purchase", order_id=oid,
                      return_date=RETURN_DAY.isoformat(), reason="合成实际部分采购退货",
                      items=[{"product_id": pid, "quantity": 1}], idempotency_key=key)
    first = run(cmd, db)
    receipt = dict(first.return_receipt)
    assert first.id == oid and first.idempotent_replay is False
    _fresh(db)
    ret = db.query(PurchaseReturn).filter_by(ledger_id=scope.gl_ledger_id, idempotency_key=key).one()
    rid, mid = ret.id, ret.move_id
    assert ret.original_order_id == oid and ret.supplier_id == sid and ret.status == "posted"
    assert ret.request_fingerprint and ret.total_with_tax_l1 == D(50)
    assert ret.return_date_l1.date() == RETURN_DAY
    assert (receipt["return_id"], receipt["order_id"], receipt["move_id"], D(receipt["total_with_tax"])) == (
        rid, oid, mid, D(50),
    )
    move = _one_move(db, scope, "purchase_return", rid)
    assert move.id == mid and move.date_l1 == RETURN_DAY
    assert _lines(db, scope, mid) == {ACCOUNTS_PAYABLE: D(50), INVENTORY_GOODS: D(-50)}
    allocation = db.query(models.ReturnAllocation).filter_by(account_id=scope.account_id,
        order_type="purchase_order", order_id=oid, return_type="purchase_return", return_id=rid, product_id=pid).one()
    assert (allocation.quantity, allocation.original_quantity, allocation.current_cost, allocation.current_tax) == (
        D(1), D(2), D(50), D(0),
    )
    stock = db.query(models.StockMove).filter_by(account_id=scope.account_id, product_id=pid,
        cause_source_type="purchase_return", cause_source_id=rid).one()
    assert (stock.quantity_l1, stock.total_cost_l2, stock.ref_source_id, stock.move_date_l1.date()) == (
        D(-1), D(50), oid, RETURN_DAY,
    )
    inventory = db.query(models.Inventory).filter_by(account_id=scope.account_id, product_id=pid).one()
    assert (inventory.quantity_l4, inventory.total_value_l4) == (1, D(50))
    order = db.get(models.PurchaseOrder, oid)
    assert (order.total_price_l1, order.status, order.payment_status) == (D(100), "completed", "unpaid")
    after = _snapshot(db)
    _unchanged(before, after, MONEY_TABLES)
    assert len(after[PurchaseReturn.__tablename__]) == len(before[PurchaseReturn.__tablename__]) + 1
    assert len(after[AccountMove.__tablename__]) == len(before[AccountMove.__tablename__]) + 1

    _closed(db, close_period, actor, RETURN_DAY)
    closed = _snapshot(db)
    second = run(replace(cmd, confirm_token=None), db)
    assert second.id == oid and second.idempotent_replay is True and second.return_receipt == receipt
    assert _snapshot(db) == closed
    _assert_error_unchanged(db, run, replace(cmd, items=[{"product_id": pid, "quantity": 2}], confirm_token=None),
                            ErrorCode.DUPLICATE_ENTRY, closed)
    # New independent key for one otherwise possible remaining item is a new
    # posting, not a replay; the actual return-day closed gate must block it.
    _assert_error_unchanged(db, run, replace(cmd, idempotency_key=key + "-new", confirm_token=None),
                            ErrorCode.PERIOD_CLOSED, closed)
    return rid



def replay_update_certified_red_invoice(db, dispatch_checked, close_period):
    """Actual certified supplemental VAT, stored exact red line, review receipt and immutable replays."""
    run = dispatch_checked
    scope, actor = _context(db)
    _set_identity(db, run, actor, "general")
    purchase_id, pid, sid, name = _purchase(db, run, actor, count=10, unit_price="113.00")
    blue = run(CreateInvoice(
        **actor, invoice_no="REPLAY-REVIEW-BLUE-" + uuid4().hex.upper(),
        direction="in", invoice_type="special", tax_rate=D(".13"),
        amount_without_tax=D(1000), tax_amount=D(130), amount_with_tax=D(1130),
        counterparty_name=name, seller_name=name, buyer_name="合成账公司",
        issue_date=INVOICE_DAY, business_date=PURCHASE_DAY, certification_status="pending",
        purchase_order_action="link_existing", related_order_type="purchase_order",
        related_order_id=purchase_id, partner_id=sid, payment_method="company",
        items=[{"product_id": pid, "quantity": 10, "unit_price": "100.00", "tax_rate": "0.13",
                "tax_amount": "130.00", "amount_with_tax": "1130.00"}],
    ), db)
    blue_id = blue.id
    run(CertifyInvoice(**actor, invoice_id=blue_id, certification_date=DAY), db)
    _fresh(db)
    original_line, = db.get(models.Invoice, blue_id).items
    original_line_id = original_line.id
    supplement = _one_move(db, scope, "purchase_invoice_supplement", blue_id)
    assert _lines(db, scope, supplement.id) == {VAT_INPUT: D(130), INVENTORY_GOODS: D(-130)}
    red = run(CreateInvoice(
        **actor, invoice_no="REPLAY-REVIEW-RED-" + uuid4().hex.upper(), direction="in", invoice_type="special",
        tax_rate=D(".13"), amount_without_tax=D(-100), tax_amount=D(-13), amount_with_tax=D(-113),
        counterparty_name=name, seller_name=name, buyer_name="合成账公司", issue_date=RETURN_DAY,
        certification_status="n_a", payment_method="company", is_red_invoice=True,
        related_original_invoice_id=blue_id, change_type="return", original_business_date=PURCHASE_DAY,
        change_date=RETURN_DAY, items=[{"product_id":pid, "quantity":1, "unit_price":"100.00",
            "tax_rate":"0.13","amount_without_tax":"-100.00","tax_amount":"-13.00",
            "amount_with_tax":"-113.00","original_invoice_item_id":original_line_id}],
    ), db)
    rid=red.id
    _fresh(db)
    assert db.get(models.Invoice,rid).review_status_l1=="pending"
    before=_snapshot(db)
    basis="合成实际核对认证补票凭证与未申报原票及退货证据"
    cmd=UpdateInvoice(**actor,invoice_id=rid,review_status="confirmed",review_reason=basis)
    first=run(cmd,db)
    assert first.id==rid and first.review_status_l1=="confirmed" and first.review_reason_l1==basis
    _fresh(db)
    actual=db.get(models.Invoice,rid)
    assert actual.booked_date_l1 is None and actual.related_original_invoice_id==blue_id
    proof, = [row.business_source for row in db.query(models.OperationLog).filter_by(
        account_id=scope.account_id,entity_type="invoice",entity_id=rid,operation="update")
        if row.business_source and row.business_source.get("kind")=="certified_red_review"]
    assert proof["basis"]==basis and str(proof["reviewer_user_id"])==str(scope.authenticated_user_id)
    assert proof["original_invoice_id"]==blue_id and proof["red_invoice_id"]==rid
    assert proof["ledger_uid"]==scope.ledger_uid
    after=_snapshot(db)
    _unchanged(before,after,set(before)-{"invoices","audit_logs","operation_logs"})
    _closed(db,close_period,actor,RETURN_DAY)
    closed=_snapshot(db)
    replay=run(replace(cmd,confirm_token=None),db)
    assert replay.id==rid and replay.review_status_l1=="confirmed" and replay.review_reason_l1==basis
    assert _snapshot(db)==closed
    _assert_error_unchanged(db,run,replace(cmd,review_reason="不同依据",confirm_token=None),
                            ErrorCode.RED_INVOICE_REVIEW_REQUIRED,closed)
    return rid


ORDER_ATTEMPT_REPLAY_CASES = {
    "PrepareBusinessAttempt": replay_prepare_business_attempt,
    "ExecuteBusinessAttempt": replay_execute_business_attempt,
    "CertifyInvoice": replay_certify_invoice,
    "UpdateInvoice": replay_update_certified_red_invoice,
    "ReverseInvoice": replay_reverse_invoice,
    "ReturnOrder": replay_return_order,
}


def run_order_attempt_replay(db, command_name, close_period, *, dispatch_checked):
    """Optional common driver; the caller must explicitly supply real checked dispatch."""
    return ORDER_ATTEMPT_REPLAY_CASES[command_name](db, dispatch_checked, close_period)
