"""TaxCheckEngine 单元测试 — 6 项账表核对（报告 C4 场景④）

覆盖:
  1. 空账本 + 全零申报 → all_passed=True
  2. 申报与账面不一致 → mismatch + warning
  3. 缺失申报数据 → no_data + warning
"""
from decimal import Decimal

import pytest

from models_finance import Ledger
from engine_tax_check import TaxCheckEngine
from tests.factories import ensure_default_account


ZERO_DECLARED = {
    # #329 默认账本为小规模：销项核对基数只含专票，手工对照值用新键 output_vat_special
    "sales": 0, "output_vat_special": 0, "input_vat": 0,
    "unpaid_vat": 0, "income_tax": 0,
    "vat_payable_l1": 0, "surcharge": 0, "gross_profit": 0,
}


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db.query(Ledger).filter(Ledger.code == "test").one()


def _check(result, name):
    return next(c for c in result["checks"] if c["name"] == name)


class TestTaxCheckEngine:
    def test_empty_books_all_zero_declared_passes(self, db, ledger):
        result = TaxCheckEngine(db, 1).execute("2026-06", declared=ZERO_DECLARED)

        assert result["all_passed"] is True
        assert result["warnings"] == []
        # 账面侧全部为 0（小规模按季取数，空发票汇总亦为 0）
        assert _check(result, "销售额")["book"] == 0.0

    def test_mismatch_reports_diff_and_warning(self, db, ledger):
        declared = dict(ZERO_DECLARED, sales=100)
        result = TaxCheckEngine(db, 1).execute("2026-06", declared=declared)

        assert result["all_passed"] is False
        c = _check(result, "销售额")
        assert c["status"] == "mismatch"
        assert c["diff"] == 100.0
        assert any("销售额" in w for w in result["warnings"])

    def test_missing_declared_data_marks_no_data(self, db, ledger):
        declared = {k: v for k, v in ZERO_DECLARED.items() if k != "sales"}
        result = TaxCheckEngine(db, 1).execute("2026-06", declared=declared)

        c = _check(result, "销售额")
        assert c["status"] == "no_data"
        assert c["passed"] is False
        assert any("缺失申报数据" in w for w in result["warnings"])

    def test_zero_diff_within_tolerance_passes(self, db, ledger):
        """diff ≤ 0.01 视为通过（四舍五入容差）"""
        declared = dict(ZERO_DECLARED, output_vat_special=0.005)
        result = TaxCheckEngine(db, 1).execute("2026-06", declared=declared)

        assert _check(result, "销项税额")["passed"] is True
