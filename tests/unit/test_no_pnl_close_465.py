"""#465 无损益月结：不制造零金额凭证、写入期间关闭状态、同月新增业务被闸门拒。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

from commands.base import dispatch
from commands.orders._no_invoice import CreateNoInvoicePurchase
from commands.orders._no_invoice_sale import CreateNoInvoiceSale
from test_support.period_source import explicit_test_period_id
from engine_period_close import PeriodCloseEngine
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountPeriod, Ledger
from schemas.order import (
    NoInvoicePurchaseCreate, NoInvoicePurchaseItem,
    NoInvoiceSaleCreate, NoInvoiceSaleItem,
)
from tests.factories import ensure_default_account, make_product
from models import Customer, Supplier, SaleOrder, PurchaseOrder

PERIOD = "2026-06"
ACCOUNT_ID = 1


db = command_fixtures.signed_db


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


@pytest.fixture
def trade(db):
    buyer = Customer(account_id=ACCOUNT_ID, name="关期测试客户")
    seller = Supplier(account_id=ACCOUNT_ID, name="关期测试供应商")
    db.add_all([buyer, seller])
    product = make_product(db, account_id=ACCOUNT_ID)
    from engine_inventory import InventoryEngine
    InventoryEngine(db).inbound(
        account_id=ACCOUNT_ID, product_id=product.id, quantity=5, unit_price=Decimal("50"),
        source_type="test_initial", source_id=1, operator="tester",
        move_date=datetime(2026, 5, 1),
    )
    db.commit()
    return buyer.id, seller.id, product.id


def _sale_cmd(customer_id, product_id):
    data = NoInvoiceSaleCreate(
        customer_id=customer_id,
        business_date=date(2026, 6, 5),
        payment_status="unpaid",
        items=[NoInvoiceSaleItem(product_id=product_id, quantity=1, gross_unit_price=Decimal("101.00"))],
        idempotency_key="no-pnl-sale-001",
    )
    return CreateNoInvoiceSale(account_id=ACCOUNT_ID, operator="user", data=data)


def _purchase_cmd(supplier_id, product_id):
    data = NoInvoicePurchaseCreate(
        supplier_id=supplier_id,
        business_date=date(2026, 6, 1),
        payment_method="company",
        payment_status="unpaid",
        purpose="resale",
        items=[NoInvoicePurchaseItem(product_id=product_id, quantity=1, unit_price=Decimal("50.00"))],
        idempotency_key="no-pnl-purchase-001",
    )
    return CreateNoInvoicePurchase(account_id=ACCOUNT_ID, operator="user", data=data)


class TestNoPnlCloseState:
    def test_engine_reports_no_voucher_and_marks_period_closed(self, db, ledger):
        result = PeriodCloseEngine(db).execute(ACCOUNT_ID, PERIOD, account_period_id=explicit_test_period_id(db, ACCOUNT_ID, PERIOD))

        assert result["status"] == "ok"
        assert result["voucher_posted"] is False
        assert db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.source_type == "period_close",
        ).count() == 0, "无损益月份不得制造零金额结转凭证"
        row = db.query(AccountPeriod).filter(
            AccountPeriod.ledger_id == ledger.id,
            AccountPeriod.name == PERIOD,
        ).one()
        assert row.state == "closed" and row.profit_closed is True

    def test_engine_reports_voucher_posted_when_pnl_exists(self, db, ledger):
        from tests.unit.test_engine_period_close import post_manual_move
        post_manual_move(db, ledger.id, [
            ("6001", Decimal("0"), Decimal("1000")),
        ], datetime(2026, 6, 10))

        result = PeriodCloseEngine(db).execute(ACCOUNT_ID, PERIOD, account_period_id=explicit_test_period_id(db, ACCOUNT_ID, PERIOD))

        assert result["status"] == "ok"
        assert result["voucher_posted"] is True


class TestClosedPeriodRejectsNewBusiness:
    def test_new_no_invoice_sale_rejected_before_any_write(self, db, ledger, trade):
        PeriodCloseEngine(db).execute(ACCOUNT_ID, PERIOD, account_period_id=explicit_test_period_id(db, ACCOUNT_ID, PERIOD))
        db.commit()

        with pytest.raises(BusinessError) as caught:
            dispatch(_sale_cmd(trade[0], trade[2]), db)

        assert caught.value.code == ErrorCode.PERIOD_CLOSED, caught.value.data
        assert caught.value.data["action"] == "新增销售"
        assert caught.value.data["period"] == PERIOD
        assert caught.value.data["command"] == "CreateNoInvoiceSale"
        assert db.query(SaleOrder).count() == 0
        assert db.query(AccountMove).count() == 0

    def test_new_no_invoice_purchase_rejected_before_any_write(self, db, ledger, trade):
        PeriodCloseEngine(db).execute(ACCOUNT_ID, PERIOD, account_period_id=explicit_test_period_id(db, ACCOUNT_ID, PERIOD))
        db.commit()

        with pytest.raises(BusinessError) as caught:
            dispatch(_purchase_cmd(trade[1], trade[2]), db)

        assert caught.value.code == ErrorCode.PERIOD_CLOSED, caught.value.data
        assert caught.value.data["action"] == "新增采购"
        assert caught.value.data["period"] == PERIOD
        assert caught.value.data["command"] == "CreateNoInvoicePurchase"
        assert db.query(PurchaseOrder).count() == 0
        assert db.query(AccountMove).count() == 0
