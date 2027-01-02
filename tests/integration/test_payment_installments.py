"""费用/采购分期付款、累计应付、幂等与冲红重算回归。"""
import pytest
from decimal import Decimal

import models
from models_finance import AccountMove

from factories import api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers, PAID_IN_FULL_HINT
from tests.integration.test_intake_business import complete_purchase, create_intake
from tests.integration.test_purchase_personal_advance import _intake_company_purchase_with_personal_settlement

H = make_headers(operator="user", account_id=1)


def _seed_bank(client, balance="1000.00"):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构分期银行", "account_number": "6222600000000002",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        "date": "2026-01-01", "bank_balance": balance, "paid_in_capital": balance,
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _create_expense(client, amount="100.00", payment_method="company"):
    response = client.post("/api/expenses", json={
        "payment_status": 'unpaid',
        "category": "办公用品", "functional_category": "管理费用",
        "amount": amount, "expense_date": "2026-10-01",
        "payment_method": payment_method, "description": "虚构分期费用",
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _pay(client, expense_id, amount, *, bank_id=None, method="company",
         payment_date="2026-10-05", **extra):
    payload = {
        "withholding_tax_amount": 0,
        "payment_type": "expense", "related_entity_type": "expense",
        "related_entity_id": expense_id, "amount": amount,
        "payment_method": method, "payment_date": payment_date,
        "description": "虚构分期付款",
    }
    if bank_id is not None and method == "company":
        payload["bank_account_id"] = bank_id
    payload.update(extra)
    return client.post("/api/payments", json=payload, headers=H)


def _expense(client, expense_id):
    response = client.get("/api/expenses?page=1&page_size=100", headers=H)
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["items"] if row["id"] == expense_id)


def _balance_sheet(client):
    response = client.get(
        "/api/financial-reports/balance-sheet?date=2026-10-31", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _payment_moves(client, payment_id):
    response = client.get(
        "/api/finance/journal/moves?move_type=payment&page=1&page_size=100", headers=H)
    assert response.status_code == 200, response.text
    return [m for m in response.json()["items"]
            if m["source_model"] == "payment" and m["source_id"] == payment_id]


def _create_company_purchase(client, amount="100.00"):
    product_id, _ = api_create_product(client, H, name="虚构分期采购商品")
    supplier_id, _ = api_create_supplier(client, H, name="虚构分期供应商")
    supplier_name = "虚构分期供应商"
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": f"FICT-INSTALL-{product_id}",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": amount, "tax_amount": "0.00", "tax_rate": "0",
        "counterparty_name": supplier_name, "seller_name": supplier_name,
        "buyer_name": "虚构公司", "issue_date": "2026-09-28",
        "business_date": "2026-09-28", "purchase_order_action": "auto_create",
        "payment_method": "company", "partner_id": supplier_id, "purpose": "resale",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": amount, "tax_rate": "0"}],
    }, headers=H)
    assert response.status_code == 200, response.text
    return response.json()["data"]["related_order_id"]


def _purchase(client, order_id):
    response = client.get(f"/api/purchases/{order_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _pay_purchase(client, order_id, amount, *, bank_id=None, method="company",
                  payment_date="2026-10-05", **extra):
    payload = {
        "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": order_id, "amount": amount,
        "payment_method": method, "payment_date": payment_date,
        "description": "虚构采购分期付款",
    }
    if bank_id is not None and method == "company":
        payload["bank_account_id"] = bank_id
    payload.update(extra)
    return client.post("/api/payments", json=payload, headers=H)


def test_expense_company_partial_payment_is_partial_and_reduces_payable(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")

    response = _pay(client, expense_id, "60.00", bank_id=bank_id)
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())

    row = _expense(client, expense_id)
    assert row["payment_status"] == "partial", row
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("40.00")
    assert len(_payment_moves(client, payment_id)) == 1


def test_expense_installments_finish_then_extra_payment_is_blocked(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    assert _pay(client, expense_id, "60.00", bank_id=bank_id).status_code == 200

    second = _pay(client, expense_id, "40.00", method="private_advance",
                  advancer_name="虚构垫付人甲")
    assert second.status_code == 200, second.text
    assert _expense(client, expense_id)["payment_status"] == "paid"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("0.00")

    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]
    advances_before = client.get("/api/personal-advances", headers=H).json()["total"]

    extra = _pay(client, expense_id, "0.01", method="private_advance",
                 advancer_name="虚构垫付人甲")
    assert extra.status_code == 422, extra.text
    assert PAID_IN_FULL_HINT in extra.text, extra.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before
    assert client.get("/api/personal-advances", headers=H).json()["total"] == advances_before


def _advance_payment_effects(db, bank_id):
    account_id = int(H["X-Account-ID"])
    db.expire_all()
    bank = db.query(models.BankAccount).filter_by(id=bank_id, account_id=account_id).one()
    return {
        "bank_balance": bank.balance_l4,
        "payments": db.query(models.Payment).filter_by(account_id=account_id).count(),
        "bank_moves": db.query(models.BankTransaction).filter_by(account_id=account_id).count(),
        "repayments": db.query(models.PersonalAdvanceRepayment).filter_by(account_id=account_id).count(),
        "vouchers": db.query(AccountMove).count(),
    }


def _assert_paid_via_personal_advance(blocked, *, entity_type, entity_id, advance_id):
    assert blocked.status_code == 422, blocked.text
    error = blocked.json()["error"]
    assert error["code"] == "VALIDATION_ERROR"
    assert PAID_IN_FULL_HINT in error["message"]
    assert f"垫付单 #{advance_id} 的偿还" in error["message"]
    facts = error["data"]
    assert (facts["entity_type"], facts["entity_id"], facts["advance_id"]) == (entity_type, entity_id, advance_id)
    assert Decimal(facts["remaining"]) == Decimal("0.00")
    assert Decimal(facts["paid"]) == Decimal(facts["total"])
    assert error["ai_instruction"].startswith("STOP_RETRYING.")
    assert "偿还个人垫付" in error["ai_instruction"]
    assert "不要再生成" in error["ai_instruction"]
    assert "/api/" not in error["ai_instruction"]


def _assert_full_advance_repayment(client, db, response, *, bank_id, advance_id, amount, before):
    assert response.status_code == 200, response.text
    account_id = int(H["X-Account-ID"])
    data = response.json()["data"]
    repaid, advance = data["repayment"], data["advance"]
    assert (repaid["account_id"], repaid["advance_id"], repaid["bank_account_id"]) == (account_id, advance_id, bank_id)
    assert Decimal(str(repaid["amount"])) == amount
    assert (advance["account_id"], advance["id"], advance["repayment_status"]) == (account_id, advance_id, "paid")
    assert Decimal(str(advance["remaining_amount"])) == Decimal("0.00")

    actual = _advance_payment_effects(db, bank_id)
    assert actual == {
        "bank_balance": before["bank_balance"] - amount,
        "payments": before["payments"],
        "bank_moves": before["bank_moves"] + 1,
        "repayments": before["repayments"] + 1,
        "vouchers": before["vouchers"] + 1,
    }
    flow = db.get(models.BankTransaction, repaid["bank_transaction_id"])
    assert (flow.account_id, flow.bank_account_id, flow.transaction_type) == (account_id, bank_id, "outflow")
    assert (flow.source_type, flow.source_id, flow.amount_l1) == ("personal_advance_repayment", repaid["id"], amount)
    assert Decimal(str(_balance_sheet(client)["other_payable"])) == Decimal("0.00")


def test_expense_fully_personal_advanced_blocks_company_payment_and_repays_via_advance(client, db):
    bank_id = _seed_bank(client, "500.00")
    expense_id = _create_expense(client, "100.00")

    created = _pay(client, expense_id, "100.00", method="private_advance",
                   advancer_name="虚构垫付人乙")
    assert created.status_code == 200, created.text
    advance_id = created.json()["data"]["personal_advance_id"]
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    before = _advance_payment_effects(db, bank_id)
    blocked = _pay(client, expense_id, "100.00", bank_id=bank_id)
    _assert_paid_via_personal_advance(blocked, entity_type="expense", entity_id=expense_id, advance_id=advance_id)
    assert _advance_payment_effects(db, bank_id) == before
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before

    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "100.00", "repayment_date": "2026-10-10", "bank_account_id": bank_id,
    }, headers=H)
    _assert_full_advance_repayment(client, db, repaid, bank_id=bank_id, advance_id=advance_id,
                                  amount=Decimal("100.00"), before=before)
    advance = client.get(f"/api/personal-advances/{advance_id}", headers=H).json()
    assert advance["repayment_status"] == "paid"
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_expense_overpayment_is_blocked_with_verification_hint(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    assert _pay(client, expense_id, "60.00", bank_id=bank_id).status_code == 200
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    over = _pay(client, expense_id, "50.00", bank_id=bank_id)
    assert over.status_code == 422, over.text
    assert "超过剩余应付 40.00 元" in over.text, over.text
    assert "其他单据、预付款或重复付款" in over.text, over.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before
    assert _expense(client, expense_id)["payment_status"] == "partial"


def test_reversing_one_installment_recomputes_partial_then_unpaid(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    company = _pay(client, expense_id, "60.00", bank_id=bank_id)
    assert company.status_code == 200, company.text
    company_id = get_entity_id(company.json())
    private = _pay(client, expense_id, "40.00", method="private_advance",
                   advancer_name="虚构垫付人丙")
    assert private.status_code == 200, private.text
    private_id = get_entity_id(private.json())
    advance_id = private.json()["data"]["personal_advance_id"]

    first = client.post(f"/api/payments/{company_id}/reverse", headers=H)
    assert first.status_code == 200, first.text
    row = _expense(client, expense_id)
    assert row["payment_status"] == "partial", row
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("60.00")
    assert client.get(f"/api/personal-advances/{advance_id}", headers=H).json()["is_reversed"] is False

    second = client.post(f"/api/payments/{private_id}/reverse", headers=H)
    assert second.status_code == 200, second.text
    row = _expense(client, expense_id)
    assert row["payment_status"] == "unpaid", row
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("100.00")
    assert client.get(f"/api/personal-advances/{advance_id}", headers=H).json()["is_reversed"] is True


def test_same_client_request_id_l1_is_idempotent_but_equal_installments_are_allowed(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")

    first = _pay(client, expense_id, "50.00", bank_id=bank_id,
                 client_request_id_l1="fictitious-request-001")
    assert first.status_code == 200, first.text
    first_id = get_entity_id(first.json())
    assert len(_payment_moves(client, first_id)) == 1

    replay = _pay(client, expense_id, "50.00", bank_id=bank_id,
                  client_request_id_l1="fictitious-request-001")
    assert replay.status_code == 200, replay.text
    assert get_entity_id(replay.json()) == first_id
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == 1
    assert len(_payment_moves(client, first_id)) == 1
    assert _expense(client, expense_id)["payment_status"] == "partial"

    same_amount = _pay(client, expense_id, "50.00", bank_id=bank_id,
                       client_request_id_l1="fictitious-request-002")
    assert same_amount.status_code == 200, same_amount.text
    assert get_entity_id(same_amount.json()) != first_id
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == 2
    assert _expense(client, expense_id)["payment_status"] == "paid"


def test_purchase_installments_complete_and_repay_advance_separately(client, db):
    bank_id = _seed_bank(client, "500.00")
    order_id = _create_company_purchase(client, "100.00")

    first = _pay_purchase(client, order_id, "60.00", bank_id=bank_id)
    assert first.status_code == 200, first.text
    assert _purchase(client, order_id)["payment_status"] == "partial"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("40.00")

    second = _pay_purchase(client, order_id, "40.00", method="private_advance",
                           advancer_name="虚构垫付人丁")
    assert second.status_code == 200, second.text
    advance_id = second.json()["data"]["personal_advance_id"]
    assert _purchase(client, order_id)["payment_status"] == "paid"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("0.00")

    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]
    extra = _pay_purchase(client, order_id, "0.01", bank_id=bank_id)
    assert extra.status_code == 422, extra.text
    assert PAID_IN_FULL_HINT in extra.text, extra.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before

    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "40.00", "repayment_date": "2026-10-10", "bank_account_id": bank_id,
    }, headers=H)
    assert repaid.status_code == 200, repaid.text
    assert client.get(f"/api/personal-advances/{advance_id}", headers=H).json()["repayment_status"] == "paid"
    assert _purchase(client, order_id)["payment_status"] == "paid"
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_intake_2202_personal_settlement_is_paid_and_blocks_new_payment(client, db):
    bank_id = _seed_bank(client, "500.00")
    order_id, advance_id = _intake_company_purchase_with_personal_settlement(
        client, invoice_no="FICT-INTAKE-INSTALL.pdf")
    assert _purchase(client, order_id)["payment_status"] == "paid"
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    before = _advance_payment_effects(db, bank_id)
    blocked = _pay_purchase(client, order_id, "113.00", bank_id=bank_id)
    _assert_paid_via_personal_advance(blocked, entity_type="purchase_order", entity_id=order_id, advance_id=advance_id)
    assert _advance_payment_effects(db, bank_id) == before
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before

    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "113.00", "repayment_date": "2026-10-10", "bank_account_id": bank_id,
    }, headers=H)
    _assert_full_advance_repayment(client, db, repaid, bank_id=bank_id, advance_id=advance_id,
                                  amount=Decimal("113.00"), before=before)
    assert _purchase(client, order_id)["payment_status"] == "paid"
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_quick_private_advance_purchase_is_paid_and_blocks_new_payment(client, db):
    bank_id = _seed_bank(client, "500.00")
    product_id, _ = api_create_product(client, H, name="虚构快捷垫付商品")
    supplier_id, _ = api_create_supplier(client, H, name="虚构快捷供应商")
    response = client.post("/api/invoices/quick", json={

        "certification_status": 'n_a',
        "is_red_invoice": False,
        "invoice_no": "FICT-QUICK-ADVANCE-INSTALL",
        "direction": "in", "invoice_type": "ordinary",
        "amount_with_tax": "100.00", "tax_amount": "0.00", "tax_rate": "0",
        "counterparty_name": "虚构快捷供应商", "seller_name": "虚构快捷供应商",
        "buyer_name": "虚构公司", "issue_date": "2026-09-28",
        "business_date": "2026-09-27", "advance_date": "2026-10-02",
        "purchase_order_action": "auto_create", "payment_method": "private_advance",
        "partner_id": supplier_id, "purpose": "resale",
        "advancer_name": "虚构快捷垫付人",
        "items": [{"product_id": product_id, "quantity": 1,
                   "unit_price": "100.00", "tax_rate": "0"}],
    }, headers=H)
    assert response.status_code == 200, response.text
    order_id = response.json()["data"]["related_order_id"]
    assert _purchase(client, order_id)["payment_status"] == "paid"

    advances = client.get("/api/personal-advances", headers=H).json()["items"]
    advance = next(a for a in advances
                   if a["settled_entity_type"] == "purchase_order"
                   and a["settled_entity_id"] == order_id)
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    before = _advance_payment_effects(db, bank_id)
    blocked = _pay_purchase(client, order_id, "100.00", bank_id=bank_id)
    _assert_paid_via_personal_advance(blocked, entity_type="purchase_order", entity_id=order_id, advance_id=advance["id"])
    assert _advance_payment_effects(db, bank_id) == before
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before

    repaid = client.post(f"/api/personal-advances/{advance['id']}/repay", json={
        "amount": "100.00", "repayment_date": "2026-10-10", "bank_account_id": bank_id,
    }, headers=H)
    _assert_full_advance_repayment(client, db, repaid, bank_id=bank_id, advance_id=advance["id"],
                                  amount=Decimal("100.00"), before=before)
    assert _purchase(client, order_id)["payment_status"] == "paid"
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_purchase_payment_status_cannot_be_set_manually(client, db):
    bank_id = _seed_bank(client)
    order_id = _create_company_purchase(client, "100.00")
    response = client.put(f"/api/purchases/{order_id}",
                          json={"payment_status": "paid"}, headers=H)
    assert response.status_code == 409 and response.json()["error"]["code"] == "ORDER_NOT_EDITABLE", response.text
    assert _purchase(client, order_id)["payment_status"] == "unpaid"
    # The locked public order rejects before the field-level invariant. Check
    # that invariant directly as a separate defense, without changing any row.
    from commands.orders._purchase import update_purchase_fields
    from errors import BusinessError, ErrorCode
    from helpers import get_account_id
    with pytest.raises(BusinessError) as field_error:
        update_purchase_fields(db, get_account_id(), "test", order_id, payment_status="paid")
    assert field_error.value.code == ErrorCode.VALIDATION_ERROR
    assert "累计付款" in str(field_error.value)
    assert _pay_purchase(client, order_id, "100.00", bank_id=bank_id).status_code == 200
    response = client.put(f"/api/purchases/{order_id}",
                          json={"payment_status": "unpaid"}, headers=H)
    assert response.status_code == 409 and response.json()["error"]["code"] == "ORDER_NOT_EDITABLE", response.text
    assert _purchase(client, order_id)["payment_status"] == "paid"
    with pytest.raises(BusinessError) as field_error:
        update_purchase_fields(db, get_account_id(), "test", order_id, payment_status="unpaid")
    assert field_error.value.code == ErrorCode.VALIDATION_ERROR
    assert _purchase(client, order_id)["payment_status"] == "paid"


def test_payment_type_and_related_entity_mismatch_is_blocked(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    order_id = _create_company_purchase(client, "100.00")
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    purchase_as_expense = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "expense",
        "related_entity_id": expense_id, "amount": "10.00",
        "payment_method": "company", "payment_date": "2026-10-05",
        "bank_account_id": bank_id,
    }, headers=H)
    assert purchase_as_expense.status_code == 422, purchase_as_expense.text
    assert "purchase 付款必须关联采购单或固定资产" in purchase_as_expense.text, purchase_as_expense.text

    expense_as_purchase = client.post("/api/payments", json={
        "withholding_tax_amount": 0,
        "payment_type": "expense", "related_entity_type": "purchase_order",
        "related_entity_id": order_id, "amount": "10.00",
        "payment_method": "company", "payment_date": "2026-10-05",
        "bank_account_id": bank_id,
    }, headers=H)
    assert expense_as_purchase.status_code == 422, expense_as_purchase.text
    assert "expense 付款必须关联费用单" in expense_as_purchase.text, expense_as_purchase.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_purchase_payment_method_cannot_change_after_payment(client, db):
    bank_id = _seed_bank(client)
    order_id = _create_company_purchase(client, "100.00")
    assert _pay_purchase(client, order_id, "60.00", bank_id=bank_id).status_code == 200

    response = client.put(f"/api/purchases/{order_id}",
                          json={"payment_method": "private_advance"}, headers=H)
    assert response.status_code == 409 and response.json()["error"]["code"] == "ORDER_NOT_EDITABLE", response.text
    assert _purchase(client, order_id)["payment_method"] == "company"
    from commands.orders._purchase import update_purchase_fields
    from errors import BusinessError, ErrorCode
    from helpers import get_account_id
    with pytest.raises(BusinessError) as field_error:
        update_purchase_fields(db, get_account_id(), "test", order_id, payment_method="private_advance")
    assert field_error.value.code == ErrorCode.VALIDATION_ERROR
    assert "不能直接修改付款方式" in str(field_error.value)


def test_fixed_asset_payment_allows_one_payment_and_blocks_repeat(client, db):
    bank_id = _seed_bank(client)
    intake_id, _ = complete_purchase(client, "虚构固定资产_付款边界.pdf")
    base = f"/api/intakes/{intake_id}/business"
    saved = client.patch(base + "/facts", json={"expected_revision": 1, "changes": {
        "business_kind": "fixed_asset", "purpose": "self_use",
        "asset_code": "FA-PAY-BOUNDARY", "asset_name": "虚构边界资产",
        "asset_start_date": "2026-10-01", "useful_life": 36,
        "salvage_rate": "0.05", "settlement": "unpaid",
    }}, headers=H)
    assert saved.status_code == 200, saved.text
    preview = client.post(base + "/preview", headers=H)
    assert preview.status_code == 200, preview.text
    executed = client.post(base + "/execute", json={
        "preview_token": preview.json()["preview_token"]}, headers=H)
    assert executed.status_code == 200, executed.text
    asset_id = executed.json()["result"]["business_id"]

    payload = {
        "withholding_tax_amount": 0,
        "payment_type": "purchase", "related_entity_type": "fixed_asset",
        "related_entity_id": asset_id, "amount": "113.00",
        "payment_method": "company", "payment_date": "2026-10-05",
        "bank_account_id": bank_id, "description": "固定资产单次付款",
    }
    first = client.post("/api/payments", json=payload, headers=H)
    assert first.status_code == 200, first.text
    payments_before = client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"]

    replay = client.post("/api/payments", json=payload, headers=H)
    assert replay.status_code == 200, replay.text
    assert replay.json()["entity_id"] == first.json()["entity_id"]
    assert replay.json()["_idempotent"] is True
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before

    different = dict(payload, amount="1.00")
    blocked = client.post("/api/payments", json=different, headers=H)
    assert blocked.status_code == 422, blocked.text
    assert "固定资产付款暂不支持分期或重复付款" in blocked.text, blocked.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == payments_before


def test_intake_expense_advance_reversal_recalculates_expense_status(client, db):
    intake_id = create_intake(client, "虚构房租收据_红冲.pdf")
    base = f"/api/intakes/{intake_id}/business"
    saved = client.patch(base + "/facts", json={"expected_revision": 0, "changes": {
        "business_kind": "expense", "purpose": "expense", "actual_date": "2026-09-01",
        "delivery_completed": True, "amount_with_tax": "1300.00", "tax_amount": "0.00",
        "has_invoice": False, "expense_category": "房租", "functional_category": "管理费用",
        "settlement": "personal", "settlement_date": "2026-09-01",
        "settlement_amount": "1300.00", "advancer_name": "虚构垫付人",
    }}, headers=H)
    assert saved.status_code == 200, saved.text
    preview = client.post(base + "/preview", headers=H)
    assert preview.status_code == 200, preview.text
    executed = client.post(base + "/execute", json={
        "preview_token": preview.json()["preview_token"]}, headers=H)
    assert executed.status_code == 200, executed.text
    expense_id = executed.json()["result"]["business_id"]
    advance_id = executed.json()["result"]["personal_advance_id"]
    assert _expense(client, expense_id)["payment_status"] == "paid"

    reversed_advance = client.post(f"/api/personal-advances/{advance_id}/reverse", headers=H)
    assert reversed_advance.status_code == 200, reversed_advance.text
    assert _expense(client, expense_id)["payment_status"] == "unpaid"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("1300.00")
    assert Decimal(str(_balance_sheet(client)["other_payable"])) == Decimal("0.00")


def test_partially_paid_expense_cannot_be_edited(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    assert _pay(client, expense_id, "60.00", bank_id=bank_id).status_code == 200
    # 改描述：金额/类别这类进凭证的字段在参数契约层就被拒（另一道闸，见
    # test_expense_entry_parity），所以「已付款禁止修改」这条要用不进凭证的字段来验。
    response = client.put(f"/api/expenses/{expense_id}",
                          json={"description": "改个说明"}, headers=H)
    assert response.status_code == 422, response.text
    assert "已付款费用禁止修改" in response.text, response.text
    assert _expense(client, expense_id)["payment_status"] == "partial"


def test_same_client_request_id_l1_with_different_amount_is_rejected(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    first = _pay(client, expense_id, "30.00", bank_id=bank_id,
                 client_request_id_l1="fictitious-request-conflict")
    assert first.status_code == 200, first.text
    conflict = _pay(client, expense_id, "40.00", bank_id=bank_id,
                    client_request_id_l1="fictitious-request-conflict")
    assert conflict.status_code == 409, conflict.text
    assert "已被另一笔付款使用" in conflict.text, conflict.text
    date_conflict = _pay(client, expense_id, "30.00", bank_id=bank_id,
                         client_request_id_l1="fictitious-request-conflict",
                         payment_date="2026-10-06")
    assert date_conflict.status_code == 409, date_conflict.text
    assert "已被另一笔付款使用" in date_conflict.text, date_conflict.text
    assert client.get("/api/payments?page=1&page_size=100", headers=H).json()["total"] == 1
    assert _expense(client, expense_id)["payment_status"] == "partial"


def test_reversing_purchase_installment_recomputes_partial_then_unpaid(client, db):
    bank_id = _seed_bank(client)
    order_id = _create_company_purchase(client, "100.00")
    company = _pay_purchase(client, order_id, "60.00", bank_id=bank_id)
    assert company.status_code == 200, company.text
    company_id = get_entity_id(company.json())
    private = _pay_purchase(client, order_id, "40.00", method="private_advance",
                            advancer_name="虚构垫付人戊")
    assert private.status_code == 200, private.text
    private_id = get_entity_id(private.json())

    assert client.post(f"/api/payments/{company_id}/reverse", headers=H).status_code == 200
    assert _purchase(client, order_id)["payment_status"] == "partial"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("60.00")

    assert client.post(f"/api/payments/{private_id}/reverse", headers=H).status_code == 200
    assert _purchase(client, order_id)["payment_status"] == "unpaid"
    assert Decimal(str(_balance_sheet(client)["accounts_payable"])) == Decimal("100.00")


def test_salary_payment_linked_to_expense_does_not_consume_expense_payable(client, db):
    bank_id = _seed_bank(client)
    expense_id = _create_expense(client, "100.00")
    salary = _pay(client, expense_id, "100.00", method="private_advance",
                  advancer_name="虚构工资垫付人", payment_type="salary")
    assert salary.status_code == 200, salary.text
    assert "payable" not in salary.json()["changes"], salary.json()["changes"]
    assert _expense(client, expense_id)["payment_status"] == "unpaid"

    expense_payment = _pay(client, expense_id, "100.00", bank_id=bank_id)
    assert expense_payment.status_code == 200, expense_payment.text
    assert _expense(client, expense_id)["payment_status"] == "paid"
