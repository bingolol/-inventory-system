"""#466 事务层：已有有效退货的销售/采购单整单取消被拒，失败不留半笔记录。"""
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

import pytest

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE
from commands.base import dispatch
from commands.orders import CancelOrder, CreateInvoice, ReturnOrder
from errors import BusinessError, ErrorCode
from models import (
    Customer,
    Inventory,
    PurchaseOrder,
    ReturnAllocation,
    SaleOrder,
    SaleReturn,
    StockMove,
    Supplier,
)
from models_finance import AccountMove, LedgerAccount
from tests.factories import make_customer, make_product, make_supplier


def _make_purchase(db, product_id, supplier_id, quantity, unit_price="50.00"):
    supplier = db.query(Supplier).filter_by(id=supplier_id, account_id=1).one()
    total = quantity * Decimal(str(unit_price))
    day = datetime(2026, 6, 1, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-466-P-{uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=supplier.name, seller_name=supplier.name,
        buyer_name="合成测试企业", partner_id=supplier.id,
        issue_date=day, business_date=day,
        items=[{"product_id": product_id, "quantity": quantity,
                "unit_price": str(unit_price), "tax_rate": "0"}],
        purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    return db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        supplier_id=supplier_id).one()


def _make_sale(db, product_id, customer_id, quantity, unit_price="101.00"):
    customer = db.query(Customer).filter_by(id=customer_id, account_id=1).one()
    total = quantity * Decimal(str(unit_price))
    day = datetime(2026, 6, 5, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-466-S-{uuid4().hex}",
        direction="out", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=customer.name, seller_name="合成测试企业",
        buyer_name=customer.name, partner_id=customer.id,
        issue_date=day, business_date=day,
        items=[{"product_id": product_id, "quantity": quantity,
                "unit_price": str(unit_price), "tax_rate": "0"}],
        sale_order_action="auto_create", payment_method=None,
    ), db)
    return db.query(SaleOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        customer_id=customer_id).one()


def _return(db, order_type, order_id, product_id, quantity):
    return dispatch(ReturnOrder(
        order_type=order_type, account_id=1, operator="user",
        order_id=order_id, return_date="2026-06-09", reason="虚构部分退货",
        idempotency_key=f"return-466-{uuid4().hex}",
        items=[{"product_id": product_id, "quantity": quantity}],
    ), db)


def _cancel(db, order_type, order_id):
    return dispatch(CancelOrder(
        order_type=order_type, account_id=1, operator="user", order_id=order_id), db)


def _net(db):
    moves = db.query(AccountMove).filter_by(state="posted").all()
    codes = {row.id: row.code for row in db.query(LedgerAccount)}
    balances = {}
    for move in moves:
        for line in move.line_ids:
            code = codes[line.ledger_account_id]
            balances[code] = balances.get(code, Decimal("0")) + line.debit_l2 - line.credit_l2
    return balances


def _stock(db, product_id):
    row = db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()
    return row.quantity_l4, Decimal(str(row.total_value_l4))


def _delta(before, after, code):
    return after.get(code, Decimal("0")) - before.get(code, Decimal("0"))


def _snapshot(db):
    db.expire_all()
    return {
        "stock": [(row.quantity_l4, Decimal(str(row.total_value_l4)))
                  for row in db.query(Inventory).order_by(Inventory.id)],
        "sales": [(row.id, row.status, row.payment_status)
                  for row in db.query(SaleOrder).order_by(SaleOrder.id)],
        "purchases": [(row.id, row.status, row.payment_status)
                      for row in db.query(PurchaseOrder).order_by(PurchaseOrder.id)],
        "stock_moves": db.query(StockMove).count(),
        "journal": db.query(AccountMove).count(),
        "sale_returns": db.query(SaleReturn).count(),
        "return_allocations": db.query(ReturnAllocation).count(),
        "net": {code: value for code, value in _net(db).items() if value != 0},
    }


class TestSaleCancelWithReturns:
    def test_partial_return_cancel_rejected_and_state_unchanged(self, db):
        base_net = _net(db)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        customer = make_customer(db, 1)
        _make_purchase(db, product.id, supplier.id, 200)
        sale = _make_sale(db, product.id, customer.id, 2)
        _return(db, "sale", sale.id, product.id, 1)
        sale_return = db.query(SaleReturn).filter_by(original_order_id=sale.id).one()
        before = _snapshot(db)
        assert _stock(db, product.id) == (199, Decimal("9950.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_RECEIVABLE) == Decimal("101.00")

        with pytest.raises(BusinessError) as exc:
            _cancel(db, "sale", sale.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert exc.value.data["returned_quantity"] == 1
        assert exc.value.data["remaining_quantity"] == 1
        assert exc.value.data["original_quantity"] == 2
        assert sale_return.return_no in exc.value.message
        assert "退货流程" in exc.value.message
        assert "return_sale_order" in exc.value.message

        db.rollback()
        assert _snapshot(db) == before
        assert _stock(db, product.id) == (199, Decimal("9950.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_RECEIVABLE) == Decimal("101.00")

    def test_batch_returns_then_full_return_have_distinct_conclusions(self, db):
        base_net = _net(db)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        customer = make_customer(db, 1)
        _make_purchase(db, product.id, supplier.id, 200)
        sale = _make_sale(db, product.id, customer.id, 3)

        for returned, remaining in [(1, 2), (2, 1)]:
            _return(db, "sale", sale.id, product.id, 1)
            before = _snapshot(db)
            with pytest.raises(BusinessError) as exc:
                _cancel(db, "sale", sale.id)
            assert exc.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
            assert exc.value.data["returned_quantity"] == returned
            assert exc.value.data["remaining_quantity"] == remaining
            assert exc.value.data["original_quantity"] == 3
            db.rollback()
            assert _snapshot(db) == before

        _return(db, "sale", sale.id, product.id, 1)
        before = _snapshot(db)
        with pytest.raises(BusinessError) as exc:
            _cancel(db, "sale", sale.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_FULLY_RETURNED
        assert exc.value.data["returned_quantity"] == 3
        assert exc.value.data["remaining_quantity"] == 0
        assert exc.value.data["original_quantity"] == 3
        assert "已全部退货" in exc.value.message
        db.rollback()
        assert _snapshot(db) == before
        assert _stock(db, product.id) == (200, Decimal("10000.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_RECEIVABLE) == Decimal("0")

    def test_service_product_return_blocks_cancel(self, db):
        product = make_product(db, 1, track_inventory=False, purchase_price=Decimal("50"))
        customer = make_customer(db, 1)
        sale = _make_sale(db, product.id, customer.id, 2, unit_price="101.00")
        _return(db, "sale", sale.id, product.id, 1)
        before = _snapshot(db)

        with pytest.raises(BusinessError) as exc:
            _cancel(db, "sale", sale.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert exc.value.data["returned_quantity"] == 1
        assert exc.value.data["remaining_quantity"] == 1
        db.rollback()
        assert _snapshot(db) == before


class TestPurchaseCancelWithReturns:
    def test_partial_return_cancel_rejected_and_state_unchanged(self, db):
        base_net = _net(db)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        first = _make_purchase(db, product.id, supplier.id, 2)
        _make_purchase(db, product.id, supplier.id, 5)
        _return(db, "purchase", first.id, product.id, 1)
        before = _snapshot(db)
        assert _stock(db, product.id) == (6, Decimal("300.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_PAYABLE) == Decimal("-300.00")

        with pytest.raises(BusinessError) as exc:
            _cancel(db, "purchase", first.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert exc.value.data["returned_quantity"] == 1
        assert exc.value.data["remaining_quantity"] == 1
        assert exc.value.data["original_quantity"] == 2
        assert "采购退货单" in exc.value.message
        assert "return_purchase_order" in exc.value.message

        db.rollback()
        assert _snapshot(db) == before
        assert _stock(db, product.id) == (6, Decimal("300.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_PAYABLE) == Decimal("-300.00")

    def test_batch_returns_then_full_return_have_distinct_conclusions(self, db):
        base_net = _net(db)
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        purchase = _make_purchase(db, product.id, supplier.id, 2)

        _return(db, "purchase", purchase.id, product.id, 1)
        before = _snapshot(db)
        with pytest.raises(BusinessError) as exc:
            _cancel(db, "purchase", purchase.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_HAS_PARTIAL_RETURNS
        assert exc.value.data["returned_quantity"] == 1
        assert exc.value.data["remaining_quantity"] == 1
        db.rollback()
        assert _snapshot(db) == before

        _return(db, "purchase", purchase.id, product.id, 1)
        before = _snapshot(db)
        with pytest.raises(BusinessError) as exc:
            _cancel(db, "purchase", purchase.id)
        assert exc.value.code is ErrorCode.ORDER_CANCEL_FULLY_RETURNED
        assert exc.value.data["returned_quantity"] == 2
        assert exc.value.data["remaining_quantity"] == 0
        assert "已全部退货" in exc.value.message
        db.rollback()
        assert _snapshot(db) == before
        assert _stock(db, product.id) == (0, Decimal("0.00"))
        assert _delta(base_net, _net(db), ACCOUNTS_PAYABLE) == Decimal("0")
