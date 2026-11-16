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
    """锁含义：每档在自身边界上的判定结果由**生产判定点**给出，不是自写算术。"""

    @pytest.mark.parametrize("debit, credit, raises", [
        ("100.00", "100.00", False),
        ("100.01", "100.00", False),   # 差一分：仍在容差内
        ("100.02", "100.00", True),    # 差二分：超出一分，拒
        ("101.00", "100.00", True),
    ])
    def test_money_tolerance_decides_balance(self, db, debit, credit, raises):
        """一档：借贷平衡由 JournalEngine._validate 判定（生产点）。"""
        engine = JournalEngine(db)
        lines = [_line(debit, "0.00"), _line("0.00", credit)]
        if raises:
            with pytest.raises(AccountingError):
                engine._validate(lines, {"balance_check": True})
        else:
            engine._validate(lines, {"balance_check": True})

    @pytest.mark.parametrize("sql_val, matched", [
        ("1000.00", True),
        ("1000.01", True),
        ("1000.0199", True),
        ("1000.02", False),   # 严格小于：二分差即翻未匹配
        ("999.99", True),
    ])
    def test_reconcile_tolerance_decides_matched(self, db, sql_val, matched):
        """二档：报表对账 matched 由 ReportReconciliation 判定（生产点）。"""
        field = Field(key="net_profit", label="净利润",
                      source=LEDGER_PERIOD(["6001"]), visible=True)
        rec = ReportReconciliation(db=None, snapshot=_StubSnapshot(), report_type="income")
        rec._reconcile_field = lambda f, source_mode: (Decimal(sql_val), "", False, "")
        result = rec.reconcile([field], {"net_profit": Decimal("1000.00")})
        assert [(row.key, row.matched) for row in result.fields] == [("net_profit", matched)]

    def test_half_cent_decides_nonzero_amount(self):
        """三档：金额已按 Q2 落库，半分界只可能由消费方各留副本而漂移。

        边界值 0.005 在 2 位小数金额上取不到（`_q` 先量化到分），所以这里锁
        「唯一收敛点」本身：两个消费方必须引用同一常量对象，不得各写副本。
        """
        from commands.orders import _red_cascade
        from services import red_invoice

        assert red_invoice.HALF_CENT_THRESHOLD is HALF_CENT_THRESHOLD
        assert _red_cascade.HALF_CENT_THRESHOLD is HALF_CENT_THRESHOLD


class TestNamedPointsAliasTruthSource:
    """既有命名点必须再导出同一常量，不得各留副本。"""

    def test_runtime_checks_tolerance_is_money_tolerance(self):
        assert runtime_checks.TOLERANCE is MONEY_TOLERANCE

    def test_dsl_check_default_tolerance_is_money_tolerance(self):
        """报表模板里的 Check 必须引用真相源，不得自带 Decimal 字面量副本。

        `Check.tolerance` 是无默认值的必填字段，显式传参再断言自身是自证；
        真正要锁的是**模板定义**这一侧的取值来源。
        """
        from reports.definitions.balance_sheet import BALANCE_CHECKS

        assert BALANCE_CHECKS, "资产负债表未声明平衡校验"
        for check in BALANCE_CHECKS:
            assert check.tolerance is MONEY_TOLERANCE, check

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
        """差额未知时既不能判平也不能判必须修，必须保持 pending 且不编造差额。"""
        verdict = report_contract.classify_difference(None, scope="external")
        assert verdict["level"] == "pending"
        assert verdict["difference"] is None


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
