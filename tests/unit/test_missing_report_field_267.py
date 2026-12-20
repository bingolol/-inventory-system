"""#267 读侧报表缺键不折 0：核对三态与 TRUTH_SOURCE_FIELD_MISSING。

复现基准（修复前）：
- balance_sheet_check 在报表生成器返回 {} 时报「资产负债表平衡」（valid=True）——假结论；
- income_tax._calc_accounting_caliber 在 is_data 缺 total_operating_expenses 时
  算出营业费用 -10.00 并写入 IncomeTaxReport.operating_expenses。

本文件成对钉死：缺键 → 报错/无法判定；字段齐 → 原结论逐条不变；
字段齐但金额真为 0 → 仍判平衡（0 是金额值不是空值）。
"""
from datetime import datetime
from decimal import Decimal

import pytest

from errors import BusinessError, ErrorCode
from routers import income_tax as income_tax_router
from services import accounting_checks as ac

FULL_BS = {
    "total_assets": Decimal("100.00"),
    "total_liabilities": Decimal("60.00"),
    "total_equity": Decimal("40.00"),
}
FULL_IS = {
    "revenue": Decimal("100.00"),
    "cost_of_goods_sold": Decimal("40.00"),
    "gross_profit": Decimal("60.00"),
    "total_operating_expenses": Decimal("20.00"),
    "operating_profit": Decimal("40.00"),
    "net_profit": Decimal("30.00"),
}
FULL_CF = {
    "operating_activities": {"net": Decimal("10.00")},
    "investing_activities": {"net": Decimal("-5.00")},
    "financing_activities": {"net": Decimal("2.00")},
    "net_cash_flow": Decimal("7.00"),
}
FULL_TAX_IS = {
    "revenue": Decimal("100.00"),
    "cost_of_goods_sold": Decimal("0.00"),
    "tax_surcharges": Decimal("10.00"),
    "total_operating_expenses": Decimal("30.00"),
    "gross_profit": Decimal("100.00"),
    "non_operating_income": Decimal("0.00"),
    "non_operating_expense": Decimal("0.00"),
    "gross_profit_total": Decimal("100.00"),
}


def _without(mapping: dict, *keys):
    return {k: v for k, v in mapping.items() if k not in keys}


# ---------- 资产负债表核对：三态 ----------

class TestBalanceSheetCheckThreeStates:
    def _check_with(self, monkeypatch, payload):
        monkeypatch.setattr(ac, "read_balance_sheet",
                            lambda *a, **kw: payload)
        return ac.balance_sheet_check(db=None, account_id=1, report_date="2026-09-30")

    def test_all_keys_missing_is_indeterminate_not_balanced(self, monkeypatch):
        """N1 复现钉：报表全字段缺失绝不能再报 valid=True。"""
        out = self._check_with(monkeypatch, {})
        assert out["valid"] is False
        assert out["missing_fields"] == ["total_assets", "total_liabilities", "total_equity"]
        assert "result" not in out
        # 缺口消息必须点名缺的是哪个字段（走 ERROR_REGISTRY 模板）
        assert any("total_assets" in text or "资产总计" in text for text in out["violations"])

    def test_single_key_missing_names_only_that_key(self, monkeypatch):
        out = self._check_with(monkeypatch, _without(FULL_BS, "total_equity"))
        assert out["valid"] is False
        assert out["missing_fields"] == ["total_equity"]

    def test_full_keys_balanced_result_unchanged(self, monkeypatch):
        out = self._check_with(monkeypatch, dict(FULL_BS))
        assert out["valid"] is True
        assert out["missing_fields"] == []
        assert out["result"] == {"total_assets": 100.0, "total_liabilities": 60.0,
                                 "total_equity": 40.0}

    def test_full_keys_real_zero_balances(self, monkeypatch):
        """要求 3：字段齐全但金额真的是 0，必须仍判平衡——不许把真 0 当缺失。"""
        zero_bs = {k: Decimal("0.00") for k in FULL_BS}
        out = self._check_with(monkeypatch, zero_bs)
        assert out["valid"] is True
        assert out["missing_fields"] == []
        assert out["result"] == {"total_assets": 0.0, "total_liabilities": 0.0,
                                 "total_equity": 0.0}

    def test_full_keys_imbalanced_is_violation_without_gap(self, monkeypatch):
        out = self._check_with(monkeypatch,
                               _without(FULL_BS, "total_equity") | {"total_equity": Decimal("30.00")})
        assert out["valid"] is False
        assert out["missing_fields"] == []
        assert any("资产负债表不平衡" in text for text in out["violations"])

    @pytest.mark.parametrize("assets, reported, expected", [
        ("100", "99", "-1"), ("120", "100.001", "20"),
    ])
    def test_reported_total_cannot_mask_an_imbalance(self, monkeypatch, assets, reported, expected):
        from services.report_reads import balance_difference
        data = dict(FULL_BS, total_assets=Decimal(assets),
                    total_liabilities_and_equity=Decimal(reported))
        assert balance_difference(data) == Decimal(expected)
        assert balance_difference({k: {"value": v} for k, v in data.items()}) == Decimal(expected)
        out = self._check_with(monkeypatch, data)
        assert out["valid"] is False
        assert out["identity"] == "self_evident"

    def test_null_equity_is_named_as_a_gap(self, monkeypatch):
        """键存在但值为空仍须点名缺口，不得给出平衡结论。"""
        out = self._check_with(monkeypatch, {**FULL_BS, "total_equity": None})
        assert out["valid"] is False
        assert out["missing_fields"] == ["total_equity"]
        assert out["violations"], out


# ---------- 利润表核对 ----------

class TestIncomeStatementCheck:
    def _check_with(self, monkeypatch, payload):
        monkeypatch.setattr(ac, "read_income_statement",
                            lambda *a, **kw: payload)
        return ac.income_statement_check(db=None, account_id=1,
                                         start_date="2026-01-01", end_date="2026-06-30")

    @pytest.mark.parametrize("payload, expected_missing", [
        pytest.param({}, [
            "revenue", "cost_of_goods_sold", "gross_profit",
            "total_operating_expenses", "operating_profit", "net_profit",
        ], id="全缺"),
        pytest.param(_without(FULL_IS, "total_operating_expenses"),
                     ["total_operating_expenses"], id="单缺"),
    ])
    def test_missing_keys_indeterminate(self, monkeypatch, payload, expected_missing):
        """利润表缺键 → 不可判定，并逐个点名缺哪个键。

        全缺与单缺走同一条 missing_report_field_errors 分支，
        两档都断 valid is False + 精确列表（单缺那档原来少了 valid 断言）。
        """
        out = self._check_with(monkeypatch, payload)
        assert out["valid"] is False
        assert out["missing_fields"] == expected_missing

    def test_full_consistent_equations_balanced(self, monkeypatch):
        out = self._check_with(monkeypatch, dict(FULL_IS))
        assert out["valid"] is True
        assert out["missing_fields"] == []

    def test_full_zero_values_balanced(self, monkeypatch):
        zero_is = {k: Decimal("0.00") for k in FULL_IS}
        out = self._check_with(monkeypatch, zero_is)
        assert out["valid"] is True

    def test_broken_equation_still_violation(self, monkeypatch):
        out = self._check_with(monkeypatch, {**FULL_IS, "gross_profit": Decimal("99.00")})
        assert out["valid"] is False
        assert out["missing_fields"] == []
        assert any("毛利计算错误" in text for text in out["violations"])


# ---------- 现金流量表核对 ----------

class TestCashFlowCheck:
    def _check_with(self, monkeypatch, payload):
        monkeypatch.setattr(ac, "read_cash_flow_statement",
                            lambda *a, **kw: payload)
        return ac.cash_flow_check(db=None, account_id=1,
                                  start_date="2026-01-01", end_date="2026-06-30")

    @pytest.mark.parametrize("payload, expected_missing", [
        pytest.param({}, [
            "operating_activities.net", "investing_activities.net",
            "financing_activities.net", "net_cash_flow",
        ], id="全缺"),
        pytest.param(_without(FULL_CF, "net_cash_flow"),
                     ["net_cash_flow"], id="单缺"),
    ])
    def test_missing_sections_indeterminate(self, monkeypatch, payload, expected_missing):
        """现金流量表缺节 → 不可判定，并逐个点名缺哪个键（理由同利润表那组）。"""
        out = self._check_with(monkeypatch, payload)
        assert out["valid"] is False
        assert out["missing_fields"] == expected_missing

    def test_full_equation_balanced(self, monkeypatch):
        out = self._check_with(monkeypatch, dict(FULL_CF))
        assert out["valid"] is True
        assert out["missing_fields"] == []

    def test_full_zero_values_balanced(self, monkeypatch):
        zero_cf = {
            "operating_activities": {"net": Decimal("0.00")},
            "investing_activities": {"net": Decimal("0.00")},
            "financing_activities": {"net": Decimal("0.00")},
            "net_cash_flow": Decimal("0.00"),
        }
        out = self._check_with(monkeypatch, zero_cf)
        assert out["valid"] is True


# ---------- 所得税口径：写申报字段必须先有点名报错 ----------

class TestIncomeTaxCaliberRaisesOnMissingKey:
    def _calc(self, monkeypatch, payload):
        monkeypatch.setattr(income_tax_router, "read_income_statement",
                            lambda *a, **kw: payload)
        return income_tax_router._calc_accounting_caliber(
            None, 1, datetime(2026, 1, 1), datetime(2027, 1, 1))

    @pytest.mark.parametrize("missing_key", [
        pytest.param("total_operating_expenses", id="缺营业费用"),
        pytest.param("revenue", id="缺收入"),
    ])
    def test_missing_key_raises_truth_source_error(self, monkeypatch, missing_key):
        """所得税口径缺键必须抛 TRUTH_SOURCE_FIELD_MISSING 并点名缺哪个键。

        N2 复现钉：缺 total_operating_expenses 时不得再算出 -10.00 写进申报。
        两档走同一 raise 点，都带 field_label，所以断言统一取并集。
        """
        payload = _without(FULL_TAX_IS, missing_key)
        with pytest.raises(BusinessError) as exc:
            self._calc(monkeypatch, payload)
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == missing_key
        assert exc.value.data["field_label"]

    def test_full_fields_values_unchanged(self, monkeypatch):
        out = self._calc(monkeypatch, dict(FULL_TAX_IS))
        assert out["revenue"] == Decimal("100.00")
        assert out["tax_surcharge"] == Decimal("10.00")
        # 营业费用 = 30.00 - 10.00 = 20.00（正数，费用与附加税口径分离）
        assert out["operating_expenses"] == Decimal("20.00")
        assert out["taxable_income"] == Decimal("100.00")

    def test_full_fields_real_zero_opex_keeps_caliber(self, monkeypatch):
        """字段齐、金额真 0：按原口径算（0 - 附加税），不是缺键路径。"""
        payload = {**FULL_TAX_IS, "total_operating_expenses": Decimal("0.00")}
        out = self._calc(monkeypatch, payload)
        assert out["operating_expenses"] == Decimal("-10.00")


@pytest.mark.parametrize("key", [
    "revenue", "cost_of_goods_sold", "tax_surcharges", "total_operating_expenses", "gross_profit_total",
])
@pytest.mark.parametrize("absent", [True, False])
def test_income_tax_consumers_reject_missing_or_null_base(db, monkeypatch, key, absent):
    from accounting_guide import tax_modules
    from crud.finance.tax_declarations import generate_income_tax_prepayment
    from services import report_statements
    from tests.factories import ensure_default_account

    account = ensure_default_account(db)
    data = dict(FULL_TAX_IS)
    if absent:
        del data[key]
    else:
        data[key] = None
    for module in (tax_modules, income_tax_router, report_statements):
        monkeypatch.setattr(module, "read_income_statement", lambda *a, **kw: data)
    args = db, account.id, datetime(2026, 1, 1), datetime(2026, 4, 1)
    for call in (lambda: income_tax_router._calc_accounting_caliber(*args),
                 lambda: generate_income_tax_prepayment(db, account.id, 2026, 1),
                 lambda: tax_modules.build_module_income_tax(*args, None)):
        with pytest.raises(BusinessError) as exc:
            call()
        assert exc.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
        assert exc.value.data["field"] == key
