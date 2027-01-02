"""#497 月结放行合并：本期差异与历史旧错按对象去重并带上确认进度。"""
from services.reconciliation_business import business_check_view
from services.observation_period import (
    CONDITION_OBJECT_MISMATCH,
    CONDITION_UNEXPLAINED_DIFFERENCE,
    evaluate_release_conditions,
)
from tests.unit.test_observation_period_484 import _bank, _item, _result


class TestReleaseMerge:
    def test_本期差异与历史旧错同键去重并带上确认进度(self):
        key = "funds_counterparties:receivable_by_customer:sale_order:7"
        item = _item("receivable_by_customer",
                     root_cause="receivable_order_customer_mismatch",
                     difference_amount="202.00")
        item["key"] = key
        business = business_check_view(_result([item]), history_errors=[{
            "key": key,
            "round": 1,
            "category": "receivable_by_customer",
            "root_cause": "receivable_order_customer_mismatch",
            "blocking_condition": CONDITION_OBJECT_MISMATCH,
            "first_anomaly_month": "2026-06",
            "last_confirmed_month": "2026-06",
            "last_confirmed_amount": "202.00",
            "current_difference_amount": "202.00",
            "last_seen_month": "2026-06",
            "lifecycle": "new",
            "lifecycle_label": "当期新增",
            "difference_amount": "202.00",
            "source_document": {"kind": "sale_order", "id": 7, "no": "销售单 #7"},
        }])
        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"), enforce=True)

        assert release["ready"] is False
        blockers = [
            row for row in release["blockers"]
            if row.get("detail_kind") == "confirmed_error"
        ]
        assert len(blockers) == 1
        blocker = blockers[0]
        assert blocker["condition"] == CONDITION_OBJECT_MISMATCH
        assert blocker["item_keys"] == [key]
        assert len(blocker["items"]) == 1
        detail = blocker["items"][0]
        assert detail["first_anomaly_month"] == "2026-06"
        assert detail["last_confirmed_month"] == "2026-06"
        assert detail["last_confirmed_amount"] == "202.00"
        assert detail["current_difference_amount"] == "202.00"
        assert detail["last_seen_month"] == "2026-06"
        assert detail["lifecycle"] == "new"
        assert detail["round"] == 1

    def test_历史未复核项保留上次确认金额与未知本期差额(self):
        key = "inventory:inventory_gl_value:ledger:1"
        business = business_check_view(_result([]), history_errors=[{
            "key": key,
            "round": 1,
            "category": "inventory_gl_value",
            "root_cause": "inventory_gl_mismatch",
            "blocking_condition": CONDITION_UNEXPLAINED_DIFFERENCE,
            "first_anomaly_month": "2026-06",
            "last_confirmed_month": "2026-06",
            "last_confirmed_amount": "20.00",
            "current_difference_amount": None,
            "last_seen_month": "2026-07",
            "lifecycle": "unreviewed",
            "unreviewed_reason": "7 月采购入库成本待核",
            "unreviewed_kind": "pending",
            "source_document": {"kind": "ledger", "id": 1, "no": "总账"},
        }])
        release = evaluate_release_conditions(
            business=business, bank=_bank("not_started"), enforce=True)

        blockers = [
            row for row in release["blockers"]
            if row.get("detail_kind") == "confirmed_error"
        ]
        assert len(blockers) == 1
        assert blockers[0]["condition"] == CONDITION_UNEXPLAINED_DIFFERENCE
        assert blockers[0]["item_keys"] == [key]
        detail = blockers[0]["items"][0]
        assert detail["last_confirmed_month"] == "2026-06"
        assert detail["last_confirmed_amount"] == "20.00"
        assert detail["current_difference_amount"] is None
        assert detail["unreviewed_reason"] == "7 月采购入库成本待核"
        assert detail["unreviewed_kind"] == "pending"
        assert detail["last_seen_month"] == "2026-07"
