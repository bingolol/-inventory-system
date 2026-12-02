"""申报表版本按属期选表 — 真实申报路径集成测试（#389）

钉住三件事：

1. `DeclareVAT` 走真实路径时按**税款所属期起始日**选表，不看申报日期；
2. 选中的版本落到 `VATDeclaration.form_version` 并能从接口读回；
3. 2026 年及以前所属期仍是旧表（2026），2027 年起是新表（2027）。

运行：pytest tests/integration/test_vat_form_version_389.py -v
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
from helpers import make_headers

HEADERS = make_headers("user")


def _out_invoice(db, invoice_no, issue_date, revenue, rate):
    """造一张销项发票，供申报汇总取数。"""
    tax = (revenue * rate).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="out",
        invoice_type="ordinary", tax_rate_l1=rate,
        amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
        certification_status_l3='n_a',
        change_type_l1='normal',
        is_red_invoice=False,
        review_status_l1='not_required',
    ))
    db.commit()


class TestFormVersionByPeriod:
    """选表只看所属期起始日。"""

    def test_2026属期落旧表版本(self, client, db):
        """2026-Q4（起始 2026-10-01）→ form_version = 2026。"""
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"VAT26-{suffix}", date(2026, 11, 15),
                     Decimal("10000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q4", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["form_version"] == "2026", (
            "2026 年所属期必须用旧表"
        )

    def test_2027属期落新表版本(self, client, db):
        """2027-Q1（起始 2027-01-01）→ form_version = 2027。"""
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"VAT27-{suffix}", date(2027, 2, 15),
                     Decimal("10000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2027-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["form_version"] == "2027", (
            "2027-01-01 及以后所属期必须用新表"
        )

    def test_版本落库并能从列表接口读回(self, client, db):
        """落库的 form_version 与接口返回值一致，不是只在响应里算一遍。"""
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"VATLK-{suffix}", date(2027, 8, 10),
                     Decimal("8000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2027-Q3", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        declared = resp.json()["data"]

        listed = client.get("/api/tax/declarations", headers=HEADERS)
        assert listed.status_code == 200, listed.text
        row = next(r for r in listed.json() if r["period"] == "2027-Q3")
        assert row["form_version"] == declared["form_version"] == "2027"

        # 直接查库确认：接口返回不是现算的，而是落库值
        record = db.query(models.VATDeclaration).filter(
            models.VATDeclaration.period == "2027-Q3").one()
        assert record.form_version == "2027"

    def test_存量快照版本为NULL不是旧表断言(self, client, db):
        """本列上线前的存量快照没有记录过版本，必须保持 NULL，不能填成 2026。"""
        suffix = uuid.uuid4().hex[:8].upper()
        legacy = models.VATDeclaration(
            account_id=1, period="2026-Q1", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("1000.00"),
            output_tax_l1=Decimal("10.00"),
            input_tax_l1=Decimal("0.00"),
            vat_payable_l1=Decimal("10.00"),
            carry_forward_l1=Decimal("0.00"),
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
            verification_status="pending",
            form_version=None,   # 上线前的存量：版本未记录
        )
        db.add(legacy)
        db.commit()

        listed = client.get("/api/tax/declarations", headers=HEADERS)
        assert listed.status_code == 200, listed.text
        row = next(r for r in listed.json() if r["period"] == "2026-Q1")
        assert row["form_version"] is None, (
            "存量快照的版本未记录，填 '2026' 等于替历史断言当时用的是旧表"
        )
