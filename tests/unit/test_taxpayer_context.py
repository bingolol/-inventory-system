"""身份 → 增值税申报期频率唯一映射（policy.taxpayer_context）的钉测。

审查 M7：mcp_server/tools.py 红冲检查曾直读 Account.taxpayer_type_l3 决定
申报期按季还是按月，现收敛到 vat_declaration_period_of；此处逐值钉住
收敛前行为（small_scale→季，general/small_micro/缺账本→月），防止漂移。
"""
from datetime import date

from policy.taxpayer_context import vat_declaration_period_of


class _FakeAccount:
    """只需暴露 taxpayer_type_l3 列值的最小替身。"""

    def __init__(self, taxpayer_type_l3):
        self.taxpayer_type_l3 = taxpayer_type_l3


def test_small_scale_maps_to_quarter():
    assert vat_declaration_period_of(_FakeAccount("small_scale"), date(2026, 6, 15)) == "2026-Q2"
    assert vat_declaration_period_of(_FakeAccount("small_scale"), date(2026, 1, 1)) == "2026-Q1"


def test_general_maps_to_month():
    assert vat_declaration_period_of(_FakeAccount("general"), date(2026, 6, 15)) == "2026-06"


def test_small_micro_maps_to_month():
    # small_micro 是所得税优惠资格，不改变增值税申报节奏（收敛前 == 判定即走月）。
    assert vat_declaration_period_of(_FakeAccount("small_micro"), date(2026, 6, 15)) == "2026-06"


def test_missing_account_keeps_legacy_month_fallback():
    # 收敛前 `if acc and ...` 在账本缺失时走按月分支，行为必须原样保留。
    assert vat_declaration_period_of(None, date(2026, 6, 15)) == "2026-06"


def test_missing_type_value_keeps_legacy_month_fallback():
    assert vat_declaration_period_of(_FakeAccount(None), date(2026, 6, 15)) == "2026-06"


def test_quarter_boundary_dates():
    assert vat_declaration_period_of(_FakeAccount("small_scale"), date(2026, 3, 31)) == "2026-Q1"
    assert vat_declaration_period_of(_FakeAccount("small_scale"), date(2026, 4, 1)) == "2026-Q2"
