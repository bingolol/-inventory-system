"""周期费用计划正式命令：事件留痕、事务回滚与幂等重放回归。

判据：
  - 创建计划与逐月判定都留 OperationLog，逐月改判再留一条（创建者字段不能代替变更历史）；
  - 幂等重放不重复留痕，且保留既有的请求号重试契约；
  - unit_of_work 内失败时业务表与操作日志一起回滚，非法判定不留痕；
  - 两个新命令确实注册进 dispatch 注册表。
"""
import pytest

import models
from commands.base import dispatch, get_registered_commands
from commands.recurring_expense_commands import request_body_fingerprint
from commands.recurring_plan_commands import CreateRecurringPlan, MarkRecurringPlanPeriod
from errors import BusinessError, ErrorCode
from uow import unit_of_work
from helpers import field

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
HEADERS_AI = {"X-Account-ID": "1", "X-Operator": "user"}
PERIOD = "2026-06"


def _payload(**overrides):
    payload = {
        "category": "房租",
        "functional_category": "管理费用",
        "period_start": "2026-01",
        "period_end": None,
        "amount_kind": "confirmed",
        "amount": "1300.00",
        "fact_source": "验收用例：房租每月 1300 元",
    }
    payload.update(overrides)
    return payload


def _logs(db, entity_type, entity_id):
    return (db.query(models.OperationLog)
            .filter(models.OperationLog.entity_type == entity_type,
                    models.OperationLog.entity_id == entity_id)
            .order_by(models.OperationLog.id).all())


class TestRecurringPlanCommandAudit:
    """路由走 dispatch + unit_of_work 之后，写操作的可回查性与原子性。"""

    def _clean(self, db):
        db.query(models.RecurringExpensePlanPeriod).delete()
        db.query(models.RecurringExpensePlan).delete()
        # 类级夹具整表重建只发生在类开始前；删空计划行后 SQLite 会复用 id=1，
        # 不清掉本类前几条用例留下的日志会让按 entity_id 的计数串到一起。
        db.query(models.OperationLog).filter(
            models.OperationLog.entity_type.in_(
                ['recurring_expense_plan', 'recurring_expense_plan_period'])
        ).delete(synchronize_session=False)
        db.commit()

    def _create(self, client, payload=None, headers=None):
        response = client.post('/api/recurring-expense-plans',
                               json=payload or _payload(),
                               headers=headers or HEADERS)
        assert response.status_code == 200, response.text
        body = response.json()
        return body.get("entity", body)["id"]

    def _mark(self, client, plan_id, state, notes, headers=None):
        return client.post('/api/recurring-expense-plans/periods',
                           json={"plan_id": plan_id, "period": PERIOD,
                                 "state": state, "notes": notes},
                           headers=headers or HEADERS)

    def test_create_and_mark_leave_audit_trail(self, db, client):
        """创建留一条，逐月判定留一条，改判再留一条。"""
        self._clean(db)
        plan_id = self._create(client)

        db.expire_all()
        create_logs = _logs(db, 'recurring_expense_plan', plan_id)
        assert len(create_logs) == 1, "计划登记应恰好 1 条操作日志"
        assert create_logs[0].operation == 'create'
        assert create_logs[0].operator, "操作人必须来自登录态，不能猜"
        assert '房租' in create_logs[0].detail

        first = self._mark(client, plan_id, 'not_applicable', '本月停业')
        assert first.status_code == 200, first.text
        db.expire_all()
        marks = _logs(db, 'recurring_expense_plan_period', plan_id)
        assert len(marks) == 1
        assert PERIOD in marks[0].detail
        assert 'not_applicable' in marks[0].detail
        assert '本月停业' in marks[0].detail

        changed = self._mark(client, plan_id, 'missing', '复核后确认未发生')
        assert changed.status_code == 200, changed.text
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == 2, \
            "改判是另一次用户表态，必须单独留痕"

    def test_invalid_mark_leaves_no_audit(self, db, client):
        """非法判定被拒时，逐月判定日志与业务数据都不落库。"""
        self._clean(db)
        plan_id = self._create(client)
        db.expire_all()
        before = len(_logs(db, 'recurring_expense_plan_period', plan_id))
        before_rows = db.query(models.RecurringExpensePlanPeriod).count()

        rejected = self._mark(client, plan_id, 'expense_linked', '不允许手工标记已落实')
        assert rejected.status_code >= 400, rejected.text
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan_period', plan_id)) == before
        assert db.query(models.RecurringExpensePlanPeriod).count() == before_rows

    def test_idempotent_replay_does_not_duplicate_audit(self, db, client):
        """同号同字节重放返回首次结果，不产生第二条操作日志。"""
        self._clean(db)
        payload = _payload(request_id='req-audit-replay')
        first = client.post('/api/recurring-expense-plans', json=payload, headers=HEADERS_AI)
        assert first.status_code == 200, first.text
        plan_id = field(first.json(), "id")
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan', plan_id)) == 1

        second = client.post('/api/recurring-expense-plans', json=payload, headers=HEADERS_AI)
        assert second.status_code == 200, second.text
        # 幂等重放的判据是「同一条记录 + 审计不重复」，不依赖旧 AI 外壳的 idempotent 标记
        assert field(second.json(), "entity_id") == field(first.json(), "entity_id")
        assert field(second.json(), "id") == plan_id
        db.expire_all()
        assert len(_logs(db, 'recurring_expense_plan', plan_id)) == 1

    def test_failure_inside_unit_of_work_rolls_back_business_and_log(self, db):
        """日志已写但事务后续失败：业务行与操作日志必须一起回滚。"""
        self._clean(db)
        plans_before = db.query(models.RecurringExpensePlan).count()
        logs_before = db.query(models.OperationLog).count()
        payload = _payload()

        with pytest.raises(BusinessError):
            with unit_of_work(db):
                dispatch(CreateRecurringPlan(
                    account_id=1, operator='user',
                    category=payload['category'],
                    functional_category=payload['functional_category'],
                    period_start=payload['period_start'],
                    period_end=payload['period_end'],
                    amount_kind=payload['amount_kind'],
                    amount=payload['amount'],
                    fact_source=payload['fact_source'],
                    notes='', request_id=None,
                    payload_fingerprint=request_body_fingerprint(b'{}'),
                ), db)
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={'details': '模拟后续步骤失败'})

        db.expire_all()
        assert db.query(models.RecurringExpensePlan).count() == plans_before
        assert db.query(models.OperationLog).count() == logs_before

    def test_commands_registered(self):
        registry = get_registered_commands()
        assert CreateRecurringPlan in registry
        assert MarkRecurringPlanPeriod in registry
