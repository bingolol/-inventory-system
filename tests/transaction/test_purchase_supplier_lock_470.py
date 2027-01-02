"""事务层测试：#470 已过账采购锁定供应商（缺陷 8）。

命令层验证：已入账或有发票/付款/垫付/退货/凭证的采购单不能直接更换供应商，
拒绝发生在写库前，订单、明细、总账都不变；未入账的挂起单仍可改供应商。
"""
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from account_codes import ACCOUNTS_PAYABLE
from commands.base import dispatch
from commands.orders import CancelOrder, CreateInvoice, UpdateOrderFields, UpdateOrderItems
from errors import BusinessError, ErrorCode
from models import Account, PurchaseOrder, Supplier
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from tests.factories import make_product, make_supplier


def _make_purchase(db, supplier_id, *, business_date=None, quantity=1, unit_price="100.00"):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("10"))
    supplier = db.get(Supplier, supplier_id)
    assert supplier.account_id == 1
    business_day = business_date or datetime(2026, 6, 18, 10, 0, 0)
    # A future fulfillment is supported by an invoice issued before that day.
    issue_day = min(business_day.date(), datetime.now().date())
    total = Decimal(unit_price) * quantity
    db.commit()
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-470-{uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total, tax_amount=Decimal("0"),
        amount_with_tax=total, counterparty_name=supplier.name,
        seller_name=supplier.name, buyer_name=db.get(Account, 1).name,
        partner_id=supplier.id, issue_date=issue_day, business_date=business_day,
        items=[{"product_id": product.id, "quantity": quantity,
                "unit_price": unit_price, "tax_rate": "0"}],
        purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    order = db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id).one()
    assert order.supplier_id == supplier_id
    return order, product


def _ap_lines(db, order_id):
    """该采购单应付账款（2202）分录：往来对象与贷方金额。"""
    db.expire_all()
    return [
        (line.partner_type, line.partner_id, Decimal(str(line.credit_l2)))
        for line in db.query(AccountMoveLine)
        .join(AccountMove, AccountMove.id == AccountMoveLine.move_id)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(AccountMove.source_type == "purchase_order",
                AccountMove.source_id == order_id,
                LedgerAccount.code == ACCOUNTS_PAYABLE)
        .order_by(AccountMoveLine.id)
        .all()
    ]


def _moves_count(db, order_id):
    db.expire_all()
    return db.query(AccountMove).filter(
        AccountMove.source_type == "purchase_order",
        AccountMove.source_id == order_id,
    ).count()


class TestPostedPurchaseSupplierLocked:
    def test_fields_update_supplier_rejected_before_writes(self, db):
        """已入账采购单改供应商：拒绝且订单、应付往来、凭证均不变。"""
        s1 = make_supplier(db, 1)
        s2 = make_supplier(db, 1)
        order, _ = _make_purchase(db, s1.id)
        moves_before = _moves_count(db, order.id)
        ap_before = _ap_lines(db, order.id)
        assert ap_before == [("supplier", s1.id, Decimal("100.00"))]

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, supplier_id=s2.id,
            ), db)
        assert exc.value.code == ErrorCode.PURCHASE_SUPPLIER_LOCKED
        assert order.order_no in exc.value.message

        db.expire_all()
        kept = db.get(PurchaseOrder, order.id)
        assert kept.supplier_id == s1.id
        assert kept.total_price_l1 == Decimal("100.00")
        assert _moves_count(db, order.id) == moves_before
        assert _ap_lines(db, order.id) == ap_before

    def test_items_update_with_new_supplier_rejected_without_repost(self, db):
        """明细更新同时换供应商同样被拒，不冲红不重建、明细保持原样。"""
        s1 = make_supplier(db, 1)
        s2 = make_supplier(db, 1)
        order, product = _make_purchase(db, s1.id)
        moves_before = _moves_count(db, order.id)
        ap_before = _ap_lines(db, order.id)

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id,
                items=[{"product_id": product.id, "quantity_l1": 3,
                        "unit_price_l1": Decimal("100.00"), "tax_rate_l1": Decimal("0")}],
                supplier_id=s2.id,
            ), db)
        assert exc.value.code == ErrorCode.PURCHASE_SUPPLIER_LOCKED

        db.expire_all()
        kept = db.get(PurchaseOrder, order.id)
        assert kept.supplier_id == s1.id
        assert kept.status == "completed"
        assert kept.total_price_l1 == Decimal("100.00")
        assert len(kept.items) == 1 and kept.items[0].quantity_l1 == Decimal("1")
        assert _moves_count(db, order.id) == moves_before
        assert _ap_lines(db, order.id) == ap_before

    def test_same_supplier_does_not_allow_notes_update(self, db):
        """原样回传当前供应商时也不能改备注。"""
        s1 = make_supplier(db, 1)
        order, _ = _make_purchase(db, s1.id)
        moves_before = _moves_count(db, order.id)

        db.commit()
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, supplier_id=s1.id, notes="补充备注",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_NOT_EDITABLE
        db.expire_all()
        assert order.supplier_id == s1.id and order.notes != "补充备注"
        assert _moves_count(db, order.id) == moves_before

    def test_cancelled_posted_purchase_still_locked(self, db):
        """已入账后取消（仍有冲红凭证）同样不能换供应商。"""
        s1 = make_supplier(db, 1)
        s2 = make_supplier(db, 1)
        order, _ = _make_purchase(db, s1.id)
        dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user",
                             order_id=order.id), db)
        db.expire_all()
        assert db.get(PurchaseOrder, order.id).status == "cancelled"

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, supplier_id=s2.id,
            ), db)
        assert exc.value.code == ErrorCode.PURCHASE_SUPPLIER_LOCKED
        db.expire_all()
        assert db.get(PurchaseOrder, order.id).supplier_id == s1.id


class TestSuspendedPurchaseSupplierLocked:
    def test_suspended_purchase_cannot_change_supplier(self, db):
        """挂起单据只能到期确认或删除，不允许变更供应商。"""
        s1 = make_supplier(db, 1)
        s2 = make_supplier(db, 1)
        future = datetime.now() + timedelta(days=40)
        order, _ = _make_purchase(db, s1.id, business_date=future)
        db.expire_all()
        assert db.get(PurchaseOrder, order.id).status == "suspended"
        assert _moves_count(db, order.id) == 0

        db.commit()
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, supplier_id=s2.id,
            ), db)
        assert exc.value.code == ErrorCode.PURCHASE_SUPPLIER_LOCKED
        db.expire_all()
        assert db.get(PurchaseOrder, order.id).supplier_id == s1.id
