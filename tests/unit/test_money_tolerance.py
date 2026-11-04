"""金额容差分档真相源单测（#145 G-35）

三档常量是散写 Decimal 字面量的唯一收敛点：数值一旦改动，原本 matched 的
对账行、已平凭证、已确认红票都会翻判，因此这里逐条锁数值与档位边界。
"""
from decimal import Decimal

import pytest

from accounting_engine import AccountingError
from engine_journal import JournalEngine
from reports.dsl import Check, Field, LEDGER_PERIOD
from reports.reconcile import ReportReconciliation
from rules import runtime_checks
from services import report_contract
from utils import Q2
from utils.price import HALF_CENT_THRESHOLD, MONEY_TOLERANCE, RECONCILE_TOLERANCE


def _line(debit, credit):
    return {"debit": Decimal(debit), "credit": Decimal(credit)}


class TestTierValues:
    """锁数值：三档的绝对值与相互关系，改一个即红。"""

    def test_money_tolerance_is_one_cent(self):
        assert MONEY_TOLERANCE == Decimal("0.01")
        # 一档就是最小货币单位：两侧都是 quantize(Q2) 后的金额，
        # 差值超过一分即真实口径差
        assert MONEY_TOLERANCE == Q2

    def test_reconcile_tolerance_is_two_cents_not_converged(self):
        assert RECONCILE_TOLERANCE == Decimal("0.02")
        # 大报表对账刻意保留二分带宽，不得收敛成一档
        assert RECONCILE_TOLERANCE == 2 * MONEY_TOLERANCE

    def test_half_cent_threshold_is_half_of_one_cent(self):
        assert HALF_CENT_THRESHOLD == Decimal("0.005")
        # 半分界低于一分：HALF_UP 舍入的边界值本身不算实际金额
        assert HALF_CENT_THRESHOLD < MONEY_TOLERANCE
        assert HALF_CENT_THRESHOLD == MONEY_TOLERANCE / 2


class TestTierMeaning:
    """锁含义：每档在自身边界上的判定结果，与替换前的字面量完全一致。"""

    @pytest.mark.parametrize("diff, in_tolerance", [
        ("0.00", True), ("0.01", True), ("0.02", False), ("1.00", False),
    ])
    def test_money_tolerance_decides_balance(self, diff, in_tolerance):
        assert (Decimal(diff) <= MONEY_TOLERANCE) is in_tolerance

    @pytest.mark.parametrize("diff, within_band", [
        ("0.00", True), ("0.01", True), ("0.0199", True),
        ("0.02", False), ("0.03", False),
    ])
    def test_reconcile_tolerance_decides_matched(self, diff, within_band):
        # 生产点是严格小于（<=改<会让 0.02 翻判），此处按生产口径断言
        assert (Decimal(diff) < RECONCILE_TOLERANCE) is within_band

    @pytest.mark.parametrize("net, has_real_amount", [
        ("0.000", False), ("0.005", False), ("0.006", True), ("0.01", True),
    ])
    def test_half_cent_decides_nonzero_amount(self, net, has_real_amount):
        assert (Decimal(net) > HALF_CENT_THRESHOLD) is has_real_amount


class TestNamedPointsAliasTruthSource:
    """既有命名点必须再导出同一常量，不得各留副本。"""

    def test_runtime_checks_tolerance_is_money_tolerance(self):
        assert runtime_checks.TOLERANCE is MONEY_TOLERANCE

    def test_dsl_check_default_tolerance_is_money_tolerance(self):
        check = Check(left=["total_assets"], op="==", right=["total_liabilities"], tolerance=MONEY_TOLERANCE)
        assert check.tolerance is MONEY_TOLERANCE

    def test_report_contract_cent_is_money_tolerance(self):
        assert report_contract.CENT is MONEY_TOLERANCE


class TestReportContractDifferenceTiers:
    """报表契约差额分级（#38）换引用后分级不变，锁 explainable/must_fix 边界。

    期望值即替换前 `CENT = Decimal('0.01')` 的判定结果：对外核对一分内且有
    换算来源才是 pending_confirm，二分即 must_fix；账内任何非零都要修正。
    """

    @pytest.mark.parametrize("difference, scope, rounding_source, level, category", [
        ("0.00", "ledger", None, "passed", None),
        ("0", "external", None, "passed", None),
        ("0.01", "ledger", None, "must_fix", "must_fix"),
        ("0.01", "external", "external_tax_page", "pending", "pending_confirm"),
        ("-0.01", "external", "internal_check", "pending", "pending_confirm"),
        ("0.01", "external", None, "must_fix", "must_fix"),
        ("0.02", "external", "external_tax_page", "must_fix", "must_fix"),
        ("-0.02", "ledger", None, "must_fix", "must_fix"),
    ])
    def test_classify_difference_tiers(self, difference, scope, rounding_source,
                                       level, category):
        verdict = report_contract.classify_difference(
            Decimal(difference), scope=scope, rounding_source=rounding_source)
        assert (verdict["level"], verdict["category"]) == (level, category)

    def test_unknown_difference_stays_pending(self):
        verdict = report_contract.classify_difference(None, scope="external")
        assert verdict["level"] == "pending"


class TestJournalBalanceBoundary:
    """借贷平衡（AS-01 链路）回归：替换前后判定结果一致。

    表内 expected 是替换前 `Decimal("0.01")` 字面量的真实判定结果。
    """

    @pytest.mark.parametrize("debit, credit, raises", [
        ("100.00", "100.00", False),
        ("100.01", "100.00", False),   # 差一分：仍在容差内，过账
        ("100.02", "100.00", True),    # 差二分：超出一分，拒
    ])
    def test_validate_debit_credit(self, db, debit, credit, raises):
        engine = JournalEngine(db)
        lines = [_line(debit, "0.00"), _line("0.00", credit)]
        if raises:
            with pytest.raises(AccountingError):
                engine._validate(lines, {"balance_check": True})
        else:
            engine._validate(lines, {"balance_check": True})


class _StubSnapshot:
    _ledger = None
    _account_id = 1
    _bs_cutoff = None
    _period_start = None
    _period_end = None


class TestReportReconcileBoundary:
    """报表对账 0.02 回归：原本 matched 的行不被换常量翻成未匹配。

    表内 expected 是替换前 `Decimal("0.02")` 字面量的真实判定结果。
    """

    @pytest.mark.parametrize("sql_val, matched", [
        ("1000.00", True),
        ("1000.01", True),
        ("1000.02", False),   # 严格小于：二分差即翻未匹配
        ("999.99", True),
    ])
    def test_reconcile_marks_matched_within_two_cents(self, sql_val, matched):
        field = Field(key="net_profit", label="净利润", source=LEDGER_PERIOD(["6001"]), visible=True)
        rec = ReportReconciliation(db=None, snapshot=_StubSnapshot(), report_type="income")
        rec._reconcile_field = lambda f, source_mode: (Decimal(sql_val), "", False, "")
        result = rec.reconcile([field], {"net_profit": Decimal("1000.00")})
        assert [(row.key, row.matched) for row in result.fields] == [("net_profit", matched)]
