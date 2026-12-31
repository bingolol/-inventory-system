"""FinanceEngine 单元测试 — 验证会计凭证正确生成"""
import pytest
from helpers import FIXED_DATE
from decimal import Decimal
from models import (Account, Invoice, Product, PurchaseOrder, PurchaseItem,
                    SaleOrder, SaleItem)
from models_finance import (
    Ledger, LedgerAccount, AccountMove, AccountMoveLine,
)
from engine_finance import FinanceEngine
from tests.factories import seed_sale_outbound
from enums import (CertificationStatus, InvoiceDirection, InvoiceType,
                   OrderStatus, PaymentMethod)
from tests.factories import ensure_identity_baseline


@pytest.fixture
def account(db):
    a = Account(id=1, name="测试", type="company", code="test",
                taxpayer_type_l3="general", urban_tax_rate_tier_l3='city')
    db.add(a)
    db.flush()
    ensure_identity_baseline(db, a)
    db.commit()
    return a


@pytest.fixture
def ledger(db, account):
    l = Ledger(id=1, account_uid=account.ledger_uid, name="测试账本", type="company", code="test")
    db.add(l)
    db.commit()
    return l


@pytest.fixture
def accts(db, ledger, account):
    """创建科目"""
    seed = [
        ("1002", "银行存款", "asset"),
        ("1122", "应收账款", "asset"),
        ("1405", "库存商品", "asset"),
        ("2202", "应付账款", "liability"),
        ("222101", "应交增值税-销项税额", "liability"),
        ("222102", "应交增值税-进项税额", "liability"),
        ("6001", "主营业务收入", "income"),
        ("6401", "主营业务成本", "expense"),
    ]
    result = {}
    for code, name, atype in seed:
        a = LedgerAccount(ledger_id=ledger.id, code=code, name=name, account_type=atype, is_leaf=True)
        db.add(a)
        db.flush()
        result[code] = a
    from test_support.accounts import initialize_test_chart
    initialize_test_chart(db, account.id)
    db.commit()
    return result


@pytest.fixture
def product(db):
    p = Product(id=1, account_id=1, name="测试商品", sku="T-001",
                purchase_price_l3=Decimal("10"), sale_price_l3=Decimal("20"), track_inventory_l3=True)
    db.add(p)
    db.commit()
    return p


class TestRecordPurchase:
    def test_creates_purchase_journal(self, db, account, accts, product):
        """采购单无进项发票时票种未知：不得推断进项抵扣，税额并入存货成本"""
        po = PurchaseOrder(
            account_id=1, order_no="PO-TEST-001", supplier_id=1,
            total_price_l1=Decimal("113.00"),
            tax_amount_l1=Decimal("13.00"),
            status=OrderStatus.COMPLETED,
            payment_method=PaymentMethod.COMPANY,
            purchase_date_l1=FIXED_DATE,
            inventory_account_code_l3="1405",
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(po)
        db.flush()
        pi = PurchaseItem(
            order_id=po.id, product_id=product.id,
            quantity_l1=10, unit_price_l1=Decimal("10.00"),
            tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("100.00"),
        )
        db.add(pi)
        db.commit()

        fin = FinanceEngine(db, account_id=1)
        fin.record_purchase(po)
        db.flush()

        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
        ).all()
        assert len(moves) == 1
        move = moves[0]

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()
        assert len(lines) == 2

        codes = {}
        for line in lines:
            la = db.query(LedgerAccount).filter(
                LedgerAccount.id == line.ledger_account_id
            ).first()
            codes[la.code] = {"debit": line.debit_l2, "credit": line.credit_l2}

        assert "222102" not in codes, "票种未知不得推断可抵扣"
        assert codes["1405"]["debit"] == Decimal("113.00")
        assert codes["2202"]["credit"] == Decimal("113.00")

    def test_idempotent_duplicate_call(self, db, account, accts, product):
        po = PurchaseOrder(
            account_id=1, order_no="PO-TEST-002", supplier_id=1,
            total_price_l1=Decimal("56.50"),
            tax_amount_l1=Decimal("6.50"),
            status=OrderStatus.COMPLETED,
            payment_method=PaymentMethod.COMPANY,
            purchase_date_l1=FIXED_DATE,
            inventory_account_code_l3="1405",
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(po)
        db.flush()
        pi = PurchaseItem(
            order_id=po.id, product_id=product.id,
            quantity_l1=5, unit_price_l1=Decimal("10.00"),
            tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("50.00"),
        )
        db.add(pi)
        db.commit()

        fin = FinanceEngine(db, account_id=1)
        fin.record_purchase(po)
        db.flush()
        fin.record_purchase(po)
        db.flush()

        count = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
        ).count()
        assert count == 1


class TestUncertifiedInputVat:
    """GT-D06：未认证专票不得计入可抵扣进项税额，认证后才分离。"""

    def _build(self, db, product, certification):
        po = PurchaseOrder(
            account_id=1, order_no="PO-GT-D06", supplier_id=1,
            total_price_l1=Decimal("1130.00"),
            tax_amount_l1=Decimal("130.00"),
            status=OrderStatus.COMPLETED,
            payment_method=PaymentMethod.COMPANY,
            purchase_date_l1=FIXED_DATE,
            inventory_account_code_l3="1405",
            order_type='retail',
            payment_status='unpaid',
        )
        db.add(po)
        db.flush()
        db.add(PurchaseItem(
            order_id=po.id, product_id=product.id,
            quantity_l1=10, unit_price_l1=Decimal("100.00"),
            tax_rate_l1=Decimal("0.13"), tax_amount_l1=Decimal("130.00"),
            total_price_l1=Decimal("1000.00"),
        ))
        db.add(Invoice(
            account_id=1, invoice_no="IN-GT-D06", direction=InvoiceDirection.IN,
            invoice_type=InvoiceType.SPECIAL, counterparty_name="供应商",
            seller_name="供应商", buyer_name="测试",
            amount_without_tax_l1=Decimal("1000.00"),
            tax_amount_l1=Decimal("130.00"),
            amount_with_tax_l1=Decimal("1130.00"),
            issue_date_l1=FIXED_DATE,
            is_red_invoice=False,
            change_type_l1="",
            review_status_l1="",
            notes="",
            certification_status_l3=certification,
            related_order_type="purchase_order", related_order_id=po.id,
        ))
        db.commit()
        return po

    def test_uncertified_special_does_not_debit_input_vat(self, db, account, accts, product):
        po = self._build(db, product, CertificationStatus.N_A)
        fin = FinanceEngine(db, account_id=1)
        assert fin.input_vat_deductible(po) is False

        fin.record_purchase(po)
        db.flush()
        move = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
        ).one()
        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id).all()
        codes = {
            db.query(LedgerAccount).filter(
                LedgerAccount.id == line.ledger_account_id).one().code: line
            for line in lines
        }
        assert "222102" not in codes, "未认证专票不得计入可抵扣进项"
        assert codes["1405"].debit_l2 == Decimal("1130.00")

    def test_certified_special_is_deductible(self, db, account, accts, product):
        po = self._build(db, product, CertificationStatus.CERTIFIED)
        fin = FinanceEngine(db, account_id=1)
        assert fin.input_vat_deductible(po) is True

        fin.record_purchase(po)
        db.flush()
        move = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
        ).one()
        codes = {
            db.query(LedgerAccount).filter(
                LedgerAccount.id == line.ledger_account_id).one().code: line
            for line in db.query(AccountMoveLine).filter(
                AccountMoveLine.move_id == move.id).all()
        }
        assert codes["222102"].debit_l2 == Decimal("130.00")
        assert codes["1405"].debit_l2 == Decimal("1000.00")


class TestRecordSale:
    def test_creates_revenue_and_cogs_journal(self, db, account, accts, product):
        so = SaleOrder(
            account_id=1, order_no="SO-TEST-001", customer_id=1,
            total_price_l1=Decimal("226.00"),
            tax_amount_l1=Decimal("26.00"),
            status=OrderStatus.COMPLETED,
            sale_date_l1=FIXED_DATE,
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(so)
        db.flush()
        si = SaleItem(
            order_id=so.id, product_id=product.id,
            quantity_l1=10, unit_price_l1=Decimal("20.00"),
            tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("200.00"),
        )
        si.set_calculated_cost(Decimal("10.00"))
        db.add(si)
        db.commit()

        fin = FinanceEngine(db, account_id=1)
        seed_sale_outbound(db, so, si, Decimal("10.00"))
        fin.record_sale(so)
        db.flush()

        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == so.id,
        ).all()
        assert len(moves) == 1
        move = moves[0]

        lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == move.id
        ).order_by(AccountMoveLine.id).all()

        codes = {}
        for line in lines:
            la = db.query(LedgerAccount).filter(
                LedgerAccount.id == line.ledger_account_id
            ).first()
            codes[la.code] = {"debit": line.debit_l2, "credit": line.credit_l2}

        assert codes["1122"]["debit"] == Decimal("226.00")
        assert codes["6001"]["credit"] == Decimal("200.00")
        assert codes["222101"]["credit"] == Decimal("26.00")
        assert codes["6401"]["debit"] == Decimal("100.00")
        assert codes["1405"]["credit"] == Decimal("100.00")


class TestReverse:
    def test_reverse_purchase(self, db, account, accts, product):
        po = PurchaseOrder(
            account_id=1, order_no="PO-TEST-003", supplier_id=1,
            total_price_l1=Decimal("100.00"),
            status=OrderStatus.COMPLETED,
            payment_method=PaymentMethod.COMPANY,
            purchase_date_l1=FIXED_DATE,
            inventory_account_code_l3="1405",
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(po)
        db.flush()
        pi = PurchaseItem(
            order_id=po.id, product_id=product.id,
            quantity_l1=10, unit_price_l1=Decimal("10.00"),
            tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("100.00"),
        )
        db.add(pi)
        db.commit()

        fin = FinanceEngine(db, account_id=1)
        fin.record_purchase(po)
        db.flush()
        fin.reverse_purchase(po.id)
        db.flush()

        reversals = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
            AccountMove.is_reversal == True,
        ).all()
        assert len(reversals) == 1

        original = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order",
            AccountMove.source_id == po.id,
            AccountMove.is_reversal == False,
        ).first()

        rev_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == reversals[0].id
        ).order_by(AccountMoveLine.id).all()
        orig_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == original.id
        ).order_by(AccountMoveLine.id).all()

        # zip 在两侧行数不等时静默截断：冲红凭证少一行（只反向了一半分录）仍能绿，
        # 所以先钉行数与逐行对应
        assert len(orig_lines) == 2, f"原凭证应有 2 行，实际 {len(orig_lines)}"
        assert len(rev_lines) == len(orig_lines), (
            f"冲红行数 {len(rev_lines)} ≠ 原凭证 {len(orig_lines)}，可能只反向了一半")
        for rl, ol in zip(rev_lines, orig_lines):
            assert rl.debit_l2 == ol.credit_l2
            assert rl.credit_l2 == ol.debit_l2

    def test_reverse_sale(self, db, account, accts, product):
        so = SaleOrder(
            account_id=1, order_no="SO-TEST-002", customer_id=1,
            total_price_l1=Decimal("200.00"),
            status=OrderStatus.COMPLETED,
            sale_date_l1=FIXED_DATE,
        order_type='retail',
        payment_status='unpaid',
        )
        db.add(so)
        db.flush()
        si = SaleItem(
            order_id=so.id, product_id=product.id,
            quantity_l1=10, unit_price_l1=Decimal("20.00"),
            tax_rate_l1=Decimal("0.13"), total_price_l1=Decimal("200.00"),
        )
        si.set_calculated_cost(Decimal("10.00"))
        db.add(si)
        db.commit()

        fin = FinanceEngine(db, account_id=1)
        seed_sale_outbound(db, so, si, Decimal("10.00"))
        fin.record_sale(so)
        db.flush()
        fin.reverse_sale(so.id)
        db.flush()

        reversals = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == so.id,
            AccountMove.is_reversal == True,
        ).all()
        assert len(reversals) == 1

        # 只断条数时，冲红凭证分录为空或金额错仍能绿；补逐行借贷互换（与上一条对称）
        original = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_order",
            AccountMove.source_id == so.id,
            AccountMove.is_reversal == False,
        ).first()
        assert original is not None, "未找到原始销售凭证"
        rev_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == reversals[0].id
        ).order_by(AccountMoveLine.id).all()
        orig_lines = db.query(AccountMoveLine).filter(
            AccountMoveLine.move_id == original.id
        ).order_by(AccountMoveLine.id).all()
        assert rev_lines, "冲红凭证没有任何分录"
        assert len(rev_lines) == len(orig_lines), (
            f"冲红行数 {len(rev_lines)} ≠ 原凭证 {len(orig_lines)}")
        for rl, ol in zip(rev_lines, orig_lines):
            assert rl.debit_l2 == ol.credit_l2
            assert rl.credit_l2 == ol.debit_l2
