"""2027 版新表结构随申报产出 — 真实路径集成测试（#390）

钉住：属期 ≥ 2027-01-01 时申报返回体带 `form_2027` 新表结构，
2026 及以前属期为 None（不渲染新表），且新表缺口不被抹成 0。

运行：pytest tests/integration/test_vat_form_2027_payload_390.py -v
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import models
from helpers import make_headers

HEADERS = make_headers("user")


def _out_invoice(db, invoice_no, issue_date, revenue, rate):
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


class TestNewFormPayload:
    def test_2027属期返回新表结构(self, client, db):
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"F27-{suffix}", date(2027, 2, 10),
                     Decimal("50000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2027-Q1", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]

        assert data["form_version"] == "2027"
        form = data["form_2027"]
        assert form is not None, "2027 属期必须返回新表结构"
        assert form["form_version"] == "2027"
        assert "general" in form and "immediate_refund" in form
        # 一般项目有真实事实：销售额与销项必须填上
        assert form["general"]["values"]["0A00"] == 50000.00
        assert form["general"]["values"]["0B01"] == 500.00

    def test_2026属期不返回新表结构(self, client, db):
        """旧表路径完全不受影响：form_2027 为 None。"""
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"F26-{suffix}", date(2026, 11, 10),
                     Decimal("50000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2026-Q4", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        assert data["form_version"] == "2026"
        assert data["form_2027"] is None, "2026 属期不应产出新表结构"

    def test_新表缺口不出现0(self, client, db):
        """加计抵减、简易计税等无业务栏次必须是缺口，不能在 values 里出现 0。"""
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"FGP-{suffix}", date(2027, 8, 10),
                     Decimal("30000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2027-Q3", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        form = resp.json()["data"]["form_2027"]
        general = form["general"]

        for row in ("0B09", "0B10", "0A00a"):
            assert row not in general["values"], (
                f"{row} 无业务事实，不得出现在 values（填 0 会被读成「申报了 0 元」）"
            )
        gap_rows = {g["row"] for g in general["gaps"]}
        assert {"0B09", "0B10", "0A00a"}.issubset(gap_rows)

    def test_即征即退列全缺口(self, client, db):
        suffix = uuid.uuid4().hex[:8].upper()
        _out_invoice(db, f"FIZ-{suffix}", date(2027, 5, 10),
                     Decimal("20000.00"), Decimal("0.01"))

        resp = client.post("/api/tax/declare", json={
            "period": "2027-Q2", "taxpayer_type": "small_scale",
        }, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        immediate = resp.json()["data"]["form_2027"]["immediate_refund"]
        assert immediate["values"] == {}
        assert immediate["gaps"], "即征即退列必须列出缺口"
