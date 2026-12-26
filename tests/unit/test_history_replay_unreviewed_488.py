"""#488 历史回放：覆盖不足时保留上期异常标「未复核」，不按已更正消除。"""
from datetime import date

from services import history_replay as replay_mod
from services.history_replay import _unreviewed_skip_reason, replay_history
from test_support.history_replay_fixtures import replay_item as _item
from test_support.history_replay_fixtures import replay_result as _result
from tests.unit.test_report_trace_32 import _account_id, _ledger


def _run(monkeypatch, db, june_result, july_result):
    _ledger(db)
    account_id = _account_id(db)
    results = {
        date(2026, 5, 31): _result([], []),
        date(2026, 6, 30): june_result,
        date(2026, 7, 31): july_result,
    }
    monkeypatch.setattr(
        replay_mod, "reconcile",
        lambda db_, account_id_, *, as_of=None, **kwargs: results[as_of],
    )
    return replay_history(
        db, account_id, start_month="2026-06", end_month="2026-07")


def test_核对被跳过时保留上期异常标未复核(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    skip_reason = "期初应付账款无供应商分户依据，只确认总账汇总层级"
    july_skip = [{
        "object": "应付账款分供应商核对",
        "reason": skip_reason,
        "categories": ["payable_by_supplier"],
    }]

    data = _run(
        monkeypatch, db,
        _result([_item(key)], []),
        _result([], july_skip),
    )
    june, july = data["months"]
    assert june["items"][0]["lifecycle"] == "new"

    july_item = july["items"][0]
    assert july_item["key"] == key
    assert july_item["lifecycle"] == "unreviewed"
    assert july_item["lifecycle_label"] == "未复核"
    assert july_item["unreviewed_reason"] == skip_reason
    assert july_item["previous_difference_amount"] == "100.00"
    assert july_item["difference_amount"] == "100.00"
    assert july_item["difference_changed"] is False
    assert july["corrected_items"] == []
    assert july["summary"]["unreviewed"] == 1
    assert july["summary"]["corrected"] == 0
    assert july["status"] == "differences_found"

    anom = data["anomalies"][0]
    assert anom["status"] == "active"
    assert anom["corrected_in_month"] is None
    assert [row["lifecycle"] for row in anom["months"]] == ["new", "unreviewed"]
    assert data["summary"]["unreviewed"] == 1
    assert data["summary"]["corrected_anomalies"] == 0


def test_同范围核对正常执行差异消失仍标已更正(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    data = _run(
        monkeypatch, db,
        _result([_item(key)], []),
        _result([], []),
    )
    june, july = data["months"]
    assert june["items"][0]["lifecycle"] == "new"
    assert july["items"] == []
    corrected = july["corrected_items"][0]
    assert corrected["key"] == key
    assert corrected["lifecycle"] == "corrected"
    assert corrected["lifecycle_label"] == "已更正"
    assert july["summary"]["unreviewed"] == 0
    assert july["summary"]["corrected"] == 1
    anom = data["anomalies"][0]
    assert anom["status"] == "corrected"
    assert anom["corrected_in_month"] == "2026-07"
    assert data["summary"]["corrected_anomalies"] == 1


def test_跳过项按原单限定不误伤其他原单():
    item = {"category": "sale_order_payment_status", "source_document": {"id": 9}}
    skip = {
        "object": "销售单 XS-1 收款状态",
        "reason": "存在挂发票收款，逐单收款状态由发票链路派生，不在本次独立推导范围",
        "categories": ["sale_order_payment_status"],
        "source_ids": [8],
    }
    assert _unreviewed_skip_reason(item, [skip]) is None
    skip["source_ids"] = [9]
    assert _unreviewed_skip_reason(item, [skip]) == skip["reason"]
