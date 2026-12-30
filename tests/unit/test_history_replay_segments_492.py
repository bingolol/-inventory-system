"""#492 历史回放按月分段：分段结果与连续回放一致，跨段更正正确衔接。"""
import calendar
from datetime import date, timedelta

from sqlalchemy import event

from services import history_replay as replay_mod
from services.history_replay import replay_history
from test_support.history_replay_fixtures import replay_evidence as _evidence
from test_support.history_replay_fixtures import replay_item as _item
from test_support.history_replay_fixtures import replay_result as _result
from tests.unit.test_report_trace_32 import _account_id, _ledger


def _month_ends(start_year, start_month, end_year, end_month):
    months = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month):
        last_day = calendar.monthrange(year, month)[1]
        months.append((year, month, date(year, month, last_day)))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _build_results(key):
    """2021-06 首次出现差异，持续 60 个月，2026-06（第 61 个月）更正消失。"""
    results = {date(2021, 5, 31): _result([], [])}
    for year, month, month_end in _month_ends(2021, 6, 2026, 6):
        if (year, month) == (2026, 6):
            results[month_end] = _result(
                [], [], evidence=[_evidence(key, as_of="2026-06-30")])
        else:
            results[month_end] = _result([_item(key)], [], evidence=[_evidence(
                key, outcome="difference", expected="100.00", actual="0.00",
                as_of=month_end.isoformat())])
    return results


def _run(monkeypatch, db, results, *, max_months):
    _ledger(db)
    account_id = _account_id(db)
    monkeypatch.setattr(replay_mod, "REPLAY_SEGMENT_MONTHS", max_months)
    monkeypatch.setattr(
        replay_mod, "reconcile",
        lambda db_, account_id_, *, as_of=None, **kwargs: results[as_of],
    )
    return replay_history(
        db, account_id, start_month="2021-06", end_month="2026-06")


def test_跨段更正与连续回放结果一致(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    results = _build_results(key)

    segmented = _run(monkeypatch, db, results, max_months=60)
    continuous = _run(monkeypatch, db, results, max_months=120)

    assert len(segmented["months"]) == 61
    assert segmented["months"] == continuous["months"]
    assert segmented["summary"] == continuous["summary"]
    assert segmented["anomalies"] == continuous["anomalies"]

    last = segmented["months"][-1]
    assert last["month"] == "2026-06"
    corrected = [row for row in last["corrected_items"] if row["key"] == key]
    assert len(corrected) == 1, last["corrected_items"]
    assert corrected[0]["lifecycle"] == "corrected"
    assert corrected[0]["first_anomaly_month"] == "2021-06"
    assert corrected[0]["resolution_evidence"]["as_of"] == "2026-06-30"
    anomaly = segmented["anomalies"][0]
    assert anomaly["status"] == "corrected"
    assert anomaly["corrected_in_month"] == "2026-06"
    assert anomaly["first_anomaly_month"] == "2021-06"


def test_跨段未复核持续保留旧差异(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    skip = [{
        "object": "应付账款分供应商核对",
        "reason": "存在无法归属的付款，分供应商口径无法独立归属",
        "categories": ["payable_by_supplier"],
    }]
    results = {date(2021, 5, 31): _result([], [])}
    for year, month, month_end in _month_ends(2021, 6, 2026, 6):
        if (year, month) == (2021, 6):
            results[month_end] = _result([_item(key)], [])
        else:
            results[month_end] = _result([], skip)

    segmented = _run(monkeypatch, db, results, max_months=60)
    continuous = _run(monkeypatch, db, results, max_months=120)
    assert segmented["months"] == continuous["months"]
    assert segmented["anomalies"] == continuous["anomalies"]

    boundary = segmented["months"][60]
    assert boundary["month"] == "2026-06"
    item = boundary["items"][0]
    assert item["lifecycle"] == "unreviewed"
    assert item["unreviewed_kind"] == "skipped"
    assert item["first_anomaly_month"] == "2021-06"
    assert item["last_confirmed_month"] == "2021-06"
    assert item["last_confirmed_amount"] == "100.00"
    assert item["current_difference_amount"] is None
    assert item["last_seen_month"] == "2026-06"
    assert boundary["corrected_items"] == []
    anomaly = segmented["anomalies"][0]
    assert anomaly["status"] == "active"
    assert [row["lifecycle"] for row in anomaly["months"]] == ["new"] + ["unreviewed"] * 60


def test_跨段持续差异保持历史结转(monkeypatch, db):
    key = "funds:payable_by_supplier:supplier:2"
    results = {date(2021, 5, 31): _result([], [])}
    for _year, _month, month_end in _month_ends(2021, 6, 2026, 6):
        results[month_end] = _result([_item(key)], [])

    data = _run(monkeypatch, db, results, max_months=60)
    assert len(data["months"]) == 61
    boundary = data["months"][60]
    assert boundary["month"] == "2026-06"
    item = boundary["items"][0]
    assert item["lifecycle"] == "carried_over"
    assert item["first_anomaly_month"] == "2021-06"
    assert boundary["summary"]["new"] == 0
    assert data["anomalies"][0]["status"] == "active"


def _results_for(start_year, start_month, end_year, end_month, keys):
    months = _month_ends(start_year, start_month, end_year, end_month)
    baseline = date(months[0][0], months[0][1], 1) - timedelta(days=1)
    results = {baseline: _result([], [])}
    for _year, _month, month_end in months:
        results[month_end] = _result([_item(key) for key in keys], [])
    return results


def test_回放查询次数不随月份跨度与同月旧错条数增长(monkeypatch, db):
    _ledger(db)
    account_id = _account_id(db)
    engine = db.get_bind()

    def measure(results, start_month, end_month):
        monkeypatch.setattr(replay_mod, "REPLAY_SEGMENT_MONTHS", 120)
        monkeypatch.setattr(
            replay_mod, "reconcile",
            lambda db_, account_id_, *, as_of=None, **kwargs: results[as_of],
        )
        counter = {"count": 0}

        def _count(conn, cursor, statement, parameters, context, executemany):
            counter["count"] += 1

        event.listen(engine, "before_cursor_execute", _count)
        try:
            replay_history(
                db, account_id, start_month=start_month, end_month=end_month)
        finally:
            event.remove(engine, "before_cursor_execute", _count)
        return counter["count"]

    key = "funds:payable_by_supplier:supplier:2"
    keys_12 = [f"funds:payable_by_supplier:supplier:{index}" for index in range(1, 13)]
    queries_12_one = measure(
        _results_for(2025, 7, 2026, 6, [key]), "2025-07", "2026-06")
    queries_61_one = measure(
        _results_for(2021, 6, 2026, 6, [key]), "2021-06", "2026-06")
    queries_12_many = measure(
        _results_for(2025, 7, 2026, 6, keys_12), "2025-07", "2026-06")
    assert queries_12_one == queries_61_one == queries_12_many
