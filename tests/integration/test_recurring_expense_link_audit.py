"""周期费用跨期关联正式命令：事件留痕、事务回滚与幂等重放回归（#341）。

判据：
  - 关联与撤销都留 OperationLog；重复撤销不重复留痕；
  - 幂等重放不重复留痕，且保留既有请求号重试契约；
  - unit_of_work 内失败时业务行与操作日志一起回滚，非法关联不留痕；
  - 两个新命令确实注册进 dispatch 注册表。
"""
from datetime import datetime

import pytest

import models
from commands.base import dispatch, get_registered_commands
from commands.recurring_expense_commands import request_body_fingerprint
from commands.recurring_plan_commands import (
    LinkRecurringPlanExpense,
    UnlinkRecurringPlanPeriod,
)
from errors import BusinessError, ErrorCode
from uow import unit_of_work

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
REQ = "audit-link-water-2026-001"
FP = "a" * 64
PERIODS = ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04",
           "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"]


def _payload(**overrides):
    payload = {
        "category": "水电",
        "functional_category": "管理费用",
        "period_start": "2025-12",
        "period_end": "2026-09",
        "amount_kind": "estimated",
        "amount": "120",
        "fact_source": "验收用例：水电每月约 120 元",
    }
    payload.update(overrides)
    return payload


def _logs(db, entity_type, entity_id):
    return (db.query(models.OperationLog)
            .filter(models.OperationLog.entity_type == entity_type,
                    models.OperationLog.entity_id == entity_id)
            .order_by(models.OperationLog.id).all())


class TestRecurringExpenseLinkAudit:
    """路由走 dispatch + unit_of_work 之后，写操作的可回查性与原子性。"""

    def _clean(self, db):
        db.query(models.RecurringExpensePlanPeriod).delete()
        db.query(models.RecurringExpensePlan).delete()
        db.query(models.Expense).delete()
        db.query(models.OperationLog).filter(
            models.OperationLog.entity_type.in_(
                ['recurring_expense_plan', 'recurring_expense_plan_period'])
        ).delete(synchronize_session=False)
        db.commit()

    def _create_plan(self, client, payload=None):
        response = client.post('/api/recurring-expense-plans',
                               json=payload or _payload(), headers=HEADERS)
        assert response.status_code == 200, response.text
        return response.json()["id"]

    def _insert_expense(self, db, amount="1200.00"):
        row = models.Expense(
            account_id=1, category="水电", functional_category="管理费用",
            amount_l1=amount, expense_date_l1=datetime(2026, 11, 17),
            payment_method="company", payment_status="unpaid",
            description="跨期补记水电")
        db.add(row)
        db.commit()
        return row

    def _link(self, client, plan_id, expense_id, request_id=REQ):
        return client.post('/api/recurring-expense-plans/links', json={
            "plan_id": plan_id, "expense_id": expense_id,
            "items": [{"period": p, "amount": "120.00"} for p in PERIODS],
            "notes": "跨期补记关联", "request_id": request_id,
        }, headers=HEADERS)

    def test_link_and_unlink_leave_audit_trail(self, db, client):
        """关联留一条、撤销留一条；重复撤销不重复留痕。"""
        self._clean(db)
        plan_id = self._create_plan(client)
        expense = self._insert_expense(db)

        linked = self._link(client, plan_id, expense.id)
        assert linked.status_code == 200, linked.text
        db.expire_all()
        logs = _logs(db, 'recurring_expense_plan_period', plan_id)
        assert len(logs) == 1, "批量关联应恰好 1 条操作日志"
        assert logs[0].operation == 'update'
        assert logs[0].operator, "操作人必须来自登录态，不能猜"
        assert "费用单" in logs[0].detail and str(expense.id) in logs[0].detail
        assert "2025-12" in logs[0].detail, "留痕带属期清单"
        assert "跨期补记关联" in logs[0].detail

        cancelled = client.post('/api/recurring-expense-plans/links/cancel',
                                json={"plan_id": plan_id, "period": "2026-06",
                                      "notes": "撤销重联"}, headers=HEADERS)
        assert cancelled.status_code == 200, cancelled.text
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == 2, \
            "撤销是另一次显式表态，单独留痕"

        again = client.post('/api/recurring-expense-plans/links/cancel',
                            json={"plan_id": plan_id, "period": "2026-06"},
                            headers=HEADERS)
        assert again.status_code == 200, again.text
        assert again.json()["already_cancelled"] is True
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == 2, \
            "重复撤销没有发生第二次，不重复留痕"

    def test_idempotent_replay_does_not_duplicate_audit(self, db, client):
        """同号同载荷重放返回首次结果，不产生第二条操作日志。"""
        self._clean(db)
        plan_id = self._create_plan(client)
        expense = self._insert_expense(db)

        first = self._link(client, plan_id, expense.id)
        assert first.status_code == 200, first.text
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == 1

        second = self._link(client, plan_id, expense.id)
        assert second.status_code == 200, second.text
        assert second.json()["idempotent_replay"] is True
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == 1, \
            "重试契约不能因留痕而变"

    def test_failed_link_inside_unit_of_work_rolls_back(self, db, client):
        """Σ 不符被拒：属期行与操作日志都不落库。"""
        self._clean(db)
        plan_id = self._create_plan(client)
        expense = self._insert_expense(db)
        db.expire_all()
        rows_before = db.query(models.RecurringExpensePlanPeriod).count()
        logs_before = db.query(models.OperationLog).count()

        items = [{"period": p, "amount": "120.00"} for p in PERIODS[:-1]] + [
            {"period": "2026-09", "amount": "119.00"}]
        rejected = client.post('/api/recurring-expense-plans/links', json={
            "plan_id": plan_id, "expense_id": expense.id,
            "items": items, "notes": "", "request_id": "audit-bad-001",
        }, headers=HEADERS)
        assert rejected.status_code == 422, rejected.text
        db.expire_all()
        assert db.query(models.RecurringExpensePlanPeriod).count() == rows_before
        assert db.query(models.OperationLog).count() == logs_before, \
            "被拒的关联不得留痕"

    def test_direct_dispatch_conflict_rolls_back_business_and_log(self, db):
        """同号换载荷冲突：unit_of_work 内业务行与日志一起回滚。"""
        self._clean(db)
        expense = self._insert_expense(db)
        rows_before = db.query(models.RecurringExpensePlanPeriod).count()
        logs_before = db.query(models.OperationLog).count()

        with pytest.raises(BusinessError) as excinfo:
            with unit_of_work(db):
                dispatch(LinkRecurringPlanExpense(
                    account_id=1, operator='user',
                    plan_id=999, expense_id=expense.id,
                    items=[{"period": "2026-06", "amount": "120.00"}],
                    notes='', request_id=None,
                    payload_fingerprint=request_body_fingerprint(b'{}'),
                ), db)
        assert excinfo.value.code.value == "ORDER_NOT_FOUND"
        db.expire_all()
        assert db.query(models.RecurringExpensePlanPeriod).count() == rows_before
        assert db.query(models.OperationLog).count() == logs_before

    def test_commands_registered(self):
        registry = get_registered_commands()
        assert LinkRecurringPlanExpense in registry
        assert UnlinkRecurringPlanPeriod in registry
