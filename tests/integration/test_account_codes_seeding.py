"""账套播种链路一致性：真相源清单 → LedgerAccount 实际播种结果。"""
from account_codes import CHART_OF_ACCOUNTS
from database import set_maintenance_mode
from helpers import make_headers
from models import Account, User, UserAccount
from models_finance import LedgerAccount

H = make_headers(operator="user", account_id=1)


def _clear_identity_tables(db):
    """bootstrap/init 只允许空库：先清掉用户与账本，保留“播种科目”的验证意图。"""
    set_maintenance_mode(True)
    try:
        from sqlalchemy import text
        # 子表 → 父表；账套三表不清会让断言退化成“所有账本科目并集”
        for table in ("ledger_account_balances", "ledger_accounts", "ledgers",
                      "user_accounts", "users", "accounts"):
            db.execute(text(f"DELETE FROM {table}"))
        db.commit()
    finally:
        set_maintenance_mode(False)


def test_chart_seeds_all_ledger_accounts(client, db):
    """bootstrap 建账本后，LedgerAccount 必须与 CHART_OF_ACCOUNTS 完全一致。"""
    _clear_identity_tables(db)
    response = client.post("/api/bootstrap/init", headers=H, json={
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"})
    assert response.status_code == 200, response.text

    rows = db.query(LedgerAccount).all()
    seeded = {row.code: (row.name, row.account_type) for row in rows}
    expected = {code: (name, atype) for code, name, atype in CHART_OF_ACCOUNTS}
    assert seeded == expected
