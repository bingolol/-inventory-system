"""Five #378 real-command replay recipes, for one isolated, signed-in ledger per case.

Integrate SCENARIOS and ENTITY_TYPE_BY_COMMAND into the existing replay inventory.
Use assert_scenario rather than just comparing the generic response's entity_id:
the bank classification, per-bank allocations and inventory original are separate
persistent identities.  Never call this against a real/accounting workspace.
"""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import uuid4

import models
from account_codes import (
    BANK_DEPOSITS,
    FINANCIAL_EXPENSES,
    INVENTORY_GOODS,
    NON_OPERATING_INCOME,
    PAID_IN_CAPITAL,
    PENDING_PROPERTY_GAINS_LOSSES,
)
from commands.bank_commands import ClassifyBankTransaction, CreateBankAccount, CreateBankEntry
from commands.bank_reconcile import ImportBankStatement
from commands.base import NO_BUSINESS_DATE
from commands.finance_commands import BindOpeningBankAllocations, CreateOpeningBalance
from commands.month_end import MonthEndClose
from commands.product_commands import AdjustInventory, CreateProduct
from enums import BankEntryKind, EvidenceSourceType
from errors import BusinessError, ErrorCode
from ledger_authority import require_authorized_ledger
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem
from models_finance import (
    AccountMove,
    AccountMoveLine,
    AccountPartialReconcile,
    AccountPeriod,
    LedgerAccount,
    LedgerAccountBalance,
    VoucherSequence,
)
from operation_result import EntityType
from schemas.bank import BankAccountCreate, BankTransactionClassify
from services.accounting_periods import is_period_closed
from test_support.replay_dispatch import dispatch
from workspace import get_test_run_id

ACCOUNT_ID = 1
MONTH = "2026-06"
DAY = date(2026, 6, 15)
D = Decimal


def _tag():
    return uuid4().hex[:12]


def _scope(db):
    # No mock authority or account-code-based lookup, no direct business setup writes.
    assert get_test_run_id(), "this recipe must use an owned, synthetic workspace"
    scope = require_authorized_ledger(db, account_id=ACCOUNT_ID, check_write_intent=True)
    assert scope.account_id == ACCOUNT_ID
    assert scope.gl_ledger_id is not None
    return scope


def _bank(db, tag):
    bank = dispatch(CreateBankAccount(
        account_id=ACCOUNT_ID, operator="user",
        data=BankAccountCreate(
            bank_name="合成幂等银行", account_number=f"REPLAY-{tag}", balance=D("0"),
        ),
    ), db)
    return bank.id


def _product(db, tag):
    product = dispatch(CreateProduct(
        account_id=ACCOUNT_ID, operator="user", name=f"合成盘点商品-{tag}",
        sku=f"REPLAY-{tag}", category="合成商品", unit="件",
        purchase_price=10.0, sale_price=20.0, min_stock=0,
        track_inventory=True, initial_stock=0.0,
    ), db)
    return product.id


def _interest(db, bank_id):
    result = dispatch(CreateBankEntry(
        account_id=ACCOUNT_ID, operator="user",
        entry_type=BankEntryKind.INTEREST_INCOME,
        amount=18.0, transaction_date="2026-06-10",
        bank_account_id=bank_id, description="合成银行实际利息",
    ), db)
    tx_id = result["entity_id"]
    assert result["success"] is True
    tx = db.query(models.BankTransaction).filter_by(id=tx_id, account_id=ACCOUNT_ID).one()
    assert (tx.bank_account_id, tx.transaction_type, tx.amount_l1,
            tx.transaction_date_l1.date()) == (bank_id, "inflow", D("18"), date(2026, 6, 10))
    assert db.get(models.BankAccount, bank_id).balance_l4 == D("18")
    _assert_voucher(
        db, EntityType.BANK_ENTRY.value, tx_id, date(2026, 6, 10),
        [(BANK_DEPOSITS, D("18"), D("0")), (FINANCIAL_EXPENSES, D("0"), D("18"))],
    )
    return tx_id


def _classify_recipe(db):
    bank_id = _bank(db, _tag())
    tx_id = _interest(db, bank_id)
    return ClassifyBankTransaction(
        account_id=ACCOUNT_ID, operator="user", bank_transaction_id=tx_id,
        data=BankTransactionClassify(
            cash_flow_item_code="CF03", basis="合成原银行利息回单，6月10日",
        ),
    )


def _statement_recipe(db):
    bank_id = _bank(db, _tag())
    _interest(db, bank_id)
    return ImportBankStatement(
        account_id=ACCOUNT_ID, operator="user", bank_account_id=bank_id,
        period_start="2026-06-01", period_end="2026-06-30",
        opening_balance=D("0"), closing_balance=D("18"),
        basis_source_type=EvidenceSourceType.USER_STATEMENT,
        basis_source_detail="合成独立银行原件A，6月期初0，6月10日利息18，期末18",
        basis_confirmed=True,
        lines=[{"transaction_date": "2026-06-10", "amount": "18.00",
                "description": "合成银行原件A的利息原文"}],
    )


def _opening_command(*, bank, inventory, capital, bank_items, items):
    # Explicit zero for each non-applicable monetary fact; manual cash writes stay closed.
    return CreateOpeningBalance(
        account_id=ACCOUNT_ID, operator="user", date="2026-06-01",
        cash_balance=D("0"), bank_balance=D(bank),
        accounts_receivable=D("0"), inventory_value=D(inventory),
        fixed_assets_original=D("0"), accumulated_depreciation=D("0"),
        intangible_assets_original=D("0"), accumulated_amortization=D("0"),
        accounts_payable=D("0"), tax_payable=D("0"), long_term_borrowings=D("0"),
        paid_in_capital=D(capital), retained_earnings=D("0"),
        bank_items=bank_items, items=items, force=False,
    )


def _opening_recipe(db):
    tag = _tag()
    bank_id = _bank(db, f"opening-{tag}")
    product_id = _product(db, f"opening-{tag}")
    return _opening_command(
        bank="30", inventory="20", capital="50",
        bank_items=[{"bank_account_id": bank_id, "amount": "30.00"}],
        items=[{"product_id": product_id, "quantity": 2, "unit_cost": "10.00"}],
    )


def _bind_recipe(db):
    # Pending is an actual supported initial state: a positive original balance
    # before any bank master record exists, not a forged incomplete legacy row.
    assert not db.query(models.BankAccount).filter_by(account_id=ACCOUNT_ID).first()
    opening = dispatch(_opening_command(
        bank="30", inventory="0", capital="30", bank_items=None, items=None,
    ), db)
    opening_id = opening.id
    assert opening.bank_allocation_status == "pending"
    assert not db.query(models.OpeningBalanceBankAllocation).filter_by(
        opening_balance_id=opening_id).all()
    _assert_voucher(
        db, EntityType.OPENING_BALANCE.value, opening_id, date(2026, 6, 1),
        [(BANK_DEPOSITS, D("30"), D("0")), (PAID_IN_CAPITAL, D("0"), D("30"))],
    )
    tag = _tag()
    first, second = _bank(db, f"bind-1-{tag}"), _bank(db, f"bind-2-{tag}")
    assert db.get(models.BankAccount, first).balance_l4 == D("0")
    assert db.get(models.BankAccount, second).balance_l4 == D("0")
    return BindOpeningBankAllocations(
        account_id=ACCOUNT_ID, operator="user", opening_id=opening_id,
        bank_items=[{"bank_account_id": first, "amount": "11.00"},
                    {"bank_account_id": second, "amount": "19.00"}],
    )


def _inventory_recipe(db):
    tag = _tag()
    product_id = _product(db, f"adjust-{tag}")
    cmd = AdjustInventory(
        account_id=ACCOUNT_ID, operator="user", product_id=product_id,
        quantity=3, adjust_date="2026-06-12", reason="合成实际盘点新增实物3件",
        unit_cost=10.0, approved=True, disposition="gain",
        gain_account_code=NON_OPERATING_INCOME, idempotency_key=f"replay-adjust-{tag}",
    )
    # A price on a new master record is not an accounting classification.
    # The former recipe must still fail without posting any business facts.
    _reject_without_write(db, cmd, ErrorCode.TRUTH_SOURCE_FIELD_MISSING)
    opening = dispatch(_opening_command(
        bank="0", inventory="10", capital="10", bank_items=[],
        items=[{"product_id": product_id, "quantity": 1, "unit_cost": "10.00"}],
    ), db)
    stock = db.query(models.StockMove).filter_by(
        account_id=ACCOUNT_ID, product_id=product_id,
        source_type=EntityType.PRODUCT_OPENING.value, source_id=opening.id,
    ).one()
    assert (stock.quantity_l1, stock.total_cost_l2, stock.move_date_l1.date()) == (
        D("1"), D("10"), date(2026, 6, 1))
    _assert_voucher(
        db, EntityType.OPENING_BALANCE.value, opening.id, date(2026, 6, 1),
        [(INVENTORY_GOODS, D("10"), D("0")), (PAID_IN_CAPITAL, D("0"), D("10"))],
    )
    inventory = db.query(models.Inventory).filter_by(account_id=ACCOUNT_ID, product_id=product_id).one()
    assert (inventory.quantity_l4, inventory.total_value_l4, inventory.average_cost_l4) == (1, D("10"), D("10"))
    # Keep the original 3-unit/30-yuan gain on top of the real opening stock.
    return replace(cmd, quantity=4)


SCENARIOS = {
    "ClassifyBankTransaction": _classify_recipe,
    "ImportBankStatement": _statement_recipe,
    "CreateOpeningBalance": _opening_recipe,
    "BindOpeningBankAllocations": _bind_recipe,
    "AdjustInventory": _inventory_recipe,
}
# Business audit entity, not necessarily the persistent request identity.
ENTITY_TYPE_BY_COMMAND = {
    "ClassifyBankTransaction": EntityType.BANK_ENTRY.value,
    "ImportBankStatement": "bank_statement",
    "CreateOpeningBalance": EntityType.OPENING_BALANCE.value,
    "BindOpeningBankAllocations": EntityType.OPENING_BALANCE.value,
    "AdjustInventory": "inventory",
}
CLOSE_MONTH_BY_COMMAND = {name: MONTH for name in SCENARIOS}
# Import is not a posting: deliberately test the *first* import in a closed
# month, then same-original replay and a distinct original while books are shut.
NO_BUSINESS_DATE_SPECIAL = {
    "ImportBankStatement": "已关账仍可追加银行原件证据；原件不变且不写银行账载、库存或总账。",
}


def _classify_identity(result):
    assert result["success"] is True
    return result["entity_id"], result["data"]["classification_id"], result["data"]["cash_flow_item_code"]


def _statement_identity(result):
    assert result["status"] == "imported"
    return result["id"], result["bank_account_id"]


def _opening_identity(result):
    return result.id


def _binding_identity(result):
    assert result["bank_allocation_status"] == "allocated"
    assert result["opening_reversed"] is False
    rows = tuple(sorted(
        (row["allocation_id"], row["bank_account_id"], D(row["amount"]))
        for row in result["bank_items"]
    ))
    return result["opening_id"], rows


def _inventory_identity(result):
    original = deepcopy(result.adjustment_receipt["original_receipt"])
    assert result.adjustment_receipt["current"]["posting_status"] == "posted"
    assert result.adjustment_receipt["current"]["reversed"] is False
    assert original["adjustment_id"] == result.adjustment_id
    for key in ("adjustment_id", "stock_move_id", "transition_voucher_id", "approval_voucher_id"):
        assert type(original[key]) is int and original[key] > 0
    assert original["original_facts_available"] is True
    return original


REPLAY_IDENTITY = {
    "ClassifyBankTransaction": _classify_identity,
    "ImportBankStatement": _statement_identity,
    "CreateOpeningBalance": _opening_identity,
    "BindOpeningBankAllocations": _binding_identity,
    "AdjustInventory": _inventory_identity,
}


# Full row values (including primary keys and version/status fields), not
# just counts or net balances. Business facts plus all relevant derived rows.
_BOOK_MODELS = (
    models.BankAccount, models.BankTransaction, models.CashFlowTransaction,
    models.OpeningBalance, models.OpeningBalanceBankAllocation,
    models.StockMove, models.Inventory, models.DocumentSequence,
    AccountMove, AccountMoveLine, AccountPartialReconcile,
    LedgerAccountBalance, AccountPeriod, VoucherSequence,
)
_EVIDENCE_MODELS = (
    models.BankTransactionClassification, BankStatement, BankStatementLine,
    BankReconciliation, ReconciliationItem,
)
_AUDIT_MODELS = (models.OperationLog, models.AuditLog)


def _snapshot(db, groups):
    db.expire_all()
    result = {}
    for model in groups:
        table = model.__table__
        rows = db.query(model).order_by(*table.primary_key.columns).all()
        # Deep copy JSON/list values so later ORM changes cannot mutate the snapshot.
        result[table.name] = tuple(
            deepcopy(tuple(getattr(row, column.key) for column in table.columns))
            for row in rows
        )
    return result


def _business(db):
    return _snapshot(db, _BOOK_MODELS + _EVIDENCE_MODELS)


def _replay_snapshot(db):
    return _snapshot(db, _BOOK_MODELS + _EVIDENCE_MODELS + _AUDIT_MODELS)


def _assert_voucher(db, source_type, source_id, day, expected):
    scope = _scope(db)
    voucher = db.query(AccountMove).filter_by(
        ledger_id=scope.gl_ledger_id, source_type=source_type, source_id=source_id,
        state="posted", is_reversal=False,
    ).one()
    assert voucher.date_l1 == day
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).select_from(
        AccountMoveLine,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == voucher.id, LedgerAccount.ledger_id == scope.gl_ledger_id).all()
    assert Counter(tuple(row) for row in rows) == Counter(expected)
    return voucher.id


def _log_count(db, name, entity_id, operation):
    return db.query(models.OperationLog).filter_by(
        account_id=ACCOUNT_ID, entity_type=ENTITY_TYPE_BY_COMMAND[name],
        entity_id=entity_id, operation=operation,
    ).count()


def _assert_first_audit(db, name, entity_id, operation, before):
    assert _log_count(db, name, entity_id, operation) == 1
    assert len(_snapshot(db, (models.OperationLog,))["operation_logs"]) > len(
        before["operation_logs"])


def _verify_classification(db, cmd, identity, before):
    tx_id, classification_id, code = identity
    assert tx_id == cmd.bank_transaction_id and code == "CF03"
    assert type(classification_id) is int and classification_id > 0
    claims = db.query(models.BankTransactionClassification).filter_by(
        account_id=ACCOUNT_ID, bank_transaction_id=tx_id).all()
    assert len(claims) == 1
    claim = claims[0]
    assert (claim.id, claim.cash_flow_item_code_l1, claim.basis_l1, claim.is_active) == (
        classification_id, "CF03", cmd.data.basis, True)
    assert _snapshot(db, _BOOK_MODELS) == {
        model.__table__.name: before[model.__table__.name] for model in _BOOK_MODELS
    }
    _assert_first_audit(db, "ClassifyBankTransaction", tx_id, "update", before)


def _verify_statement(db, cmd, identity, before):
    statement_id, bank_id = identity
    assert type(statement_id) is int and statement_id > 0 and bank_id == cmd.bank_account_id
    row = db.query(BankStatement).filter_by(
        id=statement_id, account_id=ACCOUNT_ID, bank_account_id=bank_id).one()
    assert (row.period_start, row.period_end, row.opening_balance_l1, row.closing_balance_l1,
            row.basis_source_type, row.basis_source_detail, row.basis_confirmed) == (
        date(2026, 6, 1), date(2026, 6, 30), D("0"), D("18"),
        cmd.basis_source_type, cmd.basis_source_detail, True)
    line = db.query(BankStatementLine).filter_by(statement_id=statement_id).one()
    assert (line.transaction_date_l1, line.amount_l1, line.description) == (
        date(2026, 6, 10), D("18"), cmd.lines[0]["description"])
    assert _snapshot(db, _BOOK_MODELS) == {
        model.__table__.name: before[model.__table__.name] for model in _BOOK_MODELS
    }
    for model in (BankReconciliation, ReconciliationItem, models.BankTransactionClassification):
        table = model.__table__.name
        assert _snapshot(db, (model,))[table] == before[table]
    for model in (BankStatement, BankStatementLine):
        table = model.__table__.name
        assert len(_snapshot(db, (model,))[table]) == len(before[table]) + 1
    _assert_first_audit(db, "ImportBankStatement", statement_id, "import", before)


def _verify_opening(db, cmd, identity, before):
    opening_id = identity
    assert type(opening_id) is int and opening_id > 0
    row = db.query(models.OpeningBalance).filter_by(account_id=ACCOUNT_ID, id=opening_id).one()
    assert (row.date_l1, row.cash_balance_l1, row.bank_balance_l1, row.inventory_value_l1,
            row.paid_in_capital_l1, row.bank_allocation_status, row.is_reversed) == (
        date(2026, 6, 1), D("0"), D("30"), D("20"), D("50"), "allocated", False)
    bank_id = cmd.bank_items[0]["bank_account_id"]
    product_id = cmd.items[0]["product_id"]
    allocation = db.query(models.OpeningBalanceBankAllocation).filter_by(
        account_id=ACCOUNT_ID, opening_balance_id=opening_id).one()
    assert (allocation.bank_account_id, allocation.amount_l1) == (bank_id, D("30"))
    assert db.get(models.BankAccount, bank_id).balance_l4 == D("30")
    move = db.query(models.StockMove).filter_by(
        account_id=ACCOUNT_ID, source_type=EntityType.PRODUCT_OPENING.value,
        source_id=opening_id).one()
    assert (move.product_id, move.quantity_l1, move.total_cost_l2, move.move_date_l1.date()) == (
        product_id, D("2"), D("20"), date(2026, 6, 1))
    inventory = db.query(models.Inventory).filter_by(account_id=ACCOUNT_ID, product_id=product_id).one()
    assert (inventory.quantity_l4, inventory.total_value_l4) == (2, D("20"))
    _assert_voucher(
        db, EntityType.OPENING_BALANCE.value, opening_id, date(2026, 6, 1),
        [(BANK_DEPOSITS, D("30"), D("0")), (INVENTORY_GOODS, D("20"), D("0")),
         (PAID_IN_CAPITAL, D("0"), D("50"))],
    )
    for model in (models.OpeningBalance, models.OpeningBalanceBankAllocation, models.StockMove, AccountMove):
        table = model.__table__.name
        assert len(_snapshot(db, (model,))[table]) == len(before[table]) + 1
    for model in (models.BankTransaction, models.CashFlowTransaction):
        table = model.__table__.name
        assert _snapshot(db, (model,))[table] == before[table]
    _assert_first_audit(db, "CreateOpeningBalance", opening_id, "create", before)


def _verify_binding(db, cmd, identity, before):
    opening_id, allocations = identity
    assert opening_id == cmd.opening_id and len(allocations) == 2
    row = db.query(models.OpeningBalance).filter_by(id=opening_id, account_id=ACCOUNT_ID).one()
    assert (row.bank_balance_l1, row.bank_allocation_status, row.is_reversed) == (D("30"), "allocated", False)
    actual = db.query(models.OpeningBalanceBankAllocation).filter_by(
        account_id=ACCOUNT_ID, opening_balance_id=opening_id).all()
    assert tuple(sorted((r.id, r.bank_account_id, r.amount_l1) for r in actual)) == allocations
    assert {r.bank_account_id: r.amount_l1 for r in actual} == {
        item["bank_account_id"]: D(item["amount"]) for item in cmd.bank_items}
    for row in actual:
        bank = db.query(models.BankAccount).filter_by(account_id=ACCOUNT_ID, id=row.bank_account_id).one()
        assert bank.balance_l4 == row.amount_l1
    unchanged = (models.BankTransaction, models.CashFlowTransaction, models.StockMove,
                 models.Inventory, AccountMove, AccountMoveLine, LedgerAccountBalance)
    assert _snapshot(db, unchanged) == {
        model.__table__.name: before[model.__table__.name] for model in unchanged}
    _assert_first_audit(db, "BindOpeningBankAllocations", opening_id, "bind_bank_allocations", before)


def _verify_inventory(db, cmd, original, before):
    assert (original["product_id"], D(original["target_quantity"]), D(original["delta"]),
            D(original["amount"]), original["direction"], original["adjust_date"]) == (
        cmd.product_id, D("4"), D("3"), D("30"), "gain", "2026-06-12")
    adjustment_id = original["adjustment_id"]
    stock = db.query(models.StockMove).filter_by(
        id=original["stock_move_id"], account_id=ACCOUNT_ID, product_id=cmd.product_id).one()
    assert (stock.source_type, stock.source_id, stock.quantity_l1, stock.total_cost_l2,
            stock.adjustment_request_key, stock.adjustment_target_quantity, stock.adjustment_approved_requested) == (
        EntityType.INVENTORY_ADJUSTMENT.value, adjustment_id, D("3"), D("30"),
        cmd.idempotency_key, D("4"), True)
    assert stock.adjustment_request_fingerprint
    inventory = db.query(models.Inventory).filter_by(account_id=ACCOUNT_ID, product_id=cmd.product_id).one()
    assert (inventory.quantity_l4, inventory.total_value_l4, inventory.average_cost_l4) == (4, D("40"), D("10"))
    assert _assert_voucher(
        db, EntityType.INVENTORY_ADJUSTMENT.value, adjustment_id, date(2026, 6, 12),
        [(INVENTORY_GOODS, D("30"), D("0")), (PENDING_PROPERTY_GAINS_LOSSES, D("0"), D("30"))],
    ) == original["transition_voucher_id"]
    assert _assert_voucher(
        db, EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value, adjustment_id, date(2026, 6, 12),
        [(PENDING_PROPERTY_GAINS_LOSSES, D("30"), D("0")), (NON_OPERATING_INCOME, D("0"), D("30"))],
    ) == original["approval_voucher_id"]
    assert len(_snapshot(db, (models.StockMove,))["stock_moves"]) == len(before["stock_moves"]) + 1
    assert len(_snapshot(db, (AccountMove,))["account_moves"]) == len(before["account_moves"]) + 2
    _assert_first_audit(db, "AdjustInventory", cmd.product_id, "adjust", before)


_VERIFY_FIRST = {
    "ClassifyBankTransaction": _verify_classification,
    "ImportBankStatement": _verify_statement,
    "CreateOpeningBalance": _verify_opening,
    "BindOpeningBankAllocations": _verify_binding,
    "AdjustInventory": _verify_inventory,
}


def _close_normally(db, period):
    dispatch(MonthEndClose(account_id=ACCOUNT_ID, operator="user", period=period,
                           require_confirm=True, force=False), db)


def _assert_closed(db, period):
    scope = _scope(db)
    assert is_period_closed(db, ACCOUNT_ID, DAY) is True
    row = db.query(AccountPeriod).filter_by(ledger_id=scope.gl_ledger_id, name=period).one()
    assert row.state == "closed"
    assert row.date_start <= DAY <= row.date_end


def _assert_replay_flag(name, result, expected):
    if name in ("ImportBankStatement", "BindOpeningBankAllocations"):
        assert result["idempotent_replay"] is expected
    elif name == "AdjustInventory":
        assert result.idempotent_replay is expected


def _replay(db, name, cmd, identity):
    before = _replay_snapshot(db)
    db.rollback()  # only finish the read transaction; first actual dispatch is already committed
    result = dispatch(deepcopy(cmd), db)
    _assert_replay_flag(name, result, True)
    assert REPLAY_IDENTITY[name](result) == identity
    assert _replay_snapshot(db) == before


def _reject_without_write(db, cmd, code):
    before = _business(db)
    logs = _snapshot(db, (models.OperationLog,))
    db.rollback()
    try:
        dispatch(cmd, db)
    except BusinessError as error:
        assert error.code == code, error.to_dict()
    else:
        raise AssertionError(f"{type(cmd).__name__} changed source unexpectedly succeeded: {code}")
    assert _business(db) == before
    assert _snapshot(db, (models.OperationLog,)) == logs


def _closed_negative(db, name, cmd):
    if name == "ClassifyBankTransaction":
        _reject_without_write(db, replace(
            cmd, data=BankTransactionClassify(cash_flow_item_code="CF01", basis="合成不同判断"),
        ), ErrorCode.PERIOD_CLOSED)
    elif name == "CreateOpeningBalance":
        bank_id = cmd.bank_items[0]["bank_account_id"]
        _reject_without_write(db, replace(
            cmd, bank_balance=D("31"), paid_in_capital=D("51"),
            bank_items=[{"bank_account_id": bank_id, "amount": "31.00"}],
        ), ErrorCode.PERIOD_CLOSED)
    elif name == "BindOpeningBankAllocations":
        _reject_without_write(db, replace(
            cmd, bank_items=[{"bank_account_id": cmd.bank_items[0]["bank_account_id"], "amount": "12.00"},
                             {"bank_account_id": cmd.bank_items[1]["bank_account_id"], "amount": "18.00"}],
        ), ErrorCode.DUPLICATE_ENTRY)
    elif name == "AdjustInventory":
        _reject_without_write(db, replace(cmd, quantity=cmd.quantity + 1), ErrorCode.DUPLICATE_ENTRY)
        _reject_without_write(db, replace(
            cmd, quantity=cmd.quantity + 1, idempotency_key=f"new-closed-adjust-{_tag()}",
        ), ErrorCode.PERIOD_CLOSED)
    else:
        raise AssertionError(f"missing closed-period negative for {name}")


def _first(db, name, cmd):
    before = _replay_snapshot(db)
    db.rollback()
    result = dispatch(deepcopy(cmd), db)
    _assert_replay_flag(name, result, False)
    identity = REPLAY_IDENTITY[name](result)
    _VERIFY_FIRST[name](db, cmd, identity, before)
    return identity


def assert_scenario(db, name, close_period=_close_normally):
    """Run a complete #378 case using the caller's real signed-in ledger/session.

    One fresh synthetic ledger per case. Default closes through MonthEndClose;
    callers supplying a closure function must persist a real close, not raw
    status insertion. Fails if the real prerequisite, first write, closure,
    replay or negative guard fails. No production source is patched.
    """
    _scope(db)
    assert not is_period_closed(db, ACCOUNT_ID, DAY)
    db.rollback()
    cmd = SCENARIOS[name](db)
    assert type(cmd).__name__ == name
    if name == "ImportBankStatement":
        assert type(cmd).business_date_field is NO_BUSINESS_DATE
        db.rollback()
        close_period(db, CLOSE_MONTH_BY_COMMAND[name])
        _assert_closed(db, MONTH)
        identity = _first(db, name, cmd)
        _replay(db, name, cmd, identity)
        # Different underlying original is not a replay, despite identical dates
        # and sums. Preserve A, only append B and its line; post nothing.
        original = _snapshot(db, (BankStatement, BankStatementLine))
        distinct = replace(
            cmd, basis_source_detail="合成独立银行原件B，另一份经核对的独立原件",
            lines=[{"transaction_date": "2026-06-10", "amount": "18.00",
                    "description": "合成银行原件B的独立利息原文"}],
        )
        other = _first(db, name, distinct)
        assert other[0] != identity[0]
        after_distinct = _snapshot(db, (BankStatement, BankStatementLine))
        for table, rows in original.items():
            assert after_distinct[table][:-1] == rows
        _replay(db, name, distinct, other)
        _replay(db, name, cmd, identity)
        # Evidence does not bypass its own true input validation.
        _reject_without_write(db, replace(cmd, basis_source_detail=""), ErrorCode.TRUTH_SOURCE_FIELD_MISSING)
        _assert_closed(db, MONTH)
        return identity

    assert type(cmd).business_date_field is not NO_BUSINESS_DATE
    identity = _first(db, name, cmd)
    db.rollback()
    close_period(db, CLOSE_MONTH_BY_COMMAND[name])
    _assert_closed(db, MONTH)
    _replay(db, name, cmd, identity)
    _closed_negative(db, name, cmd)
    return identity


# The common suite can dispatch this map in lieu of its generic response-id path.
ASSERT_REPLAY = {name: assert_scenario for name in SCENARIOS}
