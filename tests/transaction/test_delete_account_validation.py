"""删除账本校验回归测试

验证：validate_empty_account_retirement 检查所有关联表（含银行/资产/收付款）
"""
import pytest
from crud.base import validate_empty_account_retirement
from errors import BusinessError
from models import (
    Account, BankAccount, Payment, FixedAsset, IntangibleAsset
)
from decimal import Decimal
from datetime import datetime


class TestDeleteAccountValidation:
    """删除账本校验"""

    def test_delete_empty_account_passes(self, db):
        """空账本校验通过，验证自身不物理删除"""
        # 创建一个空账本
        account = Account(name="测试空账本", type="company", code="test_empty", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        validate_empty_account_retirement(db, account)
        assert db.get(Account, account.id) is account

    def test_account_with_bank_account_blocked(self, db):
        """有银行账户的账本 → 删除失败"""
        account = Account(name="测试有银行账本", type="company", code="test_bank", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        bank_account = BankAccount(
            account_id=account.id,
            bank_name="测试银行",
            account_number="123456",
            balance_l4=Decimal("1000"),
        )
        db.add(bank_account)
        db.flush()

        with pytest.raises(BusinessError) as exc_info:
            validate_empty_account_retirement(db, account)
        assert "银行账户" in exc_info.value.data.get("label", "")

    def test_account_with_payment_blocked(self, db):
        """有付款记录的账本 → 删除失败，且报出的就是「付款记录」这一项。

        不建银行账户：`Payment.bank_account_id` 可空（私户垫付等场景），
        建了银行账户会让 checks 里的 BankAccount 先命中，「付款记录」分支永远测不到。
        """
        account = Account(name="测试有付款账本", type="company", code="test_payment", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        payment = Payment(
            account_id=account.id,
            payment_type="expense",
            settled_entity_type="expense",
            settled_entity_id=1,
            amount_l1=Decimal("100"),
            payment_method="private_advance",
            payment_date_l1=datetime.now(),
            bank_account_id=None,
            withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()

        with pytest.raises(BusinessError) as exc_info:
            validate_empty_account_retirement(db, account)
        assert exc_info.value.data.get("label") == "付款记录", exc_info.value.data

    def test_account_with_fixed_asset_blocked(self, db):
        """有固定资产的账本 → 删除失败"""
        account = Account(name="测试有资产账本", type="company", code="test_asset", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        fixed_asset = FixedAsset(
            account_id=account.id,
            asset_code="FA-001",
            name="测试资产",
            original_value_l1=Decimal("10000"),
            useful_life_l3=60,
            start_date_l1=datetime.now().date(),
        )
        db.add(fixed_asset)
        db.flush()

        with pytest.raises(BusinessError) as exc_info:
            validate_empty_account_retirement(db, account)
        assert "固定资产" in exc_info.value.data.get("label", "")

    def test_account_with_intangible_asset_blocked(self, db):
        """有无形资产的账本 → 删除失败"""
        account = Account(name="测试有无形资产账本", type="company", code="test_intangible", taxpayer_type_l3='small_scale', urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        intangible_asset = IntangibleAsset(
            account_id=account.id,
            asset_code="IA-001",
            name="测试软件",
            original_value_l1=Decimal("5000"),
            useful_life_l3=36,
            start_date_l1=datetime.now().date(),
        )
        db.add(intangible_asset)
        db.flush()

        with pytest.raises(BusinessError) as exc_info:
            validate_empty_account_retirement(db, account)
        assert "无形资产" in exc_info.value.data.get("label", "")
