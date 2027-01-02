"""#165 C2：项目领用出库与无票归集行（命令层）。

判据按票面验收：
- 领用凭证 借 4001 / 贷 1403（或 1405），金额 = StockMove.total_cost_l2 移动加权；
- 超领由 InventoryEngine 既有校验拒绝；同一来源重复出库不重复扣减；
- 无票归集行 借 4001 / 贷付款通道 + 代扣 222108；
- sale_order 来源禁止被归集引用；
- 全链路 log_op 审计。
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

from account_codes import (
    ACCOUNTS_PAYABLE,
    IIT_PAYABLE,
    INVENTORY_GOODS,
    OTHER_PAYABLES,
    PAYROLL_PAYABLE,
    PRODUCTION_COST,
    RAW_MATERIALS,
)
from commands.base import dispatch
from commands.personal_advance_commands import CreatePersonalAdvance
from commands.project_commands import CreateProjectCostEntry, CreateProjectIssue
from engine_inventory import InventoryEngine
from enums import (
    LaborEngagement,
    OrderStatus,
    ProjectCostChannel,
    ProjectCostEntryType,
    ProjectStatus,
)
from errors import BusinessError, ErrorCode
from models import (
    Inventory,
    OperationLog,
    Project,
    ProjectCostEntry,
    PurchaseItem,
    PurchaseOrder,
    StockMove,
)
from models_facts import BusinessFactRecord
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from schemas.personal_advance import PersonalAdvanceCreate
from schemas.project import ProjectCostEntryCreate, ProjectIssueCreate
from services.general_ledger_identity import get_existing_ledger_id
from tests.factories import ensure_default_account, make_order_no, make_product


db = command_fixtures.signed_db


def _make_project(db, name=None):
    project = Project(
        account_id=1,
        name=name or f"项目-{uuid.uuid4().hex[:8]}",
        status=ProjectStatus.ACTIVE,
    )
    db.add(project)
    db.flush()
    return project


def _make_stock(db, quantity=10, unit_price=Decimal("10"),
                inventory_code=RAW_MATERIALS, purchase_price=Decimal("999")):
    """商品主数据写 999 的静态进价，库存实际成本另走 10 的移动加权。"""
    product = make_product(db, 1, purchase_price=purchase_price,
                           sale_price=Decimal("888"))
    order = PurchaseOrder(
        account_id=1,
        order_no=make_order_no(),
        inventory_account_code_l3=inventory_code,
        status=OrderStatus.COMPLETED,
        purchase_date_l1=datetime(2026, 6, 1),
    order_type='retail',
    payment_method='company',
    payment_status='unpaid',
    )
    db.add(order)
    db.flush()
    db.add(PurchaseItem(
        order_id=order.id,
        product_id=product.id,
        quantity_l1=quantity,
        unit_price_l1=unit_price,
        tax_rate_l1=Decimal("0.13"),
        total_price_l1=(Decimal(str(quantity)) * unit_price).quantize(Decimal("0.01")),
    ))
    db.flush()
    InventoryEngine(db).inbound(
        1, product.id, quantity, unit_price, "purchase", 101,
        operator="fixture-stock", move_date=datetime(2026, 6, 1),
    )
    return product


def _setup_issue(db, quantity=10):
    ensure_default_account(db, account_id=1)
    product = _make_stock(db, quantity=quantity)
    project = _make_project(db)
    db.commit()
    return product, project


def _voucher_rows(db, source_type, source_id):
    move = db.query(AccountMove).filter_by(
        source_type=source_type, source_id=source_id).one()
    rows = (
        db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2)
        .join(AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id)
        .filter(AccountMoveLine.move_id == move.id)
        .all()
    )
    debits = {code: debit for code, debit, _credit in rows if debit}
    credits = {code: credit for code, _debit, credit in rows if credit}
    return move, debits, credits


def _collect(db, project, **overrides):
    payload = {
        "project_id": project.id,
        "entry_type": ProjectCostEntryType.OUTSOURCE_SERVICES,
        "amount": Decimal("1500.00"),
        "entry_date": date(2026, 6, 10),
        "channel": ProjectCostChannel.PAYABLE,
        "withholding_tax_amount": Decimal("0"),
        "notes": "外包安装",
    }
    payload.update(overrides)
    return dispatch(CreateProjectCostEntry(
        account_id=1, data=ProjectCostEntryCreate(**payload), operator="user"), db)


# ── 领用出库 ──

def test_issue_voucher_uses_moving_weighted_cost_and_credits_raw_materials(db):
    product, project = _setup_issue(db, quantity=10)

    result = dispatch(CreateProjectIssue(account_id=1, data=ProjectIssueCreate(
        project_id=project.id,
        product_id=product.id,
        quantity=3,
        issue_date=date(2026, 6, 5),
    ), operator="user"), db)
    db.commit()

    entry = db.query(ProjectCostEntry).one()
    assert entry.entry_type == ProjectCostEntryType.ISSUE_MATERIALS
    assert entry.amount_l1 == Decimal("30.00")
    assert result["data"]["amount"] == 30.0

    _move, debits, credits = _voucher_rows(
        db, EntityType.PROJECT_ISSUE.value, entry.id)
    assert debits == {PRODUCTION_COST: Decimal("30.00")}
    assert credits == {RAW_MATERIALS: Decimal("30.00")}

    stock_move = db.query(StockMove).filter(
        StockMove.source_type == EntityType.PROJECT_ISSUE.value).one()
    assert stock_move.quantity_l1 == Decimal("-3")
    assert stock_move.total_cost_l2 == Decimal("30.00")
    assert entry.voucher_ref == _move.id
    assert entry.source_type == EntityType.PROJECT_ISSUE.value
    assert entry.source_id == stock_move.id

    inventory = db.query(Inventory).filter(Inventory.product_id == product.id).one()
    assert inventory.quantity_l4 == Decimal("7")
    assert inventory.total_value_l4 == Decimal("70.00")

    log = db.query(OperationLog).filter_by(
        entity_type=EntityType.PROJECT_COST_ENTRY.value,
        entity_id=entry.id,
        operation="create",
    ).one()
    assert "项目领用" in log.detail
    assert "移动加权成本 30.00" in log.detail


def test_issue_uses_inventory_goods_credit_when_purchase_classified_resale(db):
    ensure_default_account(db, account_id=1)
    product = _make_stock(db, inventory_code=INVENTORY_GOODS)
    project = _make_project(db)
    db.commit()

    result = dispatch(CreateProjectIssue(account_id=1, data=ProjectIssueCreate(
        project_id=project.id, product_id=product.id, quantity=2,
        issue_date=date(2026, 6, 6)), operator="user"), db)
    db.commit()

    _move, debits, credits = _voucher_rows(
        db, EntityType.PROJECT_ISSUE.value, result["entity_id"])
    assert debits == {PRODUCTION_COST: Decimal("20.00")}
    assert credits == {INVENTORY_GOODS: Decimal("20.00")}


def test_issue_over_stock_is_rejected_by_inventory_engine(db):
    product, project = _setup_issue(db, quantity=2)

    with pytest.raises(BusinessError) as exc:
        dispatch(CreateProjectIssue(account_id=1, data=ProjectIssueCreate(
            project_id=project.id, product_id=product.id, quantity=3,
            issue_date=date(2026, 6, 7)), operator="user"), db)

    assert exc.value.code == ErrorCode.VALIDATION_ERROR
    assert "库存不足" in exc.value.message
    db.rollback()
    assert db.query(StockMove).filter(
        StockMove.source_type == EntityType.PROJECT_ISSUE.value).count() == 0
    assert db.query(ProjectCostEntry).count() == 0


def test_repeated_outbound_same_source_does_not_double_deduct(db):
    product, _project = _setup_issue(db, quantity=5)
    engine = InventoryEngine(db)

    first = engine.outbound(1, product.id, 2, EntityType.PROJECT_ISSUE.value, 777,
                            operator="fixture-stock", move_date=datetime(2026, 6, 8))
    second = engine.outbound(1, product.id, 2, EntityType.PROJECT_ISSUE.value, 777,
                             operator="fixture-stock", move_date=datetime(2026, 6, 8))

    assert first == second == Decimal("10")
    assert db.query(StockMove).filter(
        StockMove.source_type == EntityType.PROJECT_ISSUE.value,
        StockMove.source_id == 777,
    ).count() == 1
    inventory = db.query(Inventory).filter(Inventory.product_id == product.id).one()
    assert inventory.quantity_l4 == Decimal("3")


def test_issue_without_purchase_classification_raises_truth_source_missing(db):
    ensure_default_account(db, account_id=1)
    product = make_product(db, 1)
    InventoryEngine(db).inbound(
        1, product.id, 1, Decimal("10"), "purchase", 901,
        operator="fixture-stock", move_date=datetime(2026, 6, 1))
    project = _make_project(db)
    db.commit()

    with pytest.raises(BusinessError) as exc:
        dispatch(CreateProjectIssue(account_id=1, data=ProjectIssueCreate(
            project_id=project.id, product_id=product.id, quantity=1,
            issue_date=date(2026, 6, 9)), operator="user"), db)

    assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert "采购存货科目" in exc.value.message
    db.rollback()
    assert db.query(ProjectCostEntry).count() == 0


# ── 无票归集行 ──

def test_outsource_payable_voucher_shape(db):
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    result = _collect(db, project)
    db.commit()

    entry = db.query(ProjectCostEntry).one()
    assert entry.entry_type == ProjectCostEntryType.OUTSOURCE_SERVICES
    assert entry.amount_l1 == Decimal("1500.00")
    _move, debits, credits = _voucher_rows(
        db, EntityType.PROJECT_COST_ENTRY.value, entry.id)
    assert debits == {PRODUCTION_COST: Decimal("1500.00")}
    assert credits == {ACCOUNTS_PAYABLE: Decimal("1500.00")}
    assert result["data"]["credit_account_code"] == ACCOUNTS_PAYABLE


def test_labor_withholding_credits_iit_and_records_engagement_fact(db):
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    _collect(db, project,
             entry_type=ProjectCostEntryType.LABOR,
             amount=Decimal("200.00"),
             channel=ProjectCostChannel.PAYABLE,
             withholding_tax_amount=Decimal("40.00"),
             labor_engagement=LaborEngagement.ONE_OFF,
             labor_evidence_source="user_statement",
             labor_evidence_detail="老板口述：临时招一天，按次结算，无考勤")
    db.commit()

    entry = db.query(ProjectCostEntry).one()
    _move, debits, credits = _voucher_rows(
        db, EntityType.PROJECT_COST_ENTRY.value, entry.id)
    assert debits == {PRODUCTION_COST: Decimal("200.00")}
    assert credits == {ACCOUNTS_PAYABLE: Decimal("160.00"),
                       IIT_PAYABLE: Decimal("40.00")}

    fact = db.query(BusinessFactRecord).filter_by(
        subject_type=EntityType.PROJECT_COST_ENTRY.value,
        subject_id=entry.id,
        fact_kind="labor_engagement",
    ).one()
    assert fact.value == LaborEngagement.ONE_OFF
    assert "无考勤" in fact.source_detail


def test_long_term_labor_requires_payroll_channel_and_no_withholding(db):
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    with pytest.raises(BusinessError) as mismatch:
        # 现金通道整体被「手工现金未开放」拦在最前面；这条规则要在开放通道上才测得到。
        _collect(db, project,
                 entry_type=ProjectCostEntryType.LABOR,
                 channel=ProjectCostChannel.BANK, bank_account_id=1,
                 labor_engagement=LaborEngagement.LONG_TERM,
                 labor_evidence_source="user_statement",
                 labor_evidence_detail="有考勤与固定岗位")
    assert mismatch.value.code == ErrorCode.PROJECT_LABOR_ENGAGEMENT_INVALID
    db.rollback()

    with pytest.raises(BusinessError) as withholding:
        _collect(db, project,
                 entry_type=ProjectCostEntryType.LABOR,
                 channel=ProjectCostChannel.PAYROLL,
                 withholding_tax_amount=Decimal("5.00"),
                 labor_engagement=LaborEngagement.LONG_TERM,
                 labor_evidence_source="user_statement",
                 labor_evidence_detail="有考勤与固定岗位")
    assert withholding.value.code == ErrorCode.PROJECT_LABOR_WITHHOLDING_INVALID
    db.rollback()

    result = _collect(db, project,
                      entry_type=ProjectCostEntryType.LABOR,
                      channel=ProjectCostChannel.PAYROLL,
                      labor_engagement=LaborEngagement.LONG_TERM,
                      labor_evidence_source="user_statement",
                      labor_evidence_detail="有考勤与固定岗位")
    db.commit()
    _move, _debits, credits = _voucher_rows(
        db, EntityType.PROJECT_COST_ENTRY.value, result["entity_id"])
    assert credits == {PAYROLL_PAYABLE: Decimal("1500.00")}


# ── 来源互斥与幂等语义 ──

def test_sale_order_source_is_forbidden_for_project_collection(db):
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    with pytest.raises(BusinessError) as exc:
        _collect(db, project,
                 source_type=EntityType.SALE_ORDER.value, source_id=42)

    assert exc.value.code == ErrorCode.PROJECT_COST_SOURCE_FORBIDDEN
    assert "销售单 #42" in exc.value.message
    db.rollback()
    assert db.query(ProjectCostEntry).count() == 0


def test_repeated_source_returns_collected_error_without_double_posting(db):
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    # The former fixture invented PAYMENT#1: a payment is not an authorized
    # source for a fresh cost posting. Preserve that case as a negative.
    initial_moves = db.query(AccountMove).count()
    with pytest.raises(BusinessError) as unsupported:
        _collect(db, project, source_type=EntityType.PAYMENT.value, source_id=1)
    assert unsupported.value.code == ErrorCode.DATA_INTEGRITY_ERROR
    db.rollback()
    assert db.query(ProjectCostEntry).count() == 0
    assert db.query(AccountMove).count() == initial_moves

    # A real external installation outlay is instead recorded by the formal
    # owner-advance command. Project collection references the exact existing
    # 4001/2241 voucher, never posts a new expense or a second payable.
    amount = Decimal("1500.00")
    day = date(2026, 6, 10)
    advance = dispatch(CreatePersonalAdvance(account_id=1, operator="user",
        data=PersonalAdvanceCreate(advancer_name="合成实际垫付人", amount=amount,
            advance_date=day, debit_account_code=PRODUCTION_COST,
            description="合成项目外包安装个人实际垫付")), db)
    advance_id = advance["entity_id"]
    voucher, debits, credits = _voucher_rows(db, EntityType.PERSONAL_ADVANCE.value, advance_id)
    assert voucher.ledger_id == get_existing_ledger_id(db, 1)
    assert voucher.date_l1 == day and voucher.state == "posted" and not voucher.is_reversal
    assert debits == {PRODUCTION_COST: amount}
    assert credits == {OTHER_PAYABLES: amount}
    voucher_id = voucher.id
    moves_after_advance = db.query(AccountMove).count()

    first = _collect(db, project, channel=None, personal_advance_id=advance_id,
                     amount=amount, entry_date=day)
    db.commit()
    entry = db.query(ProjectCostEntry).one()
    assert entry.id == first["entity_id"] and entry.project_id == project.id
    assert entry.amount_l1 == amount and entry.voucher_ref == voucher_id
    assert (entry.source_type, entry.source_id) == (EntityType.PERSONAL_ADVANCE.value, advance_id)
    assert db.query(AccountMove).count() == moves_after_advance

    with pytest.raises(BusinessError) as exc:
        _collect(db, project, channel=None, personal_advance_id=advance_id,
                 amount=amount, entry_date=day)
    assert exc.value.code == ErrorCode.PROJECT_COST_SOURCE_COLLECTED
    assert f"#{first['entity_id']}" in exc.value.message
    db.rollback()
    assert db.query(ProjectCostEntry).count() == 1
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_COST_ENTRY.value).count() == 0
    assert db.query(AccountMove).count() == moves_after_advance == initial_moves + 1
    actual, actual_debits, actual_credits = _voucher_rows(db, EntityType.PERSONAL_ADVANCE.value, advance_id)
    assert actual.id == voucher_id and actual.date_l1 == day
    assert actual_debits == debits and actual_credits == credits


# ── #165 幂等键：HTTP/命令重发不产生第二张归集行、第二次出库、第二次过账 ──

def test_issue_idempotency_key_replays_without_second_outbound(db):
    """同一 idempotency_key 重发领用：返回首次结果，只落一张归集行、一次出库、一张凭证。"""
    product, project = _setup_issue(db, quantity=10)
    payload = dict(project_id=project.id, product_id=product.id, quantity=3,
                   issue_date=date(2026, 6, 5), idempotency_key="issue-retry-1")

    first = dispatch(CreateProjectIssue(
        account_id=1, data=ProjectIssueCreate(**payload), operator="user"), db)
    db.commit()
    second = dispatch(CreateProjectIssue(
        account_id=1, data=ProjectIssueCreate(**payload), operator="user"), db)
    db.commit()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True
    assert second["data"]["amount"] == 30.0

    assert db.query(ProjectCostEntry).count() == 1
    assert db.query(StockMove).filter(
        StockMove.source_type == EntityType.PROJECT_ISSUE.value).count() == 1
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_ISSUE.value).count() == 1

    inventory = db.query(Inventory).filter(Inventory.product_id == product.id).one()
    assert inventory.quantity_l4 == Decimal("7")


def test_cost_entry_idempotency_key_replays_without_double_posting(db):
    """同一 idempotency_key 重发归集行：只落一张归集行、一张过账凭证，无第二笔付款。"""
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    overrides = dict(idempotency_key="cost-retry-1")
    first = _collect(db, project, **overrides)
    db.commit()
    second = _collect(db, project, **overrides)
    db.commit()

    assert second["entity_id"] == first["entity_id"]
    assert second["data"]["idempotent_replay"] is True
    assert db.query(ProjectCostEntry).count() == 1
    assert db.query(AccountMove).filter_by(
        source_type=EntityType.PROJECT_COST_ENTRY.value).count() == 1


def test_blank_idempotency_key_is_not_treated_as_duplicate(db):
    """空白/未提供的幂等键各自新建，不参与唯一约束（只有真实 key 才去重）。"""
    ensure_default_account(db, account_id=1)
    project = _make_project(db)
    db.commit()

    _collect(db, project, idempotency_key="   ")
    db.commit()
    _collect(db, project, idempotency_key="   ")
    db.commit()

    assert db.query(ProjectCostEntry).count() == 2
