"""周期费用跨期补记关联（#341）命令层测试。

判据（对应规格 §六）：
  1. 批量关联 happy path（多期）：每期一行 state=expense_linked，分摊金额、
     请求号、载荷指纹、操作人可回查，缺口按原属期闭环；
  2. 整单有效分摊加本次金额必须与费用单总额精确相等：小于（1199）和大于（1201）两个方向都拒，
     报错列出两侧合计；
  3. 类别不符、跨账本、冲红费用、不覆盖属期、期内重复、空 items、暂停计划都显式拒绝；
  4. 已关联他单拒（列期号）；同单重复关联拒（提示重放或先撤销）；
  5. 幂等：同号同载荷返回首次结果且不覆盖首次写入人；同号换载荷
     EXPENSE_PLAN_REQUEST_ID_CONFLICT；金额量化口径与写入一致（重试不误判冲突）；
  6. 撤销：cancelled_* 留痕，原费用单/金额/请求号保留；gaps 回 pending；
     撤销后该期真有同期费用单 → 自动检测 linked(auto)；撤销后重关联清 cancelled_*；
  7. not_applicable / missing 旧判定被关联覆盖；反向改判（mark 到未落实两态）
     清残留关联列；
  8. DB CheckConstraint 两分支直接插行验证（未落实两态不得带关联痕迹，
     已落实必须带费用单与分摊金额）；
  9. gaps 新字段：voucher（id/name/date，同账唯一已过账的费用原凭证，非冲红）、
     amount（显式关联=该期分摊金额）、link_source（explicit/auto）、
     cancellable（只有 explicit 带）、pending 影响文案指向关联入口。
"""
import json
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

import models
from enums import AccountMoveState, EntityType
from commands.recurring_expense_commands import (
    link_plan_expense,
    list_plan_gaps,
    mark_plan_period,
    request_body_fingerprint,
    unlink_plan_period,
)
from errors import BusinessError
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.general_ledger_identity import get_existing_ledger_id
from test_support.auth import TEST_ADMIN_USERNAME
from tests.factories import ensure_default_account

# 计划覆盖 2025-12 ~ 2026-09 十个月，每期分摊 120，合计 1200
PERIODS = ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04",
           "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"]
PERIOD = "2026-06"
REQ = "link-water-crossperiod-001"
FP = "a" * 64


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    return db


def _body_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                      default=str).encode("utf-8")


def _plan(db, **kwargs):
    payload = {
        "category": "水电",
        "functional_category": "管理费用",
        "period_start": "2025-12",
        "period_end": "2026-09",
        "amount_kind": "estimated",
        "amount": Decimal("120"),
        "fact_source": "bigboss 2026-11-17：水电每月约 120 元（跨期补记验收）",
    }
    payload.update(kwargs)
    return create_plan_with_fp(db, payload)


def create_plan_with_fp(db, payload):
    from commands.recurring_expense_commands import create_plan
    fields = {key: value for key, value in payload.items() if key != "request_id"}
    return create_plan(db, 1, "user", **fields,
                       request_id=payload.get("request_id"),
                       payload_fingerprint=request_body_fingerprint(
                           _body_bytes(payload)))


def _expense(db, *, amount=Decimal("1200.00"), category="水电", account_id=1,
             expense_date=datetime(2026, 11, 17), is_reversed=False):
    row = models.Expense(
        account_id=account_id, category=category,
        functional_category="管理费用", amount_l1=amount,
        expense_date_l1=expense_date, payment_method="company",
        payment_status="unpaid", description="跨期补记 2025-12~2026-09 水电",
        is_reversed=is_reversed)
    db.add(row)
    db.flush()
    return row


def _items(periods=PERIODS, amount=Decimal("120.00")):
    return [{"period": p, "amount": amount} for p in periods]


def _link(db, expense_id, plan_id, *, items=None, request_id=REQ,
          payload_fingerprint=FP, operator="chen", **overrides):
    return link_plan_expense(
        db, 1, operator, plan_id=plan_id, expense_id=expense_id,
        items=_items() if items is None else items,
        request_id=request_id, payload_fingerprint=payload_fingerprint,
        **overrides)


def _rows(db, plan_id):
    return (db.query(models.RecurringExpensePlanPeriod)
            .filter_by(plan_id=plan_id).order_by(
                models.RecurringExpensePlanPeriod.period).all())


def _gap_item(db, plan_id, period=PERIOD):
    gaps = list_plan_gaps(db, 1, period)
    return next(i for i in gaps["items"] if i["plan_id"] == plan_id)


class TestLinkHappyPath:
    def test_batch_link_writes_rows_and_closes_gaps(self, db, ledger):
        """①批量关联多期：每期一行，金额/请求号/指纹/操作人可回查，缺口闭环。"""
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        result = _link(db, expense.id, plan["id"])
        db.commit()

        assert result["plan_id"] == plan["id"]
        assert result["expense_id"] == expense.id
        assert [item["period"] for item in result["items"]] == PERIODS
        assert all(item["amount"] == 120.0 for item in result["items"])
        assert result["request_id"] == REQ
        assert result["decided_by"] == "chen"

        rows = _rows(db, plan["id"])
        assert len(rows) == 10, "每期一行，不新增重复行"
        assert all(row.state == "expense_linked" for row in rows)
        assert all(row.expense_id == expense.id for row in rows)
        assert all(row.amount_l1 == Decimal("120.00") for row in rows)
        assert all(row.decided_by == "chen" for row in rows)
        assert all(row.request_id == REQ for row in rows)
        assert all(row.payload_fingerprint == FP for row in rows)
        assert all(row.cancelled_by is None and row.cancelled_at is None
                   for row in rows)

        item = _gap_item(db, plan["id"])
        assert item["state"] == "expense_linked"
        assert item["expense_id"] == expense.id
        assert list_plan_gaps(db, 1, PERIOD)["pending_count"] == 0

    def test_not_applicable_and_missing_are_overwritten(self, db, ledger):
        """⑦not_applicable / missing 旧判定被显式关联覆盖改写。"""
        plan = _plan(db)
        expense = _expense(db)
        mark_plan_period(db, 1, "user", plan_id=plan["id"], period="2026-01",
                         state="not_applicable", notes="当时还没租")
        mark_plan_period(db, 1, "user", plan_id=plan["id"], period="2026-02",
                         state="missing", notes="本月确实没发生")
        db.commit()

        _link(db, expense.id, plan["id"])
        db.commit()

        rows = {row.period: row for row in _rows(db, plan["id"])}
        assert rows["2026-01"].state == "expense_linked"
        assert rows["2026-01"].expense_id == expense.id
        assert rows["2026-02"].state == "expense_linked"
        assert rows["2026-02"].expense_id == expense.id
        assert len(rows) == 10, "改判覆盖原行，不新增"

    def test_relink_after_unlink_clears_cancelled(self, db, ledger):
        """⑥撤销后重关联：清掉 cancelled_*，重新按显式关联回显。

        整单核对：单期费用单（120）撤单重联，金额与费用单总额一致。
        """
        plan = _plan(db)
        expense = _expense(db, amount=Decimal("120.00"))
        _link(db, expense.id, plan["id"], items=_items([PERIOD]))
        unlink_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD,
                           notes="关联错了")
        db.commit()

        result = _link(db, expense.id, plan["id"],
                       items=_items([PERIOD]), request_id="link-relink-002",
                       payload_fingerprint="b" * 64)
        db.commit()

        assert "already_cancelled" not in result
        row = next(r for r in _rows(db, plan["id"]) if r.period == PERIOD)
        assert row.state == "expense_linked"
        assert row.cancelled_by is None and row.cancelled_at is None
        assert row.expense_id == expense.id
        assert row.request_id == "link-relink-002"
        assert _gap_item(db, plan["id"])["link_source"] == "explicit"

    def test_explicit_amount_is_alloc_amount_not_plan_amount(self, db, ledger):
        """⑨显式关联回显该期分摊金额，不用计划金额顶替。"""
        plan = _plan(db, amount=Decimal("200"))
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        item = _gap_item(db, plan["id"])
        assert item["amount"] == 120.0, "回显分摊金额，不是计划金额 200"


class TestLinkValidation:
    def test_sum_less_than_expense_total_rejected(self, db, ledger):
        """②Σ<总额拒：报错列出两侧合计。"""
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        items = _items(PERIODS[:9], Decimal("120.00")) + [
            {"period": "2026-09", "amount": Decimal("119.00")}]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=items)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "1199.00" in str(excinfo.value), "报错列分摊合计"
        assert "1200.00" in str(excinfo.value), "报错列费用单总额"
        assert _rows(db, plan["id"]) == [], "被拒不得落任何行"

    def test_sum_more_than_expense_total_rejected(self, db, ledger):
        """②Σ>总额同样拒：等号核对不是单边不等号。"""
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        items = _items(PERIODS[:9], Decimal("120.00")) + [
            {"period": "2026-09", "amount": Decimal("121.00")}]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=items)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "1201.00" in str(excinfo.value)
        assert _rows(db, plan["id"]) == []

    def test_category_mismatch_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db, category="房租")
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"])
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "类别" in str(excinfo.value)

    def test_cross_account_expense_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db, account_id=2)
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"])
        assert excinfo.value.code.value == "EXPENSE_NOT_FOUND", \
            "别的账本的费用单按不存在处理"

    def test_reversed_expense_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db, is_reversed=True)
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"])
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "冲红" in str(excinfo.value)

    def test_period_not_covered_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        items = _items(PERIODS[:9]) + [{"period": "2026-10",
                                        "amount": Decimal("120.00")}]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=items)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "2026-10" in str(excinfo.value), "报错点出越界属期"

    def test_duplicate_period_in_items_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        items = _items(PERIODS[:9]) + [{"period": "2026-06",
                                        "amount": Decimal("120.00")}]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=items)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "多次" in str(excinfo.value)

    def test_empty_items_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=[])
        assert excinfo.value.code.value == "VALIDATION_ERROR"

    def test_amount_must_be_positive_number(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        db.commit()

        for bad in (Decimal("0"), Decimal("-5"), "abc", None):
            items = _items(PERIODS[:9]) + [{"period": "2026-09", "amount": bad}]
            with pytest.raises(BusinessError) as excinfo:
                _link(db, expense.id, plan["id"], items=items)
            assert excinfo.value.code.value == "VALIDATION_ERROR"

    def test_inactive_plan_rejected(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        plan_row = db.query(models.RecurringExpensePlan).get(plan["id"])
        plan_row.is_active = False
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"])
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "暂停" in str(excinfo.value)

    def test_missing_plan_rejected(self, db, ledger):
        expense = _expense(db)
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, 999)
        assert excinfo.value.code.value == "ORDER_NOT_FOUND"


class TestLinkConflicts:
    def test_linked_to_other_expense_rejected_lists_periods(self, db, ledger):
        """④目标期已关联他单且未撤销：拒并列出期号，原关联不动。"""
        plan = _plan(db)
        expense_a = _expense(db)
        expense_b = _expense(db, amount=Decimal("1500.00"),
                             expense_date=datetime(2026, 11, 18))
        _link(db, expense_a.id, plan["id"])
        db.commit()

        items = _items(PERIODS[:5], Decimal("200.00")) + [
            {"period": p, "amount": Decimal("100.00")} for p in PERIODS[5:]]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense_b.id, plan["id"], items=items,
                  request_id="link-other-002", payload_fingerprint="c" * 64)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "2026-01" in str(excinfo.value), "报错列期号"
        rows = _rows(db, plan["id"])
        assert all(row.expense_id == expense_a.id for row in rows), \
            "被拒的关联不得改写原关联"

    def test_same_expense_relink_rejected_with_hint(self, db, ledger):
        """④同费用单重复关联（新请求号）：拒并提示重放或先撤销。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], request_id="link-same-002",
                  payload_fingerprint="d" * 64)
        assert excinfo.value.code.value == "VALIDATION_ERROR"
        assert "复用原请求号" in str(excinfo.value) or "撤销" in str(excinfo.value)

    def test_replay_returns_first_result_without_rewrite(self, db, ledger):
        """⑤同号同载荷重放返回首次结果：不新增行、不覆盖首次写入人。"""
        plan = _plan(db)
        expense = _expense(db)
        first = _link(db, expense.id, plan["id"], operator="chen")
        db.commit()

        second = _link(db, expense.id, plan["id"], operator="someone-else")
        db.commit()

        assert second["idempotent_replay"] is True
        assert second["_idempotent"] is True
        assert second["decided_by"] == "chen", "重放返回首次结果，不覆盖写入人"
        assert second["plan_id"] == first["plan_id"]
        assert second["expense_id"] == first["expense_id"]
        assert second["items"] == first["items"]
        rows = _rows(db, plan["id"])
        assert len(rows) == 10
        assert all(row.decided_by == "chen" for row in rows), "重放不得改写属期行"

    def test_replay_amount_quantization_matches_write_rounding(self, db, ledger):
        """⑤重试金额量化口径与写入一致：120.025 按 HALF_UP 写入 120.03，
        重试同值必须重放，不因量化口径漂移误判冲突。"""
        plan = _plan(db)
        expense = _expense(db, amount=Decimal("1200.03"))
        items = _items(PERIODS[:9], Decimal("120.00")) + [
            {"period": "2026-09", "amount": Decimal("120.025")}]
        _link(db, expense.id, plan["id"], items=items)
        db.commit()

        replay = _link(db, expense.id, plan["id"], items=items)
        assert replay["idempotent_replay"] is True

    def test_conflict_same_request_different_items(self, db, ledger):
        """⑤同号换载荷（金额分布不同）：EXPENSE_PLAN_REQUEST_ID_CONFLICT。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        items = _items(PERIODS[:9], Decimal("119.90")) + [
            {"period": "2026-09", "amount": Decimal("121.10")}]
        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], items=items)
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert _rows(db, plan["id"])[0].amount_l1 == Decimal("120.00"), \
            "冲突不得改写原行"

    def test_conflict_same_request_different_expense(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        other = _expense(db, amount=Decimal("1200.00"),
                         expense_date=datetime(2026, 11, 18))
        _link(db, expense.id, plan["id"])
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, other.id, plan["id"])
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"

    def test_conflict_same_request_different_fingerprint(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            _link(db, expense.id, plan["id"], payload_fingerprint="e" * 64)
        assert excinfo.value.code.value == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"


class TestUnlink:
    def test_unlink_writes_cancelled_keeps_link_facts(self, db, ledger):
        """⑥撤销留痕：cancelled_* 写入，expense_id/金额/请求号/指纹保留。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        result = unlink_plan_period(db, 1, "user", plan_id=plan["id"],
                                    period=PERIOD, notes="撤销重联")
        db.commit()

        assert result["already_cancelled"] is False
        assert result["cancelled_by"] == "user"
        assert result["cancelled_at"] is not None
        row = next(r for r in _rows(db, plan["id"]) if r.period == PERIOD)
        assert row.cancelled_by == "user"
        assert row.cancelled_at is not None
        assert row.expense_id == expense.id, "原费用单保留留痕"
        assert row.amount_l1 == Decimal("120.00"), "原分摊金额保留留痕"
        assert row.request_id == REQ
        assert row.payload_fingerprint == FP

        item = _gap_item(db, plan["id"])
        assert item["state"] == "pending", "撤销后缺口提示回到未处理"
        assert "关联已有费用" in item["impact"], "pending 文案指向关联入口"
        assert "link_source" not in item

    def test_unlink_missing_row_rejected(self, db, ledger):
        plan = _plan(db)
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            unlink_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD)
        assert excinfo.value.code.value == "ORDER_NOT_FOUND"

    def test_unlink_non_linked_state_rejected(self, db, ledger):
        plan = _plan(db)
        mark_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD,
                         state="not_applicable")
        db.commit()

        with pytest.raises(BusinessError) as excinfo:
            unlink_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD)
        assert excinfo.value.code.value == "VALIDATION_ERROR"

    def test_unlink_twice_returns_already_cancelled(self, db, ledger):
        """⑥重复撤销返回现有状态 + already_cancelled，重试不报错、时间不被覆盖。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        first = unlink_plan_period(db, 1, "user", plan_id=plan["id"],
                                   period=PERIOD)
        db.commit()
        cancelled_at = first["cancelled_at"]

        second = unlink_plan_period(db, 1, "user2", plan_id=plan["id"],
                                    period=PERIOD)
        db.commit()

        assert second["already_cancelled"] is True
        assert second["cancelled_at"] == cancelled_at, "重试不得覆盖首次撤销时间"
        assert second["cancelled_by"] == "user"
        row = next(r for r in _rows(db, plan["id"]) if r.period == PERIOD)
        assert row.cancelled_by == "user"

    def test_unlink_then_auto_detection_coexists(self, db, ledger):
        """⑥撤销后自动检测共存：该期真有同期费用单 → linked(auto)；没有 → pending。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        unlink_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD)
        unlink_plan_period(db, 1, "user", plan_id=plan["id"], period="2026-07")
        # 只给 2026-06 布一笔真实同期费用；2026-07 不布
        auto_expense = _expense(db, amount=Decimal("120.00"),
                                expense_date=datetime(2026, 6, 5))
        db.commit()

        june = _gap_item(db, plan["id"], PERIOD)
        assert june["state"] == "expense_linked"
        assert june["link_source"] == "auto", "自动检测命中，来源是事实层"
        assert june["expense_id"] == auto_expense.id
        assert "cancellable" not in june, "auto 命中不可撤销，不给出撤销入口"

        july = _gap_item(db, plan["id"], "2026-07")
        assert july["state"] == "pending"
        august = _gap_item(db, plan["id"], "2026-08")
        assert august["state"] == "expense_linked"
        assert august["link_source"] == "explicit", "其余期不受撤销影响"
        assert august["cancellable"] is True

    def test_mark_overwrite_clears_link_facts(self, db, ledger):
        """⑦关联后改判为 missing：关联列被清干净，不残留请求号。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        mark_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD,
                         state="missing", notes="复核后确认未发生")
        db.commit()

        row = next(r for r in _rows(db, plan["id"]) if r.period == PERIOD)
        assert row.state == "missing"
        assert row.expense_id is None
        assert row.amount_l1 is None
        assert row.request_id is None
        assert row.cancelled_at is None
        item = _gap_item(db, plan["id"])
        assert item["state"] == "missing"


class TestGapVoucher:
    def _add_historical_move(self, db, *, name, move_date, source_id, move_type,
                             is_reversal=False):
        """Only the isolated unit-history fixture can express impossible ordering.

        These synthetic rows are never used as proof of a successful posting.
        """
        ledger_id = get_existing_ledger_id(db, 1)
        assert ledger_id is not None
        move = AccountMove(
            ledger_id=ledger_id, name=name, move_type=move_type,
            date_l1=move_date, state=AccountMoveState.POSTED,
            source_type=EntityType.EXPENSE.value, source_id=source_id,
            is_reversal=is_reversal)
        db.add(move)
        db.flush()
        return move

    def _posted_expense(self, db, *, amount, expense_date):
        from commands.base import dispatch
        from commands.expense_commands import CreateExpense
        from schemas.expense import ExpenseCreate

        result = dispatch(CreateExpense(
            account_id=1, operator=TEST_ADMIN_USERNAME,
            expense=ExpenseCreate(
                category="水电", functional_category="管理费用", amount=amount,
                expense_date=expense_date, payment_method="company",
                description="合成周期费用正式原单",
                request_id=f"gap-voucher-expense-{expense_date.isoformat()}",
            ),
        ), db)
        expense = db.get(models.Expense, result["entity_id"])
        assert expense.account_id == 1 and expense.amount_l1 == amount
        assert expense.expense_date_l1.date() == expense_date
        assert expense.payment_status == "unpaid" and not expense.is_reversed
        ledger_id = get_existing_ledger_id(db, 1)
        assert ledger_id is not None
        move = db.query(AccountMove).filter_by(
            ledger_id=ledger_id, source_type=EntityType.EXPENSE.value,
            source_id=expense.id, state=AccountMoveState.POSTED, is_reversal=False,
        ).one()
        assert move.move_type == EntityType.EXPENSE.value
        assert move.date_l1 == expense_date and move.name
        lines = db.query(AccountMoveLine, LedgerAccount).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id).all()
        assert len(lines) == 2
        assert {account.code: line.debit_l2 - line.credit_l2 for line, account in lines} == {
            "6601": amount, "2202": -amount,
        }
        return expense, move

    def _posted_plan(self, db):
        from commands.base import dispatch
        from commands.recurring_plan_commands import CreateRecurringPlan

        payload = {
            "category": "水电", "functional_category": "管理费用",
            "period_start": PERIODS[0], "period_end": PERIODS[-1],
            "amount_kind": "estimated", "amount": Decimal("120"),
            "fact_source": "合成已明确周期费用原始依据",
            "request_id": "gap-voucher-plan",
        }
        return dispatch(CreateRecurringPlan(
            account_id=1, operator=TEST_ADMIN_USERNAME, **payload,
            payload_fingerprint=request_body_fingerprint(_body_bytes(payload)),
        ), db)

    def test_voucher_lookup_returns_first_non_reversal(self, db, ledger):
        """⑨历史冲红记录 ID 异常在前，仍只回显唯一正常费用原凭证。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        reversal = self._add_historical_move(
            db, name="冲红在前", move_date=date(2026, 11, 18),
            source_id=expense.id, move_type=EntityType.EXPENSE.value, is_reversal=True)
        normal = self._add_historical_move(
            db, name="记-001", move_date=date(2026, 11, 17),
            source_id=expense.id, move_type=EntityType.EXPENSE.value)
        db.commit()

        item = _gap_item(db, plan["id"])
        assert item["voucher"]["id"] == normal.id, "冲红凭证不冒充费用凭证"
        assert reversal.id < normal.id, "用例前提：冲红凭证 id 更小"
        assert item["voucher"]["name"] == "记-001"
        assert item["voucher"]["date"] == "2026-11-17"
        assert item["linked_by"] == "chen"
        assert item["linked_at"] is not None
        assert item["cancellable"] is True

    def test_explicit_link_carries_real_posted_expense_voucher(self, signed_db):
        """正式费用和计划命令产生原事实，跨期分摊后回显该真实原券。"""
        from commands.base import dispatch
        from commands.recurring_plan_commands import LinkRecurringPlanExpense

        db = signed_db
        plan = self._posted_plan(db)
        expense, move = self._posted_expense(
            db, amount=Decimal("1200.00"), expense_date=date(2026, 11, 17))
        link_payload = {
            "plan_id": plan["id"], "expense_id": expense.id,
            "items": _items(), "request_id": REQ,
        }
        dispatch(LinkRecurringPlanExpense(
            account_id=1, operator=TEST_ADMIN_USERNAME, **link_payload,
            payload_fingerprint=request_body_fingerprint(_body_bytes(link_payload)),
        ), db)

        item = _gap_item(db, plan["id"])
        assert item["state"] == "expense_linked"
        assert item["expense_id"] == expense.id
        assert item["link_source"] == "explicit" and item["amount"] == 120.0
        assert item["voucher"] == {"id": move.id, "name": move.name, "date": "2026-11-17"}
        assert item["linked_by"] == TEST_ADMIN_USERNAME
        assert item["linked_at"] is not None
        assert item["cancellable"] is True

    def test_voucher_absent_is_none(self, db, ledger):
        """⑨查不到凭证如实为 None，不用别的凭证冒充。"""
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        db.commit()

        item = _gap_item(db, plan["id"])
        assert item["voucher"] is None

    @pytest.mark.parametrize("link_source", ["explicit", "auto"])
    def test_historical_general_voucher_is_not_expense_evidence(self, db, ledger, link_source):
        """同账、同数值来源 ID 的历史 general 也不能冒充费用原凭证。"""
        plan = _plan(db)
        expense = _expense(db, amount=Decimal("120.00"),
                           expense_date=datetime(2026, 6, 5))
        if link_source == "explicit":
            _link(db, expense.id, plan["id"], items=_items([PERIOD]))
        historical = self._add_historical_move(
            db, name="历史非费用凭证", move_date=date(2026, 6, 5),
            source_id=expense.id, move_type="general")
        db.commit()

        assert historical.ledger_id == get_existing_ledger_id(db, 1)
        assert historical.source_id == expense.id and not historical.is_reversal
        assert historical.state == AccountMoveState.POSTED
        item = _gap_item(db, plan["id"])
        assert item["state"] == "expense_linked" and item["expense_id"] == expense.id
        assert item["link_source"] == link_source and item["amount"] == 120.0
        assert item["voucher"] is None
        if link_source == "explicit":
            assert item["cancellable"] is True
        else:
            assert "cancellable" not in item

    def test_auto_link_carries_voucher_and_no_cancellable(self, signed_db):
        """⑨auto 命中带真实费用凭证、不带 cancellable；amount 用计划金额口径。"""
        db = signed_db
        plan = self._posted_plan(db)
        expense, move = self._posted_expense(
            db, amount=Decimal("120.00"), expense_date=date(2026, 6, 5))

        item = _gap_item(db, plan["id"])
        assert item["state"] == "expense_linked"
        assert item["link_source"] == "auto"
        assert item["expense_id"] == expense.id
        assert item["voucher"]["id"] == move.id
        assert item["voucher"]["name"] == move.name
        assert item["voucher"]["date"] == "2026-06-05"
        assert "cancellable" not in item
        assert item["amount"] == 120.0, "auto 命中回显计划金额口径"


class TestPendingImpactText:
    def test_pending_impact_points_to_link_entry(self, db, ledger):
        plan = _plan(db)
        db.commit()

        item = _gap_item(db, plan["id"])
        assert item["state"] == "pending"
        assert "关联已有费用" in item["impact"]
        assert "跨期补记" in item["impact"]
        assert "不重复补录" in item["impact"]

    def test_unlink_pending_keeps_guidance(self, db, ledger):
        plan = _plan(db)
        expense = _expense(db)
        _link(db, expense.id, plan["id"])
        unlink_plan_period(db, 1, "user", plan_id=plan["id"], period=PERIOD)
        db.commit()

        item = _gap_item(db, plan["id"])
        assert item["state"] == "pending"
        assert "关联已有费用" in item["impact"]


class TestDBCheckConstraint:
    """⑧CheckConstraint 两分支直接插行走 DB 层：应用层漏拦时 DB 兜底。"""

    def _insert(self, db, **kwargs):
        payload = {
            "account_id": 1, "plan_id": 1, "period": "2026-06",
            "state": "not_applicable",
        }
        payload.update(kwargs)
        db.add(models.RecurringExpensePlanPeriod(**payload))
        db.flush()

    def test_not_applicable_with_expense_rejected(self, db, ledger):
        with pytest.raises(IntegrityError):
            self._insert(db, expense_id=1)
        db.rollback()

    def test_not_applicable_with_amount_rejected(self, db, ledger):
        with pytest.raises(IntegrityError):
            self._insert(db, amount_l1=Decimal("120.00"))
        db.rollback()

    def test_not_applicable_with_cancelled_at_rejected(self, db, ledger):
        with pytest.raises(IntegrityError):
            self._insert(db, cancelled_at=datetime(2026, 11, 21, 10, 0, 0))
        db.rollback()

    def test_expense_linked_without_expense_rejected(self, db, ledger):
        with pytest.raises(IntegrityError):
            self._insert(db, state="expense_linked", amount_l1=Decimal("120.00"))
        db.rollback()

    def test_expense_linked_without_amount_rejected(self, db, ledger):
        with pytest.raises(IntegrityError):
            self._insert(db, state="expense_linked", expense_id=1)
        db.rollback()

    def test_valid_shapes_pass(self, db, ledger):
        self._insert(db)
        self._insert(db, period="2026-07", state="missing")
        self._insert(db, period="2026-08", state="expense_linked",
                     expense_id=1, amount_l1=Decimal("120.00"))
        states = {row.period: row.state
                  for row in db.query(models.RecurringExpensePlanPeriod).all()}
        assert states == {"2026-06": "not_applicable", "2026-07": "missing",
                          "2026-08": "expense_linked"}
        db.rollback()


@pytest.mark.parametrize("other_plan", [False, True])
def test_whole_expense_allocation_limit(db, ledger, other_plan):
    plan = _plan(db, period_end="2026-10")
    expense = _expense(db)
    october = _expense(db, amount=Decimal("120"), expense_date=datetime(2026, 10, 1))
    _link(db, expense.id, plan["id"])
    db.commit()
    assert _link(db, expense.id, plan["id"])["idempotent_replay"]
    target = _plan(db, period_end="2026-10") if other_plan else plan
    with pytest.raises(BusinessError):
        _link(db, expense.id, target["id"], items=_items(["2026-10"], Decimal("1200")),
              request_id="new-request")
    assert _gap_item(db, plan["id"], "2026-10")["expense_id"] == october.id
    assert len(_rows(db, plan["id"])) == 10


def test_partial_cancel_relink_counts_remaining_allocations(db, ledger):
    plan = _plan(db, period_end="2026-10")
    expense = _expense(db)
    _link(db, expense.id, plan["id"])
    unlink_plan_period(db, 1, "user", plan_id=plan["id"], period="2026-09")
    db.commit()
    with pytest.raises(BusinessError):
        _link(db, expense.id, plan["id"], items=_items(["2026-09"], Decimal("1200")),
              request_id="overallocated")
    _link(db, expense.id, plan["id"], items=_items(["2026-09"]), request_id="remaining")
    db.commit()
    rows = _rows(db, plan["id"])
    assert sum(row.amount_l1 for row in rows if row.cancelled_at is None) == Decimal("1200")
    assert _gap_item(db, plan["id"], "2026-08")["expense_id"] == expense.id
    assert _gap_item(db, plan["id"], "2026-09")["expense_id"] == expense.id
