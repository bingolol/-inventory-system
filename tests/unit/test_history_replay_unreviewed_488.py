"""#488 历史回放：覆盖不足时保留上期异常标「未复核」，不按已更正消除。"""
from datetime import date

from services import history_replay as replay_mod
from services.history_replay import _unreviewed_skip_reason, replay_history
from test_support.history_replay_fixtures import replay_evidence as _evidence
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


def _run_span(monkeypatch, db, results, *, start_month="2026-06", end_month="2026-08"):
    _ledger(db)
    account_id = _account_id(db)
    monkeypatch.setattr(
        replay_mod, "reconcile",
        lambda db_, account_id_, *, as_of=None, **kwargs: results[as_of],
    )
    return replay_history(
        db, account_id, start_month=start_month, end_month=end_month)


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
        _result([_item(key)], [], evidence=[_evidence(
            key, outcome="difference", expected="100.00", actual="0.00", as_of="2026-06-30")]),
        _result([], [], evidence=[_evidence(key)]),
    )
    june, july = data["months"]
    assert june["items"][0]["lifecycle"] == "new"
    assert july["items"] == []
    corrected = july["corrected_items"][0]
    assert corrected["key"] == key
    assert corrected["lifecycle"] == "corrected"
    assert corrected["lifecycle_label"] == "已更正"
    assert corrected["last_confirmed_month"] == "2026-06"
    assert corrected["last_confirmed_amount"] == "100.00"
    assert corrected["current_difference_amount"] is None
    evidence = corrected["resolution_evidence"]
    assert evidence["checked_month"] == "2026-07"
    assert evidence["as_of"] == "2026-07-31"
    assert evidence["evidence_identity"] == "independent"
    assert evidence["basis"] == "object_evidence"
    assert evidence["object"]["key"] == key
    assert evidence["source_refs"]
    assert july["summary"]["unreviewed"] == 0
    assert july["summary"]["corrected"] == 1
    anom = data["anomalies"][0]
    assert anom["status"] == "corrected"
    assert anom["corrected_in_month"] == "2026-07"
    assert data["summary"]["corrected_anomalies"] == 1


def test_空结果不能解除旧差异标未复核(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    data = _run(
        monkeypatch, db,
        _result([_item(key)], []),
        _result([], []),
    )
    june, july = data["months"]
    assert june["items"][0]["lifecycle"] == "new"
    assert july["items"][0]["lifecycle"] == "unreviewed"
    assert july["corrected_items"] == []
    assert july["summary"]["corrected"] == 0
    assert july["summary"]["unreviewed"] == 1
    anom = data["anomalies"][0]
    assert anom["status"] == "active"
    assert anom["unreviewed_kind"] == "no_evidence"
    assert "相符证据" in anom["unreviewed_reason"]
    assert [row["lifecycle"] for row in anom["months"]] == ["new", "unreviewed"]


def test_同源自证或对象不符的证据不能解除(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    cases = [
        _evidence(key, evidence_identity="self_evident"),
        _evidence("funds:payable_by_supplier:supplier:9"),
        _evidence(key, as_of="2026-06-30"),
        _evidence(key, scope=""),
        _evidence(key, expected=None, actual=None),
        _evidence(key, expected="100.00", actual="95.00"),
    ]
    for evidence in cases:
        data = _run(
            monkeypatch, db,
            _result([_item(key)], []),
            _result([], [], evidence=[evidence]),
        )
        july = data["months"][1]
        assert july["corrected_items"] == [], evidence
        assert july["items"][0]["lifecycle"] == "unreviewed", evidence
        assert july["items"][0]["current_difference_amount"] is None
        assert july["items"][0]["last_confirmed_month"] == "2026-06"


def test_同对象证据冲突或未覆盖不能解除(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    conflict = [
        _evidence(key, outcome="matched"),
        _evidence(key, outcome="uncovered", reason="总账应付有未挂供应商行"),
    ]
    data = _run(
        monkeypatch, db,
        _result([_item(key)], []),
        _result([], [], evidence=conflict),
    )
    july_item = data["months"][1]["items"][0]
    assert july_item["lifecycle"] == "unreviewed"
    assert july_item["unreviewed_kind"] == "conflict"
    assert "矛盾" in july_item["unreviewed_reason"]

    uncovered = [_evidence(key, outcome="uncovered", reason="总账应付有 1 行未挂供应商主数据")]
    data = _run(
        monkeypatch, db,
        _result([_item(key)], []),
        _result([], [], evidence=uncovered),
    )
    july_item = data["months"][1]["items"][0]
    assert july_item["lifecycle"] == "unreviewed"
    assert july_item["unreviewed_kind"] == "uncovered"
    assert "未挂供应商主数据" in july_item["unreviewed_reason"]


def test_既有可验证路径的类别未声明已执行不能解除(monkeypatch, db):
    key = "funds_counterparties:receipt_voucher:receipt:5"
    item = _item(key, category="receipt_voucher", amount="50.00")
    item["section"] = "funds_counterparties"
    item["source_document"] = {"kind": "receipt", "id": 5, "no": "收款 #5"}
    data = _run(
        monkeypatch, db,
        _result([item], []),
        _result([], []),
    )
    july_item = data["months"][1]["items"][0]
    assert july_item["lifecycle"] == "unreviewed"
    assert july_item["unreviewed_kind"] == "no_evidence"
    assert "未声明该类别已执行" in july_item["unreviewed_reason"]
    assert data["months"][1]["corrected_items"] == []

    data = _run(
        monkeypatch, db,
        _result([item], []),
        _result([], [], checked_categories=["receipt_voucher"]),
    )
    corrected = data["months"][1]["corrected_items"][0]
    assert corrected["lifecycle"] == "corrected"
    assert corrected["resolution_evidence"]["coverage_boundary"] == "verified_path"
    assert corrected["resolution_evidence"]["evidence_identity"] == "verified_path"
    assert data["anomalies"][0]["status"] == "corrected"


def test_连续跳过两个月仍保留旧差异且最后确认时间不变(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    skip = [{
        "object": "应付账款分供应商核对",
        "reason": "期初应付账款无供应商分户依据，只确认总账汇总层级",
        "categories": ["payable_by_supplier"],
    }]
    results = {
        date(2026, 5, 31): _result([], []),
        date(2026, 6, 30): _result([_item(key)], []),
        date(2026, 7, 31): _result([], skip),
        date(2026, 8, 31): _result([], skip),
    }
    data = _run_span(monkeypatch, db, results)
    june, july, august = data["months"]
    assert june["items"][0]["lifecycle"] == "new"
    assert july["items"][0]["lifecycle"] == "unreviewed"
    august_item = august["items"][0]
    assert august_item["key"] == key
    assert august_item["lifecycle"] == "unreviewed"
    assert august_item["lifecycle_label"] == "未复核"
    assert august_item["first_anomaly_month"] == "2026-06"
    assert august_item["last_confirmed_month"] == "2026-06"
    assert august_item["last_confirmed_amount"] == "100.00"
    assert august_item["current_difference_amount"] is None
    assert august_item["last_seen_month"] == "2026-08"
    assert august_item["difference_amount"] == "100.00"
    assert august_item["unreviewed_reason"] == skip[0]["reason"]
    assert august_item["unreviewed_kind"] == "skipped"
    assert august["corrected_items"] == []
    assert august["summary"]["unreviewed"] == 1
    assert august["summary"]["corrected"] == 0
    assert august["status"] == "differences_found"

    anom = data["anomalies"][0]
    assert anom["status"] == "active"
    assert anom["corrected_in_month"] is None
    assert [row["lifecycle"] for row in anom["months"]] == ["new", "unreviewed", "unreviewed"]
    assert anom["last_confirmed_month"] == "2026-06"
    assert anom["last_confirmed_amount"] == "100.00"
    assert anom["current_difference_amount"] is None
    assert anom["last_seen_month"] == "2026-08"


def test_同项转为待核时保留旧差异标未复核不当作已更正(monkeypatch, db):
    key = "inventory_cost:inventory_gl_value:ledger:1"
    june_item = _item(key, category="inventory_gl_value", amount="20.00")
    june_item["section"] = "inventory_cost"
    pending = dict(june_item)
    pending.update({
        "status": "pending_review",
        "is_difference": False,
        "expected_value": None,
        "difference_amount": None,
        "root_cause": "inventory_gl_pending_review",
        "root_cause_label": "存在入库成本待核的采购单，总账存货应有余额无法确定",
    })
    results = {
        date(2026, 5, 31): _result([], []),
        date(2026, 6, 30): _result([june_item], []),
        date(2026, 7, 31): _result([pending], []),
    }
    data = _run_span(monkeypatch, db, results, end_month="2026-07")
    june, july = data["months"]
    assert june["items"][0]["lifecycle"] == "new"
    july_item = july["items"][0]
    assert july_item["key"] == key
    assert july_item["lifecycle"] == "unreviewed"
    assert july_item["unreviewed_kind"] == "pending"
    assert "入库成本待核" in july_item["unreviewed_reason"]
    assert july_item["difference_amount"] == "20.00"
    assert july_item["last_confirmed_month"] == "2026-06"
    assert july_item["last_confirmed_amount"] == "20.00"
    assert july_item["current_difference_amount"] is None
    assert july_item["last_seen_month"] == "2026-07"
    assert july["corrected_items"] == []
    assert july["summary"]["corrected"] == 0
    assert july["summary"]["unreviewed"] == 1
    # 普通待核仍单列，不因未复核项而消失
    assert len(july["pending_items"]) == 1
    anom = data["anomalies"][0]
    assert anom["status"] == "active"
    assert [row["lifecycle"] for row in anom["months"]] == ["new", "unreviewed"]


def test_未复核后恢复核对仍有差异标历史结转(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    skip = [{
        "object": "应付账款分供应商核对",
        "reason": "期初应付账款无供应商分户依据，只确认总账汇总层级",
        "categories": ["payable_by_supplier"],
    }]
    results = {
        date(2026, 5, 31): _result([], []),
        date(2026, 6, 30): _result([_item(key, amount="100.00")], []),
        date(2026, 7, 31): _result([], skip),
        date(2026, 8, 31): _result([_item(key, amount="80.00")], []),
    }
    data = _run_span(monkeypatch, db, results)
    august = data["months"][2]
    item = august["items"][0]
    assert item["lifecycle"] == "carried_over"
    assert item["first_anomaly_month"] == "2026-06"
    assert item["previous_difference_amount"] == "100.00"
    assert item["difference_amount"] == "80.00"
    assert item["difference_changed"] is True
    assert item["last_confirmed_month"] == "2026-08"
    assert item["last_confirmed_amount"] == "80.00"
    assert item["current_difference_amount"] == "80.00"
    assert item["last_seen_month"] == "2026-08"
    assert item["unreviewed_reason"] is None
    assert august["corrected_items"] == []
    anom = data["anomalies"][0]
    assert anom["status"] == "active"
    assert anom["last_confirmed_amount"] == "80.00"
    assert anom["current_difference_amount"] == "80.00"


def test_单月查询与连续回放月末未结项一致(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    skip = [{
        "object": "应付账款分供应商核对",
        "reason": "期初应付账款无供应商分户依据，只确认总账汇总层级",
        "categories": ["payable_by_supplier"],
    }]
    results = {
        date(2026, 5, 31): _result([], []),
        date(2026, 6, 30): _result([_item(key)], []),
        date(2026, 7, 31): _result([], skip),
        date(2026, 8, 31): _result([], skip),
    }
    full = _run_span(monkeypatch, db, results)
    account_id = _account_id(db)
    db.add(replay_mod.models.OpeningBalance(account_id=account_id, date_l1=date(2026, 6, 1)))
    db.flush()
    single = _run_span(monkeypatch, db, results, start_month="2026-08", end_month="2026-08")

    def snapshot(data):
        last = data["months"][-1]
        return {
            "items": [
                {
                    field: item.get(field)
                    for field in (
                        "key", "lifecycle", "first_anomaly_month", "last_confirmed_month",
                        "last_confirmed_amount", "current_difference_amount",
                        "last_seen_month", "unreviewed_reason", "difference_amount",
                    )
                }
                for item in last["items"]
            ],
            "anomalies": [
                {
                    field: anomaly.get(field)
                    for field in (
                        "key", "status", "first_anomaly_month", "last_confirmed_month",
                        "last_confirmed_amount", "current_difference_amount", "last_seen_month",
                    )
                }
                for anomaly in data["anomalies"]
            ],
        }

    assert snapshot(single) == snapshot(full)
    assert single["months"][0]["items"][0]["lifecycle"] == "unreviewed"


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


def test_wrong_account_or_ledger_cannot_clear_same_source_key(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    for row in (
        _evidence(key, account_id=999999),
        _evidence(key, ledger_id=999999),
    ):
        data = _run(monkeypatch, db, _result([_item(key)], []), _result([], [], evidence=[row]))
        june, july = data["months"]
        assert june["items"][0]["key"] == key
        assert july["corrected_items"] == []
        assert july["items"][0]["lifecycle"] == "unreviewed"
        assert july["items"][0]["last_confirmed_amount"] == "100.00"


def test_duplicate_match_with_other_owner_is_not_independent(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    rows = [_evidence(key), _evidence(key, account_id=999999)]
    data = _run(monkeypatch, db, _result([_item(key)], []), _result([], [], evidence=rows))
    july = data["months"][1]
    assert july["corrected_items"] == []
    assert july["items"][0]["lifecycle"] == "unreviewed"


def test_changed_coverage_cannot_clear_previous_source_evidence(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    previous = _evidence(key, outcome="difference", expected="100.00", actual="0.00",
                         as_of="2026-06-30", scope="原采购与应付分户完整比较")
    narrowed = _evidence(key, scope="仅查当前已挂供应商行，未查旧凭证")
    data = _run(monkeypatch, db, _result([_item(key)], [], evidence=[previous]),
                _result([], [], evidence=[narrowed]))
    july = data["months"][1]
    assert july["corrected_items"] == []
    assert july["items"][0]["lifecycle"] == "unreviewed"


def test_missing_original_scope_cannot_be_inferred_from_current_match(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    data = _run(monkeypatch, db, _result([_item(key)], []),
                _result([], [], evidence=[_evidence(key)]))
    july = data["months"][1]
    assert july["corrected_items"] == []
    assert july["items"][0]["lifecycle"] == "unreviewed"
    assert "首次异常" in july["items"][0]["unreviewed_reason"]


def test_conflicting_original_scope_cannot_be_repaired_by_later_match_alone(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    prior = _evidence(key, outcome="difference", expected="100.00", actual="0.00",
                      as_of="2026-06-30")
    for conflicting in (
        {**prior, "account_id": 999999},
        {**prior, "outcome": "matched", "expected": "0.00"},
        {**prior, "expected": "90.00"},
    ):
        data = _run(monkeypatch, db, _result([_item(key)], [], evidence=[prior, conflicting]),
                    _result([], [], evidence=[_evidence(key)]))
        july = data["months"][1]
        assert july["corrected_items"] == []
        assert july["items"][0]["lifecycle"] == "unreviewed"
        assert july["items"][0]["last_confirmed_amount"] == "100.00"
