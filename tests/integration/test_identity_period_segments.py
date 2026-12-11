"""#86 月结与会计指引按身份段切窗。

切换季场景：2025-12-01 起小规模，2026-06-17 起一般纳税人。
- 6/16 小规模 1% 专票 1000 元（税 10）
- 6/20 一般纳税人 6% 普票 3000 元（税 180）及销售凭证
- 6/20 一般纳税人 6% 认证专票 1000 元（税 60）及采购凭证
期望：小规模段按季度到切换日（4/1–6/16）、一般段按 6/17–6/30 分别计税后相加。
"""
from datetime import date, datetime
from decimal import Decimal

import uuid

import models
from engine_tax import TaxAccrualEngine
from finance_integration import post_journal
from helpers import make_headers
from tests.helpers import headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.taxpayer_history import record_type_change
from utils import _d




def _switch_identity(db):
    account = db.query(models.Account).filter(models.Account.id == 1).one()
    record_type_change(db, account, "general",
                       effective_date=date(2026, 6, 17), basis="税务事项通知书")
    db.commit()


def _invoice(db, invoice_no, direction, invoice_type, issue_date, revenue, rate,
             certification_status=None):
    if certification_status is None:
        # 专票未经认证为 pending，普票不适用——与开票路径同判据，不落 NULL
        certification_status = "pending" if invoice_type == "special" else "n_a"
    tax = (revenue * rate).quantize(Decimal("0.01"))
    db.add(models.Invoice(
        account_id=1, invoice_no=invoice_no, direction=direction,
        invoice_type=invoice_type, tax_rate_l1=rate,
        amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        certification_status_l3=certification_status,
        counterparty_name="虚构客户", seller_name="测试账本", buyer_name="虚构客户",
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    ))
    db.commit()


def _ensure_service_product(db):
    """建服务类商品（不追踪库存），让 product_id=1 不是悬空引用（#247）。

    原来这里根本没建 Product，track_inventory=False 只是「没有商品可查」时唯一
    能跑通的值；实测形态后改成显式建一个服务类商品，实参与真实字段一致。
    """
    if db.query(models.Product).filter(models.Product.id == 1).first() is None:
        db.add(models.Product(id=1, account_id=1, name="服务样例", sku="SVC-001",
                              category="服务", unit="次",
                              purchase_price_l3=Decimal("0"), sale_price_l3=Decimal("100"),
                              track_inventory_l3=False))
        db.flush()


def _sale_voucher(db, move_date, revenue, tax, source_id):
    _ensure_service_product(db)
    post_journal(db, 1, "sale_order", {
        "partner_id": 1,
        "total_with_tax": revenue + tax,
        "total_without_tax": revenue,
        "tax_amount": tax,
        "items": [{"product_id": 1, "quantity": 1, "unit_cost": "0", "track_inventory": False}],
        "account_config": {"taxpayer_type": "general"},
        "date": datetime.combine(move_date, datetime.min.time()),
        "source_model": "sale_order",
        "source_id": source_id,
    })
    db.commit()


def _purchase_voucher(db, move_date, amount, tax, source_id):
    post_journal(db, 1, "purchase_order", {
        "partner_id": 1,
        "total_with_tax": amount + tax,
        "total_without_tax": amount,
        "tax_amount": tax,
        "items": [{"product_id": 1, "total_price": str(amount),
                   "total_with_tax": str(amount + tax), "track_inventory": True}],
        "payment_method": "company",
        "inventory_account_code": "1405",
        "account_config": {"taxpayer_type": "general", "enable_vat_deduction": True},
        "date": datetime.combine(move_date, datetime.min.time()),
        "source_model": "purchase_order",
        "source_id": source_id,
    })
    db.commit()


def _switch_quarter_data(db):
    """切换季的发票与凭证；6% 发票只在 6/17 之后。"""
    _switch_identity(db)
    _invoice(db, "OUT-0616", "out", "special", date(2026, 6, 16),
             Decimal("1000.00"), Decimal("0.01"))
    _invoice(db, "OUT-0620", "out", "ordinary", date(2026, 6, 20),
             Decimal("3000.00"), Decimal("0.06"))
    _invoice(db, "IN-0620", "in", "special", date(2026, 6, 20),
             Decimal("1000.00"), Decimal("0.06"), certification_status="certified")
    _sale_voucher(db, date(2026, 6, 20), Decimal("3000.00"), Decimal("180.00"), 8601)
    _purchase_voucher(db, date(2026, 6, 20), Decimal("1000.00"), Decimal("60.00"), 8602)


def _posted_vat_transfer(db):
    """返回转出未交增值税凭证金额（222106 借方），未过账返回 None。"""
    row = db.query(AccountMoveLine).join(
        AccountMove, AccountMoveLine.move_id == AccountMove.id,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(
        AccountMove.source_type == "vat_transfer_out",
        AccountMove.is_reversal == False,  # noqa: E712
        LedgerAccount.code == "222106",
    ).first()
    return _d(row.debit_l2) if row else None


class TestJuneAccrualSplitsIdentitySegments:
    """6 月税金计提：小规模季度段 + 一般纳税人 6/17 起月度段，相加。"""

    def test_june_close_does_not_validate_general_6pct_as_small_scale(self, db):
        _switch_quarter_data(db)

        result = TaxAccrualEngine(db).execute(1, "2026-06")

        assert result["status"] == "ok"
        # 小规模段（4/1–6/16）：1000×1% = 10；一般段（6/17–6/30）：180−60 = 120
        assert result["curr_vat"] == 130.0
        assert _posted_vat_transfer(db) == Decimal("120.00")


class TestJuneAccrualIsIdempotent:
    def test_rerun_does_not_duplicate_vat_transfer(self, db):
        _switch_quarter_data(db)

        TaxAccrualEngine(db).execute(1, "2026-06")
        TaxAccrualEngine(db).execute(1, "2026-06")

        moves = db.query(AccountMove).filter(
            AccountMove.source_type == "vat_transfer_out",
            AccountMove.is_reversal == False,  # noqa: E712
        ).all()
        assert len(moves) == 1


class TestMayAccrualIgnoresJuneInvoices:
    """5 月月结只看季初到 5 月末，不因 6 月的一般税率发票报错。"""

    def test_may_close_ignores_june_invoices(self, db):
        _switch_quarter_data(db)

        result = TaxAccrualEngine(db).execute(1, "2026-05")

        assert result["status"] == "ok"
        assert result["curr_vat"] == 0.0
        assert _posted_vat_transfer(db) is None


class TestAccountingGuideIdentitySegments:
    """会计指引 Q2 按身份段汇总，6% 发票不再按小规模校验。"""

    def test_q2_guide_sums_segments_and_exposes_breakdown(self, client, db):
        _switch_quarter_data(db)

        response = client.get("/api/accounting-guide",
                              params={"year": 2026, "quarter": 2}, headers=headers())
        assert response.status_code == 200, response.text
        vat = response.json()["module_2_vat"]

        assert vat["quarterly_total"] == 4000.0
        assert vat["output_tax_l1"] == 190.0
        assert vat["input_tax_l1"] == 60.0
        assert vat["vat_payable_l1"] == 130.0
        # 季度末身份，与税务报表一致；段明细单独列出
        assert vat["taxpayer_type"] == "general"
        assert [
            (row["taxpayer_type"], row["period_start"], row["period_end"],
             row["revenue"], row["vat_payable"], row["taxpayer_type_label"])
            for row in vat["segments"]
        ] == [
            ("small_scale", "2026-04-01", "2026-06-16", 1000.0, 10.0, "小规模纳税人"),
            ("general", "2026-06-17", "2026-06-30", 3000.0, 120.0, "一般纳税人"),
        ]

    def test_new_account_current_period_income_tax_and_guide(self, client, db):
        code = f"NEW-PERIOD-{uuid.uuid4().hex[:8]}"
        created = client.post("/api/accounts", json={
            "type": 'company', "urban_tax_rate_tier": 'city',
            "name": "虚构新账本", "code": code, "taxpayer_type": "small_scale",
        }, headers=make_headers(operator="user", account_id="1"))
        assert created.status_code == 200, created.text
        account_id = created.json()["id"]
        account_headers = make_headers(operator="user", account_id=str(account_id))
        today = date.today()
        quarter = (today.month - 1) // 3 + 1

        guide = client.get("/api/accounting-guide", params={
            "year": today.year, "quarter": quarter}, headers=account_headers)
        # 新账套尚未初始化总账：向导与所得税报表都显式要求先建账，不返回全 0（AP-7.3）。
        assert guide.status_code == 409, guide.text
        assert guide.json()["error"]["code"] == "LEDGER_NOT_INITIALIZED"
        income = client.get("/api/income-tax-report", params={
            "year": today.year, "quarter": quarter}, headers=account_headers)
        assert income.status_code == 409, income.text
        assert income.json()["error"]["code"] == "LEDGER_NOT_INITIALIZED"
