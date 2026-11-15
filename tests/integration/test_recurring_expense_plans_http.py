"""周期费用计划 HTTP 契约与期间锁回归（第二批）。

判据：
  - HTTP 契约：GET/POST /api/recurring-expense-plans、GET /gaps、POST /periods 可用；
  - 只读性：GET /gaps 前后逐表不变；
  - 已月结属期：缺漏照常提示，补录被既有期间锁拦住（不自动解锁、不覆盖原凭证）；
  - 未知金额经 HTTP 提交时不落 0。
"""
from datetime import datetime
from decimal import Decimal

import models
from models_finance import AccountMove

PERIOD = "2026-06"
HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _create(client, **overrides):
    payload = {
        "category": "房租",
        "functional_category": "管理费用",
        "period_start": "2026-01",
        "period_end": None,
        "amount_kind": "confirmed",
        "amount": "1300.00",
        "fact_source": "bigboss 2026-01-05 口述：房租每月 1300 元",
        "notes": "",
    }
    payload.update(overrides)
    return client.post('/api/recurring-expense-plans', json=payload, headers=HEADERS)


class TestRecurringPlanHttp:
    """类内共用一个库（class 级重置），每条用例先清掉计划与判定，断言只看本条布置的账态。"""

    def _clean(self, db):
        db.query(models.RecurringExpensePlanPeriod).delete()
        db.query(models.RecurringExpensePlan).delete()
        db.commit()

    def test_create_and_list(self, db, client):
        self._clean(db)
        created = _create(client)
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["amount"] == 1300.0
        assert body["amount_kind"] == "confirmed"

        listed = client.get('/api/recurring-expense-plans', headers=HEADERS)
        assert listed.status_code == 200
        assert any(row["id"] == body["id"] for row in listed.json())

    def test_unknown_amount_over_http_stays_null(self, db, client):
        self._clean(db)
        created = _create(client, category="水电", amount_kind="unknown", amount=None)
        assert created.status_code == 200, created.text
        assert created.json()["amount"] is None

        rejected = _create(client, category="水电", amount_kind="unknown", amount="0")
        assert rejected.status_code == 422, rejected.text

    def test_gaps_readonly(self, db, client):
        self._clean(db)
        _create(client)
        db.commit()
        before = (db.query(models.Expense).count(), db.query(AccountMove).count(),
                  db.query(models.RecurringExpensePlanPeriod).count())

        gaps = client.get(f'/api/recurring-expense-plans/gaps?period={PERIOD}',
                          headers=HEADERS)
        assert gaps.status_code == 200, gaps.text
        body = gaps.json()
        assert body["pending_count"] == 1
        assert body["items"][0]["amount"] == 1300.0
        assert "没有计划就不猜" in body["coverage_note"]

        db.expire_all()
        after = (db.query(models.Expense).count(), db.query(AccountMove).count(),
                 db.query(models.RecurringExpensePlanPeriod).count())
        assert after == before, "缺漏查询不得写任何表"

    def test_mark_period_over_http(self, db, client):
        self._clean(db)
        plan_id = _create(client).json()["id"]
        marked = client.post('/api/recurring-expense-plans/periods', json={
            "plan_id": plan_id, "period": PERIOD,
            "state": "not_applicable", "notes": "本月免租"}, headers=HEADERS)
        assert marked.status_code == 200, marked.text
        assert marked.json()["state"] == "not_applicable"

        gaps = client.get(f'/api/recurring-expense-plans/gaps?period={PERIOD}',
                          headers=HEADERS).json()
        assert gaps["pending_count"] == 0

    def test_closed_period_still_hints_but_expense_blocked(self, db, client):
        """已月结属期：缺漏照常提示，补录被期间锁拦住，不留任何凭证。"""
        self._clean(db)
        _create(client)
        # 空账本月结不产生结转凭证、期间不会锁；先布一笔收入让结转真实发生
        from account_codes import MAIN_BUSINESS_INCOME
        from models_finance import Ledger
        from tests.factories import ensure_default_account
        from tests.unit.test_engine_period_close import post_manual_move
        ensure_default_account(db, account_id=1)
        ledger = db.query(Ledger).filter(Ledger.code == "test").one()
        post_manual_move(db, ledger.id, [
            (MAIN_BUSINESS_INCOME, Decimal("0"), Decimal("800.00")),
        ], datetime(2026, 6, 10))
        db.commit()

        # 先月结该属期（用真实命令）
        close = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)
        assert close.status_code == 200, close.text
        db.expire_all()
        assert any(m.source_type == "period_close" for m in db.query(AccountMove)), \
            "月结应真实产生结转凭证，期间才真的锁上"

        gaps = client.get(f'/api/recurring-expense-plans/gaps?period={PERIOD}',
                          headers=HEADERS)
        assert gaps.status_code == 200
        assert gaps.json()["pending_count"] == 1, "已月结不吞掉缺漏提示"

        moves_before = db.query(AccountMove).count()
        expense = client.post('/api/expenses', json={
            "category": "房租", "functional_category": "管理费用",
            "amount": "1300.00", "expense_date": f"{PERIOD}-05T00:00:00",
            "payment_method": "company", "description": "补录6月房租",
        }, headers=HEADERS)
        # 期间锁走既有 PERIOD_CLOSED（409），提示走调整凭证或反月结，不自动解锁
        assert expense.status_code == 409, expense.text
        assert _error(expense)["code"] == "PERIOD_CLOSED"
        assert "已月结" in expense.text
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before, "被拒的补录不得留下凭证"
        assert db.query(models.Expense).count() == 0
