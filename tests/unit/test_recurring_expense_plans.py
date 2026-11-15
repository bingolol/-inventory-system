"""周期费用计划（第二批）命令层测试。

判据（对应方向文档第二批判据）：
  1. 登记计划不产生费用/凭证/流水（只写计划表）；
  2. 金额性质与金额自洽：unknown 必须留空、不填 0；confirmed/estimated 必须有正金额；
  3. 有计划才提示漏录，没有计划不猜；
  4. 计划生效区间按计划自己判断，不按当前配置追溯；
  5. 已落实（本属期已有同类别费用）不提示；
  6. 用户显式判定"不适用/确认未发生"后不再提示，且不等于金额 0；
  7. 估计金额不变成实付：计划金额不进费用单、不进凭证；
  8. 已月结属期照常提示，补录被 CreateExpense 期间锁拦住；
  9. 查询失败整体报错，不返回空清单冒充没有缺漏。
"""
from datetime import datetime
from decimal import Decimal

import pytest

import models
from commands.month_end_pending import collect_pending_items
from commands.recurring_expense_commands import (
    create_plan,
    list_plan_gaps,
    mark_plan_period,
)
from models_finance import AccountMove
from tests.factories import ensure_default_account

PERIOD = "2026-06"


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db


def _plan(db, **kwargs):
    payload = {
        "category": "房租",
        "functional_category": "管理费用",
        "period_start": "2026-01",
        "period_end": None,
        "amount_kind": "confirmed",
        "amount": Decimal("1300.00"),
        "fact_source": "bigboss 2026-01-05 口述：房租每月 1300 元，房东固定",
    }
    payload.update(kwargs)
    return create_plan(db, 1, "user", **payload)


class TestPlanCreation:
    def test_plan_creates_no_expense_or_voucher(self, db, ledger):
        """①登记计划只写计划表：费用、凭证、流水都不新增。"""
        moves_before = db.query(AccountMove).count()
        expenses_before = db.query(models.Expense).count()

        row = _plan(db)
        db.commit()

        assert db.query(models.Expense).count() == expenses_before, "计划不得自动生成费用"
        assert db.query(AccountMove).count() == moves_before, "计划不得生成凭证"
        assert row["amount"] == 1300.0
        assert row["amount_kind"] == "confirmed"

    def test_unknown_amount_must_stay_empty(self, db, ledger):
        """②金额未知必须留空：填 0 被拒（0 是金额值不是'不知道'）。"""
        from errors import BusinessError

        with pytest.raises(BusinessError) as excinfo:
            _plan(db, amount_kind="unknown", amount=Decimal("0"))
        assert "金额未知时不得填金额" in str(excinfo.value) or excinfo.value.code.value == "VALIDATION_ERROR"

        ok = _plan(db, category="水电", amount_kind="unknown", amount=None)
        assert ok["amount"] is None

    def test_estimated_plan_keeps_amount_but_is_not_paid(self, db, ledger):
        """⑦估计金额只用于提示，不变成费用单金额。"""
        row = _plan(db, category="水电", amount_kind="estimated",
                    amount=Decimal("120.00"))
        db.commit()

        assert row["amount"] == 120.0
        assert row["amount_kind"] == "estimated"
        assert db.query(models.Expense).count() == 0

        gaps = list_plan_gaps(db, 1, PERIOD)
        item = next(i for i in gaps["items"] if i["plan_id"] == row["id"])
        assert "不是实付" in item["impact"]

    def test_fact_source_required(self, db, ledger):
        from errors import BusinessError

        with pytest.raises(BusinessError) as excinfo:
            _plan(db, fact_source="   ")
        assert excinfo.value.code.value == "TRUTH_SOURCE_FIELD_MISSING"


class TestPlanGaps:
    def test_no_plan_no_hint(self, db, ledger):
        """③没有计划就不猜：清单为空，且不报错。"""
        gaps = list_plan_gaps(db, 1, PERIOD)
        assert gaps["items"] == []
        assert gaps["pending_count"] == 0
        assert "没有计划就不猜" in gaps["coverage_note"]

    def test_plan_without_expense_reports_gap(self, db, ledger):
        row = _plan(db)
        db.commit()

        gaps = list_plan_gaps(db, 1, PERIOD)
        item = next(i for i in gaps["items"] if i["plan_id"] == row["id"])
        assert item["state"] == "pending"
        assert item["amount"] == 1300.0
        assert item["route"] == "/expenses"
        assert gaps["pending_count"] == 1

    def test_plan_period_range_not_retroactive(self, db, ledger):
        """④生效区间按计划自己判断：开始前的属期不提示，结束后的也不提示。"""
        row = _plan(db, period_start="2026-06", period_end="2026-08")
        db.commit()

        assert not [i for i in list_plan_gaps(db, 1, "2026-05")["items"]
                    if i["plan_id"] == row["id"]]
        assert [i for i in list_plan_gaps(db, 1, "2026-06")["items"]
                if i["plan_id"] == row["id"]]
        assert [i for i in list_plan_gaps(db, 1, "2026-08")["items"]
                if i["plan_id"] == row["id"]]
        assert not [i for i in list_plan_gaps(db, 1, "2026-09")["items"]
                    if i["plan_id"] == row["id"]]

    def test_existing_expense_satisfies_plan(self, db, ledger):
        """⑤本属期已有同类别费用 → 已落实，不再提示漏录。"""
        row = _plan(db)
        db.add(models.Expense(
            account_id=1, category="房租", functional_category="管理费用",
            amount_l1=Decimal("1300.00"),
            expense_date_l1=datetime(2026, 6, 5),
            payment_method="company", payment_status="unpaid",
            description="6月房租"))
        db.commit()

        item = next(i for i in list_plan_gaps(db, 1, PERIOD)["items"]
                    if i["plan_id"] == row["id"])
        assert item["state"] == "expense_linked"
        assert item["expense_id"] is not None
        assert "不缺漏" in item["impact"]

    def test_expense_amount_mismatch_still_counts_as_present(self, db, ledger):
        """金额不等也算发生：不能因为金额不同就当没录。"""
        row = _plan(db)
        db.add(models.Expense(
            account_id=1, category="房租", functional_category="管理费用",
            amount_l1=Decimal("1500.00"),
            expense_date_l1=datetime(2026, 6, 5),
            payment_method="company", payment_status="unpaid",
            description="6月房租涨价"))
        db.commit()

        item = next(i for i in list_plan_gaps(db, 1, PERIOD)["items"]
                    if i["plan_id"] == row["id"])
        assert item["state"] == "expense_linked"

    def test_reversed_expense_does_not_satisfy(self, db, ledger):
        row = _plan(db)
        db.add(models.Expense(
            account_id=1, category="房租", functional_category="管理费用",
            amount_l1=Decimal("1300.00"),
            expense_date_l1=datetime(2026, 6, 5),
            payment_method="company", payment_status="unpaid",
            description="6月房租", is_reversed=True))
        db.commit()

        item = next(i for i in list_plan_gaps(db, 1, PERIOD)["items"]
                    if i["plan_id"] == row["id"])
        assert item["state"] == "pending", "已冲红的费用不算落实"


class TestPeriodMarks:
    def test_not_applicable_stops_hint(self, db, ledger):
        """⑥用户判定"本月不适用"后不再提示，且这不是金额 0。"""
        row = _plan(db)
        db.commit()

        mark_plan_period(db, 1, "user", plan_id=row["id"], period=PERIOD,
                         state="not_applicable", notes="本月房屋免租")
        db.commit()

        item = next(i for i in list_plan_gaps(db, 1, PERIOD)["items"]
                    if i["plan_id"] == row["id"])
        assert item["state"] == "not_applicable"
        assert item["amount"] == 1300.0, "计划金额不变，不是被改成 0"
        assert list_plan_gaps(db, 1, PERIOD)["pending_count"] == 0

    def test_missing_mark_is_explicit_not_zero(self, db, ledger):
        row = _plan(db)
        db.commit()

        mark_plan_period(db, 1, "user", plan_id=row["id"], period=PERIOD,
                         state="missing", notes="本月房东免收，确实没发生")
        db.commit()

        item = next(i for i in list_plan_gaps(db, 1, PERIOD)["items"]
                    if i["plan_id"] == row["id"])
        assert item["state"] == "missing"
        assert item["amount"] == 1300.0
        assert "不是金额 0" in item["impact"]

    def test_mark_outside_plan_range_rejected(self, db, ledger):
        from errors import BusinessError

        row = _plan(db, period_start="2026-06", period_end="2026-06")
        db.commit()
        with pytest.raises(BusinessError):
            mark_plan_period(db, 1, "user", plan_id=row["id"], period="2026-09",
                             state="not_applicable")

    def test_mark_is_idempotent_per_period(self, db, ledger):
        row = _plan(db)
        db.commit()
        mark_plan_period(db, 1, "user", plan_id=row["id"], period=PERIOD,
                         state="not_applicable")
        mark_plan_period(db, 1, "user", plan_id=row["id"], period=PERIOD,
                         state="missing")
        db.commit()

        rows = db.query(models.RecurringExpensePlanPeriod).filter_by(
            plan_id=row["id"], period=PERIOD).all()
        assert len(rows) == 1, "同一计划同一属期只保留一条判定"
        assert rows[0].state == "missing"


class TestPendingIntegration:
    def test_gap_appears_in_month_end_pending(self, db, ledger):
        row = _plan(db)
        db.commit()

        pending = collect_pending_items(db, 1, PERIOD,
                                        {"state": "no_accounts", "items": []})

        items = [i for i in pending["items"]
                 if i["source_type"] == "recurring_expense_gap"]
        assert len(items) == 1
        assert items[0]["amount"] == 1300.0
        assert items[0]["period"] == PERIOD
        assert items[0]["detail"]["plan_id"] == row["id"]

    def test_no_plan_no_pending_item(self, db, ledger):
        pending = collect_pending_items(db, 1, PERIOD,
                                        {"state": "no_accounts", "items": []})
        assert not [i for i in pending["items"]
                    if i["source_type"] == "recurring_expense_gap"]

    def test_query_failure_raises_not_empty(self, db, ledger, monkeypatch):
        import commands.month_end_pending as pending_mod
        from errors import BusinessError

        def boom(*args, **kwargs):
            raise BusinessError(code=pending_mod.ErrorCode.TODO_QUERY_FAILED,
                                data={"details": "模拟计划读取失败"})

        monkeypatch.setattr(pending_mod, "_recurring_gaps", boom)
        with pytest.raises(BusinessError):
            collect_pending_items(db, 1, PERIOD,
                                  {"state": "no_accounts", "items": []})
