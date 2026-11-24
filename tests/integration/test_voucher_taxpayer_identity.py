"""#76 销售/采购凭证按业务日期判定纳税人身份（隔离临时库）。

核对点：6/16 仍按小规模、6/17 起按一般纳税人；身份不明不下凭证且草稿保留；
发票驱动的业务日期优先于开票日期；税务核对按核对期末日判身份。
"""
import uuid
from datetime import date
from decimal import Decimal

from engine_tax_check import TaxCheckEngine
from factories import api_create_customer, api_create_product, api_create_supplier
from helpers import get_account_id, make_headers
from models import Account, Invoice, PurchaseOrder, SaleOrder, TaxpayerTypeHistory
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.taxpayer_history import record_type_change
from factories import ensure_test_product

SWITCH_DATE = date(2026, 6, 17)
ZERO_DECLARED = {
    "sales": 0, "output_vat": 0, "input_vat": 0,
    "unpaid_vat": 0, "income_tax": 0,
    "vat_payable_l1": 0, "surcharge": 0, "gross_profit": 0,
}


def _headers():
    return make_headers(operator="user", account_id=get_account_id())


def _switch_to_general(db):
    """登记 2026-06-17 起为一般纳税人，当前身份字段随之变为 general。"""
    account_id = get_account_id()
    account = db.query(Account).filter(Account.id == account_id).one()
    existing = db.query(TaxpayerTypeHistory).filter(
        TaxpayerTypeHistory.account_id == account_id,
        TaxpayerTypeHistory.effective_date == SWITCH_DATE,
    ).first()
    if existing is None:
        record_type_change(db, account, "general", effective_date=SWITCH_DATE,
                           basis="测试：2026-06-17 起登记为一般纳税人")
        db.commit()


def _sale_payload(product_id, issue_date):
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"IDV-OUT-{uuid.uuid4().hex[:10]}",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "1030.00",
        "tax_rate": "0.03",
        "tax_amount": "30.00",
        "counterparty_name": "虚构身份测试买方",
        "seller_name": "本账本",
        "buyer_name": "虚构身份测试买方",
        "issue_date": issue_date,
        "business_date": issue_date,
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.03"}],
        "sale_order_action": "auto_create",
    }


def _purchase_payload(product_id, issue_date):
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"IDV-IN-{uuid.uuid4().hex[:10]}",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "1130.00",
        "tax_rate": "0.13",
        "tax_amount": "130.00",
        "counterparty_name": "虚构身份测试卖方",
        "seller_name": "虚构身份测试卖方",
        "buyer_name": "本账本",
        "issue_date": issue_date,
        "business_date": issue_date,
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.13"}],
        "purchase_order_action": "auto_create",
        "payment_method": "company",
    }


def _quick_invoice(client, payload):
    response = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _voucher(db, source_type, source_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"{source_type}#{source_id} 未生成凭证"
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                    AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    amounts = {
        code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
        for code, debit, credit in rows
    }
    return move, amounts


def _date_of(move):
    return str(move.date_l1)[:10]


def _create_intake(client, *, direction, invoice_type, counterparty, issue_date,
                   amount_with_tax, tax_amount, tax_rate):
    response = client.post(
        "/api/intakes/upload",
        files={"file": (f"身份测试-{uuid.uuid4().hex[:8]}.pdf",
                        b"%PDF-fictional-identity-" + uuid.uuid4().hex.encode(),
                        "application/pdf")},
        headers=_headers(),
    )
    assert response.status_code == 200, response.text
    intake_id = response.json()["id"]
    draft = client.patch(f"/api/intakes/{intake_id}", json={

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"IDV-INTAKE-{uuid.uuid4().hex[:10]}",
        "direction": direction,
        "invoice_type": invoice_type,
        "counterparty_name": counterparty,
        "issue_date": issue_date,
        "tax_rate": tax_rate,
        "amount_with_tax": amount_with_tax,
        "tax_amount": tax_amount,
    }, headers=_headers())
    assert draft.status_code == 200, draft.text
    return intake_id


def _run_intake_business(client, intake_id, facts):
    facts_response = client.patch(
        f"/api/intakes/{intake_id}/business/facts",
        json={"expected_revision": 0, "changes": facts}, headers=_headers(),
    )
    assert facts_response.status_code == 200, facts_response.text
    preview = client.post(f"/api/intakes/{intake_id}/business/preview", headers=_headers())
    assert preview.status_code == 200, preview.text
    preview_body = preview.json()
    assert preview_body["status"] == "previewed", preview_body
    executed = client.post(
        f"/api/intakes/{intake_id}/business/execute",
        json={"preview_token": preview_body["preview_token"]}, headers=_headers(),
    )
    assert executed.status_code == 200, executed.text
    body = executed.json()
    assert body["status"] == "executed", body
    return body["result"]


class TestSaleVoucherIdentity:
    """销售凭证按 sale_date_l1 判身份，不读账本当前身份。"""

    def test_sale_on_0616_posts_small_scale_vat_code(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        data = _quick_invoice(client, _sale_payload(product_id, "2026-06-16"))

        move, amounts = _voucher(db, "sale_order", data["related_order_id"])
        assert amounts["222103"][1] == Decimal("30.00")
        assert "222101" not in amounts
        assert _date_of(move) == "2026-06-16"

    def test_sale_on_switch_day_posts_general_vat_code(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        data = _quick_invoice(client, _sale_payload(product_id, "2026-06-17"))

        move, amounts = _voucher(db, "sale_order", data["related_order_id"])
        assert amounts["222101"][1] == Decimal("30.00")
        assert "222103" not in amounts
        assert _date_of(move) == "2026-06-17"

    def test_sale_return_uses_return_date_identity(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        data = _quick_invoice(client, _sale_payload(product_id, "2026-06-16"))

        response = client.post(f"/api/sales/{data['related_order_id']}/return", json={
            "return_date": "2026-06-20",
            "reason": "身份切换后退货",
            "items": [{"product_id": product_id, "quantity": 10}],
        }, headers=_headers())
        assert response.status_code == 200, response.text

        move = db.query(AccountMove).filter(
            AccountMove.source_type == "sale_return",
        ).order_by(AccountMove.id.desc()).first()
        assert move is not None
        rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                        AccountMoveLine.credit_l2).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id).all()
        amounts = {
            code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows
        }
        assert amounts["222101"][0] == Decimal("30.00")
        assert "222103" not in amounts
        assert _date_of(move) == "2026-06-20"


class TestPurchaseVoucherIdentity:
    """采购凭证按 purchase_date_l1 判身份，决定进项税是否抵扣。"""

    def test_purchase_on_0616_does_not_deduct_input_vat(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        data = _quick_invoice(client, _purchase_payload(product_id, "2026-06-16"))

        move, amounts = _voucher(db, "purchase_order", data["related_order_id"])
        assert "222102" not in amounts
        assert amounts["1405"][0] == Decimal("1130.00")
        assert amounts["2202"][1] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-16"

    def test_purchase_on_switch_day_deducts_special_invoice_input_vat(self, client, db):
        """切换当日取得已认证专票：按采购业务日期属一般段，进项可抵扣。

        GT-D06：专票只有已认证才计入可抵扣进项，未认证票的税额随成本入账。
        """
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        supplier_name = "虚构身份测试卖方-切换日"
        supplier_id, _ = api_create_supplier(client, _headers(), name=supplier_name)
        intake_id = _create_intake(
            client, direction="in", invoice_type="special",
            counterparty=supplier_name, issue_date="2026-06-17",
            amount_with_tax="1130.00", tax_amount="130.00", tax_rate="0.13",
        )
        result = _run_intake_business(client, intake_id, {
            "business_kind": "purchase", "purpose": "resale",
            "actual_date": "2026-06-17", "delivery_completed": True,
            "partner_id": supplier_id, "amount_with_tax": "1130.00",
            "tax_amount": "130.00", "input_tax_deducted": True,
            "input_tax_deduction_date": "2026-06-17",
            "items": [{"product_id": product_id, "quantity": 10,
                       "unit_price": "113.00", "tax_rate": "0.13"}],
            "settlement": "unpaid",
        })

        move, amounts = _voucher(db, "purchase_order", result["business_id"])
        assert amounts["222102"][0] == Decimal("130.00")
        assert amounts["1405"][0] == Decimal("1000.00")
        assert amounts["2202"][1] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-17"

    def test_purchase_return_uses_original_purchase_identity(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        data = _quick_invoice(client, _purchase_payload(product_id, "2026-06-16"))

        response = client.post(f"/api/purchases/{data['related_order_id']}/return", json={
            "return_date": "2026-06-20",
            "reason": "身份切换后退货",
            "items": [{"product_id": product_id, "quantity": 10}],
        }, headers=_headers())
        assert response.status_code == 200, response.text

        move = db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_return",
        ).order_by(AccountMove.id.desc()).first()
        assert move is not None
        rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2,
                        AccountMoveLine.credit_l2).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id).all()
        amounts = {
            code: (Decimal(str(debit or 0)), Decimal(str(credit or 0)))
            for code, debit, credit in rows
        }
        assert "222102" not in amounts
        assert amounts["1405"][1] == Decimal("1130.00")
        assert amounts["2202"][0] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-20"


class TestInvoiceDrivenBusinessDate:
    """发票驱动建单时，确认后的实际业务日期优先于开票日期。"""

    def test_sale_uses_confirmed_actual_date_not_invoice_date(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        customer_name = "虚构身份测试买方"
        customer_id, _ = api_create_customer(client, _headers(), name=customer_name)
        intake_id = _create_intake(
            client, direction="out", invoice_type="ordinary",
            counterparty=customer_name, issue_date="2026-06-17",
            amount_with_tax="1030.00", tax_amount="30.00", tax_rate="0.03",
        )
        result = _run_intake_business(client, intake_id, {
            "business_kind": "sale", "purpose": "resale", "actual_date": "2026-06-16",
            "delivery_completed": True, "partner_id": customer_id,
            "amount_with_tax": "1030.00", "tax_amount": "30.00",
            "items": [{"product_id": product_id, "quantity": 10,
                       "unit_price": "103.00", "tax_rate": "0.03"}],
            "settlement": "unpaid",
        })

        move, amounts = _voucher(db, "sale_order", result["business_id"])
        assert amounts["222103"][1] == Decimal("30.00")
        assert "222101" not in amounts
        assert _date_of(move) == "2026-06-16"

    def test_purchase_uses_confirmed_actual_date_not_invoice_date(self, client, db):
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        supplier_name = "虚构身份测试卖方"
        supplier_id, _ = api_create_supplier(client, _headers(), name=supplier_name)
        intake_id = _create_intake(
            client, direction="in", invoice_type="special",
            counterparty=supplier_name, issue_date="2026-06-17",
            amount_with_tax="1130.00", tax_amount="130.00", tax_rate="0.13",
        )
        result = _run_intake_business(client, intake_id, {
            "business_kind": "purchase", "purpose": "resale",
            "actual_date": "2026-06-16", "delivery_completed": True,
            "partner_id": supplier_id, "amount_with_tax": "1130.00",
            "tax_amount": "130.00", "input_tax_deducted": False,
            "items": [{"product_id": product_id, "quantity": 10,
                       "unit_price": "113.00", "tax_rate": "0.13"}],
            "settlement": "unpaid",
        })

        move, amounts = _voucher(db, "purchase_order", result["business_id"])
        assert "222102" not in amounts
        assert amounts["1405"][0] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-16"

    def test_purchase_deducts_by_actual_date_when_invoice_is_before_switch(self, client, db):
        """实际业务日 6/17 已是一般纳税人时，6/16 开票也应抵扣。"""
        _switch_to_general(db)
        product_id = ensure_test_product(get_account_id())
        supplier_name = "虚构身份测试卖方-后开票"
        supplier_id, _ = api_create_supplier(client, _headers(), name=supplier_name)
        intake_id = _create_intake(
            client, direction="in", invoice_type="special",
            counterparty=supplier_name, issue_date="2026-06-16",
            amount_with_tax="1130.00", tax_amount="130.00", tax_rate="0.13",
        )
        result = _run_intake_business(client, intake_id, {
            "business_kind": "purchase", "purpose": "resale",
            "actual_date": "2026-06-17", "delivery_completed": True,
            "partner_id": supplier_id, "amount_with_tax": "1130.00",
            "tax_amount": "130.00", "input_tax_deducted": True,
            "input_tax_deduction_date": "2026-06-17",
            "items": [{"product_id": product_id, "quantity": 10,
                       "unit_price": "113.00", "tax_rate": "0.13"}],
            "settlement": "unpaid",
        })

        move, amounts = _voucher(db, "purchase_order", result["business_id"])
        assert amounts["222102"][0] == Decimal("130.00")
        assert amounts["1405"][0] == Decimal("1000.00")
        assert amounts["2202"][1] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-17"


class TestUnknownIdentityBlocksVoucher:
    """身份不明时不生成凭证，错误可读，业务草稿保留。"""

    def test_preview_fails_with_readable_error_and_keeps_draft(self, client, db):
        supplier_id, _ = api_create_supplier(client, _headers(), name="虚构身份缺失供应商")
        product_id, _ = api_create_product(client, _headers(), name="虚构身份缺失商品")
        intake_id = _create_intake(
            client, direction="in", invoice_type="special",
            counterparty="虚构身份缺失供应商", issue_date="2026-06-20",
            amount_with_tax="113.00", tax_amount="13.00", tax_rate="0.13",
        )
        facts = client.patch(f"/api/intakes/{intake_id}/business/facts", json={
            "expected_revision": 0, "changes": {
                "business_kind": "purchase", "purpose": "materials",
                "actual_date": "2026-06-16", "delivery_completed": True,
                "partner_id": supplier_id, "amount_with_tax": "113.00",
                "tax_amount": "13.00", "input_tax_deducted": False,
                "items": [{"product_id": product_id, "quantity": 1,
                           "unit_price": "113.00", "tax_rate": "0.13"}],
                "settlement": "unpaid"},
        }, headers=_headers())
        assert facts.status_code == 200, facts.text

        for row in db.query(TaxpayerTypeHistory).filter(
                TaxpayerTypeHistory.account_id == get_account_id()).all():
            db.delete(row)
        db.commit()

        response = client.post(f"/api/intakes/{intake_id}/business/preview", headers=_headers())
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "failed", body
        error = body["last_error"]
        assert error["code"] == "TAXPAYER_IDENTITY_UNCONFIRMED"
        assert error["data"]["reason"] == "no_record"
        assert error["data"]["ref_date"] == "2026-06-16"
        assert "纳税人身份无法确定" in error["message"]

        intake = client.get(f"/api/intakes/{intake_id}", headers=_headers()).json()
        assert intake["status"] == "pending"
        assert intake["invoice_id"] is None
        assert db.query(Invoice).count() == 0
        assert db.query(PurchaseOrder).count() == 0
        assert db.query(SaleOrder).count() == 0
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "purchase_order").count() == 0


class TestTaxCheckIdentityByPeriodEnd:
    """税务核对按**身份段**取窗（#88）：切换月两段各返回一组，不再按月末身份二选一。

    账本 2026-06-17 起登记为一般纳税人，此前是小规模。核对响应里的 `checks` 是各段
    结果的并集，每行自带 `taxpayer_type` 与该段窗口，所以按身份取行而不是取第一条。
    """

    def _sales_checks(self, db, period):
        result = TaxCheckEngine(db, get_account_id()).execute(
            period, declared=ZERO_DECLARED)
        return {c["taxpayer_type"]: c for c in result["checks"] if c["key"] == "sales"}

    def test_may_period_stays_quarterly_even_when_current_type_is_general(self, db):
        _switch_to_general(db)
        checks = self._sales_checks(db, "2026-05")
        assert list(checks) == ["small_scale"], "5 月内没有身份段边界，应只有小规模季度段一行"
        sales = checks["small_scale"]
        assert sales["period_start"] == "2026-04-01"
        assert sales["period_end"] == "2026-06-16"

    def test_june_period_returns_both_segments(self, db):
        """切换月返回两段：小规模段仍按季（4/1–6/16），一般纳税人段按月（6/17–6/30）。

        旧行为是按月末身份只返回 6/17–6/30 一段，会漏掉同月里小规模段的销项。
        """
        _switch_to_general(db)
        checks = self._sales_checks(db, "2026-06")
        assert sorted(checks) == ["general", "small_scale"], sorted(checks)
        assert (checks["small_scale"]["period_start"],
                checks["small_scale"]["period_end"]) == ("2026-04-01", "2026-06-16")
        assert (checks["general"]["period_start"],
                checks["general"]["period_end"]) == ("2026-06-17", "2026-06-30")
