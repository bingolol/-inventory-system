"""冲销逻辑测试 — 取消/删除订单时反转收款/付款/银行流水

测试 orders/_cash_cancel 的批量编排及 reversal_ops 的单笔执行：
- reverse_receipts: 冲销收款记录 + 银行流水 + 余额
- reverse_payments: 冲销付款记录 + 银行流水 + 余额
"""
import pytest
from test_support import command_session as command_fixtures
from decimal import Decimal
from datetime import datetime

import models
from test_support.command_session import signed_in
from account_codes import ACCOUNTS_PAYABLE
from finance_integration import post_journal
from models_finance import AccountMove
from commands.orders._cash_cancel import reverse_receipts, reverse_payments
from commands.reversal_ops import reverse_single_receipt


db = command_fixtures.command_session


def _post_cash(db, row, kind, when):
    source = {
        "source_model": kind, "source_id": row.id, "amount": row.amount_l1,
        "date": when, "bank_account_id": row.bank_account_id,
    }
    if kind == "payment":
        source.update(payment_method=row.payment_method, debit_account_code=ACCOUNTS_PAYABLE,
                      withholding_tax_amount=row.withholding_tax_amount_l1)
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, row.account_id)
    original = post_journal(db, row.account_id, kind, source)
    assert original.state == "posted"
    return original.id


def _post_order(db, order, kind, day):
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, order.account_id)
    purchase = kind == "purchase_order"
    db.add(models.Product(id=1, account_id=order.account_id, sku="ORIG", name="原单商品",
                          track_inventory_l3=purchase, purchase_price_l3=Decimal("0"),
                          sale_price_l3=order.total_price_l1))
    party = models.Supplier if purchase else models.Customer
    db.add(party(id=1, account_id=order.account_id, name="原单对方"))
    db.flush()
    amount = order.total_price_l1
    original = post_journal(db, order.account_id, kind, {
        "source_model": kind, "source_id": order.id, "date": day, "partner_id": 1,
        "total_with_tax": amount, "total_without_tax": amount, "tax_amount": Decimal("0"),
        "account_config": {"taxpayer_type": "small_scale", "enable_vat_deduction": False},
        "items": [{"product_id": 1, "quantity": 1, "unit_cost": "0",
                   "total_price": str(amount), "total_with_tax": str(amount),
                   "track_inventory": purchase}],
        "payment_method": "company", "inventory_account_code": "1405",
    })
    assert original.state == "posted"


@pytest.fixture
def seed_sale_with_receipt(db):
    """创建已收款的销售单"""
    account = models.Account(id=1, name="测试账本", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)

    bank_account = models.BankAccount(id=1, account_id=1, bank_name="测试银行", account_number="123456", balance_l4=Decimal("11300"))
    db.add(bank_account)

    sale = models.SaleOrder(id=100, account_id=1, customer_id=1, order_no="SO-001", total_price_l1=Decimal("11300"), payment_status="paid", status="completed", sale_date_l1=datetime(2026, 1, 15), order_type='retail')
    db.add(sale)

    receipt = models.Receipt(id=1, account_id=1, receipt_type="sale", settled_entity_type="sale_order", settled_entity_id=100, amount_l1=Decimal("11300"), receipt_method="company", receipt_date_l1=datetime(2026, 1, 16), bank_account_id=1, bank_transaction_id=1)
    db.add(receipt)

    bank_tx = models.BankTransaction(is_reversed=False, id=1, account_id=1, bank_account_id=1, transaction_type="inflow", amount_l1=Decimal("11300"), balance_after_l4=Decimal("11300"), transaction_date_l1=datetime(2026, 1, 16), description="收款", source_type="receipt", source_id=1, flow_category_l2="operating")
    db.add(bank_tx)

    db.flush()
    _post_order(db, sale, "sale_order", sale.sale_date_l1)
    move_id = _post_cash(db, receipt, "receipt", receipt.receipt_date_l1)
    return {"account_id": 1, "move_id": move_id, "sale_id": 100, "receipt_id": 1, "bank_account_id": 1, "bank_tx_id": 1}


@pytest.fixture
def seed_purchase_with_payment(db):
    """创建已付款的采购单"""
    account = models.Account(id=1, name="测试账本", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)

    bank_account = models.BankAccount(id=1, account_id=1, bank_name="测试银行", account_number="123456", balance_l4=Decimal("0"))
    db.add(bank_account)

    purchase = models.PurchaseOrder(id=200, account_id=1, supplier_id=1, order_no="PO-001", total_price_l1=Decimal("5650"), payment_status="paid", status="completed", purchase_date_l1=datetime(2026, 2, 1), order_type='retail', payment_method='company')
    db.add(purchase)

    payment = models.Payment(id=1, account_id=1, payment_type="purchase", settled_entity_type="purchase_order", settled_entity_id=200, amount_l1=Decimal("5650"), payment_method="company", payment_date_l1=datetime(2026, 2, 2), bank_account_id=1, bank_transaction_id=2, withholding_tax_amount_l1=0)
    db.add(payment)

    bank_tx = models.BankTransaction(is_reversed=False, id=2, account_id=1, bank_account_id=1, transaction_type="outflow", amount_l1=Decimal("5650"), balance_after_l4=Decimal("0"), transaction_date_l1=datetime(2026, 2, 2), description="付款", source_type="payment", source_id=1, flow_category_l2="operating")
    db.add(bank_tx)

    db.flush()
    _post_order(db, purchase, "purchase_order", purchase.purchase_date_l1)
    move_id = _post_cash(db, payment, "payment", payment.payment_date_l1)
    return {"account_id": 1, "move_id": move_id, "purchase_id": 200, "payment_id": 1, "bank_account_id": 1, "bank_tx_id": 2}


class TestReverseReceipts:
    def test_creates_reversal_receipt(self, db, seed_sale_with_receipt):
        """冲销收款：生成反向收款记录"""
        account_id = seed_sale_with_receipt["account_id"]
        with signed_in(db, 1):
            reverse_receipts(db, account_id, 100, operator="测试")
        assert db.query(AccountMove).filter_by(
            reversed_entry_id=seed_sale_with_receipt["move_id"], state="posted").count() == 1
        receipts = db.query(models.Receipt).filter(
            models.Receipt.account_id == account_id,
            models.Receipt.settled_entity_type == "sale_order",
            models.Receipt.settled_entity_id == 100,
        ).all()
        # 原收款 + 冲销 = 2 条
        assert len(receipts) == 2
        reversal = [r for r in receipts if r.amount_l1 < 0]
        assert len(reversal) == 1
        assert reversal[0].amount_l1 == Decimal("-11300")

    def test_creates_reversal_bank_transaction(self, db, seed_sale_with_receipt):
        """冲销收款：生成反向银行流水"""
        account_id = seed_sale_with_receipt["account_id"]
        with signed_in(db, 1):
            reverse_receipts(db, account_id, 100, operator="测试")
        txs = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == account_id,
            models.BankTransaction.source_type == "receipt",
        ).all()
        # 原流水 + 冲销 = 2 条
        assert len(txs) == 2
        reversal = [t for t in txs if t.transaction_type == "outflow"]
        assert len(reversal) == 1
        assert reversal[0].amount_l1 == Decimal("11300")
        # #216：冲红镜像继承原流水的现金流量分类。
        # 注意：这条不具备鉴别力——原流水本身就是 operating，
        # 硬编码兜底 operating 也满足；真正的鉴别力在下面
        # test_reversal_inherits_financing_category（原流水 financing）。
        assert reversal[0].flow_category_l2 == "operating"

    def test_reversal_inherits_financing_category(self, db):
        """#216：原流水是筹资类时冲红行继承 financing，证明继承不是恒兜底 operating"""
        account_id = 1
        db.add(models.Account(id=1, name="测试账本", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
        db.add(models.BankAccount(id=1, account_id=account_id, bank_name="测试银行", account_number="123456", balance_l4=Decimal("50000")))
        db.add(models.Receipt(id=1, account_id=account_id, receipt_type="other", settled_entity_type="other", settled_entity_id=1, amount_l1=Decimal("50000"), receipt_method="company", receipt_date_l1=datetime(2026, 1, 16), bank_account_id=1, bank_transaction_id=1))
        db.add(models.BankTransaction(is_reversed=False, id=1, account_id=account_id, bank_account_id=1, transaction_type="inflow", amount_l1=Decimal("50000"), balance_after_l4=Decimal("50000"), transaction_date_l1=datetime(2026, 1, 16), description="借款流入", source_type="receipt", source_id=1, flow_category_l2="financing"))
        db.flush()

        receipt = db.get(models.Receipt, 1)
        move_id = _post_cash(db, receipt, "receipt", receipt.receipt_date_l1)
        reverse_single_receipt(db, account_id, 1)
        assert db.query(AccountMove).filter_by(reversed_entry_id=move_id, state="posted").count() == 1
        reversal = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == account_id,
            models.BankTransaction.source_type == "receipt",
            models.BankTransaction.transaction_type == "outflow",
        ).first()
        assert reversal is not None
        assert reversal.flow_category_l2 == "financing"

    def test_reverses_bank_balance(self, db, seed_sale_with_receipt):
        """冲销收款：银行余额回滚"""
        with signed_in(db, 1):
            reverse_receipts(db, 1, 100, operator="测试")
        bank_account = db.get(models.BankAccount, 1)
        assert bank_account.balance_l4 == Decimal("0")

    def test_resets_payment_status(self, db, seed_sale_with_receipt):
        """冲销收款：重置销售单付款状态"""
        with signed_in(db, 1):
            reverse_receipts(db, 1, 100, operator="测试")
        sale = db.get(models.SaleOrder, 100)
        assert sale.payment_status == "unpaid"


class TestReversePayments:
    def test_creates_reversal_payment(self, db, seed_purchase_with_payment):
        """冲销付款：生成反向付款记录"""
        account_id = seed_purchase_with_payment["account_id"]
        with signed_in(db, 1):
            reverse_payments(db, account_id, 200, operator="测试")
        assert db.query(AccountMove).filter_by(
            reversed_entry_id=seed_purchase_with_payment["move_id"], state="posted").count() == 1
        payments = db.query(models.Payment).filter(
            models.Payment.account_id == account_id,
            models.Payment.settled_entity_type == "purchase_order",
            models.Payment.settled_entity_id == 200,
        ).all()
        # 原付款 + 冲销 = 2 条
        assert len(payments) == 2
        reversal = [p for p in payments if p.amount_l1 < 0]
        assert len(reversal) == 1
        assert reversal[0].amount_l1 == Decimal("-5650")

    def test_creates_reversal_bank_transaction(self, db, seed_purchase_with_payment):
        """冲销付款：生成反向银行流水"""
        account_id = seed_purchase_with_payment["account_id"]
        with signed_in(db, 1):
            reverse_payments(db, account_id, 200, operator="测试")
        txs = db.query(models.BankTransaction).filter(
            models.BankTransaction.account_id == account_id,
            models.BankTransaction.source_type == "payment",
        ).all()
        # 原流水 + 冲销 = 2 条
        assert len(txs) == 2
        reversal = [t for t in txs if t.transaction_type == "inflow"]
        assert len(reversal) == 1
        assert reversal[0].amount_l1 == Decimal("5650")

    def test_reverses_bank_balance(self, db, seed_purchase_with_payment):
        """冲销付款：银行余额回滚"""
        with signed_in(db, 1):
            reverse_payments(db, 1, 200, operator="测试")
        bank_account = db.get(models.BankAccount, 1)
        assert bank_account.balance_l4 == Decimal("5650")

    def test_resets_payment_status(self, db, seed_purchase_with_payment):
        """冲销付款：重置采购单付款状态"""
        with signed_in(db, 1):
            reverse_payments(db, 1, 200, operator="测试")
        purchase = db.get(models.PurchaseOrder, 200)
        assert purchase.payment_status == "unpaid"


def _cash_reversal_snapshot(db, model, order_model):
    """Read actual original and mirror rows; equal totals alone cannot prove idempotence."""
    from copy import deepcopy
    from models_finance import AccountMoveLine

    return {
        table.__tablename__: tuple(
            deepcopy(tuple(getattr(row, col.key) for col in table.__table__.columns))
            for row in db.query(table).order_by(*table.__table__.primary_key.columns).all()
        )
        for table in (model, order_model, models.BankAccount, models.BankTransaction,
                      AccountMove, AccountMoveLine, models.OperationLog)
    }


def test_order_batch_receipt_reversal_repeat_preserves_original_and_mirror(db, seed_sale_with_receipt):
    with signed_in(db, 1):
        reverse_receipts(db, 1, 100, operator="测试")
        before = _cash_reversal_snapshot(db, models.Receipt, models.SaleOrder)
        assert db.query(AccountMove).filter_by(
            reversed_entry_id=seed_sale_with_receipt["move_id"], state="posted").count() == 1
        assert db.get(models.BankAccount, 1).balance_l4 == Decimal("0")
        reverse_receipts(db, 1, 100, operator="测试")
        assert _cash_reversal_snapshot(db, models.Receipt, models.SaleOrder) == before


def test_order_batch_payment_reversal_repeat_preserves_original_and_mirror(db, seed_purchase_with_payment):
    with signed_in(db, 1):
        reverse_payments(db, 1, 200, operator="测试")
        before = _cash_reversal_snapshot(db, models.Payment, models.PurchaseOrder)
        assert db.query(AccountMove).filter_by(
            reversed_entry_id=seed_purchase_with_payment["move_id"], state="posted").count() == 1
        assert db.get(models.BankAccount, 1).balance_l4 == Decimal("5650")
        reverse_payments(db, 1, 200, operator="测试")
        assert _cash_reversal_snapshot(db, models.Payment, models.PurchaseOrder) == before
