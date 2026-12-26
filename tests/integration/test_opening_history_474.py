"""#474 期初历史只读与可追溯更正入口。

历史记录只读可查：GET 返回期初记录并带出原凭证号（journal_move_id），可追溯到已过账的期初凭证；
PUT/DELETE 仍被只读保护拦为 403 READONLY_DATA，记录保持不变；
没有凭证的历史记录不造假链接（journal_move_id 为 None）。
"""
from datetime import date
from decimal import Decimal

from models import OpeningBalance
from models_finance import AccountMove
from tests.helpers import headers

ZERO_OPENING_FIELDS = {
    "cash_balance": "0", "accounts_receivable": "0", "inventory_value": "0",
    "fixed_assets_original": "0", "accumulated_depreciation": "0",
    "intangible_assets_original": "0", "accumulated_amortization": "0",
    "accounts_payable": "0", "tax_payable": "0", "long_term_borrowings": "0",
    "retained_earnings": "0",
}
OPENING = {
    "date": "2026-01-01", "bank_balance": "100000", "paid_in_capital": "100000",
    **ZERO_OPENING_FIELDS,
}


def post_opening(client, body=OPENING):
    return client.post("/api/opening-balances", json={**body, "force": False}, headers=headers())


class TestOpeningHistoryTraceable:
    def test_history_is_viewable_and_traceable_to_original_voucher(self, client, db):
        created = post_opening(client)
        assert created.status_code == 200, created.text
        ob_id = created.json()["data"]["id"]

        listed = client.get("/api/opening-balances", headers=headers())
        assert listed.status_code == 200
        rows = listed.json()
        assert len(rows) == 1
        row = rows[0]
        assert row["id"] == ob_id
        assert row["date"] == "2026-01-01"
        assert Decimal(str(row["bank_balance"])) == Decimal("100000")
        assert Decimal(str(row["paid_in_capital"])) == Decimal("100000")
        assert row["created_at"]
        move_id = row["journal_move_id"]
        assert isinstance(move_id, int) and move_id > 0

        db.expire_all()
        move = db.get(AccountMove, move_id)
        assert move is not None
        assert move.state == "posted"
        assert move.is_reversal is False
        assert move.source_type == "opening_balance"
        assert move.source_id == ob_id
        detail = client.get(f"/api/finance/journal/moves/{move_id}", headers=headers())
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == move_id

        single = client.get(f"/api/opening-balances/{ob_id}", headers=headers())
        assert single.status_code == 200, single.text
        assert single.json()["journal_move_id"] == move_id
        latest = client.get("/api/opening-balances/latest", headers=headers())
        assert latest.status_code == 200, latest.text
        assert latest.json()["journal_move_id"] == move_id


class TestOpeningHistoryReadonly:
    def test_put_and_delete_still_blocked_and_record_unchanged(self, client):
        ob_id = post_opening(client).json()["data"]["id"]
        before = client.get("/api/opening-balances", headers=headers()).json()

        put = client.put(f"/api/opening-balances/{ob_id}",
                         json={"bank_balance": "200000"}, headers=headers())
        assert put.status_code == 403, put.text
        assert put.json()["error"]["code"] == "READONLY_DATA"

        delete = client.delete(f"/api/opening-balances/{ob_id}", headers=headers())
        assert delete.status_code == 403, delete.text
        assert delete.json()["error"]["code"] == "READONLY_DATA"

        after = client.get("/api/opening-balances", headers=headers()).json()
        assert after == before


class TestOpeningHistoryMissingVoucher:
    def test_history_without_voucher_reports_none_instead_of_fake_link(self, client, db):
        db.add(OpeningBalance(
            account_id=1, date_l1=date(2025, 12, 31),
            cash_balance_l1=Decimal("0"), bank_balance_l1=Decimal("50"),
            accounts_receivable_l1=Decimal("0"), inventory_value_l1=Decimal("0"),
            fixed_assets_original_l1=Decimal("0"), accumulated_depreciation_l1=Decimal("0"),
            intangible_assets_original_l1=Decimal("0"), accumulated_amortization_l1=Decimal("0"),
            accounts_payable_l1=Decimal("0"), tax_payable_l1=Decimal("0"),
            long_term_borrowings_l1=Decimal("0"), paid_in_capital_l1=Decimal("50"),
            retained_earnings_l1=Decimal("0"),
        ))
        db.commit()

        rows = client.get("/api/opening-balances", headers=headers()).json()
        assert len(rows) == 1
        assert rows[0]["journal_move_id"] is None
