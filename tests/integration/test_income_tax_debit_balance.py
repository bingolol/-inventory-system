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


def _seed_declaration(db, period, amount):
    from models_finance import IncomeTaxDeclaration
    existing = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == 1,
        IncomeTaxDeclaration.period == period,
    ).first()
    if existing is not None:
        return
    year = int(period[:4])
    db.add(IncomeTaxDeclaration(
        account_id=1, period=period,
        period_start=date(year, 1, 1), period_end=date(year, 12, 31),
        income_type="small_micro", tax_supplement_l1=Decimal(amount),
    ))
    db.commit()


def _register_and_convert(client, period, amount):
    """登记 → 全字段核实订正（双日期相同无关系待核）→ 核实转正入账（dr 222105）。"""
    created = client.post("/api/tax/payment-registrations", json={
        "tax_type": "income_tax", "tax_period": period, "amount_l1": amount,
    }, headers=HEADERS).json()["data"]
    patched = client.patch(
        f"/api/tax/payment-registrations/{created['id']}",
        json={"declared_amount_l1": amount,
              "tax_office_query_date_l1": "2026-10-23",
              "personal_payment_date_l1": "2026-10-23",
              "payer_name_l1": "陈洪亮",
              "source_evidence": "电子税务局缴款回执 No.9",
              "declared_source_evidence": "申报查询页截图",
              "declared_date": "2026-10-20"},
        headers=HEADERS)
    assert patched.status_code in (200, 201), patched.text
    converted = client.post(
        f"/api/tax/payment-registrations/{created['id']}/convert",
        json={}, headers=HEADERS)
    assert converted.status_code in (200, 201), converted.text
    return converted.json()["data"]


class TestIncomeTaxDebitBalance:
    def test_no_222105_movement_returns_none(self, client):
        """222105 无任何发生时不出该区块，不给空账本制造噪音。"""
        payload = _differences(client)
        assert payload["income_tax_debit_balance"] is None

    def test_debit_balance_lifecycle(self, client, db):
        """一条生命周期走完三种状态（模块库共享，222105 累计状态下按序断言）：
        计提→等额缴款=balanced；再只缴款不计提=借方余额性质待核。"""
        from finance_integration import post_journal
        from utils.period import period_hash

        # 1) 计提 30 → 有发生、无借方余额
        _seed_declaration(db, "2026", "30.00")
        post_journal(db, 1, "tax_income", {
            "amount": Decimal("30.00"),
            "date": date(2026, 9, 30),
            "source_model": "tax_income",
            "source_id": period_hash("2026", "income"),
        })
        db.commit()
        balance = _differences(client)["income_tax_debit_balance"]
        assert balance["status"] == "balanced"
        assert balance["status_label"] == "无借方余额"
        assert Decimal(str(balance["debit_balance"])) == Decimal("0.00")
        assert Decimal(str(balance["accrued_net"])) == Decimal("30.00")

        # 2) 等额缴款转正（dr 222105 30）→ 仍 balanced，缴款净额可见
        data_q3 = _register_and_convert(client, "2026", "30.00")
        balance = _differences(client)["income_tax_debit_balance"]
        assert balance["status"] == "balanced"
        assert Decimal(str(balance["debit_balance"])) == Decimal("0.00")
        assert Decimal(str(balance["accrued_net"])) == Decimal("30.00")
        assert Decimal(str(balance["paid_net"])) == Decimal("30.00")
        assert Decimal(str(balance["other_net"])) == Decimal("0.00")
        assert any(entry["payment_id"] == data_q3["payment_id"]
                   for entry in balance["entries"])

        # 3) 只缴款不计提（2025 年度 87.84）→ 借方余额 87.84 标「性质待核」
        _seed_declaration(db, "2025", "87.84")
        data_2025 = _register_and_convert(client, "2025", "87.84")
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
        assert entry["declaration_snapshot_id"] is not None
        assert Decimal(str(entry["amount"])) == Decimal("87.84")
        assert "待核" in balance["note"]
        assert "不当作可退税" in balance["note"]

    def test_hidden_reclass_field_does_not_assert_overpaid(self):
        """BS 隐藏字段不再按「多缴」断言性质（#296），聚合行为不变。"""
        from reports.definitions.balance_sheet import BALANCE_SHEET
        field = next(f for f in BALANCE_SHEET if f.key == "_income_tax_overpaid")
        assert "多缴" not in field.label
        assert "性质待核" in field.label
