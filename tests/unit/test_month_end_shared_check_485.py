"""#485 月结共用核对：单元判据。

判据：
1. 放行条件启用阻断后，已证实账务错误（漏冲、重复入账、对象错配、无法解释的
   内部差异）与关键事实缺失/读取失败全部为强制阻断项，不再标「只报告」；
2. 观察期仍不显示全量通过（不把本次已核范围相符说成全账无误）；
3. 月结预览与报表页共用同一份业务核对；预览的 can_close 与阻断项包含放行阻断
   并写明原因；
4. 月结执行在计提、结转前重新读取当前数据执行同一核对，有阻断项即拒绝且不
   进入后续计提/结转；
5. 默认观察模式（不传 enforce）保持只报告语义，不影响 #484 观察期展示。
"""
from datetime import date

import pytest
from test_support import command_session as command_fixtures

import commands.month_end as month_end_mod
import commands.month_end_precheck as precheck_mod
import commands.reconciliation_observations as business_mod
from commands.month_end_preview import preview_month_close
from commands.base import dispatch
from commands.month_end import MonthEndClose
from services.reconciliation_business import business_check_view
from errors import BusinessError, ErrorCode
from services.observation_period import (
    CONDITION_DUPLICATE_ENTRY,
    CONDITION_MISSED_REVERSAL,
    evaluate_release_conditions,
)
from tests.factories import ensure_default_account
from tests.unit.test_observation_period_484 import _bank, _item, _result


db = command_fixtures.signed_db


def _confirmed_business(*items):
    return business_check_view(_result(list(items)))


class TestEnforcedReleaseConditions:
    def test_启用阻断_已证实错误全部强制阻断且不再标只报告(self):
        business = _confirmed_business(
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"),
            _item("order_voucher_amount", root_cause="order_voucher_amount_mismatch",
                  expected_value="113.00", actual_value="226.00",
                  difference_amount="113.00"),
        )

        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"), enforce=True)

        assert release["ready"] is False
        assert release["would_block_month_end"] is True
        assert release["blocking_enabled"] is True
        assert release["report_only"] is False
        assert release["blockers"]
        assert release["enforced_blockers"] == release["blockers"]
        assert all(blocker["enforced"] is True for blocker in release["blockers"])
        conditions = {blocker["condition"] for blocker in release["blockers"]}
        assert conditions == {CONDITION_MISSED_REVERSAL, CONDITION_DUPLICATE_ENTRY}
        assert "月结" in release["summary_note"]
        assert "阻断" in release["summary_note"]
        # 观察期仍不宣称全量通过
        assert "试运行" in release["note"]
        assert "不显示全量通过" in release["note"]

    def test_启用阻断_清洁样例放行且不宣称全量通过(self):
        release = evaluate_release_conditions(
            business=business_check_view(_result([])),
            bank=_bank("not_started"), enforce=True)

        assert release["ready"] is True
        assert release["blockers"] == []
        assert release["blocking_enabled"] is True
        assert release["report_only"] is False
        assert "不显示全量通过" in release["summary_note"]
        assert "不显示全量通过" in release["note"]

    def test_默认观察模式保持只报告(self):
        business = _confirmed_business(
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"))

        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"))

        assert release["blocking_enabled"] is False
        assert release["report_only"] is True
        assert release["blockers"][0]["enforced"] is False
        assert release["enforced_blockers"] == []


class TestPreviewSharedCheck:
    def test_预览共用业务核对_放行阻断拦下并写明原因(self, db, monkeypatch):
        ensure_default_account(db, account_id=1)
        fake = _confirmed_business(
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"))
        monkeypatch.setattr(precheck_mod, "build_business_check", lambda *a, **k: fake)

        result = preview_month_close(db, 1, "2026-06")

        assert result["can_close"] is False
        missed = [
            blocker for blocker in result["blockers"]
            if blocker.get("condition") == CONDITION_MISSED_REVERSAL
        ]
        assert len(missed) == 1, result["blockers"]
        blocker = missed[0]
        assert blocker["enforced"] is True
        assert blocker["code"] == "OBSERVATION_BLOCKED"
        assert "已证实漏冲" in blocker["message"]
        assert "收款 #1" in blocker["message"]
        assert blocker["source"] == "services.observation_period.evaluate_release_conditions"

        # 报表页/月结预览/助手读同一份：放行条件已启用阻断，月结行暂不能结账
        reconciliation = result["reconciliation"]
        assert reconciliation["release_conditions"]["blocking_enabled"] is True
        assert reconciliation["release_conditions"]["ready"] is False
        month_end_row = next(
            row for row in reconciliation["checks"] if row["key"] == "month_end")
        assert month_end_row["state"] == "blocked"
        assert month_end_row["state_label"] == "暂不能结账"
        assert month_end_row["can_close"] is False
        assert "已证实漏冲" in month_end_row["note"]
        assert "收款 #1" in month_end_row["note"]

    def test_预览干净账态可结账且不重复计算业务核对(self, db, monkeypatch):
        ensure_default_account(db, account_id=1)
        calls = []
        fake = business_check_view(_result([]))

        def fake_build(*args, **kwargs):
            calls.append(kwargs.get("period"))
            return fake

        monkeypatch.setattr(precheck_mod, "build_business_check", fake_build)

        result = preview_month_close(db, 1, "2026-06")

        assert calls == ["2026-06"]
        assert result["can_close"] is True
        assert result["blockers"] == []
        assert result["reconciliation"]["release_conditions"]["blocking_enabled"] is True
        assert result["reconciliation"]["release_conditions"]["ready"] is True


class TestExecutionGate:
    def test_执行前共用放行核对_有已证实差异拒绝并写明原因(self, db, monkeypatch):
        ensure_default_account(db, account_id=1)
        fake = _confirmed_business(
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"))
        monkeypatch.setattr(business_mod, "build_business_check", lambda *a, **k: fake)

        def must_not_accrue(*args, **kwargs):
            raise AssertionError("放行核对未通过时不得进入计提/结转")

        # Pre-check must reject before the actual parent can dispatch any
        # posting/period child, even if there are no assets to depreciate.
        from commands.month_end import MonthEndCloseHandler
        monkeypatch.setattr(MonthEndCloseHandler, "handle", must_not_accrue)

        cmd = MonthEndClose(account_id=1, operator="user", period="2026-06",
                            require_confirm=False)
        with pytest.raises(BusinessError) as exc_info:
            dispatch(cmd, db)

        error = exc_info.value
        assert error.code == ErrorCode.VALIDATION_ERROR
        assert "已证实漏冲" in error.data["details"]
        assert "收款 #1" in error.data["details"]
        assert error.data["period"] == "2026-06"
        assert error.data["stage"] == "pre_check"
        assert error.data["blockers"][0]["condition"] == CONDITION_MISSED_REVERSAL

    def test_提交前复核失败前缀与阶段(self, db, monkeypatch):
        ensure_default_account(db, account_id=1)
        fake = _confirmed_business(
            _item("receipt_voucher", root_cause="receipt_voucher_active_after_reversal"))
        monkeypatch.setattr(business_mod, "build_business_check", lambda *a, **k: fake)

        with pytest.raises(BusinessError) as exc_info:
            month_end_mod.assert_month_end_releasable(
                db, 1, "2026-06", stage="pre_commit")

        error = exc_info.value
        assert error.code == ErrorCode.VALIDATION_ERROR
        assert error.data["stage"] == "pre_commit"
        assert "提交前复核失败" in error.data["details"]
        assert "已证实漏冲" in error.data["details"]

    def test_放行核对业务核对取属期末日与属期(self, db, monkeypatch):
        ensure_default_account(db, account_id=1)
        seen = {}
        fake = business_check_view(_result([]))

        def fake_build(db_, account_id, as_of_date=None, *, period=None):
            seen["account_id"] = account_id
            seen["as_of_date"] = as_of_date
            seen["period"] = period
            return fake

        monkeypatch.setattr(business_mod, "build_business_check", fake_build)

        result = month_end_mod.evaluate_month_end_release(db, 1, "2026-06")

        assert seen == {
            "account_id": 1,
            "as_of_date": date(2026, 6, 30),
            "period": "2026-06",
        }
        assert result["blockers"] == []
        assert result["release_conditions"]["ready"] is True
