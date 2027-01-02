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
from models import (Account, Customer, IntakeBusiness, Invoice, OperationLog, PurchaseOrder,
                    SaleOrder, Supplier, TaxpayerTypeHistory)
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, PurchaseReturn, SaleReturn
from services.taxpayer_history import resolve_identity_record
from services.general_ledger_identity import get_existing_ledger_id
from test_support.auth import TEST_ADMIN_USERNAME, test_auth_headers as _test_auth_headers
from tests.integration.test_ledger_identity import _physical_snapshot

SWITCH_DATE = date(2026, 6, 17)
ZERO_DECLARED = {
    "sales": 0, "output_vat": 0, "input_vat": 0,
    "unpaid_vat": 0, "income_tax": 0,
    "vat_payable_l1": 0, "surcharge": 0, "gross_profit": 0,
}


def _headers():
    return make_headers(operator="user", account_id=get_account_id())



def _identity_facts(db, account_id):
    return [(row.id, row.taxpayer_type_l3, row.effective_date, row.basis, row.confirmation_status)
            for row in db.query(TaxpayerTypeHistory).filter_by(account_id=account_id)
            .order_by(TaxpayerTypeHistory.id)]


def _switch_to_general(client, db):
    """Use the formal account entry; existing baseline stays immutable."""
    aid = get_account_id()
    account = db.get(Account, aid)
    before = _identity_facts(db, aid)
    existing = db.query(TaxpayerTypeHistory).filter_by(account_id=aid, effective_date=SWITCH_DATE).one_or_none()
    name = account.name
    if existing is None:
        db.rollback()
        response = client.put(f"/api/accounts/{aid}", headers=_headers(), json={
            "name": name, "taxpayer_type": "general",
            "effective_date": SWITCH_DATE.isoformat(),
            "basis": "合成主管税务机关2026-06-17一般纳税人登记通知",
        })
        assert response.status_code == 200, response.text
        db.expire_all()
        after = _identity_facts(db, aid)
        assert after[:-1] == before and len(after) == len(before) + 1
    else:
        assert existing.taxpayer_type_l3 == "general" and existing.confirmation_status == "confirmed"
    db.expire_all()
    account = db.get(Account, aid)
    assert account.taxpayer_type_l3 == "general"
    assert resolve_identity_record(db, account, date(2026, 6, 16))["taxpayer_type_l3"] == "small_scale"
    assert resolve_identity_record(db, account, SWITCH_DATE)["taxpayer_type_l3"] == "general"


def _product(client, *, stock=False):
    product_id, _ = api_create_product(client, _headers(), track_inventory=True)
    if stock:
        supplier_id, _ = api_create_supplier(client, _headers())
        result = client.post("/api/purchases/no-invoice", headers=_headers(), json={
            "supplier_id": supplier_id, "business_date": "2026-01-01",
            "purpose": "resale", "payment_method": "company", "payment_status": "unpaid",
            "items": [{"product_id": product_id, "quantity": 1000, "unit_price": "10.00"}],
            "idempotency_key": f"IDV-STOCK-{uuid.uuid4().hex}",
        })
        assert result.status_code == 200, result.text
    return product_id


def _sale_payload(client, product_id, issue_date):
    customer_name = "虚构身份测试买方"
    partner_id, _ = api_create_customer(client, _headers(), name=customer_name)
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"IDV-OUT-{uuid.uuid4().hex[:10]}",
        "direction": "out",
        "invoice_type": "ordinary",
        "amount_with_tax": "1030.00",
        "tax_rate": "0.03",
        "tax_amount": "30.00",
        "counterparty_name": customer_name,
        "seller_name": "本账本", "buyer_name": customer_name,
        "partner_id": partner_id,
        "issue_date": issue_date,
        "business_date": issue_date,
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.03"}],
        "sale_order_action": "auto_create",
    }


def _purchase_payload(client, product_id, issue_date):
    supplier_name = "虚构身份测试卖方"
    partner_id, _ = api_create_supplier(client, _headers(), name=supplier_name)
    return {

        "certification_status": 'n_a', "is_red_invoice": False,
        "invoice_no": f"IDV-IN-{uuid.uuid4().hex[:10]}",
        "direction": "in",
        "invoice_type": "special",
        "amount_with_tax": "1130.00",
        "tax_rate": "0.13",
        "tax_amount": "130.00",
        "counterparty_name": supplier_name,
        "seller_name": supplier_name, "buyer_name": "本账本",
        "partner_id": partner_id, "purpose": "resale",
        "issue_date": issue_date,
        "business_date": issue_date,
        "items": [{"product_id": product_id, "quantity": 10,
                   "unit_price": "100.00", "tax_rate": "0.13"}],
        "purchase_order_action": "auto_create",
        "payment_method": "company",
    }



def _quick_invoice(client, db, payload):
    # Compatibility resolves one exact same-account name. A missing selection
    # is a real refusal only if the party does not exist or the name is ambiguous.
    sale = payload["direction"] == "out"
    model = Customer if sale else Supplier
    query = db.query(model).filter_by(account_id=get_account_id())
    matching = query.filter_by(name=payload["counterparty_name"]).count()
    missing_partner = {key: value for key, value in payload.items() if key != "partner_id"}
    if matching == 1:
        unknown_name = f"合成未建档往来方-{uuid.uuid4().hex}"
        assert query.filter_by(name=unknown_name).count() == 0
        missing_partner["counterparty_name"] = unknown_name
        missing_partner["buyer_name" if sale else "seller_name"] = unknown_name
    else:
        assert matching > 1  # the proper same-name positive selection remains explicit
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    denied = client.post("/api/invoices/quick", json=missing_partner, headers=_headers())
    assert denied.status_code == 422, denied.text
    error = denied.json()["error"]
    assert error["code"] == "VALIDATION_ERROR" and "明确选择同账真实往来方" in error["data"]["details"]
    assert _physical_snapshot(db.get_bind()) == before
    response = client.post("/api/invoices/quick", json=payload, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    db.expire_all()
    invoice = db.get(Invoice, data["id"])
    assert invoice is not None and invoice.account_id == get_account_id()
    assert invoice.related_order_id == data["related_order_id"]
    sale = payload["direction"] == "out"
    model = SaleOrder if sale else PurchaseOrder
    order = db.get(model, data["related_order_id"])
    assert order.account_id == invoice.account_id
    assert (order.customer_id if sale else order.supplier_id) == payload["partner_id"]
    assert str(order.sale_date_l1 if sale else order.purchase_date_l1)[:10] == payload["business_date"]
    return data


def _voucher(db, source_type, source_id):
    ledger = get_existing_ledger_id(db, get_account_id())
    move = db.query(AccountMove).filter_by(
        ledger_id=ledger, source_type=source_type, source_id=source_id, state="posted",
    ).one()
    rows = db.query(LedgerAccount.code, LedgerAccount.ledger_id,
                    AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    assert rows and all(owner == ledger for _, owner, _, _ in rows)
    amounts = {}
    for code, _, debit, credit in rows:
        d, c = amounts.get(code, (Decimal("0.00"), Decimal("0.00")))
        amounts[code] = d + Decimal(str(debit or 0)), c + Decimal(str(credit or 0))
    assert sum(d for d, c in amounts.values()) == sum(c for d, c in amounts.values())
    return move, amounts


def _return_voucher(client, db, kind, order_id, product_id):
    path = f"/api/{'sales' if kind == 'sale' else 'purchases'}/{order_id}/return"
    facts = {"return_date": "2026-06-20", "reason": "身份切换后退货",
             "items": [{"product_id": product_id, "quantity": 10}]}
    db.rollback()
    before = _physical_snapshot(db.get_bind())
    denied = client.post(path, json=facts, headers=_headers())
    assert denied.status_code == 422, denied.text
    error = denied.json()["error"]
    assert error["code"] == "VALIDATION_ERROR" and error["data"]["field"] == "idempotency_key"
    assert _physical_snapshot(db.get_bind()) == before
    request = {**facts, "idempotency_key": f"IDV-RETURN-{uuid.uuid4().hex}"}
    response = client.post(path, json=request, headers=_headers())
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["idempotent_replay"] is False
    receipt = data["return_receipt"]
    assert receipt["order_id"] == order_id and receipt["return_date"][:10] == facts["return_date"]
    db.expire_all()
    model = SaleReturn if kind == "sale" else PurchaseReturn
    doc = db.get(model, receipt["return_id"])
    assert doc.ledger_id == get_existing_ledger_id(db, get_account_id())
    assert doc.original_order_id == order_id and doc.idempotency_key == request["idempotency_key"]
    assert doc.status == "posted" and doc.move_id == receipt["move_id"]
    move, amounts = _voucher(db, f"{kind}_return", doc.id)
    assert move.id == doc.move_id
    assert Decimal(receipt["total_with_tax"]) == doc.total_with_tax_l1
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
        _switch_to_general(client, db)
        product_id = _product(client, stock=True)
        data = _quick_invoice(client, db, _sale_payload(client, product_id, "2026-06-16"))

        move, amounts = _voucher(db, "sale_order", data["related_order_id"])
        assert amounts["222103"][1] == Decimal("30.00")
        assert "222101" not in amounts
        assert _date_of(move) == "2026-06-16"

    def test_sale_on_switch_day_posts_general_vat_code(self, client, db):
        _switch_to_general(client, db)
        product_id = _product(client, stock=True)
        data = _quick_invoice(client, db, _sale_payload(client, product_id, "2026-06-17"))

        move, amounts = _voucher(db, "sale_order", data["related_order_id"])
        assert amounts["222101"][1] == Decimal("30.00")
        assert "222103" not in amounts
        assert _date_of(move) == "2026-06-17"

    def test_sale_return_uses_return_date_identity(self, client, db):
        _switch_to_general(client, db)
        product_id = _product(client, stock=True)
        data = _quick_invoice(client, db, _sale_payload(client, product_id, "2026-06-16"))

        move, amounts = _return_voucher(client, db, "sale", data["related_order_id"], product_id)
        assert amounts["222101"][0] == Decimal("30.00")
        assert "222103" not in amounts
        assert _date_of(move) == "2026-06-20"


class TestPurchaseVoucherIdentity:
    """采购凭证按 purchase_date_l1 判身份，决定进项税是否抵扣。"""

    def test_purchase_on_0616_does_not_deduct_input_vat(self, client, db):
        _switch_to_general(client, db)
        product_id = _product(client)
        data = _quick_invoice(client, db, _purchase_payload(client, product_id, "2026-06-16"))

        move, amounts = _voucher(db, "purchase_order", data["related_order_id"])
        assert "222102" not in amounts
        assert amounts["1405"][0] == Decimal("1130.00")
        assert amounts["2202"][1] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-16"

    def test_purchase_on_switch_day_deducts_special_invoice_input_vat(self, client, db):
        """切换当日取得已认证专票：按采购业务日期属一般段，进项可抵扣。

        GT-D06：专票只有已认证才计入可抵扣进项，未认证票的税额随成本入账。
        """
        _switch_to_general(client, db)
        product_id = _product(client)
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
        _switch_to_general(client, db)
        product_id = _product(client)
        data = _quick_invoice(client, db, _purchase_payload(client, product_id, "2026-06-16"))

        move, amounts = _return_voucher(client, db, "purchase", data["related_order_id"], product_id)
        assert "222102" not in amounts
        assert amounts["1405"][1] == Decimal("1130.00")
        assert amounts["2202"][0] == Decimal("1130.00")
        assert _date_of(move) == "2026-06-20"


class TestInvoiceDrivenBusinessDate:
    """发票驱动建单时，确认后的实际业务日期优先于开票日期。"""

    def test_sale_uses_confirmed_actual_date_not_invoice_date(self, client, db):
        _switch_to_general(client, db)
        product_id = _product(client, stock=True)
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
        _switch_to_general(client, db)
        product_id = _product(client)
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
        _switch_to_general(client, db)
        product_id = _product(client)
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

        identity_rows = db.query(TaxpayerTypeHistory).filter_by(account_id=get_account_id()).all()
        assert identity_rows
        source_engine = db.get_bind()
        db.rollback()
        source_before = _physical_snapshot(source_engine)
        db.load_history(*[(row, None) for row in identity_rows])
        assert db.query(TaxpayerTypeHistory).filter_by(account_id=get_account_id()).count() == 0
        assert _physical_snapshot(source_engine) == source_before
        assert _test_auth_headers(db=db)["Authorization"].startswith("Bearer ")
        draft_row = db.query(IntakeBusiness).filter_by(intake_id=intake_id).one()
        draft_identity = (draft_row.id, draft_row.revision, draft_row.facts, draft_row.history)
        prior_logs = dict(_physical_snapshot(db.get_bind()))["operation_logs"]
        before = _physical_snapshot(db.get_bind(), omit=("intake_businesses", "operation_logs"))
        db.rollback()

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
        db.expire_all()
        failed = db.query(IntakeBusiness).filter_by(intake_id=intake_id).one()
        assert (failed.id, failed.revision, failed.facts, failed.history) == draft_identity
        assert failed.status == "failed" and failed.result is None and failed.preview_token is None
        assert failed.last_error == error
        assert _physical_snapshot(db.get_bind(), omit=("intake_businesses", "operation_logs")) == before
        current_logs = dict(_physical_snapshot(db.get_bind()))["operation_logs"]
        assert len(current_logs) == len(prior_logs) + 1 and current_logs[:-1] == prior_logs
        log = db.get(OperationLog, current_logs[-1][0])
        assert (log.account_id, log.operation, log.entity_type, log.entity_id, log.operator) == (
            get_account_id(), "failed", "invoice_intake", intake_id, TEST_ADMIN_USERNAME)
        assert "TAXPAYER_IDENTITY_UNCONFIRMED" in log.detail and log.business_source is None
        assert _physical_snapshot(source_engine) == source_before


class TestTaxCheckIdentityByPeriodEnd:
    """税务核对按**身份段**取窗（#88）：切换月两段各返回一组，不再按月末身份二选一。

    账本 2026-06-17 起登记为一般纳税人，此前是小规模。核对响应里的 `checks` 是各段
    结果的并集，每行自带 `taxpayer_type` 与该段窗口，所以按身份取行而不是取第一条。
    """

    def _sales_checks(self, db, period):
        result = TaxCheckEngine(db, get_account_id()).execute(
            period, declared=ZERO_DECLARED)
        return {c["taxpayer_type"]: c for c in result["checks"] if c["key"] == "sales"}

    def test_may_period_stays_quarterly_even_when_current_type_is_general(self, client, db):
        _switch_to_general(client, db)
        checks = self._sales_checks(db, "2026-05")
        assert list(checks) == ["small_scale"], "5 月内没有身份段边界，应只有小规模季度段一行"
        sales = checks["small_scale"]
        assert sales["period_start"] == "2026-04-01"
        assert sales["period_end"] == "2026-06-16"

    def test_june_period_returns_both_segments(self, client, db):
        """切换月返回两段：小规模段仍按季（4/1–6/16），一般纳税人段按月（6/17–6/30）。

        旧行为是按月末身份只返回 6/17–6/30 一段，会漏掉同月里小规模段的销项。
        """
        _switch_to_general(client, db)
        checks = self._sales_checks(db, "2026-06")
        assert sorted(checks) == ["general", "small_scale"], sorted(checks)
        assert (checks["small_scale"]["period_start"],
                checks["small_scale"]["period_end"]) == ("2026-04-01", "2026-06-16")
        assert (checks["general"]["period_start"],
                checks["general"]["period_end"]) == ("2026-06-17", "2026-06-30")
