"""账套播种链路一致性：真相源清单 → LedgerAccount 实际播种结果。"""
from account_codes import CHART_OF_ACCOUNTS
from helpers import make_headers
from models_finance import LedgerAccount

H = make_headers(operator="user", account_id=1)


def test_chart_seeds_all_ledger_accounts(client, db):
    """bootstrap 建账本后，LedgerAccount 必须与 CHART_OF_ACCOUNTS 完全一致。"""
    response = client.post("/api/bootstrap/init", headers=H, json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
    assert response.status_code == 200, response.text

    rows = db.query(LedgerAccount).all()
    seeded = {row.code: (row.name, row.account_type) for row in rows}
    expected = {code: (name, atype) for code, name, atype in CHART_OF_ACCOUNTS}
    assert seeded == expected
