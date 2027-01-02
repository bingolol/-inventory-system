"""#378 真实幂等命令：首写 → 月结 → 同键重放返回首次结果。

**命令集合从真实注册表派生**，不手维护命令名清单：凡是声明了 `idempotency`
的命令都必须在这里有一条场景配方；配方与集合双向相等——漏一条或留一条过期配方
都红。这样「新命令声明幂等」和「它被真实重放验证过」是同一件事。

每条配方跑同一组判据（`_assert_replay_contract`）：

1. 首写成功，返回首次结果里的实体标识；
2. 关掉该笔业务所在的期间；
3. 同键重放**不报 PERIOD_CLOSED**，返回同一实体标识；
4. 重放不新增业务记录、不新增成功 OperationLog（重放自己那条「幂等命中」留痕除外）。

场景用真实命令、真实 fixture，不做合成探针：探针只能证明 dispatch 的顺序，
证明不了「这个命令的键派生得对」。
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from commands.base import dispatch, get_registered_commands
from commands.contract import declared_contract
from test_support.auth import TEST_ADMIN_USERNAME
from test_support.command_session import signed_in
from schemas.bank import BankTransactionCreate
from schemas.expense import ExpenseCreate
from schemas.order import NoInvoicePurchaseCreate, NoInvoiceSaleCreate
from schemas.project import ProjectCostEntryCreate, ProjectCostTransferCreate
from schemas.receipt import ReceiptCreate
from services.accounting_periods import get_ledger, is_period_closed, mark_period_closed


# ═══════════════════════════════════════════════════════════
# 场景配方注册表：命令类 → 首写/重放的可调用配方
# ═══════════════════════════════════════════════════════════

def _dispatch(cmd, fixture):
    """实际命令使用与HTTP/MCP同一安全会话与物理观察；夹具会话只布景、读回。"""
    import database
    from ledger_authority import require_authorized_ledger
    from ledger_identity import ledger_write_scope

    assert not (fixture.new or fixture.dirty or fixture.deleted)
    fixture.rollback()
    permission = database._request_write_perm.set(True)
    try:
        with database.SessionLocal() as actual:
            assert actual.get_bind().url == fixture.get_bind().url
            scope = require_authorized_ledger(actual, account_id=cmd.account_id, check_write_intent=True)
            actual.expire_on_commit = False
            with ledger_write_scope((scope.account_id, scope.ledger_uid)):
                result = dispatch(cmd, actual)
        fixture.expire_all()
        return result
    finally:
        database._request_write_perm.reset(permission)


def _close_period(db, month: str) -> None:
    """夹具建立精确关闭状态；重放判据依然走实际 is_period_closed 唯一入口。"""
    ledger = get_ledger(db, 1)
    assert ledger is not None
    mark_period_closed(db, ledger.id, month)
    db.commit()


def _entity_of(result):
    """从各命令自己的返回形状里取实体标识：命令对外契约由各域自持，这里只认几种。"""
    if isinstance(result, dict):
        for key in ("entity_id", "id", "plan_id", "sale_id"):
            if result.get(key) is not None:
                return result[key]
        entity = result.get("entity")
        if isinstance(entity, dict):
            return entity.get("id") or entity.get("entity_id")
        data = result.get("data")
        if isinstance(data, dict):
            for key in ("purchase_id", "sale_id", "id", "payment_id",
                        "receipt_id", "expense_id", "registration_id"):
                if data.get(key) is not None:
                    return data[key]
    return getattr(result, "id", None)


def _log_count(db, entity_type: str, entity_id) -> int:
    return (db.query(models.OperationLog)
            .filter(models.OperationLog.entity_type == entity_type,
                    models.OperationLog.entity_id == entity_id)
            .count())


def _expense_recipe(db):
    """费用：request_id 是幂等键，业务日期在子对象上。"""
    from commands.cash_commands import CreateExpense

    tag = uuid.uuid4().hex[:8]
    payload = ExpenseCreate(
        category="办公用品", functional_category="管理费用",
        amount=Decimal("88.00"), expense_date=datetime(2026, 6, 15),
        payment_method="company", description=f"虚构幂等费用-{tag}",
        request_id=f"replay-expense-{tag}",
    )
    return CreateExpense(account_id=1, operator=TEST_ADMIN_USERNAME, expense=payload)


def _payment_recipe(db):
    """付款：显式幂等键；核销对象是刚建的费用单，银行账户先备好余额。"""
    from commands.cash_commands import CreateExpense, CreatePayment
    from schemas.payment import PaymentCreate

    tag = uuid.uuid4().hex[:8]
    expense = _dispatch(CreateExpense(account_id=1, operator=TEST_ADMIN_USERNAME, expense=ExpenseCreate(
        category="办公用品", functional_category="管理费用",
        amount=Decimal("120.00"), expense_date=datetime(2026, 6, 10),
        payment_method="company", description=f"虚构付款源费用-{tag}",
    )), db)
    expense_id = expense["entity_id"] if isinstance(expense, dict) else expense.id
    bank_id = _bank_account_with_balance(db, tag, "1000.00")
    return CreatePayment(account_id=1, operator=TEST_ADMIN_USERNAME, data=PaymentCreate(
        payment_type="expense", related_entity_type="expense",
        related_entity_id=expense_id, amount=Decimal("120.00"),
        withholding_tax_amount=Decimal("0"), payment_method="company",
        payment_date=datetime(2026, 6, 16), description=f"虚构幂等付款-{tag}",
        bank_account_id=bank_id,
        idempotency_key=f"replay-payment-{tag}",
    ))


def _bank_account_with_balance(db, tag: str, amount: str) -> int:
    """建一个带余额的银行账户：账户建账余额必须为 0，再走真实流水入金。

    付款/收款要过资金充足校验，所以这里先用正式银行流水命令把余额补上，
    不用账户建账的 balance 字段（那条路要求期初余额，是另一条业务口径）。
    """
    from commands.bank_commands import CreateBankAccount, CreateBankTransaction
    from schemas.bank import BankAccountCreate, BankTransactionCreate

    account = _dispatch(CreateBankAccount(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=BankAccountCreate(bank_name="幂等测试银行",
                               account_number=f"REPLAY{tag}",
                               balance=Decimal("0")),
    ), db)
    bank_id = account.id if hasattr(account, "id") else account["id"]
    _dispatch(CreateBankTransaction(account_id=1, operator=TEST_ADMIN_USERNAME,
                                   data=BankTransactionCreate(
        bank_account_id=bank_id, transaction_type="inflow",
        amount=Decimal(amount), transaction_date=datetime(2026, 6, 1),
        description="虚构账户入金",
        client_request_id_l1=f"replay-fund-{tag}",
    )), db)
    return bank_id


def _receipt_recipe(db):
    """收款：显式幂等键；核销对象是刚建的销售单。"""
    from commands.cash_commands import CreateReceipt
    from commands.orders import CreateInvoice
    from services.taxpayer_history import record_type_change

    tag = uuid.uuid4().hex[:8]
    # 本场景原票面为13%一般纳税人；明确建立合成原身份和真实往来方。
    record_type_change(db, db.get(models.Account, 1), "general",
                       effective_date=date(2026, 1, 1), basis="合成13%票面原身份")
    customer = models.Customer(account_id=1, name=f"虚构客户-{tag}")
    db.add(customer)
    db.commit()
    customer_id = customer.id
    product_id = _seed_stock_for_replay(db, tag)
    invoice = _dispatch(CreateInvoice(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        invoice_no=f"REPLAY-SALE-{tag}", invoice_code="", direction="out",
        invoice_type="ordinary", tax_rate=Decimal("0.13"),
        amount_without_tax=Decimal("100.00"), tax_amount=Decimal("13.00"),
        amount_with_tax=Decimal("113.00"), counterparty_name=f"虚构客户-{tag}",
        seller_name="本公司", buyer_name=f"虚构客户-{tag}",
        issue_date=date(2026, 6, 12), business_date=date(2026, 6, 12),
        partner_id=customer_id, items=[{
            "product_id": product_id, "quantity": 1,
            "unit_price": "100.00", "tax_rate": "0.13",
            "tax_amount": "13.00", "amount_with_tax": "113.00"}],
        sale_order_action="auto_create", payment_method="company",
        certification_status="n_a",
    ), db)
    bank_id = _bank_account_with_balance(db, tag, "1000.00")
    return CreateReceipt(account_id=1, operator=TEST_ADMIN_USERNAME, data=ReceiptCreate(
        sale_order_id=invoice.related_order_id, amount=Decimal("113.00"),
        receipt_date=datetime(2026, 6, 20), receipt_method="company",
        bank_account_id=bank_id,
        description=f"虚构幂等收款-{tag}",
        idempotency_key=f"replay-receipt-{tag}",
    ))


def _bank_txn_recipe(db):
    """银行流水：client_request_id_l1 是幂等键。"""
    from commands.bank_commands import CreateBankAccount, CreateBankTransaction
    from schemas.bank import BankAccountCreate

    tag = uuid.uuid4().hex[:8]
    account = _dispatch(CreateBankAccount(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=BankAccountCreate(bank_name="幂等测试银行",
                               account_number=f"REPLAY{tag}", balance=Decimal("0")),
    ), db)
    bank_id = account.id if hasattr(account, "id") else account["id"]
    return CreateBankTransaction(account_id=1, operator=TEST_ADMIN_USERNAME,
                                 data=BankTransactionCreate(
        bank_account_id=bank_id, transaction_type="inflow",
        amount=Decimal("500.00"),
        transaction_date=datetime(2026, 6, 18),
        description=f"虚构幂等流水-{tag}",
        client_request_id_l1=f"replay-bank-{tag}",
    ))


def _no_invoice_purchase_recipe(db):
    """无票采购：idempotency_key 必填，同键返回原采购单。"""
    from commands.orders import CreateNoInvoicePurchase

    tag = uuid.uuid4().hex[:8]
    product_id = _seed_stock_for_replay(db, tag)
    supplier_id = _ensure_supplier(db)
    return CreateNoInvoicePurchase(account_id=1, operator=TEST_ADMIN_USERNAME,
                                   data=NoInvoicePurchaseCreate(
        supplier_id=supplier_id,
        business_date=datetime(2026, 6, 14),
        payment_status="unpaid",
        purpose="resale",
        items=[{"product_id": product_id, "quantity": 2,
                "unit_price": "50.00"}],
        payment_method="company",
        idempotency_key=f"replay-no-invoice-{tag}",
    ))


def _ensure_supplier(db) -> int:
    row = db.query(models.Supplier).filter(
        models.Supplier.account_id == 1).first()
    if row is None:
        row = models.Supplier(account_id=1, name=f"幂等供应商-{uuid.uuid4().hex[:6]}")
        db.add(row)
        db.commit()
    return row.id


def _no_invoice_sale_recipe(db):
    """无票销售：idempotency_key 必填，同键返回原销售单。"""
    from commands.orders import CreateNoInvoiceSale

    tag = uuid.uuid4().hex[:8]
    product_id = _seed_stock_for_replay(db, tag)
    customer_id = _ensure_customer(db)
    return CreateNoInvoiceSale(account_id=1, operator=TEST_ADMIN_USERNAME,
                               data=NoInvoiceSaleCreate(
        customer_id=customer_id,
        business_date=datetime(2026, 6, 14),
        payment_status="unpaid",
        items=[{"product_id": product_id, "quantity": 1,
                "gross_unit_price": "80.00"}],
        idempotency_key=f"replay-no-invoice-sale-{tag}",
    ))


def _no_invoice_sale_with_receipt_recipe(db):
    """同一业务键同时保护销售、实收和到账流水。"""
    from commands.orders._no_invoice_receipt import CreateNoInvoiceSaleWithReceipt
    from schemas.no_invoice_receipt import NoInvoiceSaleWithReceiptCreate

    sale = _no_invoice_sale_recipe(db).data
    bank_id = _bank_account_with_balance(db, uuid.uuid4().hex[:8], "100.00")
    return CreateNoInvoiceSaleWithReceipt(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=NoInvoiceSaleWithReceiptCreate(
            sale=sale.model_dump(), receipt_date=datetime(2026, 6, 15),
            bank_account_id=bank_id, amount=Decimal("80.00"),
        ),
    )


def _ensure_customer(db) -> int:
    row = db.query(models.Customer).filter(
        models.Customer.account_id == 1).first()
    if row is None:
        row = models.Customer(account_id=1, name=f"幂等客户-{uuid.uuid4().hex[:6]}")
        db.add(row)
        db.commit()
    return row.id


def _project_issue_recipe(db):
    """项目领用：idempotency_key 在输入契约上；库存先由真实入库命令备好。"""
    from commands.project_commands import CreateProjectIssue
    from schemas.project import ProjectIssueCreate

    tag = uuid.uuid4().hex[:8]
    project = _ensure_project(db)
    product_id = _seed_stock_for_replay(db, tag, purpose="materials", quantity=10)
    return CreateProjectIssue(account_id=1, operator=TEST_ADMIN_USERNAME, data=ProjectIssueCreate(
        project_id=project.id, product_id=product_id, quantity=1,
        issue_date=date(2026, 6, 11), idempotency_key=f"replay-issue-{tag}",
    ))


def _seed_stock_for_replay(db, tag: str, *, purpose="resale", quantity=1000) -> int:
    """通过当前授权的无票采购单形成实际库存。"""
    from commands.orders import CreateNoInvoicePurchase
    from schemas.order import NoInvoicePurchaseCreate

    product = models.Product(
        account_id=1, name=f"幂等领用商品-{tag}",
        sku=f"REPLAY-ISSUE-{tag.upper()}", unit="个",
        purchase_price_l3=Decimal("10.00"), sale_price_l3=Decimal("20.00"),
        track_inventory_l3=True, category="测试",
    )
    db.add(product)
    db.commit()
    product_id = product.id
    supplier_id = _ensure_supplier(db)
    _dispatch(CreateNoInvoicePurchase(account_id=1, operator=TEST_ADMIN_USERNAME,
                                     data=NoInvoicePurchaseCreate(
        supplier_id=supplier_id, business_date=datetime(2026, 6, 1),
        payment_status="unpaid", purpose=purpose,
        items=[{"product_id": product_id, "quantity": quantity,
                "unit_price": "10.00"}],
        payment_method="company",
        idempotency_key=f"replay-seed-stock-{tag}",
    )), db)
    return product_id


def _project_cost_entry_recipe(db):
    """项目归集：idempotency_key 在输入契约上。"""
    from commands.project_commands import CreateProjectCostEntry

    tag = uuid.uuid4().hex[:8]
    project = _ensure_project(db)
    return CreateProjectCostEntry(account_id=1, operator=TEST_ADMIN_USERNAME,
                                  data=ProjectCostEntryCreate(
        project_id=project.id, entry_type="outsource_services",
        amount=Decimal("300.00"), entry_date=date(2026, 6, 11),
        channel="payable", withholding_tax_amount=Decimal("0"),
        idempotency_key=f"replay-cost-{tag}",
    ))


def _ensure_project(db):
    row = db.query(models.Project).filter(
        models.Project.account_id == 1).first()
    if row is None:
        row = models.Project(account_id=1, name=f"幂等项目-{uuid.uuid4().hex[:6]}",
                             status="active")
        db.add(row)
        db.commit()
    return row


def _transfer_recipe(db):
    """项目结转：重复结转命中「已无未结转行」，返回原批次。"""
    from commands.project_transfer_commands import TransferProjectCost

    entry = _project_cost_entry_recipe(db)
    created = _dispatch(entry, db)
    return TransferProjectCost(account_id=1, operator=TEST_ADMIN_USERNAME,
                               data=ProjectCostTransferCreate(
        project_id=entry.data.project_id, transfer_date=date(2026, 6, 30),
        entry_ids=[created["entity_id"]],
    ))


def _reverse_transfer_recipe(db):
    """红冲结转：同批次已红冲时重试返回 already 结果。"""
    from commands.project_transfer_commands import (
        ReverseProjectCostTransfer,
    )
    from schemas.project import ProjectCostTransferReverse

    transfer = _transfer_recipe(db)
    batch = _dispatch(transfer, db)
    batch_id = batch["entity_id"] if isinstance(batch, dict) else batch.id
    # AS-15：冲红凭证日期必须与原凭证一致，所以红冲日期取结转当天
    # 不能在配方内提前红冲；首次成功必须由统一重放判据的首写真正执行。
    return ReverseProjectCostTransfer(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=ProjectCostTransferReverse(transfer_id=batch_id,
                                        reversal_date=date(2026, 6, 30),
                                        reason="虚构红冲"))


def _tax_payment_registration_recipe(db):
    """税款缴款登记：idempotency_key 在命令字段上。"""
    from commands.tax_payment_registration_commands import RegisterTaxPayment

    tag = uuid.uuid4().hex[:8]
    return RegisterTaxPayment(
        account_id=1, operator=TEST_ADMIN_USERNAME, tax_type="income_tax",
        tax_period="2026", amount_l1=Decimal("100.00"),
        idempotency_key=f"replay-tax-{tag}",
    )


def _recurring_plan_recipe(db):
    """周期费用计划：请求号 + 载荷指纹。"""
    from commands.recurring_expense_commands import request_body_fingerprint
    from commands.recurring_plan_commands import CreateRecurringPlan

    tag = uuid.uuid4().hex[:8]
    return CreateRecurringPlan(
        account_id=1, operator=TEST_ADMIN_USERNAME, category="房租",
        functional_category="管理费用", period_start="2026-01",
        period_end=None, amount_kind="confirmed", amount=Decimal("1300.00"),
        fact_source=f"虚构计划-{tag}", notes="",
        request_id=f"replay-plan-{tag}",
        payload_fingerprint=request_body_fingerprint(f"plan-{tag}".encode()),
    )


def _repay_personal_advance_recipe(db):
    """个人垫付偿还：幂等键在 data.request_id，绑定本账本银行流水的请求号。

    偿还必须落到真实出款银行（手工现金未开放），先实际建立银行资金和原垫付凭证。
    """
    from commands.personal_advance_commands import CreatePersonalAdvance, RepayPersonalAdvance
    from schemas.personal_advance import PersonalAdvanceCreate, PersonalAdvanceRepaymentCreate

    tag = uuid.uuid4().hex[:8]
    bank_id = _bank_account_with_balance(db, tag, "5000.00")
    advance = _dispatch(CreatePersonalAdvance(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        data=PersonalAdvanceCreate(
            advancer_name="虚构垫付人", amount=Decimal("1000.00"),
            advance_date=date(2026, 6, 1), debit_account_code="6601",
            description=f"合成实际垫付-{tag}",
        ),
    ), db)
    return RepayPersonalAdvance(
        account_id=1, operator=TEST_ADMIN_USERNAME, advance_id=advance["entity_id"],
        data=PersonalAdvanceRepaymentCreate(
            amount=Decimal("300.00"), repayment_date=date(2026, 6, 2),
            bank_account_id=bank_id, description="虚构偿还",
            request_id=f"replay-repay-{tag}",
        ),
    )


def _link_recurring_expense_recipe(db):
    """周期费用关联：请求号 + 载荷指纹，同号同载荷返回首次关联。"""
    from commands.recurring_expense_commands import request_body_fingerprint
    from commands.recurring_plan_commands import (
        LinkRecurringPlanExpense,
    )

    tag = uuid.uuid4().hex[:8]
    plan = _dispatch(_recurring_plan_recipe(db), db)
    plan_id = plan["id"] if isinstance(plan, dict) else plan.id
    from commands.cash_commands import CreateExpense
    expense = _dispatch(CreateExpense(
        account_id=1, operator=TEST_ADMIN_USERNAME,
        expense=ExpenseCreate(
            category="房租", functional_category="管理费用", amount=Decimal("240.00"),
            expense_date=date(2026, 6, 17), payment_method="company",
            description=f"虚构跨期费用-{tag}", request_id=f"replay-link-expense-{tag}",
        ),
    ), db)
    return LinkRecurringPlanExpense(
        account_id=1, operator=TEST_ADMIN_USERNAME, plan_id=plan_id, expense_id=_entity_of(expense),
        items=[{"period": "2026-06", "amount": "120.00"},
               {"period": "2026-07", "amount": "120.00"}],
        notes="虚构跨期补记", request_id=f"replay-link-{tag}",
        payload_fingerprint=request_body_fingerprint(f"link-{tag}".encode()),
    )


SCENARIOS = {
    "CreateExpense": _expense_recipe,
    "CreatePayment": _payment_recipe,
    "CreateReceipt": _receipt_recipe,
    "CreateBankTransaction": _bank_txn_recipe,
    "CreateNoInvoicePurchase": _no_invoice_purchase_recipe,
    "CreateNoInvoiceSale": _no_invoice_sale_recipe,
    "CreateNoInvoiceSaleWithReceipt": _no_invoice_sale_with_receipt_recipe,
    "CreateProjectIssue": _project_issue_recipe,
    "CreateProjectCostEntry": _project_cost_entry_recipe,
    "TransferProjectCost": _transfer_recipe,
    "ReverseProjectCostTransfer": _reverse_transfer_recipe,
    "RegisterTaxPayment": _tax_payment_registration_recipe,
    "CreateRecurringPlan": _recurring_plan_recipe,
    "LinkRecurringPlanExpense": _link_recurring_expense_recipe,
    "RepayPersonalAdvance": _repay_personal_advance_recipe,
}

# These cases have distinct result identities or evidence-only semantics. Their
# own assertions inspect original physical rows, audit and rejection paths.
from test_support import replay_bank_opening, replay_cash_reconciliation
from test_support import replay_order_attempt, replay_report_lifecycle, replay_tax_lifecycle
from test_support.replay_dispatch import use_checked_dispatch

_EXTENDED_GROUPS = {
    "bank": replay_bank_opening.SCENARIOS,
    "cash": replay_cash_reconciliation.SCENARIOS,
    "order": replay_order_attempt.ORDER_ATTEMPT_REPLAY_CASES,
    "report": replay_report_lifecycle.SCENARIOS,
    "tax": replay_tax_lifecycle.TAX_SCENARIOS,
}
_EXTENDED_CASES = {
    name: group for group, cases in _EXTENDED_GROUPS.items() for name in cases
}
assert len(_EXTENDED_CASES) == sum(map(len, _EXTENDED_GROUPS.values()))
assert not (set(_EXTENDED_CASES) & set(SCENARIOS))


# ═══════════════════════════════════════════════════════════
# 集合双向相等：真实注册表派生，不手维护命令名
# ═══════════════════════════════════════════════════════════

def _idempotent_commands():
    import main  # noqa: F401  完整应用导入触发全部命令模块注册
    return {
        cls.__name__ for cls in get_registered_commands()
        if declared_contract(cls) is not None
        and declared_contract(cls).idempotency is not None
    }


def test_scenarios_match_registry_both_ways():
    """声明了幂等键的命令集合 == 有场景配方的集合。"""
    declared = _idempotent_commands()
    covered = set(SCENARIOS) | set(_EXTENDED_CASES)
    assert covered == declared, (
        f"缺场景配方（声明了幂等但没验证真实重放）: {sorted(declared - covered)}；"
        f"过期配方（配方在但命令不再声明幂等）: {sorted(covered - declared)}")


def test_idempotent_commands_have_declared_keys_and_hooks():
    """声明幂等的命令必须既有键声明、又有重放钩子（注册期已校验，这里再钉一次语义）。"""
    import main  # noqa: F401
    for cls in get_registered_commands():
        contract = declared_contract(cls)
        if contract is None or contract.idempotency is None:
            continue
        assert contract.idempotency.source.strip(), f"{cls.__name__} 没写键的来源"
        assert "replay_if_already_applied" in cls.__dict__, \
            f"{cls.__name__} 声明了幂等键但没有钩子"


# ═══════════════════════════════════════════════════════════
# 每条配方：首写 → 月结 → 同键重放
# ═══════════════════════════════════════════════════════════

def _assert_replay_contract(db, cmd_factory, month: str, entity_type: str):
    """首写 → 关期间 → 同键重放：返回首次结果，且不新增业务行与成功日志。"""
    first_cmd = cmd_factory(db)
    first = _dispatch(first_cmd, db)
    first_id = _entity_of(first)
    assert first_id is not None, f"{type(first_cmd).__name__} 首写没返回实体标识"

    db.expire_all()
    logs_after_first = _log_count(db, entity_type, first_id)
    paired = cmd_factory is _no_invoice_sale_with_receipt_recipe
    if paired:
        assert first["idempotent_replay"] is False
        tracked = (models.SaleOrder, models.Receipt, models.BankTransaction)
        counts = tuple(db.query(model).count() for model in tracked)

    _close_period(db, month)
    assert is_period_closed(db, 1, date(int(month[:4]), int(month[5:]), 15)) is True

    # 同键重放：同一个命令对象再派发一次（键、载荷都不变）
    second = _dispatch(first_cmd, db)
    assert _entity_of(second) == first_id, (
        f"{type(first_cmd).__name__} 月结后同键重放没返回首次结果")
    assert second != first or first_id == _entity_of(second)

    db.expire_all()
    if paired:
        assert second["idempotent_replay"] is True
        for key in ("sale_id", "receipt_id", "bank_transaction_id"):
            assert first[key] is not None and second[key] == first[key]
        assert tuple(db.query(model).count() for model in tracked) == counts
    logs_after_replay = _log_count(db, entity_type, first_id)
    # 允许重放自己留一条「幂等命中」的留痕，但不允许再记一条成功日志：
    # 成功日志数在重放前后必须一致，除非这条命令的既有契约就是留重放痕迹
    # （无票采购/销售、银行流水），它们由下面的显式白名单放行。
    if type(first_cmd).__name__ in _REPLAY_TRACE_COMMANDS:
        assert logs_after_replay - logs_after_first <= 1, (
            f"{type(first_cmd).__name__} 重放新增了 {logs_after_replay - logs_after_first} 条日志")
    else:
        assert logs_after_replay == logs_after_first, (
            f"{type(first_cmd).__name__} 重放新增了成功日志")
    return first_id


_REPLAY_TRACE_COMMANDS = {
    # 这三族的既有契约就是「重放也留一条命中痕迹」（#306/#314），不改口径
    "CreateBankTransaction", "CreateNoInvoicePurchase", "CreateNoInvoiceSale",
}


@pytest.mark.parametrize("command_name", sorted(SCENARIOS))
def test_real_command_replays_after_month_close(db, command_name):
    """每个真实幂等命令：首写后月结，同键重放返回首次结果（票面核心判据）。"""
    recipe = SCENARIOS[command_name]
    entity_type = _ENTITY_TYPE_BY_COMMAND.get(command_name)
    assert entity_type, f"{command_name} 缺实体类型映射"
    with signed_in(db, 1):
        _assert_replay_contract(db, recipe, "2026-06", entity_type)


@pytest.mark.parametrize("command_name", sorted(_EXTENDED_CASES))
def test_extended_real_command_replays(command_name, db, fresh_tables):
    """Each specialized recipe proves actual originals and no duplicate postings."""
    from models_reporting import ReportEvidence

    group = _EXTENDED_CASES[command_name]
    assert command_name in _EXTENDED_GROUPS[group]
    with signed_in(db, 1), use_checked_dispatch(_dispatch):
        if group == "bank":
            identity = replay_bank_opening.assert_scenario(db, command_name)
            # The bank helper returns the actual original identity, which may be
            # a tuple or a structured inventory receipt, not a guessed entity ID.
            assert identity
        elif group == "cash":
            identity = replay_cash_reconciliation.SCENARIOS[command_name](db, _dispatch, _close_period)
            assert type(identity) is int and identity > 0
        elif group == "order":
            identity = replay_order_attempt.run_order_attempt_replay(
                db, command_name, _close_period, dispatch_checked=_dispatch)
            assert (type(identity) is int and identity > 0) or (
                isinstance(identity, str) and uuid.UUID(identity).hex == identity)
        elif group == "report":
            replay_report_lifecycle.SCENARIOS[command_name](db, _dispatch, _close_period)
            # Report evidence is not necessarily a financial write. Its actual
            # persisted same-account evidence must exist; the month close case
            # instead proves a closed period through the canonical read.
            assert (is_period_closed(db, 1, date(2026, 6, 15))
                    if command_name == "MonthEndClose" else
                    db.query(ReportEvidence).filter_by(account_id=1).count() > 0)
        else:
            assert group == "tax", f"Unknown replay group: {group}"
            identity = replay_tax_lifecycle.assert_tax_replay(db, command_name, _close_period)
            assert type(identity) is int and identity > 0


_ENTITY_TYPE_BY_COMMAND = {
    "CreateExpense": "expense",
    "CreatePayment": "payment",
    "CreateReceipt": "receipt",
    "CreateBankTransaction": "bank_transaction",
    "CreateNoInvoicePurchase": "purchase_order",
    "CreateNoInvoiceSale": "sale_order",
    "CreateNoInvoiceSaleWithReceipt": "sale_order",
    "CreateProjectIssue": "project_cost_entry",
    "CreateProjectCostEntry": "project_cost_entry",
    "TransferProjectCost": "project_cost_transfer",
    "ReverseProjectCostTransfer": "project_cost_transfer",
    "RegisterTaxPayment": "tax_payment_registration",
    "CreateRecurringPlan": "recurring_expense_plan",
    "LinkRecurringPlanExpense": "recurring_expense_plan_period",
    "RepayPersonalAdvance": "personal_advance_repayment",
}


def test_entity_type_map_covers_all_scenarios():
    """实体类型映射不得漏：漏一条上一条用例会以 KeyError 而非判据失败。"""
    assert set(_ENTITY_TYPE_BY_COMMAND) == set(SCENARIOS)
