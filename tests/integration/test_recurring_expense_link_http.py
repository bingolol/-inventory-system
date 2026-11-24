"""周期费用跨期关联 HTTP 契约（#341）。

判据：
  - POST /api/recurring-expense-plans/links、POST /links/cancel 可用，契约字段完整；
  - gaps 新字段：voucher / amount（分摊金额）/ link_source / cancellable；
  - 幂等重放：同号同字节返回首次结果（user 通道原样透出 idempotent_replay），
    同号换字节 409 EXPENSE_PLAN_REQUEST_ID_CONFLICT；
  - Σ≠总额 422 且列出两侧合计；
  - 已月结属期照常可关联（不声明 business_date_field，只写提醒元数据）。
"""
import json
from datetime import datetime
from decimal import Decimal

import models
from enums import EntityType
from models_finance import AccountMove

PERIOD = "2026-06"
HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
REQ = "http-link-water-2026-001"
FP_MARKER = None  # 指纹来自请求体原始字节，由服务端计算


def _error(response):
    body = response.json()
    return body.get("error") or body.get("entity", {}).get("error", {})


def _create_plan(client, **overrides):
    payload = {
        "category": "水电",
        "functional_category": "管理费用",
        "period_start": "2025-12",
        "period_end": "2026-09",
        "amount_kind": "estimated",
        "amount": "120",
        "fact_source": "bigboss 2026-11-17：水电每月约 120 元（跨期补记验收）",
    }
    payload.update(overrides)
    created = client.post('/api/recurring-expense-plans', json=payload,
                          headers=HEADERS)
    assert created.status_code == 200, created.text
    return created.json()


def _insert_expense(db, *, amount=Decimal("1200.00"), category="水电",
                    expense_date=datetime(2026, 11, 17)):
    row = models.Expense(
        account_id=1, category=category, functional_category="管理费用",
        amount_l1=amount, expense_date_l1=expense_date,
        payment_method="company", payment_status="unpaid",
        description="跨期补记 2025-12~2026-09 水电")
    db.add(row)
    db.commit()
    return row


def _periods():
    return ["2025-12", "2026-01", "2026-02", "2026-03", "2026-04",
            "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"]


def _items(amount="120.00"):
    return [{"period": p, "amount": amount} for p in _periods()]


def _link_payload(**overrides):
    payload = {
        "plan_id": None,
        "expense_id": None,
        "items": _items(),
        "notes": "跨期补记关联验收",
        "request_id": REQ,
    }
    payload.update(overrides)
    return payload


def _link(client, **overrides):
    return client.post('/api/recurring-expense-plans/links',
                       json=_link_payload(**overrides), headers=HEADERS)


def _cancel(client, plan_id, period, notes=""):
    return client.post('/api/recurring-expense-plans/links/cancel',
                       json={"plan_id": plan_id, "period": period,
                             "notes": notes}, headers=HEADERS)


def _gap_item(client, plan_id, period=PERIOD):
    gaps = client.get(f'/api/recurring-expense-plans/gaps?period={period}',
                      headers=HEADERS).json()
    return next(i for i in gaps["items"] if i["plan_id"] == plan_id)


class TestRecurringExpenseLinkHttp:
    """类内共用一个库（class 级重置），每条用例先清掉计划与判定，断言只看本条布置的账态。"""

    def _clean(self, db):
        db.query(models.RecurringExpensePlanPeriod).delete()
        db.query(models.RecurringExpensePlan).delete()
        db.query(models.Expense).delete()
        db.commit()

    def test_link_and_cancel_contract(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)

        linked = _link(client, plan_id=plan["id"], expense_id=expense.id)
        assert linked.status_code == 200, linked.text
        body = linked.json()
        assert body["plan_id"] == plan["id"]
        assert body["expense_id"] == expense.id
        assert len(body["items"]) == 10
        assert body["items"][0]["period"] == "2025-12"
        assert body["items"][0]["amount"] == 120.0
        assert body["request_id"] == REQ

        item = _gap_item(client, plan["id"])
        assert item["state"] == "expense_linked"
        assert item["link_source"] == "explicit"
        assert item["expense_id"] == expense.id
        assert item["amount"] == 120.0, "显式关联回显分摊金额"
        assert item["cancellable"] is True
        assert item["voucher"] is None, "直插费用没有凭证，如实为 None"

        cancelled = _cancel(client, plan["id"], PERIOD, notes="撤销重联")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["already_cancelled"] is False
        assert cancelled.json()["cancelled_by"], "撤销人来自登录态，不能猜"

        db.expire_all()
        row = (db.query(models.RecurringExpensePlanPeriod)
               .filter_by(plan_id=plan["id"], period=PERIOD).one())
        assert row.cancelled_at is not None
        assert row.expense_id == expense.id, "撤销保留原关联留痕"
        assert row.amount_l1 == Decimal("120.00")
        assert row.request_id == REQ

        item = _gap_item(client, plan["id"])
        assert item["state"] == "pending"
        assert "关联已有费用" in item["impact"]
        assert "link_source" not in item

        again = _cancel(client, plan["id"], PERIOD)
        assert again.status_code == 200, again.text
        assert again.json()["already_cancelled"] is True, "重复撤销重试不报错"

    def test_reversed_linked_expense_reopens_gap(self, db, client):
        """关联后费用被冲红：已落实失效，缺口回到 pending，不带原费用/凭证。"""
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)
        linked = _link(client, plan_id=plan["id"], expense_id=expense.id)
        assert linked.status_code == 200, linked.text

        expense.is_reversed = True
        db.commit()

        item = _gap_item(client, plan["id"])
        assert item["state"] == "pending"
        assert item["expense_id"] is None
        assert "voucher" not in item
        assert "link_source" not in item
        assert "原关联费用已冲红或不存在" in item["impact"]

    def test_link_http_idempotent_replay(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)
        payload = _link_payload(plan_id=plan["id"], expense_id=expense.id)

        first = client.post('/api/recurring-expense-plans/links', json=payload,
                            headers=HEADERS)
        assert first.status_code == 200, first.text
        assert first.json().get("idempotent_replay") is None, "首次写入不是重放"
        decided_by_first = first.json()["decided_by"]

        second = client.post('/api/recurring-expense-plans/links', json=payload,
                             headers=HEADERS)
        assert second.status_code == 200, second.text
        assert second.json()["idempotent_replay"] is True
        assert second.json()["_idempotent"] is True
        assert second.json()["decided_by"] == decided_by_first, \
            "重放返回首次结果，不覆盖写入人"
        assert second.json()["items"] == first.json()["items"]

        db.expire_all()
        rows = (db.query(models.RecurringExpensePlanPeriod)
                .filter_by(plan_id=plan["id"]).all())
        assert len(rows) == 10, "重放不得新增属期行"
        assert all(row.decided_by == decided_by_first for row in rows)

    def test_link_http_conflict_payload_409(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)
        first = _link(client, plan_id=plan["id"], expense_id=expense.id)
        assert first.status_code == 200, first.text

        changed = _items("119.90")
        changed[-1] = {"period": "2026-09", "amount": "121.10"}
        conflict = _link(client, plan_id=plan["id"], expense_id=expense.id,
                         items=changed)
        assert conflict.status_code == 409, conflict.text
        err = _error(conflict)
        assert err["code"] == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        assert err["data"]["request_id"] == REQ
        assert err["data"]["plan_id"] == plan["id"]

    def test_link_http_body_byte_difference_conflict(self, db, client):
        """业务字段相同但请求体字节不同，同号复用一律拒绝，不静默重放。"""
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)
        payload = _link_payload(plan_id=plan["id"], expense_id=expense.id)
        headers = {**HEADERS, "Content-Type": "application/json"}
        raw_first = json.dumps(payload, ensure_ascii=False,
                               separators=(",", ":")).encode("utf-8")
        created = client.post('/api/recurring-expense-plans/links',
                              content=raw_first, headers=headers)
        assert created.status_code == 200, created.text

        variants = (
            json.dumps(dict(reversed(list(payload.items()))), ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8"),
            json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        for raw in variants:
            conflict = client.post('/api/recurring-expense-plans/links',
                                   content=raw, headers=headers)
            assert conflict.status_code == 409, conflict.text
            assert _error(conflict)["code"] == "EXPENSE_PLAN_REQUEST_ID_CONFLICT"
        db.expire_all()
        assert (db.query(models.RecurringExpensePlanPeriod)
                .filter_by(plan_id=plan["id"]).count()) == 10

    def test_link_http_sum_mismatch_422(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db)
        items = _items("120.00")
        items[-1] = {"period": "2026-09", "amount": "119.00"}

        rejected = _link(client, plan_id=plan["id"], expense_id=expense.id,
                         items=items)
        assert rejected.status_code == 422, rejected.text
        assert _error(rejected)["code"] == "VALIDATION_ERROR"
        assert "1199.00" in rejected.text and "1200.00" in rejected.text, \
            "报错列出两侧合计"
        db.expire_all()
        assert (db.query(models.RecurringExpensePlanPeriod)
                .filter_by(plan_id=plan["id"]).count()) == 0

    def test_link_http_category_mismatch_422(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        expense = _insert_expense(db, category="房租")
        rejected = _link(client, plan_id=plan["id"], expense_id=expense.id)
        assert rejected.status_code == 422, rejected.text
        assert "类别" in rejected.text

    def test_cancel_missing_row_404(self, db, client):
        self._clean(db)
        plan = _create_plan(client)
        rejected = _cancel(client, plan["id"], PERIOD)
        assert rejected.status_code == 404, rejected.text
        assert _error(rejected)["code"] == "ORDER_NOT_FOUND"

    def test_gaps_auto_detection_fields_over_http(self, db, client):
        """自动检测命中：link_source=auto、无 cancellable；pending 带指引文案。"""
        self._clean(db)
        plan = _create_plan(client)
        _insert_expense(db, amount=Decimal("120.00"),
                        expense_date=datetime(2026, 6, 5))

        item = _gap_item(client, plan["id"])
        assert item["state"] == "expense_linked"
        assert item["link_source"] == "auto"
        assert "cancellable" not in item

        self._clean(db)
        plan2 = _create_plan(client)
        item = _gap_item(client, plan2["id"])
        assert item["state"] == "pending"
        assert "关联已有费用" in item["impact"]
        assert "跨期补记" in item["impact"]

    def test_gaps_voucher_from_real_posted_expense(self, db, client):
        """真实入账费用（走 POST /api/expenses）→ gaps voucher 指向生成的凭证。"""
        self._clean(db)
        plan = _create_plan(client)
        posted = client.post('/api/expenses', json={
            "category": "水电", "functional_category": "管理费用",
            "amount": "1200.00", "expense_date": "2026-11-17T00:00:00",
            "payment_method": "company", "description": "跨期补记水电合计单",
        }, headers=HEADERS)
        assert posted.status_code == 200, posted.text
        # 响应是 OperationResult 结构，费用行按类别从库里取（本类已清空费用表）
        expense_id = db.query(models.Expense).filter_by(category="水电").one().id

        linked = _link(client, plan_id=plan["id"], expense_id=expense_id)
        assert linked.status_code == 200, linked.text

        expected = (db.query(AccountMove)
                    .filter(AccountMove.source_type == EntityType.EXPENSE.value,
                            AccountMove.source_id == expense_id,
                            AccountMove.is_reversal == False)
                    .order_by(AccountMove.id).first())
        assert expected is not None, "真实入账费用应已生成凭证"

        item = _gap_item(client, plan["id"])
        assert item["voucher"]["id"] == expected.id
        assert item["voucher"]["name"] == expected.name
        assert item["voucher"]["date"] == expected.date_l1.isoformat()

    def test_closed_period_still_linkable(self, db, client):
        """已月结属期照常可关联：本功能只写提醒元数据，不声明业务日期。"""
        self._clean(db)
        _create_plan(client)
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
        close = client.post('/api/finance/month-close', json={
            'period': PERIOD, 'require_confirm': False}, headers=HEADERS)
        assert close.status_code == 200, close.text
        db.expire_all()
        assert any(m.source_type == "period_close"
                   for m in db.query(AccountMove)), "月结应真实锁上期间"

        expense = _insert_expense(db)
        plan_id = db.query(models.RecurringExpensePlan).first().id
        linked = _link(client, plan_id=plan_id, expense_id=expense.id)
        # 已月结属期不拦关联：本功能只写提醒元数据，不声明业务日期
        assert linked.status_code == 200, linked.text

        item = _gap_item(client, plan_id)
        assert item["state"] == "expense_linked"
        assert item["link_source"] == "explicit"


    def test_new_request_cannot_reallocate_whole_expense(self, db, client):
        self._clean(db)
        plan = _create_plan(client, period_end="2026-10")
        expense = _insert_expense(db)
        october = _insert_expense(db, amount=Decimal("120"),
                                  expense_date=datetime(2026, 10, 1))
        assert _link(client, plan_id=plan["id"], expense_id=expense.id).status_code == 200
        before = _gap_item(client, plan["id"], "2026-10")
        assert before["expense_id"] == october.id
        rejected = _link(client, plan_id=plan["id"], expense_id=expense.id,
                         request_id="different-request",
                         items=[{"period": "2026-10", "amount": "1200"}])
        assert rejected.status_code == 422, rejected.text
        assert _gap_item(client, plan["id"], "2026-10") == before
        assert _link(client, plan_id=plan["id"], expense_id=expense.id).json()["idempotent_replay"]
        assert _cancel(client, plan["id"], "2026-09").status_code == 200
        remaining = _link(client, plan_id=plan["id"], expense_id=expense.id,
                          request_id="restore-september",
                          items=[{"period": "2026-09", "amount": "120"}])
        assert remaining.status_code == 200, remaining.text
        assert _gap_item(client, plan["id"], "2026-08")["expense_id"] == expense.id
