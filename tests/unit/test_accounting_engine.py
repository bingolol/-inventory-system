"""AccountingEngine 测试 - TDD 循环

Behavior 1: 发票金额自动计算（含税→不含税+税额）
Behavior 2: 发票金额平衡校验
Behavior 3: 固定资产折旧-年限平均法
Behavior 4: 固定资产折旧-双倍余额递减法
Behavior 5: 固定资产折旧-年数总和法

增值税/企业所得税计算已迁移至 policy_engine，
对应测试见 tests/unit/test_policy_engine.py。
"""

import sys
import os
import pytest
from decimal import Decimal
from datetime import datetime, date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

from accounting_engine import AccountingEngine, InvoiceAmounts, AccountingError, AccountingErrorCode


@pytest.fixture
def engine():
    return AccountingEngine()


# ═══════════════════════════════════════════════════════════
# Behavior 1: 发票金额自动计算（Critical）
# ═══════════════════════════════════════════════════════════
# calculate_invoice_amounts — BR-27: no longer derives tax
# Tax is external input. Function returns values as-is.
# ═══════════════════════════════════════════════════════════

def test_calculate_invoice_amounts_passthrough(engine):
    """BR-27: tax is external input, no longer derived. Passthrough only."""
    result = engine.calculate_invoice_amounts(
        amount_with_tax=Decimal('11300'),
        tax_rate=Decimal('0.13')
    )
    assert result.amount_with_tax == Decimal('11300')
    assert result.tax_amount == Decimal('0')  # not derived
    assert result.amount_without_tax == Decimal('11300')  # passthrough


# ═══════════════════════════════════════════════════════════
# Behavior 2: 发票金额平衡校验（Critical）
# ═══════════════════════════════════════════════════════════

def test_validate_invoice_amounts_balanced(engine):
    """平衡的情况：10000 + 1300 = 11300 → 通过"""
    # 不应抛出异常
    engine.validate_invoice_amounts(
        amount_without_tax=Decimal('10000.00'),
        tax_amount=Decimal('1300.00'),
        amount_with_tax=Decimal('11300.00')
    )


def test_validate_invoice_amounts_unbalanced(engine):
    """不平衡的情况：10000 + 1300 = 11400 → 抛出异常"""
    with pytest.raises(AccountingError) as exc_info:
        engine.validate_invoice_amounts(
            amount_without_tax=Decimal('10000.00'),
            tax_amount=Decimal('1300.00'),
            amount_with_tax=Decimal('11400.00')
        )
    assert exc_info.value.code == AccountingErrorCode.INVOICE_AMOUNTS_NOT_BALANCED
    assert "STOP_RETRYING" in exc_info.value.ai_instruction


# ═══════════════════════════════════════════════════════════
# Behavior 3: 固定资产折旧-年限平均法（High）
# ═══════════════════════════════════════════════════════════

def test_depreciation_straight_line_basic(engine):
    """年限平均法：原值10000，残值率5%，寿命60个月，已用12个月"""
    result = engine.calculate_depreciation_straight_line(
        original_value=Decimal('10000'),
        salvage_rate=Decimal('0.05'),
        useful_life=60,
        months_used=12
    )
    # 月折旧 = 10000 * (1 - 0.05) / 60 = 158.33
    # 累计折旧 = 158.33 * 12 = 1899.96
    assert result.monthly_depreciation == Decimal('158.33')
    assert result.accumulated_depreciation == Decimal('1899.96')
    assert result.net_value == Decimal('8100.04')


def test_depreciation_straight_line_full_life(engine):
    """年限平均法：已用时间超过使用寿命，折旧到残值"""
    result = engine.calculate_depreciation_straight_line(
        original_value=Decimal('10000'),
        salvage_rate=Decimal('0.05'),
        useful_life=60,
        months_used=72  # 超过60个月
    )
    # 累计折旧 = 158.33 * 60 = 9499.80
    assert result.accumulated_depreciation == Decimal('9499.80')
    assert result.net_value == Decimal('500.20')


def test_depreciation_straight_line_zero_life(engine):
    """年限平均法：使用寿命为0 → 抛出异常"""
    with pytest.raises(AccountingError) as exc_info:
        engine.calculate_depreciation_straight_line(
            original_value=Decimal('10000'),
            salvage_rate=Decimal('0.05'),
            useful_life=0,
            months_used=12
        )
    assert exc_info.value.code == AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO


# ═══════════════════════════════════════════════════════════
# Behavior 4: 固定资产折旧-双倍余额递减法（High）
# ═══════════════════════════════════════════════════════════

def test_depreciation_double_declining_basic(engine):
    """双倍余额递减法：原值10000，寿命60个月，已用12个月"""
    result = engine.calculate_depreciation_double_declining(
        original_value=Decimal('10000'),
        useful_life=60,
        months_used=12
    )
    # 月折旧率 = 2 / 60 = 0.0333
    # 逐月递减，第11个月(0-indexed)折旧 = close to 229.57
    assert result.monthly_depreciation == Decimal('229.57')
    assert result.accumulated_depreciation == Decimal('3342.34')
    assert result.net_value == Decimal('6657.66')


def test_depreciation_double_declining_zero_life(engine):
    """双倍余额递减法：使用寿命为0 → 抛出异常"""
    with pytest.raises(AccountingError) as exc_info:
        engine.calculate_depreciation_double_declining(
            original_value=Decimal('10000'),
            useful_life=0,
            months_used=12
        )
    assert exc_info.value.code == AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO


# ═══════════════════════════════════════════════════════════
# Behavior 5: 固定资产折旧-年数总和法（High）
# ═══════════════════════════════════════════════════════════

def test_depreciation_sum_of_years_basic(engine):
    """年数总和法：原值10000，残值率5%，寿命5年(60月)，已用12个月"""
    result = engine.calculate_depreciation_sum_of_years(
        original_value=Decimal('10000'),
        salvage_rate=Decimal('0.05'),
        useful_life=60,
        months_used=12
    )
    # 应计折旧总额 = 10000 * (1 - 0.05) = 9500
    # 年数总和 = 5 * 6 / 2 = 15（使用年数，非月数）
    # 第1年(月0~11): 剩余年数 5~4.08, 末月折旧≈215.51
    assert result.monthly_depreciation == Decimal('215.51')
    assert result.accumulated_depreciation == Decimal('2876.39')
    assert result.net_value == Decimal('7123.61')


def test_depreciation_sum_of_years_zero_life(engine):
    """年数总和法：使用寿命为0 → 抛出异常"""
    with pytest.raises(AccountingError) as exc_info:
        engine.calculate_depreciation_sum_of_years(
            original_value=Decimal('10000'),
            salvage_rate=Decimal('0.05'),
            useful_life=0,
            months_used=12
        )
    assert exc_info.value.code == AccountingErrorCode.DEPRECIATION_USEFUL_LIFE_ZERO


