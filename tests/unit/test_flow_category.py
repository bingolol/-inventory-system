"""flow_category 测试 — 现金流量分类由引擎按业务事实派生（#216）

测试：
- 两张流水表的 flow_category_l2 无列默认值：缺值被 NOT NULL 约束拒绝
- BankEngine.record_transaction 按 business_kind（业务事实类型）派生分类
- business_kind 与 flow_category 互斥必居其一；未知业务事实显式报错
- 现金流量表按 flow_category 分类（报表消费口径保留）
"""
import pytest
from decimal import Decimal
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from helpers import FIXED_DATE

import models
from engine_bank import BankEngine
from errors import BusinessError, ErrorCode
from enums import FlowBusinessKind, derive_flow_category


@pytest.fixture
def seed_data(db):
    """创建测试基础数据"""
    account = models.Account(id=1, name="测试账本", type="company", code="test", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
    db.add(account)

    bank_account = models.BankAccount(id=1, account_id=1, bank_name="测试银行", account_number="123456", balance_l4=Decimal("10000"))
    db.add(bank_account)

    db.flush()
    return {"account_id": 1, "bank_account_id": 1}


class TestNoColumnDefault:
    def test_bank_transaction_missing_category_rejected(self, db, seed_data):
        """flow_category_l2 无列默认值：直接构造缺分类被 NOT NULL 约束拒绝（#216）"""
        tx = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="inflow", amount_l1=Decimal("1000"),
            balance_after_l4=Decimal("11000"),
            transaction_date_l1=FIXED_DATE,
        )
        db.add(tx)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    def test_cash_flow_transaction_missing_category_rejected(self, db, seed_data):
        """CashFlowTransaction.flow_category_l2 同样无默认值（#216）"""
        tx = models.CashFlowTransaction(
            account_id=1, type="inflow", amount_l1=Decimal("1000"),
            transaction_date_l1=FIXED_DATE,
        )
        db.add(tx)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


class TestBankTransactionFlowCategory:
    @pytest.mark.parametrize(
        "transaction_type,amount,balance_after,category",
        [
            ("inflow", "1000", "11000", "operating"),
            ("outflow", "5000", "5000", "investing"),
            ("inflow", "50000", "60000", "financing"),
        ],
        ids=["operating", "investing", "financing"],
    )
    def test_flow_category_persists(self, db, seed_data, transaction_type, amount,
                                    balance_after, category):
        """BankTransaction.flow_category_l2 三类分类都能落库读回"""
        tx = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type=transaction_type, amount_l1=Decimal(amount),
            balance_after_l4=Decimal(balance_after),
            transaction_date_l1=FIXED_DATE,
            flow_category_l2=category,
        )
        db.add(tx)
        db.flush()
        assert tx.flow_category_l2 == category


class TestBankEngineDerivesCategory:
    """BankEngine.record_transaction 按 business_kind 派生分类（#216 唯一派生现场）"""

    def record(self, db, seed_data, business_kind=None, flow_category=None):
        return BankEngine(db, 1).record_transaction(
            bank_account_id=1,
            transaction_type="inflow",
            amount=Decimal("100"),
            transaction_date=FIXED_DATE,
            description="测试流水",
            business_kind=business_kind,
            flow_category=flow_category,
        )

    @pytest.mark.parametrize(
        "business_kind,expected_category",
        [
            (FlowBusinessKind.PAYMENT_RECEIPT, "operating"),
            (FlowBusinessKind.FIXED_ASSET_INTANGIBLE, "investing"),
            (FlowBusinessKind.BORROWING, "financing"),
            (FlowBusinessKind.PERSONAL_ADVANCE_REPAYMENT, "financing"),
            (FlowBusinessKind.PROJECT_COST, "operating"),
            (FlowBusinessKind.BANK_FEE_INTEREST, "operating"),
        ],
        ids=["payment_receipt", "fixed_asset_purchase", "borrowing",
             "personal_advance_repayment", "project_cost", "bank_fee_interest"],
    )
    def test_business_kind_derives_category(self, db, seed_data, business_kind, expected_category):
        """business_kind 唯一派生分类（#216 AC：固定资产/借款/还垫付不再恒为 operating）"""
        tx = self.record(db, seed_data, business_kind=business_kind)
        assert tx.flow_category_l2 == expected_category

    def test_business_kind_and_flow_category_both_missing_rejected(self, db, seed_data):
        """两者都不传：引擎拒绝写入，不静默兑默认"""
        with pytest.raises(BusinessError) as exc:
            self.record(db, seed_data)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR

    def test_business_kind_and_flow_category_both_given_rejected(self, db, seed_data):
        """两者同时传：互斥校验拒绝"""
        with pytest.raises(BusinessError) as exc:
            self.record(db, seed_data,
                        business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
                        flow_category="operating")
        assert exc.value.code == ErrorCode.VALIDATION_ERROR

    def test_unknown_business_kind_raises_truth_source_missing(self, db, seed_data):
        """未知业务事实：显式 TRUTH_SOURCE_FIELD_MISSING，不用相近分类顶替"""
        with pytest.raises(BusinessError) as exc:
            self.record(db, seed_data, business_kind="not_a_kind")
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING


class TestCashFlowStatementClassification:
    def test_operating_transactions_classified_correctly(self, db, seed_data):
        """经营活动流水正确分类"""
        from crud.finance import generate_cash_flow_statement

        tx1 = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="inflow", amount_l1=Decimal("1000"),
            balance_after_l4=Decimal("11000"),
            transaction_date_l1=datetime(2026, 1, 15),
            flow_category_l2="operating",
        )
        db.add(tx1)
        db.flush()

        result = generate_cash_flow_statement(db, 1, "2026-01-01", "2026-01-31")
        assert result["operating_activities"]["inflows"] == Decimal("1000.00")

    def test_investing_transactions_classified_correctly(self, db, seed_data):
        """投资活动流水正确分类"""
        from crud.finance import generate_cash_flow_statement

        tx = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="outflow", amount_l1=Decimal("5000"),
            balance_after_l4=Decimal("5000"),
            transaction_date_l1=datetime(2026, 1, 15),
            flow_category_l2="investing",
        )
        db.add(tx)
        db.flush()

        result = generate_cash_flow_statement(db, 1, "2026-01-01", "2026-01-31")
        assert result["investing_activities"]["outflows"] == Decimal("5000.00")
        assert result["operating_activities"]["outflows"] == Decimal("0.00")

    def test_financing_transactions_classified_correctly(self, db, seed_data):
        """筹资活动流水正确分类"""
        from crud.finance import generate_cash_flow_statement

        tx = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="inflow", amount_l1=Decimal("50000"),
            balance_after_l4=Decimal("60000"),
            transaction_date_l1=datetime(2026, 1, 15),
            flow_category_l2="financing",
        )
        db.add(tx)
        db.flush()

        result = generate_cash_flow_statement(db, 1, "2026-01-01", "2026-01-31")
        assert result["financing_activities"]["inflows"] == Decimal("50000.00")
        assert result["operating_activities"]["inflows"] == Decimal("0.00")

    def test_mixed_categories(self, db, seed_data):
        """混合分类正确"""
        from crud.finance import generate_cash_flow_statement

        tx1 = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="inflow", amount_l1=Decimal("1000"),
            balance_after_l4=Decimal("11000"),
            transaction_date_l1=datetime(2026, 1, 15),
            flow_category_l2="operating",
        )
        tx2 = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="outflow", amount_l1=Decimal("5000"),
            balance_after_l4=Decimal("6000"),
            transaction_date_l1=datetime(2026, 1, 20),
            flow_category_l2="investing",
        )
        tx3 = models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=1,
            transaction_type="inflow", amount_l1=Decimal("50000"),
            balance_after_l4=Decimal("56000"),
            transaction_date_l1=datetime(2026, 1, 25),
            flow_category_l2="financing",
        )
        db.add_all([tx1, tx2, tx3])
        db.flush()

        result = generate_cash_flow_statement(db, 1, "2026-01-01", "2026-01-31")
        assert result["operating_activities"]["inflows"] == Decimal("1000.00")
        assert result["investing_activities"]["outflows"] == Decimal("5000.00")
        assert result["financing_activities"]["inflows"] == Decimal("50000.00")
