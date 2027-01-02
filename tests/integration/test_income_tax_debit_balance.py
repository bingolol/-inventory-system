"""#296 222105 借方余额视角：缴款入账、计提未核实 → 性质待核；不隐藏不补提。

口径与月结引擎一致（#295）：已计提=计提族净发生；借方余额=222105 总净额
为负时的绝对值。独立测试文件保证模块级隔离库内 222105 状态可控。
"""
from datetime import date
from decimal import Decimal

from helpers import make_headers

HEADERS = make_headers("user")


def _differences(client):
    resp = client.get("/api/tax/payment-differences", headers=HEADERS)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _register_and_convert(client, db, period, amount, link):
    """Register and explicitly verify the actual source version before posting."""
    from models import Payment
    response = client.post("/api/tax/payment-registrations", json={
        "tax_type": "income_tax", "tax_period": period, "amount_l1": amount,
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    created = response.json()["data"]
    patched = client.patch(
        f"/api/tax/payment-registrations/{created['id']}",
        json={**link,
              "tax_office_query_date_l1": "2026-10-23",
              "personal_payment_date_l1": "2026-10-23",
              "payer_name_l1": "陈洪亮",
              "source_evidence": "合成电子税务局缴款回执 No.9"},
        headers=HEADERS)
    assert patched.status_code in (200, 201), patched.text
    assert patched.json()["data"]["declaration_id"] == link["declaration_id"]
    converted = client.post(
        f"/api/tax/payment-registrations/{created['id']}/convert",
        json={}, headers=HEADERS)
    assert converted.status_code in (200, 201), converted.text
    data = converted.json()["data"]
    assert db.get(Payment, data["payment_id"]).tax_declaration_id == link["declaration_id"]
    return data


class TestIncomeTaxDebitBalance:
    def test_no_222105_movement_returns_none(self, client):
        """222105 无任何发生时不出该区块，不给空账本制造噪音。"""
        payload = _differences(client)
        assert payload["income_tax_debit_balance"] is None

    def test_debit_balance_lifecycle(self, client, db):
        """一条生命周期走完三种状态（模块库共享，222105 累计状态下按序断言）：
        计提→等额缴款=balanced；再只缴款不计提=借方余额性质待核。"""
        from finance_integration import post_journal
        from tests.integration.test_tax_payment_registration import _seed_income_tax_declaration
        from utils.period import period_hash

        # 1) 计提 30 → 有发生、无借方余额
        # September accrual and October payment belong to Q3, not the
        # still-unfinished annual period. Use the actual synthetic filing row.
        link_q3 = _seed_income_tax_declaration(client, db, "2026-Q3", "30.00",
                                               declared_date="2026-10-20")
        post_journal(db, 1, "tax_income", {
            "amount": Decimal("30.00"),
            "date": date(2026, 9, 30),
            "source_model": "tax_income",
            "source_id": period_hash("2026-Q3", "income"),
        })
        db.commit()
        balance = _differences(client)["income_tax_debit_balance"]
        assert balance["status"] == "balanced"
        assert balance["status_label"] == "无借方余额"
        assert Decimal(str(balance["debit_balance"])) == Decimal("0.00")
        assert Decimal(str(balance["accrued_net"])) == Decimal("30.00")

        # 2) 等额缴款转正（dr 222105 30）→ 仍 balanced，缴款净额可见
        data_q3 = _register_and_convert(client, db, "2026-Q3", "30.00", link_q3)
        balance = _differences(client)["income_tax_debit_balance"]
        assert balance["status"] == "balanced"
        assert Decimal(str(balance["debit_balance"])) == Decimal("0.00")
        assert Decimal(str(balance["accrued_net"])) == Decimal("30.00")
        assert Decimal(str(balance["paid_net"])) == Decimal("30.00")
        assert Decimal(str(balance["other_net"])) == Decimal("0.00")
        assert any(entry["payment_id"] == data_q3["payment_id"]
                   and entry["declaration_snapshot_id"] == link_q3["declaration_id"]
                   for entry in balance["entries"])

        # 3) 只缴款不计提（2025 年度 87.84）→ 借方余额 87.84 标「性质待核」
        link_2025 = _seed_income_tax_declaration(client, db, "2025", "87.84",
                                                 declared_date="2026-10-20")
        data_2025 = _register_and_convert(client, db, "2025", "87.84", link_2025)
        balance = _differences(client)["income_tax_debit_balance"]
        assert balance["account_code"] == "222105"
        assert balance["status"] == "pending_verify"
        assert balance["status_label"] == "性质待核"
        assert Decimal(str(balance["debit_balance"])) == Decimal("87.84")
        assert Decimal(str(balance["accrued_net"])) == Decimal("30.00")
        assert Decimal(str(balance["paid_net"])) == Decimal("117.84")
        assert Decimal(str(balance["other_net"])) == Decimal("0.00")
        entry = next(e for e in balance["entries"]
                     if e["payment_id"] == data_2025["payment_id"])
        assert entry["tax_period"] == "2025"
        assert entry["declaration_snapshot_id"] == link_2025["declaration_id"]
        assert Decimal(str(entry["amount"])) == Decimal("87.84")
        assert "待核" in balance["note"]
        assert "不当作可退税" in balance["note"]

    def test_hidden_reclass_field_does_not_assert_overpaid(self):
        """BS 隐藏字段不再按「多缴」断言性质（#296），聚合行为不变。"""
        from reports.definitions.balance_sheet import BALANCE_SHEET
        field = next(f for f in BALANCE_SHEET if f.key == "_income_tax_overpaid")
        assert "多缴" not in field.label
        assert "性质待核" in field.label
