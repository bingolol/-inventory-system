"""#497 错账追踪 C：统一月结与回归验收。

验收覆盖：
1. 连续三个月错账（6 月客户错挂、7 月挂票收款、8 月无业务）：月结预览、月结执行、
   报表核对、独立核对与历史回放的阻断项与对象逐项一致，同一对象不重复列；
2. 6 月存货多记、7 月采购待核：旧错继续阻断且保留上次确认金额 20 元，
   本期差额未知为 None，不被 0 或库存缓存顶替；
3. 日报按请求截止日核对，不借用截止日之后的更正；月末与月结预检一致；
4. 重复点击月结幂等，不重复结转、不改期间状态；
5. 无损益月份与强制重算同样拦截；失败整笔回滚，不留凭证、期间关闭或成功日志。
"""
import uuid
from datetime import date

import pytest

from account_codes import INVENTORY_GOODS, PAID_IN_CAPITAL
from factories import api_create_customer, api_create_product
from helpers import get_account_id
from models import Account, SaleOrder
from models_finance import (
    AccountJournal,
    AccountMove,
    AccountMoveLine,
    Ledger,
    LedgerAccount,
)
from test_support.reconciliation_fixtures import _h
from tests.integration import test_invoice_linked_receipt_order_received_r3 as linked
from tests.integration import test_month_end_shared_check_485 as shared485
from tests.integration import test_sale_items_edit as sale
from tests.integration.test_misposting_trace_495 import (
    _inject_inventory_overstatement,
    _july_purchase_missing_deduction,
)
from tests.integration.test_observation_period_484 import (
    _by_key,
    _fingerprint,
    _opening,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _summary(client, day):
    resp = client.get("/api/accounting/reconciliation-summary",
                      headers=_h(), params={"date": day})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _replay(client, month):
    resp = client.get("/api/accounting/history-replay", headers=_h(), params={
        "start_month": month, "end_month": month,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _reconcile(client, day):
    resp = client.get("/api/accounting/independent-reconciliation", headers=_h(),
                      params={"as_of": day})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _business_blockers(blockers):
    return [
        (row.get("condition"), tuple(row.get("item_keys") or []))
        for row in blockers
        if row.get("detail_kind") == "confirmed_error"
    ]


def _manual_overstatement(db, day, amount=20):
    """在指定日期注入一张存货多记、权益同步虚增的手工凭证，返回凭证 id。"""
    account = db.query(Account).filter(Account.id == get_account_id()).one()
    ledger = db.query(Ledger).filter(Ledger.code == account.code).one()
    journal = db.query(AccountJournal).filter(
        AccountJournal.ledger_id == ledger.id).first()
    move = AccountMove(
        ledger_id=ledger.id,
        journal_id=journal.id if journal is not None else None,
        name="TEST-C-20", move_type="entry", date_l1=day,
        state="draft", source_type="manual", source_id=49701,
        amount_total_l2=amount, amount_untaxed_l2=amount, amount_tax_l2=0,
        is_reversal=False,
    )
    db.add(move)
    db.flush()
    for code, debit, credit in ((INVENTORY_GOODS, amount, 0), (PAID_IN_CAPITAL, 0, amount)):
        row = db.query(LedgerAccount).filter_by(
            ledger_id=ledger.id, code=code).one()
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=row.id,
            debit_l2=debit, credit_l2=credit, name="测试错账"))
    db.flush()
    move.state = "posted"
    db.commit()
    return move.id


def _manual_inventory_credit(db, day, amount=15):
    """在指定日期注入一张存货减记、权益同步减记的手工凭证（模拟部分更正）。"""
    account = db.query(Account).filter(Account.id == get_account_id()).one()
    ledger = db.query(Ledger).filter(Ledger.code == account.code).one()
    journal = db.query(AccountJournal).filter(
        AccountJournal.ledger_id == ledger.id).first()
    move = AccountMove(
        ledger_id=ledger.id,
        journal_id=journal.id if journal is not None else None,
        name="TEST-C-CREDIT", move_type="entry", date_l1=day,
        state="draft", source_type="manual", source_id=49702,
        amount_total_l2=amount, amount_untaxed_l2=amount, amount_tax_l2=0,
        is_reversal=False,
    )
    db.add(move)
    db.flush()
    for code, debit, credit in ((PAID_IN_CAPITAL, amount, 0), (INVENTORY_GOODS, 0, amount)):
        row = db.query(LedgerAccount).filter_by(
            ledger_id=ledger.id, code=code).one()
        db.add(AccountMoveLine(
            move_id=move.id, ledger_account_id=row.id,
            debit_l2=debit, credit_l2=credit, name="测试部分更正"))
    db.flush()
    move.state = "posted"
    db.commit()


def _reverse_manual_move(db, move_id, day):
    """构造手工凭证的正式冲红分录（日期为 day），原凭证保留。"""
    move = db.get(AccountMove, move_id)
    lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
    reversal = AccountMove(
        ledger_id=move.ledger_id, journal_id=move.journal_id,
        name="TEST-C-REV", move_type="entry", date_l1=day,
        state="draft", source_type="manual", source_id=move.source_id + 1,
        amount_total_l2=move.amount_total_l2,
        amount_untaxed_l2=move.amount_untaxed_l2,
        amount_tax_l2=move.amount_tax_l2,
        is_reversal=True, reversed_entry_id=move.id,
    )
    db.add(reversal)
    db.flush()
    for line in lines:
        db.add(AccountMoveLine(
            move_id=reversal.id, ledger_account_id=line.ledger_account_id,
            debit_l2=line.credit_l2, credit_l2=line.debit_l2, name="测试冲红"))
    db.flush()
    reversal.state = "posted"
    db.commit()


class TestContinuousMonthsConsistency:
    def test_连续三个月错账_预览执行报表核对独立核对与历史回放逐项一致(
            self, client, db):
        order_id, _product_id, _original_customer = sale._create(client)
        order = db.get(SaleOrder, order_id)
        assert order is not None
        other_customer_id, _ = api_create_customer(client, _h())
        db.load_history((order, {"customer_id": other_customer_id}))

        july_order_id, july_customer_id = linked._sale(
            client, "虚构七月客户" + uuid.uuid4().hex[:5])
        invoice_id = linked._out_invoice_id(db, july_order_id)
        receipt_resp = linked._receipt(
            client, amount="1.00", related_entity_type="invoice",
            related_entity_id=invoice_id)
        assert receipt_resp.status_code == 200, receipt_resp.text
        db.rollback()

        for day, month in (("2026-06-30", "2026-06"), ("2026-07-31", "2026-07"),
                           ("2026-08-31", "2026-08")):
            reconcile = _reconcile(client, day)
            history = _replay(client, month)
            summary = _summary(client, day)
            preview = shared485._preview(client, month)

            reconcile_keys = sorted(
                item["key"] for item in reconcile["items"]
                if item["status"] == "difference"
                and item["category"] == "receivable_by_customer"
            )
            history_keys = sorted(
                item["key"] for item in history["months"][-1]["items"]
                if item["category"] == "receivable_by_customer"
            )
            assert reconcile_keys, (month, reconcile["items"])
            assert reconcile_keys == history_keys, month

            business = _by_key(summary)["business_reconciliation"]
            assert business["history_error_count"] == len(history_keys), month
            assert sorted(
                row["key"] for row in business["history_errors"]
            ) == history_keys, month
            assert sorted(
                row["key"] for row in business["confirmed_errors"]
            ) == sorted(
                item["key"] for item in reconcile["items"]
                if item["status"] == "difference"
            ), month

            # 同一对象不重复列：预览、报表核对、执行返回的阻断项逐项一致
            preview_blockers = _business_blockers(preview["blockers"])
            summary_blockers = _business_blockers(
                summary["release_conditions"]["blockers"])
            assert preview_blockers == summary_blockers, month
            assert preview_blockers, month
            assert all(
                condition == "object_mismatch"
                for condition, _keys in preview_blockers
            ), preview_blockers
            for _condition, keys in preview_blockers:
                assert len(keys) == len(set(keys)), keys

            assert preview["can_close"] is False
            assert _by_key(summary)["month_end"]["state"] == "blocked"
            close = shared485._post_close(client, period=month)
            assert close.status_code == 422, close.text
            error = close.json()["error"]
            assert error["data"]["stage"] == "pre_check"
            assert _business_blockers(error["data"]["blockers"]) == preview_blockers

            # 阻断明细带首次、最后确认金额与本期金额；不是 0 也不是空
            blocker = next(
                row for row in preview["blockers"]
                if row.get("detail_kind") == "confirmed_error"
            )
            assert blocker["items"], blocker
            for item in blocker["items"]:
                assert item["category"] == "receivable_by_customer"
                assert item["first_anomaly_month"] == "2026-06"
                assert item["last_confirmed_month"] == month
                assert item["last_confirmed_amount"] == "202.00"
                assert item["current_difference_amount"] == "202.00"
                assert item["last_seen_month"] == month
                assert item["lifecycle"] == (
                    "new" if month == "2026-06" else "carried_over")
                assert item["round"] == 1

        # 无业务月份也不因本月无新业务而放行
        august = _replay(client, "2026-08")
        assert august["summary"]["active_anomalies"] >= 2
        assert august["summary"]["corrected_anomalies"] == 0


class TestPendingKeepsLastConfirmedAmount:
    def test_存货待核月_旧错保留20元且本期差额未知为None(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        _july_purchase_missing_deduction(client, db)

        july = _replay(client, "2026-07")
        july_item = next(
            row for row in july["months"][-1]["items"]
            if row["category"] == "inventory_gl_value")
        assert july_item["lifecycle"] == "unreviewed"
        assert july_item["unreviewed_kind"] == "pending"
        assert july_item["last_confirmed_amount"] == "20.00"
        assert july_item["current_difference_amount"] is None

        reconcile = _reconcile(client, "2026-07-31")
        assert reconcile["status"] == "needs_review"
        assert not any(
            item["category"] == "inventory_gl_value"
            and item["status"] == "difference"
            for item in reconcile["items"]
        )

        summary = _summary(client, "2026-07-31")
        business = _by_key(summary)["business_reconciliation"]
        assert business["history_error_count"] == 1
        row = business["history_errors"][0]
        assert row["category"] == "inventory_gl_value"
        assert row["last_confirmed_month"] == "2026-06"
        assert row["last_confirmed_amount"] == "20.00"
        assert row["current_difference_amount"] is None
        assert row["unreviewed_reason"]

        preview = shared485._preview(client, "2026-07")
        assert preview["can_close"] is False
        preview_business = _by_key(preview["reconciliation"])[
            "business_reconciliation"]
        assert [
            (row["key"], row["last_confirmed_amount"],
             row["current_difference_amount"])
            for row in preview_business["history_errors"]
        ] == [
            (row["key"], row["last_confirmed_amount"],
             row["current_difference_amount"])
            for row in business["history_errors"]
        ]
        preview_blockers = _business_blockers(preview["blockers"])
        summary_blockers = _business_blockers(
            summary["release_conditions"]["blockers"])
        assert preview_blockers == summary_blockers
        assert preview_blockers == [
            ("unexplained_internal_difference", (row["key"],)),
        ]
        blocker = next(
            row for row in summary["release_conditions"]["blockers"]
            if row.get("detail_kind") == "confirmed_error")
        item = blocker["items"][0]
        assert item["last_confirmed_month"] == "2026-06"
        assert item["last_confirmed_amount"] == "20.00"
        assert item["current_difference_amount"] is None
        assert item["unreviewed_reason"]

        before = _fingerprint(db)
        close = shared485._post_close(client, period="2026-07")
        assert close.status_code == 422, close.text
        error = close.json()["error"]
        assert _business_blockers(error["data"]["blockers"]) == preview_blockers
        assert _fingerprint(db) == before


class TestDailyCutoff:
    def test_日报按截止日不借未来更正_月末与月结预检一致(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        db.expire_all()
        manual = db.query(AccountMove).filter_by(
            source_type="manual", source_id=3506, is_reversal=False).one()
        _reverse_manual_move(db, manual.id, date(2026, 7, 20))

        # 7 月 15 日：7 月 20 日的冲红尚未发生，6 月旧错继续阻断
        mid = _summary(client, "2026-07-15")
        mid_business = _by_key(mid)["business_reconciliation"]
        assert mid_business["history_error_count"] == 1
        mid_row = mid_business["history_errors"][0]
        assert mid_row["category"] == "inventory_gl_value"
        assert mid_row["first_anomaly_month"] == "2026-06"
        # 截止 7 月 15 日仍能看到 7 月当期差异，最后确认月为 2026-07
        assert mid_row["last_confirmed_month"] == "2026-07"
        assert mid_row["last_confirmed_amount"] == "20.00"
        assert mid_row["current_difference_amount"] == "20.00"
        assert mid_row["last_seen_month"] == "2026-07"
        assert mid["release_conditions"]["ready"] is False
        assert _by_key(mid)["month_end"]["state"] == "blocked"
        mid_blocker = next(
            row for row in mid["release_conditions"]["blockers"]
            if row.get("detail_kind") == "confirmed_error")
        assert mid_blocker["items"][0]["last_confirmed_amount"] == "20.00"
        assert mid_blocker["items"][0]["current_difference_amount"] == "20.00"

        # 7 月 31 日：冲红已生效并有独立相符证据，不再阻断，与月结预检一致
        end = _summary(client, "2026-07-31")
        end_business = _by_key(end)["business_reconciliation"]
        assert end_business["history_error_count"] == 0
        assert end_business["history_errors"] == []
        assert end_business["history_resolved_count"] == 1
        resolved = end_business["history_resolved"][0]
        assert resolved["category"] == "inventory_gl_value"
        assert resolved["cleared_in_month"] == "2026-07"
        assert resolved["resolution_evidence"]["basis"] == "object_evidence"
        assert resolved["resolution_evidence"]["evidence_identity"] == "independent"
        assert resolved["resolution_evidence"]["object"]["key"] == resolved["key"]
        assert end["release_conditions"]["ready"] is True
        assert _by_key(end)["month_end"]["state"] == "ready"
        preview = shared485._preview(client, "2026-07")
        assert preview["can_close"] is True, preview["blockers"]
        preview_business = _by_key(preview["reconciliation"])[
            "business_reconciliation"]
        assert preview_business["history_error_count"] == 0
        assert preview_business["history_resolved_count"] == 1
        assert preview_business["confirmed_errors"] == []

        july_history = _replay(client, "2026-07")
        corrected = july_history["months"][-1]["corrected_items"]
        assert any(
            row["category"] == "inventory_gl_value"
            and row.get("resolution_evidence", {}).get("evidence_identity")
            == "independent"
            for row in corrected
        ), corrected
        assert july_history["summary"]["corrected_anomalies"] >= 1


class TestRepeatedClickIdempotent:
    def test_重复点击月结_幂等不重复结转不改期间状态(self, client, db):
        shared485._clean_sale_receipt(client)
        first = shared485._post_close(client, period="2026-06")
        assert first.status_code == 200, first.text
        assert first.json()["period_close"]["voucher_posted"] is True
        db.expire_all()
        before = _fingerprint(db)

        second = shared485._post_close(client, period="2026-06")
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["period_close"]["status"] == "skipped"
        assert "已结转过" in body["period_close"]["msg"]
        assert body["closed_state"]["closed"] is True

        db.expire_all()
        after = _fingerprint(db)
        for key in ("stock_moves", "moves", "lines", "inventory", "banks",
                    "openings", "receipts", "payments", "bank_transactions"):
            assert after[key] == before[key], key
        periods = shared485._period_rows(db)
        assert len(periods) == 1 and periods[0].state == "closed"
        assert shared485._preview(client, "2026-06")["closed_state"]["closed"] is True


class TestCleanLinkedReceipt:
    def test_无错对照_正常挂票收款月结通过且无历史错账(self, client, db):
        order_id, _customer_id = linked._sale(
            client, "虚构正常挂票客户" + uuid.uuid4().hex[:5])
        invoice_id = linked._out_invoice_id(db, order_id)
        receipt = linked._receipt(
            client, amount="101.00", related_entity_type="invoice",
            related_entity_id=invoice_id)
        assert receipt.status_code == 200, receipt.text
        db.rollback()

        reconcile = _reconcile(client, "2026-07-31")
        assert reconcile["status"] == "passed", reconcile["items"]
        assert not any(
            "receivable_by_customer" in (row.get("categories") or [])
            for row in reconcile["coverage"]["skipped"]
        )
        evidence = [
            row for row in reconcile["object_results"]
            if row["category"] == "receivable_by_customer"
            and row["outcome"] == "matched"
        ]
        assert evidence, reconcile["object_results"]
        history = _replay(client, "2026-07")
        assert history["summary"]["active_anomalies"] == 0
        summary = _summary(client, "2026-07-31")
        business = _by_key(summary)["business_reconciliation"]
        assert business["history_error_count"] == 0
        assert business["history_errors"] == []
        preview = shared485._preview(client, "2026-07")
        assert preview["can_close"] is True, preview["blockers"]
        close = shared485._post_close(client, period="2026-07")
        assert close.status_code == 200, close.text
        assert close.json()["closed_state"]["closed"] is True


class TestPartialCorrection:
    def test_部分更正剩5元_继续阻断并更新确认金额_正式冲红后解除(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        _manual_inventory_credit(db, date(2026, 7, 10), 15)

        july = _replay(client, "2026-07")
        item = next(
            row for row in july["months"][-1]["items"]
            if row["category"] == "inventory_gl_value")
        assert item["lifecycle"] == "carried_over"
        assert item["first_anomaly_month"] == "2026-06"
        assert item["last_confirmed_month"] == "2026-07"
        assert item["last_confirmed_amount"] == "5.00"
        assert item["current_difference_amount"] == "5.00"
        assert item["difference_amount"] == "5.00"

        preview = shared485._preview(client, "2026-07")
        assert preview["can_close"] is False
        blocker = next(
            row for row in preview["blockers"]
            if row.get("detail_kind") == "confirmed_error")
        assert blocker["items"][0]["last_confirmed_amount"] == "5.00"
        assert blocker["items"][0]["current_difference_amount"] == "5.00"
        assert shared485._post_close(client, period="2026-07").status_code == 422

        # 8 月正式冲红两张手工凭证：旧错解除并留下独立依据
        db.expire_all()
        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "manual",
            AccountMove.is_reversal == False,  # noqa: E712
        ).order_by(AccountMove.id.asc()).all()
        assert len(moves) == 2
        for move in moves:
            _reverse_manual_move(db, move.id, date(2026, 8, 5))

        august = _replay(client, "2026-08")
        record = august["months"][-1]
        assert record["items"] == []
        corrected = next(
            row for row in record["corrected_items"]
            if row["category"] == "inventory_gl_value")
        assert corrected["lifecycle"] == "corrected"
        assert corrected["resolution_evidence"]["evidence_identity"] == "independent"
        assert corrected["resolution_evidence"]["basis"] == "object_evidence"
        summary = _summary(client, "2026-08-31")
        business = _by_key(summary)["business_reconciliation"]
        assert business["history_error_count"] == 0
        assert business["history_resolved_count"] == 1
        assert shared485._preview(client, "2026-08")["can_close"] is True


class TestNoPnlAndForceRecompute:
    def test_无损益月份与强制重算同样拦截_失败整笔回滚(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        _opening(client, date_str="2026-06-01", inventory="500",
                 capital="500", items=[(pid, 10, "50")])
        june = shared485._post_close(client, period="2026-06")
        assert june.status_code == 200, june.text
        assert june.json()["period_close"]["voucher_posted"] is False
        july = shared485._post_close(client, period="2026-07")
        assert july.status_code == 200, july.text
        assert july.json()["period_close"]["voucher_posted"] is False
        db.expire_all()
        periods = shared485._period_rows(db, "2026-07")
        assert len(periods) == 1 and periods[0].state == "closed"

        _manual_overstatement(db, date(2026, 7, 15), 20)
        before = _fingerprint(db)

        preview = shared485._preview(client, "2026-07")
        assert preview["can_close"] is False
        assert preview["closed_state"]["closed"] is True
        summary = _summary(client, "2026-07-31")
        business = _by_key(summary)["business_reconciliation"]
        assert business["history_error_count"] == 1
        row = business["history_errors"][0]
        assert row["category"] == "inventory_gl_value"
        assert row["first_anomaly_month"] == "2026-07"
        assert row["last_confirmed_month"] == "2026-07"
        assert row["last_confirmed_amount"] == "20.00"
        assert row["current_difference_amount"] == "20.00"
        preview_blockers = _business_blockers(preview["blockers"])
        assert preview_blockers == _business_blockers(
            summary["release_conditions"]["blockers"])

        close = shared485._post_close(client, period="2026-07")
        assert close.status_code == 422, close.text
        error = close.json()["error"]
        assert error["data"]["stage"] == "pre_check"
        assert _business_blockers(error["data"]["blockers"]) == preview_blockers
        assert _fingerprint(db) == before

        force = shared485._post_close(client, period="2026-07", force=True)
        assert force.status_code == 422, force.text
        force_error = force.json()["error"]
        assert force_error["data"]["stage"] == "pre_check"
        assert _business_blockers(
            force_error["data"]["blockers"]) == preview_blockers
        assert _fingerprint(db) == before
        db.expire_all()
        periods = shared485._period_rows(db, "2026-07")
        assert len(periods) == 1 and periods[0].state == "closed"
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "period_close").count() == 0
