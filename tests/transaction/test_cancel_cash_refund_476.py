"""#476 整单取消收付款口径（命令层回归）：默认拒绝、显式已实际退款、不重冲、失败回滚。"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

pytestmark = pytest.mark.usefixtures("signed_transaction_ledger")

from commands.base import dispatch
from commands.cash_commands import CreatePayment, ReversePayment
from commands.bank_commands import CreateBankAccount, CreateBankEntry
from commands.orders import CancelOrder, CreateInvoice, UpdateOrderFields
from enums import OrderStatus
from errors import BusinessError, ErrorCode
from models import BankAccount, Customer, Inventory, Payment, PurchaseOrder, SaleOrder, StockMove, Supplier
from models_finance import AccountMove
from schemas.payment import PaymentCreate
from schemas.bank import BankAccountCreate
from tests.factories import make_customer, make_product, make_supplier


def _invoice_lines(items):
    assert all(Decimal(str(row["tax_rate_l1"])) == 0 for row in items)
    return [{"product_id": row["product_id"], "quantity": row["quantity_l1"],
             "unit_price": str(row["unit_price_l1"]), "tax_rate": "0"} for row in items]


def _make_purchase(db, items, supplier_id):
    supplier = db.query(Supplier).filter_by(id=supplier_id, account_id=1).one()
    total = sum((Decimal(str(row["unit_price_l1"])) * row["quantity_l1"] for row in items), Decimal("0"))
    day = datetime(2026, 6, 18, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-476-P-{uuid.uuid4().hex}",
        direction="in", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=supplier.name, seller_name=supplier.name,
        buyer_name="合成测试企业", partner_id=supplier.id,
        issue_date=day, business_date=day, items=_invoice_lines(items),
        purchase_order_action="auto_create", payment_method="company", purpose="resale",
    ), db)
    return db.query(PurchaseOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        supplier_id=supplier_id).one()


def _make_sale(db, items, customer_id):
    customer = db.query(Customer).filter_by(id=customer_id, account_id=1).one()
    total = sum((Decimal(str(row["unit_price_l1"])) * row["quantity_l1"] for row in items), Decimal("0"))
    day = datetime(2026, 6, 20, 10)
    invoice = dispatch(CreateInvoice(
        account_id=1, operator="user", invoice_no=f"INV-476-S-{uuid.uuid4().hex}",
        direction="out", invoice_type="ordinary", certification_status="n_a",
        tax_rate=Decimal("0"), amount_without_tax=total,
        tax_amount=Decimal("0"), amount_with_tax=total,
        counterparty_name=customer.name, seller_name="合成测试企业",
        buyer_name=customer.name, partner_id=customer.id,
        issue_date=day, business_date=day, items=_invoice_lines(items),
        sale_order_action="auto_create", payment_method=None,
    ), db)
    return db.query(SaleOrder).filter_by(
        account_id=1, id=invoice.related_order_id, source_invoice_id=invoice.id,
        customer_id=customer.id).one()


def _make_bank(db, balance="1000.00"):
    tag = uuid.uuid4().hex[:8]
    created = dispatch(CreateBankAccount(
        account_id=1, operator="user", data=BankAccountCreate(
            bank_name=f"合成测试银行-{tag}", account_number=f"6222{tag}", balance=Decimal("0")),
    ), db)
    assert created.balance == Decimal("0")
    bank = db.query(BankAccount).filter_by(account_id=1, id=created.id).one()
    assert bank.balance_l4 == Decimal("0")
    dispatch(CreateBankEntry(
        account_id=1, operator="user", entry_type="interest_income",
        amount=Decimal(balance), transaction_date="2026-06-01",
        description="合成银行利息入账", bank_account_id=bank.id,
    ), db)
    db.refresh(bank)
    assert bank.balance_l4 == Decimal(balance)
    return bank


def _pay(db, order_id, bank_id, amount="100.00"):
    result = dispatch(CreatePayment(data=PaymentCreate(
        payment_type="purchase", related_entity_type="purchase_order",
        related_entity_id=order_id, amount=Decimal(amount),
        withholding_tax_amount=Decimal("0"), payment_method="company",
        payment_date=datetime(2026, 6, 19, 10, 0, 0),
        bank_account_id=bank_id, description="夹具付款",
        idempotency_key=f"pay-{uuid.uuid4().hex}",
    ), account_id=1, operator="user"), db)
    payment_id = result["entity_id"] if isinstance(result, dict) else result.id
    return db.get(Payment, payment_id)


def _snapshot(db, *, order_id, payment_id, bank_id, product_id):
    db.expire_all()
    return {
        "bank": Decimal(str(db.get(BankAccount, bank_id).balance_l4)),
        "payments": [
            (row.id, Decimal(str(row.amount_l1)), row.description)
            for row in db.query(Payment).filter(
                Payment.account_id == 1,
                Payment.settled_entity_type == "purchase_order",
                Payment.settled_entity_id == order_id,
            ).order_by(Payment.id)
        ],
        "moves": [
            (row.source_type, bool(row.is_reversal), row.source_id)
            for row in db.query(AccountMove).filter(
                AccountMove.state == "posted",
                ((AccountMove.source_type == "payment") & (AccountMove.source_id == payment_id))
                | ((AccountMove.source_type == "purchase_order") & (AccountMove.source_id == order_id)),
            ).order_by(AccountMove.id)
        ],
        "orders": [
            (row.id, row.status, row.payment_status)
            for row in db.query(PurchaseOrder).filter(PurchaseOrder.id == order_id)
        ],
        "stock": [
            (row.product_id, row.quantity_l4, Decimal(str(row.total_value_l4)))
            for row in db.query(Inventory).filter(
                Inventory.account_id == 1, Inventory.product_id == product_id)
        ],
        "reversal_moves": db.query(StockMove).filter(
            StockMove.source_type == "purchase_order_reversal",
            StockMove.source_id == order_id).count(),
    }


def _seed_paid_purchase(db, *, quantity=2, unit_price="50.00"):
    product = make_product(db, 1, track_inventory=True, purchase_price=Decimal(unit_price))
    supplier = make_supplier(db, 1)
    order = _make_purchase(db, [
        {"product_id": product.id, "quantity_l1": quantity,
         "unit_price_l1": Decimal(unit_price), "tax_rate_l1": 0},
    ], supplier.id)
    bank = _make_bank(db)
    payment = _pay(db, order.id, bank.id)
    db.commit()
    return product, supplier, order, bank, payment


class Test命令层取消收付款口径:
    def test_默认拒绝_非法值拒绝_显式退款逐笔冲销且不重冲(self, db):
        product, supplier, order, bank, payment = _seed_paid_purchase(db)
        order_id, payment_id = order.id, payment.id
        scope = {"order_id": order_id, "payment_id": payment_id,
                 "bank_id": bank.id, "product_id": product.id}
        before = _snapshot(db, **scope)

        # 默认口径：仍有有效付款 → 拒绝，状态不变
        with pytest.raises(BusinessError) as exc:
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user",
                                 order_id=order_id), db)
        assert exc.value.code == ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        db.rollback()
        assert _snapshot(db, **scope) == before

        # 非法口径：列出合法值 reject、refund
        with pytest.raises(BusinessError) as exc:
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user",
                                 order_id=order_id, cash_handling="retain"), db)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        assert "reject、refund" in exc.value.message
        db.rollback()
        assert _snapshot(db, **scope) == before

        # 显式已实际退款：取消同时逐笔冲销付款（负数付款 + 反向银行流水 + 冲红原付款凭证）
        cancelled = dispatch(CancelOrder(
            order_type="purchase", account_id=1, operator="user",
            order_id=order_id, cash_handling="refund"), db)
        db.flush()
        assert cancelled.status == OrderStatus.CANCELLED
        assert cancelled.payment_status == "unpaid"
        db.refresh(bank)
        assert bank.balance_l4 == Decimal("1000.00")
        mirrors = db.query(Payment).filter(
            Payment.account_id == 1, Payment.amount_l1 < 0,
            Payment.description == f"冲销付款 #{payment_id}",
        ).all()
        assert len(mirrors) == 1
        assert mirrors[0].amount_l1 == Decimal("-100.00")
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == payment_id,
            AccountMove.is_reversal == True,
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == order_id,
            AccountMove.is_reversal == True,
        ).count() == 1
        pool = db.query(Inventory).filter(
            Inventory.account_id == 1, Inventory.product_id == product.id).one()
        assert (pool.quantity_l4, Decimal(str(pool.total_value_l4))) == (0, Decimal("0.00"))

        # 已冲销的不重复冲销、不生成重复反向凭证
        again = dispatch(ReversePayment(
            account_id=1, operator="user", payment_id=payment_id), db)
        db.flush()
        assert again["reversal_id"] == mirrors[0].id
        assert db.query(Payment).filter(
            Payment.account_id == 1, Payment.amount_l1 < 0,
            Payment.description == f"冲销付款 #{payment_id}",
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == payment_id,
            AccountMove.is_reversal == True,
        ).count() == 1

    def test_显式退款后任一步失败整事务回滚_不留半笔(self, db):
        product, supplier, order, bank, payment = _seed_paid_purchase(db)
        # 卖掉 1 件，库存价值池只剩 50，取消采购需吸收 100 → 池守卫必拒
        customer = make_customer(db, 1)
        _make_sale(db, [
            {"product_id": product.id, "quantity_l1": 1, "unit_price_l1": 60, "tax_rate_l1": 0},
        ], customer.id)
        db.commit()
        order_id = order.id
        scope = {"order_id": order_id, "payment_id": payment.id,
                 "bank_id": bank.id, "product_id": product.id}
        before = _snapshot(db, **scope)

        with pytest.raises(BusinessError) as exc:
            dispatch(CancelOrder(order_type="purchase", account_id=1, operator="user",
                                 order_id=order_id, cash_handling="refund"), db)
        assert exc.value.code == ErrorCode.PURCHASE_CANCEL_COST_POOL_INSUFFICIENT
        db.rollback()

        after = _snapshot(db, **scope)
        assert after == before
        assert len([row for row in after["payments"] if row[1] < 0]) == 0
        assert sum(1 for st, rev, _ in after["moves"] if st == "payment" and rev) == 0
        assert sum(1 for st, rev, _ in after["moves"] if st == "purchase_order" and rev) == 0
        assert after["orders"] == [(order_id, OrderStatus.COMPLETED, "paid")]
        assert after["reversal_moves"] == 0

    def test_普通修改状态入口同样按口径处理(self, db):
        product, supplier, order, bank, payment = _seed_paid_purchase(db)
        order_id = order.id
        # 默认仍拒绝
        with pytest.raises(BusinessError) as exc:
            dispatch(UpdateOrderFields(order_type="purchase", account_id=1, operator="user",
                                       order_id=order_id, status="cancelled"), db)
        assert exc.value.code == ErrorCode.ORDER_HAS_ACTIVE_CASH_RECORDS
        db.rollback()

        # 显式已实际退款 → 取消 + 逐笔冲销
        updated = dispatch(UpdateOrderFields(
            order_type="purchase", account_id=1, operator="user",
            order_id=order_id, status="cancelled", cash_handling="refund"), db)
        db.flush()
        assert updated.status == OrderStatus.CANCELLED
        db.refresh(bank)
        assert bank.balance_l4 == Decimal("1000.00")
        assert db.query(Payment).filter(
            Payment.account_id == 1, Payment.amount_l1 < 0,
            Payment.description == f"冲销付款 #{payment.id}",
        ).count() == 1
