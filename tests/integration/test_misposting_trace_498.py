"""#498 错账追踪 D：更正后再次取证。

验收覆盖：
1. 原日期冲红：收款凭证与现金流缺凭证两项分别取证（原凭证、冲红关联、金额方向、
   账本、业务日期、受影响月份），保留原凭证与审计，逐项解除；
2. 原项解除后仍有其他错误时，这一条已清与全账可结分开输出，继续阻断；
3. 跨月更正：6 月存货差异 7 月冲红后解除，不把未来更正回填到 6 月；
4. 未知键、空区间、只有用户给的更正日期、来源存在但无冲红证据，一律不能返回已清除；
5. 更正早于查询起点时向前取证，但不扩大用户看到的月份；
6. 独立银行流水缺凭证确认性质生成凭证后，单独取证解除。
"""
from datetime import date

import pytest

from factories import (
    api_create_bank_account,
    api_create_customer,
    api_create_product,
)
from models import AccountMove, BankTransaction
from operation_result import EntityType
from test_support.reconciliation_fixtures import _h
from test_support.reconciliation_fixtures import setup_202_error as _setup_202_error
from tests.integration import test_correction_flow_483 as corr
from tests.integration import test_misposting_trace_497 as trace497
from tests.integration import test_sale_items_edit as sale
from tests.integration.test_misposting_trace_495 import _inject_inventory_overstatement

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _fresh_each_test(fresh_tables):
    yield


def _item_by_category(items, category):
    matched = [item for item in items if item["category"] == category]
    assert len(matched) == 1, items
    return matched[0]


class TestSameDateReversalEvidence:
    def test_原日期冲红_收款凭证与现金流缺凭证分别取证解除(self, client, db):
        ctx = _setup_202_error(client, db)
        items = corr._list(client, start_month="2026-06", end_month="2026-07")["items"]
        receipt_key = _item_by_category(items, "receipt_voucher")["key"]
        missing_key = _item_by_category(items, "cash_flow_voucher_missing")["key"]

        # 冲红前：只有用户给的更正日期，不能解除
        before = corr._recheck(
            client, anomaly_key=receipt_key, correction_month="2026-06",
            end_month="2026-07")
        assert before["anomaly_status"] == "active"
        assert before["anomaly_cleared"] is False
        assert before["item_cleared"] is False
        assert before["resolution_evidence"] is None
        assert before["evidence_status"] == "none"
        assert before["ledger_ready"] is False
        assert before["ledger_blockers"]

        resp = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )
        assert resp.status_code == 200, resp.text
        reversal_id = resp.json()["reversal_move_id"]
        db.expire_all()
        original = db.query(AccountMove).filter(AccountMove.id == ctx["voucher_id"]).one()
        assert original.state == "posted" and original.is_reversal is False
        reversal = db.query(AccountMove).filter(AccountMove.id == reversal_id).one()
        assert reversal.is_reversal is True
        assert reversal.reversed_entry_id == ctx["voucher_id"]
        fingerprint = corr._fingerprint(db)

        receipt_recheck = corr._recheck(
            client, anomaly_key=receipt_key, correction_month="2026-06",
            end_month="2026-07")
        assert receipt_recheck["anomaly_status"] == "absent"
        assert receipt_recheck["anomaly_status_label"] == "未再出现"
        assert receipt_recheck["anomaly_cleared"] is True
        assert receipt_recheck["item_cleared"] is True
        assert receipt_recheck["cleared_in_month"] == "2026-06"
        assert receipt_recheck["evidence_status"] == "verified"
        assert receipt_recheck["correction_month_matches_evidence"] is True
        assert receipt_recheck["status"] == "cleared"
        assert receipt_recheck["ledger_ready"] is True
        assert receipt_recheck["ledger_blockers"] == []
        receipt_evidence = receipt_recheck["resolution_evidence"]
        assert receipt_evidence["category"] == "receipt_voucher"
        assert receipt_evidence["evidence_identity"] == "independent"
        assert receipt_evidence["outcome"] == "verified_resolved"
        assert receipt_evidence["basis"] == "reversal_recheck"
        assert receipt_evidence["source_document"]["id"] == ctx["receipt_id"]
        assert receipt_evidence["original_voucher"]["id"] == ctx["voucher_id"]
        assert receipt_evidence["reversal_voucher"]["id"] == reversal_id
        assert receipt_evidence["reversal_voucher"]["reversed_entry_id"] == ctx["voucher_id"]
        assert receipt_evidence["original_voucher"]["date"] == ctx["voucher_date"]
        assert receipt_evidence["reversal_voucher"]["date"] == ctx["voucher_date"]
        assert receipt_evidence["business_date"] == ctx["voucher_date"]
        assert receipt_evidence["reversal_date"] == ctx["voucher_date"]
        assert receipt_evidence["amount"] == "202.00"
        assert receipt_evidence["direction"] == "reversed"
        assert receipt_evidence["ledger_id"] is not None
        assert receipt_evidence["resolved_month"] == "2026-06"
        assert receipt_evidence["affected_months"] == ["2026-06"]
        assert all(receipt_evidence["checks"].values())
        assert receipt_evidence["source_refs"] == [{
            "source_type": EntityType.RECEIPT.value,
            "source_id": str(ctx["receipt_id"]),
        }]

        missing_recheck = corr._recheck(
            client, anomaly_key=missing_key, correction_month="2026-06",
            end_month="2026-07")
        assert missing_recheck["anomaly_status"] == "absent"
        assert missing_recheck["anomaly_cleared"] is True
        assert missing_recheck["item_cleared"] is True
        assert missing_recheck["cleared_in_month"] == "2026-06"
        assert missing_recheck["evidence_status"] == "verified"
        assert missing_recheck["status"] == "cleared"
        assert missing_recheck["ledger_ready"] is True
        missing_evidence = missing_recheck["resolution_evidence"]
        assert missing_evidence["category"] == "cash_flow_voucher_missing"
        assert missing_evidence["evidence_identity"] == "independent"
        assert missing_evidence["outcome"] == "verified_resolved"
        assert missing_evidence["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert missing_evidence["source_document"]["id"] == ctx["mirror_tx_id"]
        assert missing_evidence["flow"]["id"] == ctx["mirror_tx_id"]
        assert missing_evidence["flow"]["direction"] == "outflow"
        assert missing_evidence["flow"]["amount"] == "202.00"
        assert missing_evidence["mirror_receipt"]["original_receipt_id"] == ctx["receipt_id"]
        assert missing_evidence["original_voucher"]["id"] == ctx["voucher_id"]
        assert missing_evidence["reversal_voucher"]["id"] == reversal_id
        assert missing_evidence["amount"] == "202.00"
        assert missing_evidence["resolved_month"] == "2026-06"
        assert missing_evidence["affected_months"] == ["2026-06"]
        assert all(missing_evidence["checks"].values())
        assert missing_evidence["source_refs"] == receipt_evidence["source_refs"]

        # 两项分别取证：类别、对象键、来源文档不同
        assert receipt_evidence["object"]["key"] == receipt_key
        assert missing_evidence["object"]["key"] == missing_key
        assert receipt_evidence["source_document"] != missing_evidence["source_document"]
        assert receipt_evidence["original_voucher"] == missing_evidence["original_voucher"]
        assert corr._fingerprint(db) == fingerprint

    def test_原项解除后仍有其他错误_继续阻断且分开输出全账可结(self, client, db):
        ctx = _setup_202_error(client, db)
        trace497._manual_overstatement(db, date(2026, 6, 15), 20)
        items = corr._list(client, start_month="2026-06", end_month="2026-07")["items"]
        receipt_key = _item_by_category(items, "receipt_voucher")["key"]
        inventory_key = _item_by_category(items, "inventory_gl_value")["key"]

        resp = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )
        assert resp.status_code == 200, resp.text

        receipt_recheck = corr._recheck(
            client, anomaly_key=receipt_key, correction_month="2026-06",
            end_month="2026-07")
        assert receipt_recheck["anomaly_cleared"] is True
        assert receipt_recheck["item_cleared"] is True
        assert receipt_recheck["status"] == "cleared_with_remaining"
        assert receipt_recheck["remaining"]["active_differences"] > 0
        assert inventory_key in receipt_recheck["remaining"]["active_keys"]
        assert receipt_recheck["ledger_ready"] is False
        assert receipt_recheck["ledger_blockers"]

        inventory_recheck = corr._recheck(
            client, anomaly_key=inventory_key, end_month="2026-07")
        assert inventory_recheck["anomaly_status"] == "active"
        assert inventory_recheck["anomaly_cleared"] is False
        assert inventory_recheck["item_cleared"] is False
        assert inventory_recheck["status"] == "still_active"
        assert inventory_recheck["ledger_ready"] is False


class TestCrossMonthCorrection:
    def test_跨月更正_六月差异七月冲红解除且不回填六月(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        db.expire_all()
        manual = db.query(AccountMove).filter_by(
            source_type="manual", source_id=3506, is_reversal=False).one()
        trace497._reverse_manual_move(db, manual.id, date(2026, 7, 20))

        june_items = corr._list(
            client, start_month="2026-06", end_month="2026-06")["items"]
        key = _item_by_category(june_items, "inventory_gl_value")["key"]

        recheck = corr._recheck(
            client, anomaly_key=key, start_month="2026-06", end_month="2026-07")
        assert recheck["anomaly_status"] == "corrected"
        assert recheck["cleared_in_month"] == "2026-07"
        assert recheck["anomaly_cleared"] is True
        assert recheck["item_cleared"] is True
        assert recheck["evidence_status"] == "verified"
        assert recheck["status"] == "cleared"
        evidence = recheck["resolution_evidence"]
        assert evidence["basis"] == "object_evidence"
        assert evidence["evidence_identity"] == "independent"
        assert evidence["object"]["key"] == key
        assert evidence["as_of"] == "2026-07-31"
        assert evidence["expected"] == evidence["actual"]
        assert evidence["expected"] is not None
        assert [row["month"] for row in recheck["recheck_months"]] == ["2026-07"]
        assert recheck["recheck_months"][0]["anomaly_state"] == "corrected"
        assert recheck["correction_month_matches_evidence"] is None

        # 用户把更正月份写成 6 月：不能把 7 月的冲红借来解除 6 月的差异
        backdated = corr._recheck(
            client, anomaly_key=key, correction_month="2026-06", end_month="2026-07")
        assert backdated["cleared_in_month"] == "2026-07"
        assert backdated["anomaly_cleared"] is False
        assert backdated["item_cleared"] is False
        assert backdated["status"] == "still_active"
        assert backdated["correction_month_matches_evidence"] is False
        months = {row["month"]: row for row in backdated["recheck_months"]}
        assert months["2026-06"]["anomaly_state"] == "active"
        assert months["2026-07"]["anomaly_state"] == "corrected"

    def test_更正早于查询起点_向前取证但不扩大输出月份(self, client, db):
        sale._seed_stock(client, 2)
        _inject_inventory_overstatement(db, 20)
        db.expire_all()
        manual = db.query(AccountMove).filter_by(
            source_type="manual", source_id=3506, is_reversal=False).one()
        trace497._reverse_manual_move(db, manual.id, date(2026, 7, 20))
        june_items = corr._list(
            client, start_month="2026-06", end_month="2026-06")["items"]
        key = _item_by_category(june_items, "inventory_gl_value")["key"]

        recheck = corr._recheck(
            client, anomaly_key=key, start_month="2026-08", end_month="2026-08")
        assert recheck["anomaly_cleared"] is True
        assert recheck["evidence_status"] == "verified"
        assert recheck["cleared_in_month"] == "2026-07"
        assert recheck["lookback_used"] is True
        assert [row["month"] for row in recheck["recheck_months"]] == ["2026-08"]
        assert recheck["recheck_months"][0]["anomaly_state"] == "absent"
        assert recheck["resolution_evidence"]["object"]["key"] == key

    def test_原日期冲红后从后续月份查询_向前取证但不扩大输出月份(self, client, db):
        ctx = _setup_202_error(client, db)
        items = corr._list(client, start_month="2026-06", end_month="2026-06")["items"]
        receipt_key = _item_by_category(items, "receipt_voucher")["key"]
        resp = client.post(
            f"/api/finance/journal/moves/{ctx['voucher_id']}/reverse",
            headers=_h(),
        )
        assert resp.status_code == 200, resp.text

        recheck = corr._recheck(
            client, anomaly_key=receipt_key, start_month="2026-07", end_month="2026-07")
        assert recheck["anomaly_cleared"] is True
        assert recheck["anomaly_status"] == "absent"
        assert recheck["evidence_status"] == "verified"
        assert recheck["cleared_in_month"] == "2026-06"
        assert [row["month"] for row in recheck["recheck_months"]] == ["2026-07"]
        evidence = recheck["resolution_evidence"]
        assert evidence["affected_months"] == ["2026-06"]
        assert evidence["original_voucher"]["id"] == ctx["voucher_id"]


class TestInvalidAndInsufficientEvidence:
    def test_未知键与空区间按校验错误处理_不返回已清除(self, client, db):
        ctx = _setup_202_error(client, db)

        unknown = client.get(
            "/api/accounting/correction-recheck",
            params={
                "anomaly_key": (
                    f"funds_counterparties:receipt_voucher:"
                    f"{EntityType.RECEIPT.value}:999999"),
            },
            headers=_h(),
        )
        assert unknown.status_code == 422, unknown.text
        err = unknown.json()["error"]
        assert err["code"] == "CORRECTION_REQUEST_INVALID"
        assert "未找到差异项" in err["data"]["details"]

        malformed = client.get(
            "/api/accounting/correction-recheck",
            params={"anomaly_key": "bad-key"},
            headers=_h(),
        )
        assert malformed.status_code == 422, malformed.text
        assert malformed.json()["error"]["code"] == "CORRECTION_REQUEST_INVALID"

        wrong_kind = client.get(
            "/api/accounting/correction-recheck",
            params={
                "anomaly_key": (
                    f"funds_counterparties:receipt_voucher:"
                    f"{EntityType.BANK_ENTRY.value}:{ctx['mirror_tx_id']}"),
            },
            headers=_h(),
        )
        assert wrong_kind.status_code == 422, wrong_kind.text
        assert wrong_kind.json()["error"]["code"] == "CORRECTION_REQUEST_INVALID"

        empty_range = client.get(
            "/api/accounting/correction-recheck",
            params={
                "anomaly_key": (
                    f"funds_counterparties:receipt_voucher:"
                    f"{EntityType.RECEIPT.value}:{ctx['receipt_id']}"),
                "start_month": "2026-08",
                "end_month": "2026-07",
            },
            headers=_h(),
        )
        assert empty_range.status_code == 422, empty_range.text
        err = empty_range.json()["error"]
        assert err["code"] == "CORRECTION_REQUEST_INVALID"
        assert "开始月份不能晚于结束月份" in err["data"]["details"]

    def test_来源存在但无冲红证据_只给更正日期也不能解除(self, client, db):
        h = _h()
        pid, _ = api_create_product(client, h)
        customer_id, _ = api_create_customer(client, h)
        bank_id, _ = api_create_bank_account(client, h)
        corr._opening(client, inventory="100", capital="100", items=[(pid, 20, "5")])
        sale_id = corr._no_invoice_sale(
            client, pid, 1, "202.00", date_str="2026-06-10", customer_id=customer_id)
        receipt_id = corr._receipt(
            client, sale_id, bank_id, "202.00", date_str="2026-06-20")
        key = (
            f"funds_counterparties:receipt_voucher:"
            f"{EntityType.RECEIPT.value}:{receipt_id}")
        before = corr._fingerprint(db)

        recheck = corr._recheck(
            client, anomaly_key=key, correction_month="2026-06",
            end_month="2026-06")
        assert recheck["anomaly_status"] == "unreviewed"
        assert recheck["anomaly_status_label"] == "未复核"
        assert recheck["anomaly_cleared"] is False
        assert recheck["item_cleared"] is False
        assert recheck["evidence_status"] == "insufficient"
        assert recheck["resolution_evidence"] is None
        assert "冲销记录" in recheck["unreviewed_reason"]
        assert recheck["status"] == "unreviewed"
        assert recheck["status_label"] == "未复核"
        assert recheck["cleared_in_month"] is None
        assert recheck["correction_month_matches_evidence"] is None
        assert "未复核" in recheck["note"]
        # 这一条未清除，但全账本身没有其他错误：两件事分开输出
        assert recheck["ledger_ready"] is True
        assert corr._fingerprint(db) == before

        # 无更正日期同样不能凭查询为空解除
        no_date = corr._recheck(
            client, anomaly_key=key, end_month="2026-06")
        assert no_date["anomaly_cleared"] is False
        assert no_date["status"] == "unreviewed"
        assert no_date["unreviewed_reason"]

    def test_冲红未生效时复核仍报差异存在(self, client, db):
        ctx = _setup_202_error(client, db)
        items = corr._list(client, start_month="2026-06", end_month="2026-06")["items"]
        missing_key = _item_by_category(items, "cash_flow_voucher_missing")["key"]
        recheck = corr._recheck(
            client, anomaly_key=missing_key, correction_month="2026-06",
            end_month="2026-06")
        assert recheck["anomaly_status"] == "active"
        assert recheck["anomaly_cleared"] is False
        assert recheck["resolution_evidence"] is None
        assert recheck["status"] == "still_active"
        assert recheck["ledger_ready"] is False


class TestIndependentBankFlowEvidence:
    def test_独立流水缺凭证_确认性质生成凭证后单独取证解除(self, client, db):
        h = _h()
        bank_id, _ = api_create_bank_account(client, h)
        corr._opening(client, bank="1000", capital="1000")
        tx_id = corr._manual_bank_tx(
            client, bank_id, "outflow", "10.00", "2026-06-15", "银行手续费")
        corr._classify(client, tx_id, "CF05")

        items = corr._list(client, start_month="2026-06", end_month="2026-06")["items"]
        item = _item_by_category(items, "cash_flow_voucher_missing")
        key = item["key"]
        assert key.endswith(f"{EntityType.BANK_ENTRY.value}:{tx_id}")
        before = corr._recheck(
            client, anomaly_key=key, end_month="2026-06")
        assert before["anomaly_status"] == "active"
        assert before["anomaly_cleared"] is False

        resp = client.post(
            f"/api/bank-transactions/{tx_id}/recognize",
            json={"entry_type": "bank_fee", "basis": "银行回单"},
            headers=h,
        )
        assert resp.status_code == 200, resp.text
        fingerprint = corr._fingerprint(db)

        recheck = corr._recheck(
            client, anomaly_key=key, correction_month="2026-06",
            end_month="2026-06")
        assert recheck["anomaly_status"] == "absent"
        assert recheck["anomaly_cleared"] is True
        assert recheck["item_cleared"] is True
        assert recheck["cleared_in_month"] == "2026-06"
        assert recheck["evidence_status"] == "verified"
        assert recheck["status"] == "cleared"
        evidence = recheck["resolution_evidence"]
        assert evidence["category"] == "cash_flow_voucher_missing"
        assert evidence["evidence_identity"] == "independent"
        assert evidence["source_document"]["kind"] == EntityType.BANK_ENTRY.value
        assert evidence["source_document"]["id"] == tx_id
        assert evidence["flow"]["id"] == tx_id
        assert evidence["flow"]["direction"] == "outflow"
        assert evidence["flow"]["amount"] == "10.00"
        assert evidence["voucher"]["id"] is not None
        assert evidence["voucher"]["state"] == "posted"
        assert evidence["voucher"]["source_type"] == EntityType.BANK_ENTRY.value
        assert evidence["voucher"]["source_id"] == tx_id
        assert evidence["amount"] == "10.00"
        assert evidence["direction"] == "outflow"
        assert evidence["business_date"] == "2026-06-15"
        assert evidence["resolved_month"] == "2026-06"
        assert evidence["affected_months"] == ["2026-06"]
        assert all(evidence["checks"].values())
        assert evidence["source_refs"] == [{
            "source_type": EntityType.BANK_ENTRY.value,
            "source_id": str(tx_id),
        }]
        assert corr._fingerprint(db) == fingerprint

        # 原流水与凭证保留，不删除、不覆盖
        db.expire_all()
        tx = db.query(BankTransaction).filter(BankTransaction.id == tx_id).one()
        assert tx.id == tx_id
        voucher = db.query(AccountMove).filter(
            AccountMove.id == evidence["voucher"]["id"]).one()
        assert voucher.state == "posted"
        assert voucher.is_reversal is False
