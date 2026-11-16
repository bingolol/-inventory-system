"""身份 → 增值税申报期频率唯一映射（policy.taxpayer_context）的钉测。

审查 M7：mcp_server/tools.py 红冲检查曾直读 Account.taxpayer_type_l3 决定
申报期按季还是按月，现收敛到 vat_declaration_period_of；此处逐值钉住
收敛前行为（small_scale→季，general/small_micro/缺账本→月），防止漂移。
"""
from datetime import date

import pytest

from policy.taxpayer_context import vat_declaration_period_of


class _FakeAccount:
    """只需暴露 taxpayer_type_l3 列值的最小替身。"""

    def __init__(self, taxpayer_type_l3):
        self.taxpayer_type_l3 = taxpayer_type_l3


@pytest.mark.parametrize("account, day, expected, note", [
    pytest.param(_FakeAccount("small_scale"), date(2026, 6, 15), "2026-Q2",
                 "小规模按季", id="small_scale_quarter_mid"),
    pytest.param(_FakeAccount("small_scale"), date(2026, 1, 1), "2026-Q1",
                 "小规模按季（季首）", id="small_scale_quarter_start"),
    pytest.param(_FakeAccount("small_scale"), date(2026, 3, 31), "2026-Q1",
                 "季末仍归本季", id="quarter_end_boundary"),
    pytest.param(_FakeAccount("small_scale"), date(2026, 4, 1), "2026-Q2",
                 "季初归下一季", id="quarter_start_boundary"),
    pytest.param(_FakeAccount("general"), date(2026, 6, 15), "2026-06",
                 "一般纳税人按月", id="general_month"),
    pytest.param(_FakeAccount("small_micro"), date(2026, 6, 15), "2026-06",
                 "small_micro 是所得税优惠资格，不改变增值税申报节奏",
                 id="small_micro_month"),
    pytest.param(None, date(2026, 6, 15), "2026-06",
                 "账本缺失走按月兜底（if acc and ... 的第一段短路）",
                 id="no_account_fallback"),
    pytest.param(_FakeAccount(None), date(2026, 6, 15), "2026-06",
                 "类型缺值走按月兜底（同一条件的第二段短路）",
                 id="missing_type_fallback"),
])
def test_vat_declaration_period_of(account, day, expected, note):
    """增值税申报属期：身份决定按季还是按月，两种缺值都兜底到按月。

    最后两行是 `if acc and acc.taxpayer_type_l3` 的两个短路分支，
    结果相同但走的是不同分支，所以两行都必须在表内。
    """
    assert vat_declaration_period_of(account, day) == expected, note
