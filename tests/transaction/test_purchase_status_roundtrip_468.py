"""#468 采购单状态往返：同一张单最多保留一套有效入库和应付。

缺陷 5：已完成采购单可被改回待处理（原库存与凭证保留），再改回已完成时强制
重新入库、重新过账，库存 2 件变 4 件、应付 100 元变 200 元。修复：已过账采购单
按状态表限定转换，非法转换在写库前拒绝，拒绝不留半笔记录。
"""
import pytest
from datetime import datetime
from decimal import Decimal

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

import models_finance
from commands.base import dispatch
from commands.orders import (
    CancelOrder, CreateInvoice, RestoreOrder, UpdateOrderFields, UpdateOrderItems,
)
from errors import BusinessError, ErrorCode
from models import Inventory, PurchaseItem, PurchaseOrder, StockMove
from tests.factories import make_product, make_supplier


def _make_purchase(db, product, supplier, qty=2, unit_price=50):
    """夹具建采购单：2 件、100 元，创建即完成并入账。"""
    from uuid import uuid4
    total = Decimal(str(unit_price)) * qty
    # Preserve the invoice-backed purchase scenario via the real parent/child
    # contract (a caller-supplied invoice number alone no longer authorizes it).
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-468-{uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total, tax_amount=Decimal("0"),
        amount_with_tax=total, counterparty_name=supplier.name,
        seller_name=supplier.name, buyer_name="合成测试企业", partner_id=supplier.id,
        issue_date=datetime(2026, 6, 18), business_date=datetime(2026, 6, 18),
        items=[{"product_id": product.id, "quantity": qty,
                "unit_price": str(unit_price), "tax_rate": "0"}],
        purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    order = db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id).one()
    assert order.supplier_id == supplier.id
    return order


def _pool(db, product_id):
    return db.query(Inventory).filter(
        Inventory.account_id == 1, Inventory.product_id == product_id).one()


def _journal_counts(db, order_id):
    rows = db.query(models_finance.AccountMove.is_reversal).filter(
        models_finance.AccountMove.source_type == "purchase_order",
        models_finance.AccountMove.source_id == order_id,
    ).all()
    return (sum(1 for (rev,) in rows if not rev), sum(1 for (rev,) in rows if rev))


def _payable_credit(db, order_id):
    """总账 2202 应付账款针对该采购单的贷方净额（贷 - 借，冲红凭证借贷互换自然抵消）。"""
    rows = db.query(
        models_finance.AccountMoveLine.debit_l2,
        models_finance.AccountMoveLine.credit_l2,
    ).join(
        models_finance.AccountMove,
        models_finance.AccountMove.id == models_finance.AccountMoveLine.move_id,
    ).join(
        models_finance.LedgerAccount,
        models_finance.LedgerAccount.id == models_finance.AccountMoveLine.ledger_account_id,
    ).filter(
        models_finance.AccountMove.source_type == "purchase_order",
        models_finance.AccountMove.source_id == order_id,
        models_finance.LedgerAccount.code == "2202",
    ).all()
    return sum(
        (Decimal(str(credit)) - Decimal(str(debit)) for debit, credit in rows),
        Decimal("0.00"),
    )


def _assert_single_set(db, order, product, *, qty=2, value=Decimal("100.00"),
                       forwards=1, reversals=0, payable=Decimal("100.00")):
    db.expire_all()
    fresh = db.query(PurchaseOrder).filter(PurchaseOrder.id == order.id).one()
    pool = _pool(db, product.id)
    assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (qty, value), \
        f"库存异常: qty={pool.quantity_l4} value={pool.total_value_l4}"
    assert _journal_counts(db, order.id) == (forwards, reversals), \
        f"凭证数量异常: {_journal_counts(db, order.id)}"
    assert _payable_credit(db, order.id) == payable, \
        f"应付异常: {_payable_credit(db, order.id)}"
    return fresh


class TestPurchaseStatusRoundTrip:
    def test_completed_cannot_revert_to_pending(self, db):
        """已完成采购单改为待处理必须被拒，库存、凭证、应付均不变。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        order = _make_purchase(db, product, supplier)
        db.commit()
        assert order.status == "completed"
        _assert_single_set(db, order, product)

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, status="pending",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE, exc.value.data
        assert "退回待处理" in exc.value.message, exc.value.message

        db.rollback()
        fresh = _assert_single_set(db, order, product)
        assert fresh.status == "completed"

    def test_roundtrip_does_not_duplicate_stock_or_payable(self, db):
        """缺陷复现路径：退回待处理被拒后，再置完成也不得重复入库/过账。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        order = _make_purchase(db, product, supplier)
        db.commit()

        with pytest.raises(BusinessError):
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, status="pending",
            ), db)
        db.rollback()

        # 状态重放也被拒绝，不得再入库或再次确认应付。
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, status="completed",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_NOT_EDITABLE
        db.rollback()
        fresh = _assert_single_set(db, order, product)
        assert fresh.status == "completed"

    def test_update_items_with_pending_status_rejected_without_reversal(self, db):
        """改明细同时退回待处理同样被拒，且不先冲红原凭证/库存。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        order = _make_purchase(db, product, supplier)
        db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderItems(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id,
                items=[{"product_id": product.id, "quantity_l1": 2,
                        "unit_price_l1": 50, "tax_rate_l1": 0}],
                status="pending",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE, exc.value.data

        db.rollback()
        fresh = _assert_single_set(db, order, product)
        assert fresh.status == "completed"
        assert db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == order.id,
        ).count() == 0

    def test_cancelled_cannot_revert_to_pending(self, db):
        """已删除单据不能回到待处理。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        order = _make_purchase(db, product, supplier)
        db.commit()
        dispatch(CancelOrder(
            order_type="purchase", account_id=1, operator="user", order_id=order.id,
        ), db)
        db.commit()

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, status="pending",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE, exc.value.data

        db.rollback()
        fresh = _assert_single_set(
            db, order, product, qty=0, value=Decimal("0.00"),
            forwards=1, reversals=1, payable=Decimal("0.00"))
        assert fresh.status == "cancelled"

    def test_restore_blocked_after_reversal(self, db):
        """已删除单据不可恢复，库存与应付保持冲回状态。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        order = _make_purchase(db, product, supplier)
        db.commit()

        dispatch(CancelOrder(
            order_type="purchase", account_id=1, operator="user", order_id=order.id,
        ), db)
        db.commit()
        _assert_single_set(
            db, order, product, qty=0, value=Decimal("0.00"),
            forwards=1, reversals=1, payable=Decimal("0.00"))

        with pytest.raises(BusinessError) as exc:
            dispatch(RestoreOrder(
                order_type="purchase", account_id=1, operator="user", order_id=order.id,
            ), db)
        assert exc.value.code == ErrorCode.ORDER_NOT_EDITABLE
        db.rollback()
        fresh = _assert_single_set(
            db, order, product, qty=0, value=Decimal("0.00"),
            forwards=1, reversals=1, payable=Decimal("0.00"))
        assert fresh.status == "cancelled"

    def test_pending_order_can_still_complete_once(self, db):
        """反向用例：未过账的待处理单仍可置完成，且只入账一次。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("100"))
        supplier = make_supplier(db, 1)
        order = PurchaseOrder(
            account_id=1, order_no="CG-468-PENDING-1", supplier_id=supplier.id,
            purchase_date_l1=datetime(2026, 6, 18, 10, 0, 0),
            total_price_l1=Decimal("100.00"), tax_amount_l1=Decimal("0"),
            status="pending", order_type="retail",
            payment_method="company", payment_status="unpaid",
            inventory_account_code_l3="1405",
        )
        db.add(order)
        db.flush()
        db.add(PurchaseItem(
            order_id=order.id, product_id=product.id, quantity_l1=1,
            unit_price_l1=Decimal("100.00"), tax_rate_l1=Decimal("0"),
            total_price_l1=Decimal("100.00"),
        ))
        db.commit()

        dispatch(UpdateOrderFields(
            order_type="purchase", account_id=1, operator="user",
            order_id=order.id, status="completed",
        ), db)
        db.commit()
        fresh = _assert_single_set(
            db, order, product, qty=1, value=Decimal("100.00"), payable=Decimal("100.00"))
        assert fresh.status == "completed"

    def test_pending_order_with_active_posting_cannot_complete_again(self, db):
        """历史遗留：状态停在待处理但已有生效凭证的单，再置完成必须拒绝，不得二次入账。"""
        product = make_product(db, 1, track_inventory=True, purchase_price=Decimal("50"))
        supplier = make_supplier(db, 1)
        from engine_inventory import InventoryEngine
        from engine_finance import FinanceEngine

        # 直接构造历史待处理单及其已生效的库存和凭证，保持已入账原单不可改写。
        order = PurchaseOrder(
            account_id=1, order_no="CG-468-PENDING-2", supplier_id=supplier.id,
            purchase_date_l1=datetime(2026, 6, 18), total_price_l1=Decimal("100"),
            tax_amount_l1=Decimal("0"), status="pending", order_type="retail",
            payment_method="company", payment_status="unpaid", inventory_account_code_l3="1405",
            items=[PurchaseItem(product_id=product.id, quantity_l1=2, unit_price_l1=Decimal("50"),
                                tax_rate_l1=Decimal("0"), total_price_l1=Decimal("100"))],
        )
        db.add(order)
        db.flush()
        # Deliberately inconsistent historical fixture, not a supported
        # command: two tax-free items already received and invoiced in the GL.
        # The original inventory/cost and AP posting engines seed precisely
        # one genuine positive movement and voucher, without force or replay.
        InventoryEngine(db).inbound(
            account_id=1, product_id=product.id, quantity=2,
            unit_price=Decimal("50"), source_type="purchase_order",
            source_id=order.id, operator="user", move_date=order.purchase_date_l1,
        )
        FinanceEngine(db, 1).record_purchase(order)
        db.commit()
        assert _assert_single_set(db, order, product).status == "pending"

        with pytest.raises(BusinessError) as locked:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, notes="尝试覆盖",
            ), db)
        assert locked.value.code == ErrorCode.ORDER_NOT_EDITABLE
        db.rollback()

        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(
                order_type="purchase", account_id=1, operator="user",
                order_id=order.id, status="completed",
            ), db)
        assert exc.value.code == ErrorCode.ORDER_INVALID_STATE, exc.value.data
        assert "重复完成入账" in exc.value.message, exc.value.message

        db.rollback()
        fresh = _assert_single_set(db, order, product)
        assert fresh.status == "pending"
