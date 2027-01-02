"""#165 C2 接口层验收：项目领用与无票归集行走进程内 TestClient。

命令层判据在 tests/unit/test_project_commands.py；本文件只证明 HTTP 入口契约真实存在，
并覆盖票面五条验收在接口层的形态。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import models
from account_codes import (
    ACCOUNTS_PAYABLE,
    IIT_PAYABLE,
    PRODUCTION_COST,
    RAW_MATERIALS,
    SELLING_EXPENSES,
)
from engine_inventory import InventoryEngine
from enums import OrderStatus, ProjectStatus
from models import Project, ProjectCostEntry, PurchaseItem, PurchaseOrder, SaleOrder, StockMove
from models_facts import BusinessFactRecord
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from tests.factories import ensure_default_account, make_order_no, make_product
from tests.unit.test_engine_period_close import post_manual_move

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _seed_pnl_and_close_june(db, client):
    """走真实月结链路关 2026-06。空期间 close_period 不落 period_close 凭证，
    is_period_closed 两判据都会落空；先布置 1 元销售费用让损益结转真过账。"""
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    post_manual_move(db, ledger.id,
                     [(SELLING_EXPENSES, Decimal("1.00"), Decimal("0"))],
                     datetime(2026, 6, 20))
    resp = client.post('/api/finance/month-close',
                       json={'period': '2026-06', 'require_confirm': False},
                       headers=HEADERS)
    assert resp.status_code == 200, resp.text


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _seed(db, stock_quantity=10):
    from engine_finance import FinanceEngine

    product = make_product(db, 1, purchase_price=Decimal("999"),
                           sale_price=Decimal("888"))
    total = (Decimal(str(stock_quantity)) * Decimal("10")).quantize(Decimal("0.01"))
    order = PurchaseOrder(
        account_id=1,
        order_no=make_order_no(),
        inventory_account_code_l3=RAW_MATERIALS,
        status=OrderStatus.PENDING,
        purchase_date_l1=datetime(2026, 6, 1),
        order_type='retail',
        payment_method='company',
        payment_status='unpaid',
        total_price_l1=total,
        tax_amount_l1=Decimal("0"),
    )
    db.add(order)
    db.flush()
    db.add(PurchaseItem(
        order_id=order.id,
        product_id=product.id,
        quantity_l1=stock_quantity,
        unit_price_l1=Decimal("10"),
        tax_rate_l1=Decimal("0"),
        total_price_l1=total,
        tax_amount_l1=Decimal("0"),
        amount_with_tax_l1=total,
    ))
    db.flush()
    order.status = OrderStatus.COMPLETED
    db.flush()
    # 入库流水指向本采购单，并生成采购凭证，保证月结放行核对（库存与凭证）一致
    InventoryEngine(db).inbound(
        1, product.id, stock_quantity, Decimal("10"), EntityType.PURCHASE_ORDER.value, order.id,
        operator="fixture-stock", move_date=datetime(2026, 6, 1),
    )
    FinanceEngine(db, 1).record_purchase(order)
    project = Project(
        account_id=1,
        name=f"项目-{uuid.uuid4().hex[:8]}",
        status=ProjectStatus.ACTIVE,
    )
    db.add(project)
    db.flush()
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
    return move, {code: debit for code, debit, _ in rows if debit}, \
        {code: credit for code, _, credit in rows if credit}


class TestProjectCostHttp:
    def test_project_issue_http_contract(self, db, client):
        product, project = _seed(db, stock_quantity=10)

        response = client.post('/api/projects/issues', json={
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 3,
            "issue_date": "2026-06-05",
        }, headers=HEADERS)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["success"] is True
        assert body["entity_type"] == EntityType.PROJECT_COST_ENTRY.value
        assert body["data"]["amount"] == 30.0
        assert body["data"]["inventory_account_code"] == RAW_MATERIALS

        db.expire_all()
        entry = db.query(ProjectCostEntry).filter_by(id=body["entity_id"]).one()
        move, debits, credits = _voucher_rows(
            db, EntityType.PROJECT_ISSUE.value, entry.id)
        assert debits == {PRODUCTION_COST: Decimal("30.00")}
        assert credits == {RAW_MATERIALS: Decimal("30.00")}
        assert entry.voucher_ref == move.id
        stock_move = db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value, source_id=entry.id).one()
        assert stock_move.total_cost_l2 == Decimal("30.00")
        assert db.query(models.OperationLog).filter_by(
            entity_type=EntityType.PROJECT_COST_ENTRY.value,
            entity_id=entry.id, operation="create").count() == 1

    def test_project_issue_http_rejects_over_stock(self, db, client):
        product, project = _seed(db, stock_quantity=2)
        moves_before = db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value).count()
        entries_before = db.query(ProjectCostEntry).count()

        response = client.post('/api/projects/issues', json={
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 3,
            "issue_date": "2026-06-07",
        }, headers=HEADERS)

        assert response.status_code == 422, response.text
        error = _error(response)
        assert error["code"] == "VALIDATION_ERROR"
        assert "库存不足" in error["message"]
        db.expire_all()
        assert db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value).count() == moves_before
        assert db.query(ProjectCostEntry).count() == entries_before

    def test_cost_entry_http_posts_withholding_and_records_fact(self, db, client):
        _product, project = _seed(db)

        response = client.post('/api/projects/cost-entries', json={
            "project_id": project.id,
            "entry_type": "labor",
            "amount": "200.00",
            "entry_date": "2026-06-10",
            "channel": "payable",
            "withholding_tax_amount": "40.00",
            "labor_engagement": "一次性劳务",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "老板口述：临时招一天，按次结算，无考勤",
            "notes": "临时工搬运",
        }, headers=HEADERS)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["success"] is True
        assert body["data"]["withholding_tax_amount"] == 40.0

        db.expire_all()
        entry = db.query(ProjectCostEntry).filter_by(id=body["entity_id"]).one()
        _move, debits, credits = _voucher_rows(
            db, EntityType.PROJECT_COST_ENTRY.value, entry.id)
        assert debits == {PRODUCTION_COST: Decimal("200.00")}
        assert credits == {ACCOUNTS_PAYABLE: Decimal("160.00"),
                           IIT_PAYABLE: Decimal("40.00")}
        fact = db.query(BusinessFactRecord).filter_by(
            subject_type=EntityType.PROJECT_COST_ENTRY.value,
            subject_id=entry.id, fact_kind="labor_engagement").one()
        assert fact.value == "一次性劳务"
        assert db.query(models.OperationLog).filter_by(
            entity_type=EntityType.PROJECT_COST_ENTRY.value,
            entity_id=entry.id, operation="create").count() == 1

    def test_sale_order_source_is_rejected_over_http(self, db, client):
        _product, project = _seed(db)
        entries_before = db.query(ProjectCostEntry).count()
        sale = SaleOrder(
            account_id=1,
            order_no=f"SO-{uuid.uuid4().hex[:8]}",
            status=OrderStatus.COMPLETED,
            sale_date_l1=datetime(2026, 6, 4),
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(sale)
        db.commit()

        response = client.post('/api/projects/cost-entries', json={
            "withholding_tax_amount": 0,
            "project_id": project.id,
            "entry_type": "outsource_services",
            "amount": "100.00",
            "entry_date": "2026-06-11",
            "channel": "payable",
            "source_type": EntityType.SALE_ORDER.value,
            "source_id": sale.id,
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PROJECT_COST_SOURCE_FORBIDDEN"
        assert f"销售单 #{sale.id}" in error["message"]
        db.expire_all()
        assert db.query(ProjectCostEntry).count() == entries_before

    def test_duplicate_issue_idempotency_key_does_not_double_outbound(self, db, client):
        """#165 隐患：HTTP 重发同一 idempotency_key 不得二次出库，只返回首次结果。"""
        product, project = _seed(db, stock_quantity=10)
        payload = {
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 3,
            "issue_date": "2026-06-05",
            "idempotency_key": "http-issue-retry",
        }

        first = client.post('/api/projects/issues', json=payload, headers=HEADERS)
        assert first.status_code == 200, first.text
        second = client.post('/api/projects/issues', json=payload, headers=HEADERS)
        assert second.status_code == 200, second.text
        assert second.json()["entity_id"] == first.json()["entity_id"]
        assert second.json()["data"]["idempotent_replay"] is True

        db.expire_all()
        entry_id = first.json()["entity_id"]
        assert db.query(ProjectCostEntry).filter_by(
            idempotency_key="http-issue-retry").count() == 1
        moves = db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value, source_id=entry_id).all()
        assert len(moves) == 1
        assert moves[0].total_cost_l2 == Decimal("30.00")


class TestProjectCostPeriodClosedHttp:
    """M4 月结门禁：真实月结关掉 2026-06 后，领用/归集带 6 月业务日期一律 PERIOD_CLOSED，
    不写库存流水、凭证、银行流水；未结期间（7 月）不受影响。"""

    @pytest.fixture(scope="class", autouse=True)
    def _close_june(self, client):
        """类级 DB 只关一次：先布置损益余额再走真实月结。"""
        import database
        session = database.SessionLocal()
        try:
            _seed_pnl_and_close_june(session, client)
        finally:
            session.close()

    def _write_counts(self, db):
        return {
            "issue_moves": db.query(StockMove).filter_by(
                source_type=EntityType.PROJECT_ISSUE.value).count(),
            "entries": db.query(ProjectCostEntry).count(),
            "vouchers": db.query(AccountMove).count(),
            "bank_flows": db.query(models.BankTransaction).count(),
        }

    def test_issue_rejected_when_period_closed(self, db, client):
        product, project = _seed(db, stock_quantity=10)
        before = self._write_counts(db)

        response = client.post('/api/projects/issues', json={
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 3,
            "issue_date": "2026-06-05",
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-06"
        assert "已月结" in error["message"]
        db.expire_all()
        assert self._write_counts(db) == before

    def test_issue_open_period_still_writes(self, db, client):
        """对照：同一账本未结期间（2026-07）领用正常出库过账，门禁只挡已结月份。"""
        product, project = _seed(db, stock_quantity=10)

        response = client.post('/api/projects/issues', json={
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 2,
            "issue_date": "2026-07-05",
        }, headers=HEADERS)

        assert response.status_code == 200, response.text
        assert response.json()["data"]["amount"] == 20.0

    def test_cost_entry_rejected_when_period_closed(self, db, client):
        _product, project = _seed(db)
        before = self._write_counts(db)

        response = client.post('/api/projects/cost-entries', json={
            "withholding_tax_amount": 0,
            "project_id": project.id,
            "entry_type": "labor",
            "amount": "200.00",
            "entry_date": "2026-06-10",
            "channel": "payable",
            "labor_engagement": "一次性劳务",
            "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "老板口述：临时招一天，按次结算，无考勤",
        }, headers=HEADERS)

        assert response.status_code == 409, response.text
        error = _error(response)
        assert error["code"] == "PERIOD_CLOSED"
        assert error["data"]["period"] == "2026-06"
        db.expire_all()
        assert self._write_counts(db) == before


class TestProjectIssueReplayAfterPeriodClosedHttp:
    """M4 门禁与幂等重放的顺序：重放命中返回首次结果、不写库，不构成对已结期间的写入，
    因此重放判定放在门禁之前——月结后重发同一 idempotency_key 仍能拿到首次结果。"""

    def test_idempotent_replay_after_close_returns_first_result(self, db, client):
        product, project = _seed(db, stock_quantity=10)
        payload = {
            "project_id": project.id,
            "product_id": product.id,
            "quantity": 3,
            "issue_date": "2026-06-05",
            "idempotency_key": "issue-after-close-replay",
        }

        first = client.post('/api/projects/issues', json=payload, headers=HEADERS)
        assert first.status_code == 200, first.text

        _seed_pnl_and_close_june(db, client)

        entries_before = db.query(ProjectCostEntry).count()
        issue_moves_before = db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value).count()

        replay = client.post('/api/projects/issues', json=payload, headers=HEADERS)

        assert replay.status_code == 200, replay.text
        assert replay.json()["entity_id"] == first.json()["entity_id"]
        assert replay.json()["data"]["idempotent_replay"] is True
        db.expire_all()
        assert db.query(ProjectCostEntry).count() == entries_before
        assert db.query(StockMove).filter_by(
            source_type=EntityType.PROJECT_ISSUE.value).count() == issue_moves_before
