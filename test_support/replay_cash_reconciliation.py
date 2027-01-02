"""Actual cash/reconciliation replay recipes for the #378 registry test.

Each scenario accepts (db, dispatch_checked, close_period). The caller supplies its
real authenticated command dispatcher and isolated period-closing fixture. All
ordinary prerequisites use registered production commands. Legacy unapplied
receivables use a separately copied historical fixture, never live-table edits.
No command is tested by calling its handler directly.
"""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
import json
from uuid import uuid4

import pytest
from sqlalchemy import text

import models
from commands.bank_commands import CreateBankAccount
from commands.cash_commands import (
    CreateExpense, CreatePayment, CreateReceipt, ReversePayment, ReverseReceipt,
)
from commands.finance_commands import CreateOpeningBalance
from commands.orders import CreateNoInvoiceSale
from commands.partner_commands import CreatePartner
from commands.product_commands import CreateProduct
from commands.receivable_reconciliation_commands import ApplyReceiptReconciliation, RevertReceiptReconciliation
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from instance_identity import get_restore_epoch
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, Ledger, LedgerAccount
from schemas.bank import BankAccountCreate
from schemas.expense import ExpenseCreate
from schemas.order import NoInvoiceSaleCreate
from schemas.payment import PaymentCreate
from schemas.receipt import ReceiptCreate
from services.accounting_periods import is_period_closed
from services.receivable_reconciliation_plan import build_receipt_reconciliation_plan
from test_support.auth import TEST_ADMIN_USERNAME
from workspace import get_test_run_id


AID = 1
MONTH = "2026-06"
OPENING = Decimal("1000.00")
ZERO = Decimal("0.00")
CASH = Decimal("100.00")
OTHER = Decimal("37.00")
SALE_DAY = date(2026, 6, 10)
CASH_DAY = date(2026, 6, 20)
PLAN_DAY = date(2026, 6, 29)


def _tag():
    return uuid4().hex[:12]


def _day(value):
    return value.date() if isinstance(value, datetime) else value


def _id(result):
    if isinstance(result, dict):
        assert result.get("success", True) is True, result
        identity = result["entity_id"]
    else:
        identity = result.id
    assert type(identity) is int and identity > 0
    return identity


def _scope(db):
    assert get_test_run_id(), "only an independently owned test workspace may call these recipes"
    account = db.get(models.Account, AID)
    assert account is not None and account.gl_ownership_verified
    ledger_id = get_existing_ledger_id(db, AID)
    ledger = db.get(Ledger, ledger_id)
    assert ledger is not None and ledger.account_uid == account.ledger_uid
    return ledger_id


def _physical(engine):
    """Physical rows, not ORM caches; includes tables outside model metadata."""
    with engine.connect() as connection:
        names = connection.execute(text(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )).scalars().all()
        return {
            name: tuple(sorted(
                (tuple(sorted(row.items())) for row in connection.execute(text(
                    'SELECT * FROM "' + name.replace('"', '""') + '"'
                )).mappings()), key=repr))
            for name in names
        }


def _snapshot(db):
    assert not (db.new or db.dirty or db.deleted)
    db.rollback()
    db.expire_all()
    return _physical(db.get_bind())


def _assert_auth_only(before, after):
    """Any extra row must be the explicit test dispatcher's genuine token issuance.

    Some callers enter a fresh signed scope per dispatch; all existing tokens and
    every other auth/authority table must remain unchanged. No business/audit
    table is excluded. A caller reusing its scope instead yields exact equality.
    """
    original = set(before.get("user_tokens", ()))
    current = set(after.get("user_tokens", ()))
    assert original <= current
    new = current - original
    assert len(new) <= 1
    if new:
        token, = (dict(row) for row in new)
        users = [dict(row) for row in before["users"] if dict(row)["id"] == token["user_id"]]
        assert len(users) == 1 and users[0]["username"] == TEST_ADMIN_USERNAME and users[0]["is_active"]
        assert len(token["session_uid"]) == 32 and token["restore_epoch"] == get_restore_epoch()
        assert token["session_uid"] not in {dict(row)["session_uid"] for row in original}
        assert len(token["access_token_hash"]) == len(token["refresh_token_hash"]) == 64
        assert token["access_expires_at"] > token["created_at"]
        assert token["refresh_expires_at"] > token["access_expires_at"]
    else:
        assert original == current


def _assert_unchanged(before, after):
    assert before.keys() == after.keys()
    _assert_auth_only(before, after)
    assert {key: rows for key, rows in before.items() if key != "user_tokens"} == {
        key: rows for key, rows in after.items() if key != "user_tokens"}


def _assert_rejected(db, dispatcher, cmd, expected):
    before = _snapshot(db)
    with pytest.raises(BusinessError) as error:
        dispatcher(cmd, db)
    assert error.value.code == expected, error.value
    _assert_unchanged(before, _snapshot(db))


def _bank(db, dispatcher, *, funded):
    bank = _id(dispatcher(CreateBankAccount(account_id=AID, operator="user", data=BankAccountCreate(
        bank_name="虚构核销红冲银行", account_number=f"REPLAY-{_tag()}", balance=ZERO,
    )), db))
    if funded:
        result = dispatcher(CreateOpeningBalance(
            account_id=AID, operator="user", date="2026-06-01",
            cash_balance=ZERO, bank_balance=OPENING, accounts_receivable=ZERO,
            inventory_value=ZERO, fixed_assets_original=ZERO, accumulated_depreciation=ZERO,
            intangible_assets_original=ZERO, accumulated_amortization=ZERO,
            accounts_payable=ZERO, tax_payable=ZERO, long_term_borrowings=ZERO,
            paid_in_capital=OPENING, retained_earnings=ZERO,
            bank_items=[{"bank_account_id": bank, "amount": OPENING}], force=False,
        ), db)
        opening_id = _id(result)
        db.expire_all()
        allocation = db.query(models.OpeningBalanceBankAllocation).filter_by(
            account_id=AID, opening_balance_id=opening_id, bank_account_id=bank,
        ).one()
        assert allocation.amount_l1 == OPENING
        expected = OPENING
    else:
        expected = ZERO
    db.expire_all()
    row = db.get(models.BankAccount, bank)
    assert row.account_id == AID and row.balance_l4 == expected
    return bank


def _expense_payment(db, dispatcher, bank, amount):
    expense = _id(dispatcher(CreateExpense(account_id=AID, operator="user", expense=ExpenseCreate(
        category="办公用品", functional_category="管理费用", amount=amount,
        expense_date=SALE_DAY, payment_method="company",
        description=f"虚构真实红冲费用-{_tag()}", request_id=f"expense-{_tag()}",
    )), db))
    payment = _id(dispatcher(CreatePayment(account_id=AID, operator="user", data=PaymentCreate(
        payment_type="expense", related_entity_type="expense", related_entity_id=expense,
        amount=amount, withholding_tax_amount=ZERO, payment_method="company",
        payment_date=CASH_DAY, bank_account_id=bank, idempotency_key=f"payment-{_tag()}",
    )), db))
    db.expire_all()
    assert db.get(models.Expense, expense).payment_status == "paid"
    return expense, payment


def _sale_receipt(db, dispatcher, bank, amount):
    customer = _id(dispatcher(CreatePartner(
        account_id=AID, operator="user", partner_type="customer",
        name=f"虚构真实核销客户-{_tag()}", confirm_duplicate_name=False,
    ), db))
    product = _id(dispatcher(CreateProduct(
        account_id=AID, operator="user", name=f"虚构售出服务-{_tag()}",
        sku=f"REPLAY-{_tag()}", unit="次", category="服务",
        purchase_price=0, sale_price=amount, min_stock=0, initial_stock=0,
        track_inventory=False,
    ), db))
    sale = _id(dispatcher(CreateNoInvoiceSale(account_id=AID, operator="user", data=NoInvoiceSaleCreate(
        customer_id=customer, business_date=SALE_DAY, payment_status="unpaid",
        evidence="仅合成真实客户服务完工单",
        items=[{"product_id": product, "quantity": 1, "gross_unit_price": amount}],
        idempotency_key=f"sale-{_tag()}",
    )), db))
    receipt = _id(dispatcher(CreateReceipt(account_id=AID, operator="user", data=ReceiptCreate(
        sale_order_id=sale, amount=amount, receipt_date=CASH_DAY,
        receipt_method="company", bank_account_id=bank, idempotency_key=f"receipt-{_tag()}",
    )), db))
    db.expire_all()
    row = db.get(models.SaleOrder, sale)
    assert row.account_id == AID and row.customer_id == customer
    assert row.total_price_l1 == amount and row.payment_status == "paid"
    return sale, receipt, customer


def _voucher(db, ledger_id, kind, source_id):
    return db.query(AccountMove).filter_by(
        ledger_id=ledger_id, source_type=kind, source_id=source_id,
        state="posted", is_reversal=False,
    ).one()


def _ledger_lines(move, *, inverse=False):
    return Counter((line.ledger_account_id, line.partner_type, line.partner_id,
                    line.credit_l2 if inverse else line.debit_l2,
                    line.debit_l2 if inverse else line.credit_l2) for line in move.line_ids)


def _cash_effect(db, ledger_id, kind, original_id, mirror_id, bank, amount, target, expected_bank):
    db.expire_all()
    model = models.Payment if kind == "payment" else models.Receipt
    orig = db.get(model, original_id)
    mirror = db.get(model, mirror_id)
    assert original_id != mirror_id and orig.account_id == mirror.account_id == AID
    assert orig.amount_l1 == amount and mirror.amount_l1 == -amount
    assert (orig.settled_entity_type, orig.settled_entity_id) == (
        mirror.settled_entity_type, mirror.settled_entity_id)
    assert orig.settled_entity_id == target
    assert _day(getattr(orig, f"{kind}_date_l1")) == _day(getattr(mirror, f"{kind}_date_l1")) == CASH_DAY
    assert orig.bank_account_id == mirror.bank_account_id == bank
    actual, reversal = (db.get(models.BankTransaction, row.bank_transaction_id) for row in (orig, mirror))
    assert actual.id != reversal.id and actual.account_id == reversal.account_id == AID
    assert actual.bank_account_id == reversal.bank_account_id == bank
    assert actual.source_type == reversal.source_type == kind
    assert (actual.source_id, reversal.source_id) == (original_id, mirror_id)
    assert actual.amount_l1 == reversal.amount_l1 == amount
    expected_directions = ("outflow", "inflow") if kind == "payment" else ("inflow", "outflow")
    assert (actual.transaction_type, reversal.transaction_type) == expected_directions
    assert _day(actual.transaction_date_l1) == _day(reversal.transaction_date_l1) == CASH_DAY
    assert db.get(models.BankAccount, bank).balance_l4 == expected_bank
    move = _voucher(db, ledger_id, kind, original_id)
    reverse = db.query(AccountMove).filter_by(
        ledger_id=ledger_id, state="posted", is_reversal=True,
        reversed_entry_id=move.id, source_type=kind, source_id=original_id,
    ).one()
    assert move.date_l1 == reverse.date_l1 == CASH_DAY
    assert _ledger_lines(reverse) == _ledger_lines(move, inverse=True)
    assert db.query(models.OperationLog).filter_by(account_id=AID, entity_type=kind,
        entity_id=original_id, operation="reverse").count() == 1
    return reverse.id, reversal.id


def _assert_cash_first_delta(before, after, kind):
    _assert_auth_only(before, after)
    for table in (f"{kind}s", "bank_transactions", "account_moves", "operation_logs"):
        assert len(after[table]) == len(before[table]) + 1, table
        if table == "operation_logs":
            assert set(before[table]) <= set(after[table]), table
        else:
            assert len({dict(row)["id"] for row in after[table]} -
                       {dict(row)["id"] for row in before[table]}) == 1, table


def _assert_closed(db, close_period):
    close_period(db, MONTH)
    db.expire_all()
    assert is_period_closed(db, AID, CASH_DAY)
    assert is_period_closed(db, AID, SALE_DAY)


def _reverse_payment(db, dispatch_checked, close_period):
    ledger_id = _scope(db)
    bank = _bank(db, dispatch_checked, funded=True)
    expense, original = _expense_payment(db, dispatch_checked, bank, CASH)
    other_expense, other = _expense_payment(db, dispatch_checked, bank, OTHER)
    db.expire_all()
    assert db.get(models.BankAccount, bank).balance_l4 == OPENING - CASH - OTHER
    def cmd(payment):
        return ReversePayment(account_id=AID, operator="user", payment_id=payment)
    before = _snapshot(db)
    first = dispatch_checked(cmd(original), db)
    assert first["status"] == "reversed" and not first.get("idempotent_replay", False)
    mirror = first["reversal_id"]
    _assert_cash_first_delta(before, _snapshot(db), "payment")
    identity = _cash_effect(db, ledger_id, "payment", original, mirror, bank, CASH, expense, OPENING - OTHER)
    assert db.get(models.Expense, expense).payment_status == "unpaid"
    assert db.get(models.Expense, other_expense).payment_status == "paid"
    _assert_closed(db, close_period)
    frozen = _snapshot(db)
    second = dispatch_checked(cmd(original), db)
    assert second["reversal_id"] == mirror and second["idempotent_replay"] is True
    _assert_unchanged(frozen, _snapshot(db))
    assert _cash_effect(db, ledger_id, "payment", original, mirror, bank, CASH, expense, OPENING - OTHER) == identity
    _assert_rejected(db, dispatch_checked, cmd(other), ErrorCode.PERIOD_CLOSED)
    assert db.get(models.Expense, other_expense).payment_status == "paid"
    return mirror


def _reverse_receipt(db, dispatch_checked, close_period):
    ledger_id = _scope(db)
    bank = _bank(db, dispatch_checked, funded=False)
    sale, original, _ = _sale_receipt(db, dispatch_checked, bank, CASH)
    other_sale, other, _ = _sale_receipt(db, dispatch_checked, bank, OTHER)
    db.expire_all()
    assert db.get(models.BankAccount, bank).balance_l4 == CASH + OTHER
    def cmd(receipt):
        return ReverseReceipt(account_id=AID, operator="user", receipt_id=receipt)
    before = _snapshot(db)
    first = dispatch_checked(cmd(original), db)
    assert first["status"] == "reversed" and not first.get("idempotent_replay", False)
    mirror = first["reversal_id"]
    _assert_cash_first_delta(before, _snapshot(db), "receipt")
    identity = _cash_effect(db, ledger_id, "receipt", original, mirror, bank, CASH, sale, OTHER)
    assert db.get(models.SaleOrder, sale).payment_status == "unpaid"
    assert db.get(models.SaleOrder, other_sale).payment_status == "paid"
    _assert_closed(db, close_period)
    frozen = _snapshot(db)
    second = dispatch_checked(cmd(original), db)
    assert second["reversal_id"] == mirror and second["idempotent_replay"] is True
    _assert_unchanged(frozen, _snapshot(db))
    assert _cash_effect(db, ledger_id, "receipt", original, mirror, bank, CASH, sale, OTHER) == identity
    _assert_rejected(db, dispatch_checked, cmd(other), ErrorCode.PERIOD_CLOSED)
    assert db.get(models.SaleOrder, other_sale).payment_status == "paid"
    return mirror


def _legacy_receipt_case(db, dispatcher):
    """Copy an actual fully sourced sale/receipt as historical unapplied AR.

    Modern entry automatically reconciles the designated sale; a residual with
    a fully settled original is correctly not offered to another sale. The
    historical fixture models only the absent auto-reconciliation relationship,
    with actual original amounts and intact posting, bank and authorization.
    """
    ledger = _scope(db)
    bank = _bank(db, dispatcher, funded=False)
    sale, receipt, customer = _sale_receipt(db, dispatcher, bank, CASH)
    source_move = _voucher(db, ledger, "sale_order", sale)
    receipt_move = _voucher(db, ledger, "receipt", receipt)
    debit, = [line for line in source_move.line_ids if line.partner_type == "customer"
              and line.partner_id == customer and line.debit_l2 == CASH]
    credit, = [line for line in receipt_move.line_ids if line.partner_type == "customer"
               and line.partner_id == customer and line.credit_l2 == CASH]
    assert db.get(LedgerAccount, debit.ledger_account_id).code == "1122"
    assert db.get(LedgerAccount, credit.ledger_account_id).code == "1122"
    real_link = db.query(AccountPartialReconcile).filter_by(
        ledger_id=ledger, debit_move_id=debit.id, credit_move_id=credit.id,
    ).one()
    assert real_link.amount_l2 == CASH and debit.reconciled and credit.reconciled
    assert debit.amount_residual_l2 == credit.amount_residual_l2 == ZERO
    debit_id, credit_id, move_id, old_link = debit.id, credit.id, source_move.id, real_link.id
    original_engine = db.get_bind()
    original_rows = _snapshot(db)
    # db.load_history copies committed synthetic rows, installs normal schema and
    # guarded physical engine, and keeps the original database untouched.
    assert callable(getattr(db, "load_history", None))
    db.load_history(
        (real_link, None),
        (debit, {"reconciled": False, "amount_residual_l2": debit.debit_l2}),
        (credit, {"reconciled": False, "amount_residual_l2": credit.credit_l2}),
    )
    assert db.get_bind() is not original_engine and _physical(original_engine) == original_rows
    db.expire_all()
    assert db.get(AccountPartialReconcile, old_link) is None
    assert db.get(AccountMoveLine, debit_id).amount_residual_l2 == CASH
    assert db.get(AccountMoveLine, credit_id).amount_residual_l2 == CASH
    assert db.get(models.BankAccount, bank).balance_l4 == CASH
    return ledger, sale, receipt, customer, debit_id, credit_id, move_id, original_engine, original_rows


def _plan(db, case, as_of=PLAN_DAY):
    ledger, sale, receipt, customer, debit_id, credit_id, move_id, _, _ = case
    before = _snapshot(db)
    plan = build_receipt_reconciliation_plan(db, ledger, as_of=as_of)
    assert _snapshot(db) == before
    item, = [row for row in plan.receipts if row.receipt_id == receipt]
    alloc, = item.allocations
    assert item.partner_id == customer and item.receipt_residual == CASH
    assert alloc.amount == CASH and alloc.sale_order_id == sale
    assert (alloc.candidate_move_id, alloc.candidate_line_id, alloc.receipt_line_id) == (
        move_id, debit_id, credit_id)
    # The actual dispatcher signed the test admin in during real prerequisites.
    actor = db.query(models.User).filter_by(username=TEST_ADMIN_USERNAME, is_active=True).one()
    decision = {
        "receipt_id": receipt, "sale_order_id": sale,
        "candidate_move_id": move_id, "amount": str(CASH), "action": "confirm",
        "confirmed_by": actor.username, "confirmed_at": as_of.isoformat(),
        "evidence": "合成逐笔复核真实销售单及原银行回执",
    }
    return plan.plan_hash, [decision]


def _apply_cmd(plan_hash, decisions, as_of=PLAN_DAY):
    return ApplyReceiptReconciliation(account_id=AID, operator="user",
        as_of=as_of, expected_plan_hash=plan_hash, confirmations=deepcopy(decisions))


def _revert_cmd(identity, plan_hash):
    return RevertReceiptReconciliation(account_id=AID, operator="user",
        plan_hash=plan_hash, record_ids=[identity], reason="合成明确回退同一原核销记录")


def _assert_reconciliation_delta(before, after, debit_id, credit_id):
    """The only permissible first write is the explicit two-line allocation/undo and audit."""
    assert before.keys() == after.keys()
    _assert_auth_only(before, after)
    changed = {"user_tokens", "account_move_lines", "account_partial_reconciles", "operation_logs"}
    assert {name: rows for name, rows in before.items() if name not in changed} == {
        name: rows for name, rows in after.items() if name not in changed}
    def line_facts(rows):
        facts = []
        for row in rows:
            raw = dict(row)
            if raw["id"] in (debit_id, credit_id):
                raw.pop("amount_residual_l2")
                raw.pop("reconciled")
            facts.append(tuple(sorted(raw.items())))
        return tuple(sorted(facts, key=repr))
    assert line_facts(before["account_move_lines"]) == line_facts(after["account_move_lines"])
    assert set(before["operation_logs"]) <= set(after["operation_logs"])
    assert len(after["operation_logs"]) == len(before["operation_logs"]) + 1


def _apply_first(db, dispatcher, case, plan_hash, decisions):
    ledger, _, receipt, _, debit, credit, _, _, _ = case
    before = _snapshot(db)
    result = dispatcher(_apply_cmd(plan_hash, decisions), db)
    data = result["data"]
    assert result["entity_id"] == receipt and result["_idempotent"] is False
    assert data["plan_hash"] == plan_hash and data["as_of"] == PLAN_DAY.isoformat()
    assert data["created_count"] == 1 and data["existing_count"] == 0
    record, = data["created_record_ids"]
    assert data["existing_record_ids"] == []
    after = _snapshot(db)
    _assert_reconciliation_delta(before, after, debit, credit)
    assert len(after["account_partial_reconciles"]) == len(before["account_partial_reconciles"]) + 1
    assert set(before["account_partial_reconciles"]) <= set(after["account_partial_reconciles"])
    stored = db.get(AccountPartialReconcile, record)
    assert (stored.ledger_id, stored.debit_move_id, stored.credit_move_id, stored.amount_l2) == (
        ledger, debit, credit, CASH)
    for ident in (debit, credit):
        line = db.get(AccountMoveLine, ident)
        assert line.reconciled and line.amount_residual_l2 == ZERO
    log = db.query(models.OperationLog).filter_by(account_id=AID, entity_type="receipt",
        entity_id=receipt, operation="reconcile").one()
    detail = json.loads(log.detail)
    assert detail["plan_hash"] == plan_hash and detail["reconcile_record_id"] == record
    assert log.operator == decisions[0]["confirmed_by"]
    assert (detail["candidate_line_id"], detail["receipt_line_id"]) == (debit, credit)
    assert Decimal(detail["amount"]) == CASH
    assert detail["actual_voucher_dates"] == [SALE_DAY.isoformat(), CASH_DAY.isoformat()]
    return record


def _apply_reconciliation(db, dispatch_checked, close_period):
    case = _legacy_receipt_case(db, dispatch_checked)
    _, _, receipt, _, _, _, _, original_engine, original_rows = case
    plan_hash, decisions = _plan(db, case)
    record = _apply_first(db, dispatch_checked, case, plan_hash, decisions)
    _assert_closed(db, close_period)
    frozen = _snapshot(db)
    replay = dispatch_checked(_apply_cmd(plan_hash, decisions), db)
    assert replay["entity_id"] == receipt and replay["_idempotent"] is True
    assert replay["data"]["created_count"] == 0 and replay["data"]["existing_count"] == 1
    assert replay["data"]["created_record_ids"] == []
    assert replay["data"]["existing_record_ids"] == [record]
    _assert_unchanged(frozen, _snapshot(db))
    different = deepcopy(decisions)
    different[0]["evidence"] = "另一份确认依据，不是原始批准"
    _assert_rejected(db, dispatch_checked, _apply_cmd(plan_hash, different), ErrorCode.VALIDATION_ERROR)
    # The real still-live record is not an already completed revert. The normal
    # source-period gate must reject newly reverting it after close.
    _assert_rejected(db, dispatch_checked, _revert_cmd(record, plan_hash), ErrorCode.PERIOD_CLOSED)
    assert db.get(AccountPartialReconcile, record) is not None
    assert _physical(original_engine) == original_rows
    return receipt


def _revert_reconciliation(db, dispatch_checked, close_period):
    case = _legacy_receipt_case(db, dispatch_checked)
    _, _, receipt, _, debit, credit, _, original_engine, original_rows = case
    plan_hash, decisions = _plan(db, case)
    record = _apply_first(db, dispatch_checked, case, plan_hash, decisions)
    before = _snapshot(db)
    first = dispatch_checked(_revert_cmd(record, plan_hash), db)
    assert first["entity_id"] == receipt and first["_idempotent"] is False
    assert first["data"]["reverted_count"] == 1 and first["data"]["record_ids"] == [record]
    after = _snapshot(db)
    _assert_reconciliation_delta(before, after, debit, credit)
    assert len(after["account_partial_reconciles"]) + 1 == len(before["account_partial_reconciles"])
    assert set(after["account_partial_reconciles"]) <= set(before["account_partial_reconciles"])
    assert db.get(AccountPartialReconcile, record) is None
    for ident in (debit, credit):
        line = db.get(AccountMoveLine, ident)
        assert not line.reconciled and line.amount_residual_l2 == CASH
    log = db.query(models.OperationLog).filter_by(account_id=AID, entity_type="receipt",
        entity_id=receipt, operation="unreconcile").one()
    detail = json.loads(log.detail)
    assert detail["plan_hash"] == plan_hash and detail["reconcile_record_id"] == record
    assert log.operator == decisions[0]["confirmed_by"]
    assert (detail["debit_move_id"], detail["credit_move_id"]) == (debit, credit)
    assert Decimal(detail["amount"]) == CASH
    assert detail["actual_voucher_dates"] == [SALE_DAY.isoformat(), CASH_DAY.isoformat()]
    # A legacy unallocated receivable may independently require month-close
    # review; the caller's isolated period fixture establishes a previously
    # closed source period, not a claim that its current full close is permitted.
    _assert_closed(db, close_period)
    frozen = _snapshot(db)
    replay = dispatch_checked(_revert_cmd(record, plan_hash), db)
    assert replay["entity_id"] == receipt and replay["_idempotent"] is True
    assert replay["data"]["reverted_count"] == 0 and replay["data"]["record_ids"] == []
    assert replay["data"]["requested_count"] == 1 and replay["data"]["reason"] == first["data"]["reason"]
    _assert_unchanged(frozen, _snapshot(db))
    invalid_hash = ("a" if plan_hash[0] != "a" else "b") + plan_hash[1:]
    _assert_rejected(db, dispatch_checked, _revert_cmd(record, invalid_hash), ErrorCode.VALIDATION_ERROR)
    # Old plan explicitly reverted; a genuinely new cutoff and actual new
    # confirmation must hit the closed ORIGINAL voucher dates, not replay.
    new_as_of = date(2026, 6, 30)
    new_hash, new_decisions = _plan(db, case, as_of=new_as_of)
    assert new_hash != plan_hash
    _assert_rejected(db, dispatch_checked, _apply_cmd(new_hash, new_decisions, new_as_of), ErrorCode.PERIOD_CLOSED)
    assert db.get(AccountPartialReconcile, record) is None
    assert _physical(original_engine) == original_rows
    return receipt


SCENARIOS = {
    "ReversePayment": _reverse_payment,
    "ReverseReceipt": _reverse_receipt,
    "ApplyReceiptReconciliation": _apply_reconciliation,
    "RevertReceiptReconciliation": _revert_reconciliation,
}

# Reverse commands audit the positive original, not the negative mirror returned
# to the caller. Both reconciliation commands audit the original receipt, while
# their specific result-record list has its own apply/revert replay semantics.
ENTITY_TYPES = {
    "ReversePayment": "payment",
    "ReverseReceipt": "receipt",
    "ApplyReceiptReconciliation": "receipt",
    "RevertReceiptReconciliation": "receipt",
}
