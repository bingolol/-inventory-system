"""#153 数值口径与业务默认值的命名真相源。"""
from decimal import Decimal

import models
from accounting_engine import DOUBLE_DECLINING_FACTOR, MONTHS_PER_YEAR
from policy.defaults import DEFAULT_SALVAGE_RATE, DEFAULT_SURCHARGE_HALVED_L3
from utils.price import MONEY_QUANT, TAX_RATE_QUANT, WAN_YUAN_QUANT


def test_money_quant_is_six_places():
    assert MONEY_QUANT == Decimal("0.000001")


def test_tax_rate_quant_is_four_places():
    assert TAX_RATE_QUANT == Decimal("0.0001")


def test_wan_yuan_quant_is_one_yuan_in_ten_thousand():
    assert WAN_YUAN_QUANT == Decimal("0.0001")
    assert WAN_YUAN_QUANT is not TAX_RATE_QUANT


def test_double_declining_factor():
    assert DOUBLE_DECLINING_FACTOR == Decimal("2")


def test_months_per_year():
    assert MONTHS_PER_YEAR == Decimal("12")


def test_default_salvage_rate():
    assert DEFAULT_SALVAGE_RATE == Decimal("0.05")


def test_default_surcharge_halved_is_off():
    assert DEFAULT_SURCHARGE_HALVED_L3 is False


def test_model_columns_use_policy_defaults():
    assert models.FixedAsset.__table__.c.salvage_rate_l3.default.arg == DEFAULT_SALVAGE_RATE
    assert models.Account.__table__.c.surcharge_halved_l3.default.arg is DEFAULT_SURCHARGE_HALVED_L3
