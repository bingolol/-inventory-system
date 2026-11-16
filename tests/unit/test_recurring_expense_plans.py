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
  9. 查询失败整体报错，不返回空清单冒充没有缺漏；
 10. 请求号与重试：同号且请求体逐字节相同返回原记录，同号换字节拒绝，不同号
     可建多计划；跨账套隔离，写入人/请求号/时间可追溯。
"""
import json
from datetime import datetime
from decimal import Decimal

import pytest

import models
from commands.month_end_pending import collect_pending_items
from commands.recurring_expense_commands import (
    create_plan,
    list_plan_gaps,
    mark_plan_period,
    request_body_fingerprint,
)
from models_finance import AccountMove
from tests.factories import ensure_default_account

PERIOD = "2026-06"


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db


def _body_bytes(payload: dict) -> bytes:
    """命令层用例里模拟客户端提交的 JSON 请求体原始字节。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                      default=str).encode("utf-8")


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
    return create_plan(db, 1, "user", **payload,
                       payload_fingerprint=request_body_fingerprint(_body_bytes(payload)))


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


class TestPlanRequestId:
    """⑩ 请求号与重试语义。

    载荷是客户端提交的请求体原始字节：同号且逐字节相同才返回首次记录，任何
    字节差异（空格、小数位、字段顺序）复用原号都拒绝。不做类别或金额去重，
    合法多计划靠不同请求号区分；唯一性按账本隔离。写入人、请求号、时间与
    载荷指纹用于回查首次登记。
    """

    REQ = "plan-water-2026-10-001"

    def _create(self, db, *, body_bytes=None, **kwargs):
        payload = {
            "category": "水电",
            "functional_category": "管理费用",
            "period_start": "2025-12",
            "period_end": "2026-10",
            "amount_kind": "estimated",
            "amount": Decimal("120"),
            "fact_source": "仅独立副本验收计划，不登记费用或付款",
            "request_id": self.REQ,
        }
        payload.update(kwargs)
        raw = _body_bytes(payload) if body_bytes is None else body_bytes
        fields = {key: value for key, value in payload.items() if key != "request_id"}
        return create_plan(db, 1, "chen", **fields,
                           request_id=payload["request_id"],
                           payload_fingerprint=request_body_fingerprint(raw))

    def test_first_write_then_replay_returns_original(self, db, ledger):
        """首次写入一条；重试返回原记录，不新增计划、不重复提醒、不动费用与凭证。"""
        first = self._create(db)
        db.commit()
        second = self._create(db)
        db.commit()

        rows = db.query(models.RecurringExpensePlan).all()
        assert len(rows) == 1, "重试不得新增计划"
        assert second["id"] == first["id"], "重试应返回首次创建的原记录"
        assert second["_idempotent"] is True
        assert second["idempotent_replay"] is True
        assert db.query(models.Expense).count() == 0, "计划重试不得产生费用"
        assert db.query(AccountMove).count() == 0, "计划重试不得产生凭证"
        assert list_plan_gaps(db, 1, "2026-10")["pending_count"] == 1, "不得出现重复提醒"

    def test_same_request_id_different_amount_rejected(self, db, ledger):
        """同请求号换金额：拒绝，且不得改写或追加原计划。"""
        from errors import BusinessError

        self._create(db)
        db.commit()
        with pytest.raises(BusinessError) as excinfo:
            self._create(db, amount=Decimal("999"))
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"

        rows = db.query(models.RecurringExpensePlan).all()
        assert len(rows) == 1
        assert rows[0].amount_l1 == Decimal("120.00"), "冲突不得改写原计划金额"

    def test_same_request_id_different_category_rejected(self, db, ledger):
        from errors import BusinessError

        self._create(db)
        db.commit()
        with pytest.raises(BusinessError) as excinfo:
            self._create(db, category="房租")
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert db.query(models.RecurringExpensePlan).count() == 1

    def test_conflict_is_rejected_before_payload_validation(self, db, ledger):
        """带号的非法载荷先按请求体字节判冲突，不会静默重放成一次成功写入。"""
        from errors import BusinessError

        self._create(db)
        db.commit()
        with pytest.raises(BusinessError) as excinfo:
            self._create(db, category="水电费")
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert db.query(models.RecurringExpensePlan).count() == 1

    def test_different_request_ids_keep_legitimate_multiple_plans(self, db, ledger):
        """同类别同金额不去重：不同请求号的两次登记是两条可区分的合法计划。"""
        first = self._create(db)
        second = self._create(db, request_id="plan-water-2026-10-002")
        db.commit()

        assert first["id"] != second["id"]
        assert db.query(models.RecurringExpensePlan).count() == 2
        assert list_plan_gaps(db, 1, "2026-10")["pending_count"] == 2

    def test_requests_without_id_are_not_deduplicated(self, db, ledger):
        """请求号选填：不带号的两次提交不算重试，不按类别/金额合并。"""
        a = self._create(db, request_id=None)
        b = self._create(db, request_id=None)
        db.commit()
        assert a["id"] != b["id"]
        assert db.query(models.RecurringExpensePlan).count() == 2

    def test_notation_and_whitespace_changes_are_rejected(self, db, ledger):
        """金额小数位、首尾空格、notes 缺省与否都是不同载荷，同号复用一律拒绝。"""
        from errors import BusinessError

        self._create(db)
        db.commit()
        variants = (
            {"amount": Decimal("120.00")},
            {"fact_source": "  仅独立副本验收计划，不登记费用或付款  "},
            {"category": " 水电 "},
            {"notes": "  "},
        )
        for changed in variants:
            with pytest.raises(BusinessError) as excinfo:
                self._create(db, **changed)
            assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert db.query(models.RecurringExpensePlan).count() == 1, "写法差异不得静默重放或新建"

    def test_field_order_and_json_whitespace_are_different_payloads(self, db, ledger):
        """业务字段完全相同但请求体字节不同，同样算换载荷，不得重放。"""
        from errors import BusinessError

        first_payload = {
            "category": "水电", "functional_category": "管理费用",
            "period_start": "2025-12", "period_end": "2026-10",
            "amount_kind": "estimated", "amount": Decimal("120"),
            "fact_source": "仅独立副本验收计划，不登记费用或付款",
            "request_id": self.REQ,
        }
        self._create(db)
        db.commit()
        reordered = dict(reversed(list(first_payload.items())))
        spaced = json.dumps(first_payload, ensure_ascii=False, indent=2,
                            default=str).encode("utf-8")
        for raw in (_body_bytes(reordered), spaced):
            with pytest.raises(BusinessError) as excinfo:
                self._create(db, body_bytes=raw)
            assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert db.query(models.RecurringExpensePlan).count() == 1

    def test_write_event_is_traceable(self, db, ledger):
        """写入人、请求号、时间与载荷指纹可回查；重放不覆盖首次写入事件。"""
        first = self._create(db)
        db.commit()
        row = db.query(models.RecurringExpensePlan).one()
        assert row.request_id == self.REQ
        assert row.created_by == "chen", "写入人来自正式命令的 operator，不留空"
        assert row.created_at is not None
        assert row.payload_fingerprint and len(row.payload_fingerprint) == 64

        created_at = row.created_at
        self._create(db)
        db.commit()
        db.expire_all()
        row = db.query(models.RecurringExpensePlan).one()
        assert row.id == first["id"]
        assert row.created_at == created_at, "重放不得覆盖首次写入时间"
        assert row.created_by == "chen", "重放不得覆盖首次写入人"

    def test_cross_account_isolation(self, db, ledger):
        """请求号唯一性按账本隔离：别的账套同号且请求体相同可各建一条，提示分开算。"""
        main_account = ensure_default_account(db, account_id=1)
        other_account = ensure_default_account(db, account_id=2, name="第二账本", code="test2")

        body = _body_bytes({
            "category": "水电", "functional_category": "管理费用",
            "period_start": "2025-12", "period_end": "2026-10",
            "amount_kind": "estimated", "amount": Decimal("120"),
            "fact_source": "仅独立副本验收计划，不登记费用或付款",
            "request_id": self.REQ,
        })
        first = self._create(db, body_bytes=body)
        db.commit()
        other = create_plan(
            db, other_account.id, "chen2",
            category="水电", functional_category="管理费用",
            period_start="2025-12", period_end="2026-10",
            amount_kind="estimated", amount=Decimal("120"),
            fact_source="仅独立副本验收计划，不登记费用或付款",
            request_id=self.REQ,
            payload_fingerprint=request_body_fingerprint(body),
        )
        db.commit()

        assert first["id"] != other["id"]
        assert db.query(models.RecurringExpensePlan).filter_by(account_id=main_account.id).count() == 1
        assert db.query(models.RecurringExpensePlan).filter_by(account_id=other_account.id).count() == 1
        assert list_plan_gaps(db, main_account.id, "2026-10")["pending_count"] == 1
        assert list_plan_gaps(db, other_account.id, "2026-10")["pending_count"] == 1
