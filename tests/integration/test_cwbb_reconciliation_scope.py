"""Only the real same-window reporting source may show reconciliation."""
from decimal import Decimal

from factories import api_create_customer, api_create_product, api_create_sale
from helpers import make_headers
from models_finance import AccountMove
from services.report_identity import report_fingerprint


def _json(response):
    assert response.status_code == 200, response.text
    return response.json()


def _field(window, key):
    return next(row for row in window["fields"] if row["key"] == key)


def test_cwbb_same_window_reconciliation_and_refresh_never_rewrite_report(client, db, fresh_tables):
    h = make_headers(account_id=1)
    customer, _ = api_create_customer(client, h, name="核对窗口合成客户")
    product, _ = api_create_product(client, h, name="核对窗口合成服务", track_inventory=False)
    for day, total in (("2026-06-19", "100.00"), ("2026-07-19", "200.00")):
        api_create_sale(client, h, product, customer, unit_price=total, tax_rate=0.03,
                        business_date=day, partner_id=customer, counterparty_name="核对窗口合成客户")
    moves = db.query(AccountMove).count()
    path = "/api/financial-reports/cwbb-xqykjzz"
    june = {"report_type": "monthly", "date": "2026-06-30"}
    original = _json(client.get(path, headers=h, params=june))
    checked = _json(client.get(path, headers=h, params={**june, "reconcile": True}))
    recon = checked.pop("_reconciliation")
    assert checked == original
    assert checked["prepared_fingerprint"] == report_fingerprint(original)
    assert set(recon) == {"balance_sheet", "income_statement", "cash_flow_statement"}
    opening = recon["balance_sheet"]["start"]
    assert opening["summary"]["status"] == "unverified"
    assert opening["summary"]["independent_verified"] == 0
    assert opening["fields"] == []
    assert "年初" in opening["unverified_reason"]

    direct = _json(client.get("/api/financial-reports/income-statement", headers=h,
                              params={"start_date": "2026-06-01", "end_date": "2026-06-30",
                                      "reconcile": True}))
    revenue = _field(recon["income_statement"]["period"], "revenue")
    assert revenue == _field(direct["_reconciliation"], "revenue")
    assert Decimal(str(revenue["engine_value"])) > 0
    july = _json(client.get(path, headers=h,
                            params={"report_type": "monthly", "date": "2026-07-31", "reconcile": True}))
    assert july["period_start"] == "2026-07-01"
    assert july["prepared_fingerprint"] != checked["prepared_fingerprint"]
    july_revenue = _field(july["_reconciliation"]["income_statement"]["period"], "revenue")
    assert Decimal(str(july_revenue["engine_value"])) > Decimal(str(revenue["engine_value"]))
    assert july_revenue != revenue

    wrong_period = client.get(path, headers=h, params={"report_type": "weekly",
                                                        "date": "2026-07-31", "reconcile": True})
    assert wrong_period.status_code == 422
    assert "_reconciliation" not in wrong_period.json()
    db.expire_all()
    assert db.query(AccountMove).count() == moves
