"""#492 历史回放跨度：按月分段计算，单月月结不再被 60 个月上限卡住。

复验报告规格轴 4：
- 只录一笔 2021-06 采购，结 2026-06 时内部从最早月份起算 61 个月，触发 60 个月上限；
- 口径：按月分段计算，承接未结差异，结果与连续回放一致，单月月结不受账本总跨度限制。
"""
import pytest

from helpers import get_account_id, make_headers

H = make_headers(operator="user", account_id=get_account_id())


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _opening_2021_06(client):
    resp = client.post("/api/opening-balances", json={
        "date": "2021-06-01",
        "cash_balance": "0", "bank_balance": "1000.00",
        "accounts_receivable": "0", "inventory_value": "0",
        "fixed_assets_original": "0", "accumulated_depreciation": "0",
        "intangible_assets_original": "0", "accumulated_amortization": "0",
        "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
        "paid_in_capital": "1000.00", "retained_earnings": "0", "force": False,
    }, headers=H)
    assert resp.status_code in (200, 201), resp.text


def _replay(client, start_month, end_month):
    resp = client.get("/api/accounting/history-replay", headers=H, params={
        "start_month": start_month, "end_month": end_month,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body.get("data", body)


class TestReplayMonthSpan:
    def test_59_60_61个月跨度均可完成单月回放(self, client, db):
        _opening_2021_06(client)
        for month in ("2026-04", "2026-05", "2026-06"):
            data = _replay(client, month, month)
            assert len(data["months"]) == 1, month
            assert data["months"][0]["month"] == month
            assert data["months"][0]["status"] == "needs_review", data["months"][0]["status"]
            assert data["months"][0]["summary"]["active_differences"] == 0
            assert data["months"][0]["summary"]["balance_differences"] == 0

    def test_单月月结不受账本总跨度限制(self, client, db):
        _opening_2021_06(client)
        preview = client.get("/api/finance/month-close/preview",
                             params={"period": "2026-06"}, headers=H)
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert body["can_close"] is True, body.get("blockers")
        closed = client.post("/api/finance/month-close", headers=H,
                             json={"period": "2026-06", "require_confirm": True})
        assert closed.status_code == 200, closed.text
