"""对账取数判据 —— 下划线开头的报表中间字段必须带真值进对账（#219）

起因：巧游全量回放把三笔进项票按公司采购入账，形成 2202 贷方 202.05。资产负债表
可见字段 accounts_payable 的引擎值与独立 SQL 值都是 202.05（报表本身没错），
但对账项 `_ap_credit_part` 恒报「引擎=0 / SQL=202.05」。原因是取数用
`k.startswith("_")` 剔元字段，把报表定义声明出来的中间字段一起剔掉了，
reconcile 侧再按缺键回 0 参与比对 —— 前缀抄近路，不是判据。

现在的判据：在报表定义里声明过 `Field(key)` 的就是报表字段，一律带真值进对账；
没声明过的键才是接口自己附加的元字段（如 _reconciliation），不参与比对。
"""
from decimal import Decimal

import pytest

from reports.dsl import Field, LEDGER_CREDIT
from reports.reconcile import ReportReconciliation, values_for_reconcile
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.income_statement import INCOME_STATEMENT
from helpers import field

# 巧游回放 as-of 2026-06-30 的 2202 贷方合计：27.88 + 41.98 + 132.19
AP_CREDIT = 202.05


class _StubSnapshot:
    _ledger = None
    _account_id = 1
    _bs_cutoff = None
    _period_start = None
    _period_end = None


def _ap_field():
    return Field(key="_ap_credit_part", label="应付账款贷方部分",
                 source=LEDGER_CREDIT(["2202"]), visible=False)


def _reconcile(fields, engine_values, sql_value):
    rec = ReportReconciliation(db=None, snapshot=_StubSnapshot(), report_type="balance_sheet")
    rec._reconcile_field = lambda f, source_mode: (Decimal(str(sql_value)), "", False, "")
    return rec.reconcile(fields, engine_values).to_dict()


class TestInternalFieldParticipates:
    """正向：声明过的内部字段进对账项，引擎值取真值而不是恒 0。"""

    def test_declared_internal_field_keeps_its_value(self):
        values = values_for_reconcile({"_ap_credit_part": AP_CREDIT}, [_ap_field()])
        assert values == {"_ap_credit_part": AP_CREDIT}

    def test_internal_field_matches_instead_of_reporting_zero(self):
        fields = [_ap_field()]
        result = _reconcile(fields, values_for_reconcile({"_ap_credit_part": AP_CREDIT}, fields), AP_CREDIT)
        row = result["fields"][0]
        assert (row["key"], row["engine_value"], row["sql_value"]) == (
            "_ap_credit_part", AP_CREDIT, AP_CREDIT)
        assert row["matched"] is True
        assert result["summary"]["mismatched"] == 0

    def test_dropping_the_key_flips_it_red(self):
        """判据被绕过时必红：漏掉内部字段，比对就退回 0 vs 202.05。"""
        result = _reconcile([_ap_field()], {}, AP_CREDIT)
        row = result["fields"][0]
        assert row["engine_value"] == 0.0
        assert row["matched"] is False
        assert result["summary"]["mismatched"] == 1


class TestMetaFieldsStillExcluded:
    """反向：接口附加的元字段不能被当成数值项参与比对。"""

    def test_meta_keys_are_not_extracted(self):
        result = {
            "_ap_credit_part": AP_CREDIT,
            "_reconciliation": {"summary": {"all_matched": True}},
            "_balanced_note": "文字元字段",
        }
        values = values_for_reconcile(result, [_ap_field()])
        assert set(values) == {"_ap_credit_part"}

    def test_meta_field_does_not_become_a_reconciled_row(self):
        """元字段混进对账会造出假差异；内部字段只出 1 行对账项。"""
        fields = [_ap_field()]
        values = values_for_reconcile(
            {"_ap_credit_part": AP_CREDIT, "_reconciliation": {"summary": {}}}, fields)
        assert "_reconciliation" not in values
        assert _reconcile(fields, values, AP_CREDIT)["summary"]["total"] == 1


def test_balance_sheet_declares_underscore_intermediate_fields():
    """前提锁：资产负债表确实声明了下划线中间字段，下面的结构锁才有约束力。"""
    internal = [f.key for f in BALANCE_SHEET if f.key.startswith("_") and f.label is not None]
    assert "_ap_credit_part" in internal


@pytest.mark.parametrize("definition", [BALANCE_SHEET, INCOME_STATEMENT],
                         ids=["balance_sheet", "income_statement"])
class TestExtractionMatchesDeclaration:
    """结构锁：对账取数的字段集合必须等于报表定义声明的字段集合。

    把判据改回按前缀（或按名字加白名单）剔键，这里立刻红。
    """

    def test_every_declared_field_is_extracted(self, definition):
        declared = [f.key for f in definition]
        result = {k: 1.0 for k in declared}
        result["_reconciliation"] = {"summary": {}}
        assert set(values_for_reconcile(result, definition)) == set(declared)

    def test_undeclared_key_is_rejected(self, definition):
        declared = [f.key for f in definition]
        result = {k: 1.0 for k in declared}
        result["_new_meta_field"] = 123.0
        values = values_for_reconcile(result, definition)
        assert "_new_meta_field" not in values
        assert set(values) == set(declared)
