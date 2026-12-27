"""个人垫付缴款与公司付款的银行/总账边界回归。

复现口径：虚构账本、虚构银行余额、虚构申报快照；不触真实库。
"""
from datetime import date, datetime
from decimal import Decimal


import models
from enums import FlowBusinessKind
from helpers import get_entity_id, PAID_IN_FULL_HINT, field
from models_finance import (
    AccountMove, AccountMoveLine, LedgerAccount, SurchargeDeclaration, VATDeclaration,
)

HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}
USER_HEADERS = {"X-Account-ID": "1", "X-Operator": "user"}


def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行", "account_number": "6222600000000001",
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    assert bank_id is not None, response.text
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        "date": "2026-01-01",
        "bank_balance": str(balance),
        "paid_in_capital": str(balance),
    }, headers=HEADERS)
    assert response.status_code == 200, response.text
    return bank_id


def _seed_vat(db, payable, period="2026-Q3"):
    db.add(VATDeclaration(
        account_id=1, period=period, taxpayer_type="small_scale",
        total_revenue_l1=Decimal("0"), output_tax_l1=payable,
        input_tax_l1=Decimal("0"), vat_payable_l1=payable,
        carry_forward_l1=Decimal("0"),
        period_start=date(2026, 7, 1), period_end=date(2026, 9, 30),
    verification_status='pending',
    ))
    db.commit()


def _create_expense(client, amount, payment_method="company"):
    payload = {
        "payment_status": 'unpaid',
        "category": "办公用品", "functional_category": "管理费用",
        "amount": str(amount), "expense_date": "2026-10-01",
        "payment_method": payment_method, "description": "虚构费用",
    }
    if payment_method == "private_advance":
        payload.update(advancer_name="虚构垫付人甲", advance_date="2026-10-01")
    response = client.post("/api/expenses", json=payload, headers=HEADERS)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _create_purchase_order(db, amount, payment_method):
    supplier = models.Supplier(account_id=1, name=f"虚构供应商-{payment_method}")
    db.add(supplier)
    db.flush()
    order = models.PurchaseOrder(
        account_id=1, order_no=f"PO-FICT-{payment_method}", supplier_id=supplier.id,
        total_price_l1=amount,
        payment_method=payment_method, payment_status="unpaid",
        status="completed", purchase_date_l1=datetime(2026, 10, 1),
    order_type='retail',
    )
    db.add(order)
    db.flush()
    from finance_integration import post_journal
    post_journal(db, 1, "purchase_order", {
        "partner_id": supplier.id,
        "total_with_tax": amount,
        "total_without_tax": amount,
        "tax_amount": Decimal("0"),
        "items": [{
            "product_id": 1, "track_inventory": True,
            "total_price": amount, "total_with_tax": amount,
        }],
        "payment_method": payment_method,
        "inventory_account_code": "1405",
        "account_config": {"enable_vat_deduction": False},
        "date": "2026-10-01",
        "source_model": "purchase_order",
        "source_id": order.id,
    })
    db.commit()
    return order.id


def _tax_payment(client, amount, **overrides):
    payload = {
        "payment_method": 'company', "withholding_tax_amount": 0,
        "payment_type": "tax",
        "related_entity_type": "tax_payable",
        "related_entity_id": 0,
        "amount": str(amount),
        "payment_date": "2026-10-15T00:00:00",
        "tax_type": "vat",
        "tax_period": "2026-Q3",
        "description": "虚构增值税缴款",
    }
    payload.update(overrides)
    return client.post("/api/payments", json=payload, headers=HEADERS)


def _payment(client, payload):
    return client.post("/api/payments", json=payload, headers=HEADERS)


def _reverse_payment(client, payment_id):
    response = client.post(f"/api/payments/{payment_id}/reverse", headers=HEADERS)
    return _confirm_if_needed(client, response)


def _reverse_advance(client, advance_id):
    response = client.post(f"/api/personal-advances/{advance_id}/reverse", headers=HEADERS)
    return _confirm_if_needed(client, response)


def _reverse_repayment(client, advance_id, repayment_id):
    response = client.post(
        f"/api/personal-advances/{advance_id}/repayments/{repayment_id}/reverse",
        headers=HEADERS,
    )
    return _confirm_if_needed(client, response)


def _confirm_if_needed(client, response):
    if response.status_code == 202:
        token = field(response.json(), "confirm_token")
        return client.post(f"/api/confirm/{token}", headers=USER_HEADERS)
    return response


def _repay(client, advance_id, amount, repayment_date, bank_account_id=None):
    payload = {"amount": str(amount), "repayment_date": repayment_date}
    if bank_account_id is not None:
        payload["bank_account_id"] = bank_account_id
    return client.post(
        f"/api/personal-advances/{advance_id}/repay", json=payload, headers=HEADERS)


def _response_data(response):
    return field(response.json(), "data")


def _advance(db, advance_id):
    db.expire_all()
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_id).one()


def _linked_advance(db, payment_id):
    from services.personal_advance_link import get_linked_advance
    db.expire_all()
    return get_linked_advance(db, 1, payment_id)


def _other_payable(client):
    response = client.get(
        "/api/financial-reports/balance-sheet?date=2026-10-31", headers=HEADERS)
    assert response.status_code == 200, response.text
    return Decimal(str(response.json()["other_payable"]))


def _error_code(response):
    body = response.json()
    if "error" in body:
        return body["error"]["code"]
    return body.get("entity", {}).get("error", {}).get("code")


def _entity_id(response):
    entity_id = get_entity_id(response.json())
    assert entity_id is not None, response.text
    return entity_id


def _bank_balance(client, bank_id):
    response = client.get("/api/bank-accounts", headers=HEADERS)
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == bank_id)
    return Decimal(str(row["balance"]))


def _payment_row(db, payment_id):
    db.expire_all()
    return db.query(models.Payment).filter(models.Payment.id == payment_id).one()


def _payment_lines(db, payment_id):
    db.expire_all()
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "payment", AccountMove.source_id == payment_id,
        AccountMove.is_reversal == False,
    ).one()
    return _move_lines(db, move.id)


def _move_lines(db, move_id):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move_id).all()
    return [(account.code, line.debit_l2, line.credit_l2) for line, account in rows]


def _tax_status(db, kind="vat", period="2026-Q3"):
    from crud.finance.tax_declarations import derive_tax_status
    db.expire_all()
    return derive_tax_status(db, 1, kind, period)


def _assert_no_bank_transactions(db):
    db.expire_all()
    assert db.query(models.BankTransaction).count() == 0


class TestPrivateAdvanceTaxPayment:
    def _assert_untouched_bank(self, client, db, bank_id, expected_balance):
        """个人垫付缴税的共同断言链：不动银行 + 贷 2241 而非 1002 + 状态已缴清。"""
        assert _assert_no_bank_transactions(db) is None
        assert _bank_balance(client, bank_id) == expected_balance

        report = client.get(
            "/api/financial-reports/balance-sheet?date=2026-10-31", headers=HEADERS)
        assert report.status_code == 200, report.text
        body = report.json()
        assert Decimal(str(body["monetary_funds"])) == expected_balance
        assert Decimal(str(body["other_payable"])) == Decimal("1.00")

    def _run_payment(self, client, db, bank_id):
        response = _tax_payment(client, Decimal("1"), payment_method="private_advance",
                                advancer_name="虚构垫付人甲")
        assert response.status_code == 200, response.text
        payment = _payment_row(db, _entity_id(response))

        assert payment.payment_method == "private_advance"
        assert payment.bank_account_id is None
        assert payment.bank_transaction_id is None

        lines = _payment_lines(db, payment.id)
        assert ("222103", Decimal("1.00"), Decimal("0.00")) in lines
        assert ("2241", Decimal("0.00"), Decimal("1.00")) in lines
        assert not any(code == "1002" for code, _, _ in lines)

        status = _tax_status(db)
        assert status["status"] == "已缴清"
        assert status["paid_amount"] == Decimal("1.00")
        return payment

    def test_private_advance_does_not_touch_company_bank(self, client, db):
        """余额 200 档：个人垫付缴税完全不动公司银行。"""
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        payment = self._run_payment(client, db, bank_id)
        assert payment.bank_account_id is None
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        self._assert_untouched_bank(client, db, bank_id, Decimal("200.00"))


class TestPrivateAdvanceTaxPaymentWithSmallBalance:
    def test_100_yuan_bank_stays_untouched(self, client, db):
        """余额 100 档：小额余额下同样不动银行（与 200 档同一断言链）。

        两档不能并成参数表：`/api/opening-balances` 每账套只允许一条，
        同一 fixture 上建第二次会 409。所以保留两个类、共用同一组断言助手。
        """
        bank_id = _seed_bank(client, Decimal("100"))
        _seed_vat(db, Decimal("1"))

        helper = TestPrivateAdvanceTaxPayment()
        payment = helper._run_payment(client, db, bank_id)
        assert payment.bank_account_id is None
        assert _bank_balance(client, bank_id) == Decimal("100.00")
        helper._assert_untouched_bank(client, db, bank_id, Decimal("100.00"))


class TestPrivateAdvancePaymentCreatesLinkedDetail:
    def test_creates_traceable_detail_without_second_voucher(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        response = _tax_payment(
            client, Decimal("1"), payment_method="private_advance",
            advancer_name="虚构垫付人甲")
        assert response.status_code == 200, response.text
        data = _response_data(response)
        payment_id = _entity_id(response)
        advance_id = data["personal_advance_id"]
        assert advance_id is not None
        assert data["advancer_name"] == "虚构垫付人甲"

        advance = _advance(db, advance_id)
        assert advance.advancer_name == "虚构垫付人甲"
        assert advance.amount == Decimal("1.00")
        assert advance.advance_date_l1.date() == date(2026, 10, 15)
        assert advance.debit_account_code == "222103"
        assert advance.settled_entity_type == "payment"
        assert advance.settled_entity_id == payment_id
        assert advance.repayment_status == "unpaid"
        assert advance.paid_amount_l4 == Decimal("0.00")
        assert advance.remaining_amount == Decimal("1.00")

        payment = _payment_row(db, payment_id)
        assert payment.bank_account_id is None
        assert payment.bank_transaction_id is None
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        assert _other_payable(client) == Decimal("1.00")

        db.expire_all()
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "payment",
            AccountMove.source_id == payment_id,
            AccountMove.is_reversal == False,
        ).count() == 1
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "personal_advance",
            AccountMove.source_id == advance_id,
        ).count() == 0

        list_body = client.get("/api/personal-advances", headers=HEADERS).json()
        assert any(row["id"] == advance_id for row in list_body["items"])
        totals = client.get("/api/personal-advances/totals", headers=HEADERS).json()
        assert Decimal(str(totals["total_amount"])) == Decimal("1.00")
        assert Decimal(str(totals["remaining_amount"])) == Decimal("1.00")
        summary = client.get("/api/personal-advances/summary", headers=HEADERS).json()
        row = next(item for item in summary if item["advancer_name"] == "虚构垫付人甲")
        assert row["advance_count"] == 1
        assert Decimal(str(row["remaining_amount"])) == Decimal("1.00")

        payment_list = client.get("/api/payments?page=1&page_size=10", headers=HEADERS).json()
        listed = next(item for item in payment_list["items"] if item["id"] == payment_id)
        assert listed["personal_advance_id"] == advance_id
        assert listed["advancer_name"] == "虚构垫付人甲"
        detail = client.get(f"/api/payments/{payment_id}", headers=HEADERS).json()
        assert detail["personal_advance_id"] == advance_id
        assert detail["advancer_name"] == "虚构垫付人甲"


class TestPrivateAdvanceAdvancerRequired:
    def test_private_requires_explicit_name_and_company_rejects_it(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        missing = _tax_payment(client, Decimal("1"), payment_method="private_advance")
        assert missing.status_code == 422, missing.text
        assert _error_code(missing) == "VALIDATION_ERROR"
        blank = _tax_payment(
            client, Decimal("1"), payment_method="private_advance", advancer_name="   ")
        assert blank.status_code == 422, blank.text
        assert _error_code(blank) == "VALIDATION_ERROR"
        company = _tax_payment(
            client, Decimal("1"), payment_method="company", advancer_name="虚构垫付人甲")
        assert company.status_code == 422, company.text
        assert _error_code(company) == "VALIDATION_ERROR"

        assert db.query(models.Payment).count() == 0
        assert db.query(models.PersonalAdvance).count() == 0
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")


class TestPrivateAdvanceSurchargePayment:
    def test_multi_line_tax_payment_links_single_advance(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        db.add(SurchargeDeclaration(
            account_id=1, period="2026-Q3", vat_declaration_id=1,
            vat_payable_l1=Decimal("100"), urban_construction_tax_l1=Decimal("7"),
            education_surcharge_l1=Decimal("3"), local_education_surcharge_l1=Decimal("2"),
            total_l1=Decimal("12"), status="posted",
        verification_status='pending',
        ))
        db.commit()

        response = _tax_payment(
            client, Decimal("12"), payment_method="private_advance",
            advancer_name="虚构垫付人甲", tax_type="surcharge")
        assert response.status_code == 200, response.text
        payment_id = _entity_id(response)
        advance = _advance(db, _response_data(response)["personal_advance_id"])
        assert advance.debit_account_code == "222110"
        assert advance.amount == Decimal("12.00")

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)
        lines = _payment_lines(db, payment_id)
        assert ("222110", Decimal("7.00"), Decimal("0.00")) in lines
        assert ("222111", Decimal("3.00"), Decimal("0.00")) in lines
        assert ("222112", Decimal("2.00"), Decimal("0.00")) in lines
        assert ("2241", Decimal("0.00"), Decimal("12.00")) in lines

        assert _tax_status(db, kind="surcharge")["status"] == "已缴清"


class TestLinkedAdvanceRepayment:
    def test_partial_then_full_repayment(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))
        paid = _tax_payment(
            client, Decimal("1"), payment_method="private_advance",
            advancer_name="虚构垫付人甲")
        assert paid.status_code == 200, paid.text
        advance_id = _response_data(paid)["personal_advance_id"]

        first = _repay(client, advance_id, Decimal("0.40"), "2026-10-20", bank_id)
        assert first.status_code == 200, first.text
        first_id = _entity_id(first)
        assert _bank_balance(client, bank_id) == Decimal("199.60")
        advance = _advance(db, advance_id)
        assert advance.repayment_status == "partial"
        assert advance.paid_amount_l4 == Decimal("0.40")
        assert advance.remaining_amount == Decimal("0.60")
        assert _other_payable(client) == Decimal("0.60")
        assert _tax_status(db)["status"] == "已缴清"

        second = _repay(client, advance_id, Decimal("0.60"), "2026-10-21", bank_id)
        assert second.status_code == 200, second.text
        second_id = _entity_id(second)
        assert _bank_balance(client, bank_id) == Decimal("199.00")
        advance = _advance(db, advance_id)
        assert advance.repayment_status == "paid"
        assert advance.paid_amount_l4 == Decimal("1.00")
        assert advance.remaining_amount == Decimal("0.00")
        assert _other_payable(client) == Decimal("0.00")
        assert _tax_status(db)["status"] == "已缴清"

        db.expire_all()
        for repayment_id in (first_id, second_id):
            assert db.query(AccountMove).filter(
                AccountMove.source_type == "personal_advance_repay",
                AccountMove.source_id == repayment_id,
            ).count() == 1


class TestLinkedAdvanceReversalFlow:
    def test_reversal_order_and_linkage(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))
        paid = _tax_payment(
            client, Decimal("1"), payment_method="private_advance",
            advancer_name="虚构垫付人甲")
        assert paid.status_code == 200, paid.text
        payment_id = _entity_id(paid)
        advance_id = _response_data(paid)["personal_advance_id"]

        repayment = _repay(client, advance_id, Decimal("0.40"), "2026-10-20", bank_id)
        assert repayment.status_code == 200, repayment.text
        repayment_id = _entity_id(repayment)

        blocked_payment = _reverse_payment(client, payment_id)
        assert blocked_payment.status_code == 422, blocked_payment.text
        assert _error_code(blocked_payment) == "VALIDATION_ERROR"
        assert _advance(db, advance_id).is_reversed is False
        assert _bank_balance(client, bank_id) == Decimal("199.60")
        assert _tax_status(db)["status"] == "已缴清"

        blocked_advance = _reverse_advance(client, advance_id)
        assert blocked_advance.status_code == 422, blocked_advance.text
        assert _error_code(blocked_advance) == "VALIDATION_ERROR"
        assert "偿还" in blocked_advance.text

        reversed_repayment = _reverse_repayment(client, advance_id, repayment_id)
        assert reversed_repayment.status_code == 200, reversed_repayment.text
        advance = _advance(db, advance_id)
        assert advance.repayment_status == "unpaid"
        assert advance.paid_amount_l4 == Decimal("0.00")
        assert advance.remaining_amount == Decimal("1.00")
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        assert _tax_status(db)["status"] == "已缴清"

        blocked_advance = _reverse_advance(client, advance_id)
        assert blocked_advance.status_code == 422, blocked_advance.text
        assert _error_code(blocked_advance) == "VALIDATION_ERROR"
        assert f"#{payment_id}" in blocked_advance.text

        reversed_payment = _reverse_payment(client, payment_id)
        assert reversed_payment.status_code == 200, reversed_payment.text
        advance = _advance(db, advance_id)
        assert advance.is_reversed is True
        assert advance.remaining_amount == Decimal("0.00")
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        assert _other_payable(client) == Decimal("0.00")
        assert _tax_status(db)["status"] == "已申报未缴"

        db.expire_all()
        assert db.query(models.BankTransaction).filter(
            models.BankTransaction.source_type == "payment").count() == 0
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "personal_advance",
            AccountMove.source_id == advance_id,
        ).count() == 0


class TestOldPaymentBackfill:
    def test_backfill_existing_payment_without_duplicate_voucher(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))
        from finance_integration import post_journal

        payment = models.Payment(
            account_id=1, payment_type="tax", settled_entity_type="tax_payable",
            settled_entity_id=0, amount_l1=Decimal("1"), payment_method="private_advance",
            payment_date_l1=datetime(2026, 10, 15), tax_type="vat", tax_period="2026-Q3",
            bank_account_id=None, description="旧账私账缴税",
        withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()
        post_journal(db, 1, "payment", {
            "amount": Decimal("1"), "date": "2026-10-15",
            "debit_account_code": "222103", "payment_method": "private_advance",
            "bank_account_id": None, "source_model": "payment", "source_id": payment.id,
        })
        db.commit()
        assert _linked_advance(db, payment.id) is None
        assert _other_payable(client) == Decimal("1.00")
        before_detail = client.get(f"/api/payments/{payment.id}", headers=HEADERS).json()
        assert before_detail["personal_advance_id"] is None
        assert before_detail["advancer_name"] is None
        moves_before = db.query(AccountMove).count()

        amount_mismatch = client.post("/api/personal-advances", json={
            "advancer_name": "旧账垫付人乙",
            "amount": "2", "advance_date": "2026-10-15",
            "debit_account_code": "6601", "payment_id": payment.id,
        }, headers=HEADERS)
        assert amount_mismatch.status_code == 422, amount_mismatch.text
        date_mismatch = client.post("/api/personal-advances", json={
            "advancer_name": "旧账垫付人乙",
            "amount": "1", "advance_date": "2026-10-16",
            "debit_account_code": "6601", "payment_id": payment.id,
        }, headers=HEADERS)
        assert date_mismatch.status_code == 422, date_mismatch.text
        blank_name = client.post("/api/personal-advances", json={
            "advancer_name": "   ",
            "amount": "1", "advance_date": "2026-10-15",
            "debit_account_code": "6601", "payment_id": payment.id,
        }, headers=HEADERS)
        assert blank_name.status_code == 422, blank_name.text
        assert db.query(models.PersonalAdvance).count() == 0

        response = client.post("/api/personal-advances", json={
            "advancer_name": "旧账垫付人乙",
            "amount": "1", "advance_date": "2026-10-15",
            "debit_account_code": "6601", "payment_id": payment.id,
            "description": "补建旧账垫付明细",
        }, headers=HEADERS)
        assert response.status_code == 200, response.text
        advance_id = _entity_id(response)
        advance = _advance(db, advance_id)
        assert advance.settled_entity_type == "payment"
        assert advance.settled_entity_id == payment.id
        assert advance.debit_account_code == "222103"
        assert advance.amount == Decimal("1.00")
        assert _other_payable(client) == Decimal("1.00")
        db.expire_all()
        assert db.query(AccountMove).count() == moves_before
        assert db.query(AccountMove).filter(
            AccountMove.source_type == "personal_advance",
            AccountMove.source_id == advance_id,
        ).count() == 0
        totals = client.get("/api/personal-advances/totals", headers=HEADERS).json()
        assert Decimal(str(totals["remaining_amount"])) == Decimal("1.00")

        duplicate = client.post("/api/personal-advances", json={
            "advancer_name": "旧账垫付人乙",
            "amount": "1", "advance_date": "2026-10-15",
            "debit_account_code": "6601", "payment_id": payment.id,
        }, headers=HEADERS)
        assert duplicate.status_code == 422, duplicate.text
        assert _error_code(duplicate) == "VALIDATION_ERROR"
        assert db.query(models.PersonalAdvance).count() == 1


class TestLegacyPrivateAdvancePaymentReversal:
    def test_reversal_returns_bank_from_original_transaction(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        # 旧版缺陷留下的数据：Payment 是个人垫付，但已生成银行流水且未回填 bank_account_id
        from engine_bank import BankEngine
        from finance_integration import post_journal
        payment = models.Payment(
            account_id=1, payment_type="tax", settled_entity_type="tax_payable",
            settled_entity_id=0, amount_l1=Decimal("1"), payment_method="private_advance",
            payment_date_l1=datetime(2026, 10, 15), tax_type="vat", tax_period="2026-Q3",
            bank_account_id=None, description="旧版私账缴税",
        withholding_tax_amount_l1=0,
        )
        db.add(payment)
        db.flush()
        transaction = BankEngine(db, 1).record_transaction(
            bank_account_id=bank_id, transaction_type="outflow", amount=Decimal("1"),
            transaction_date=datetime(2026, 10, 15), source_type="payment",
            source_id=payment.id,
            # 私人垫付缴税属税费缴纳，按业务事实归经营收付（#216）；后续冲红经
            # _inherited_flow_category 继承这笔流水的分类
            business_kind=FlowBusinessKind.PAYMENT_RECEIPT,
        )
        post_journal(db, 1, "payment", {
            "amount": Decimal("1"), "date": "2026-10-15",
            "debit_account_code": "222103", "bank_account_id": bank_id,
            # 付款方式取自付款记录本身（真相源），不由凭证层猜 company
            "payment_method": payment.payment_method,
            "source_model": "payment", "source_id": payment.id,
        })
        db.commit()
        db.load_history((payment, {"bank_transaction_id": transaction.id}))
        assert _bank_balance(client, bank_id) == Decimal("199.00")

        backfill = client.post("/api/personal-advances", json={
            "advancer_name": "旧账垫付人乙",
            "amount": "1", "advance_date": "2026-10-15",
            "debit_account_code": "6601", "payment_id": payment.id,
        }, headers=HEADERS)
        assert backfill.status_code == 422, backfill.text
        assert _error_code(backfill) == "VALIDATION_ERROR"
        assert db.query(models.PersonalAdvance).count() == 0

        response = _reverse_payment(client, payment.id)
        assert response.status_code == 200, response.text

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        db.expire_all()
        assert db.query(models.BankTransaction).count() == 2
        reversal = db.query(models.Payment).filter(
            models.Payment.amount_l1 < 0,
            models.Payment.description == f"冲销付款 #{payment.id}",
        ).one()
        assert reversal.bank_account_id == bank_id
        assert reversal.bank_transaction_id is not None


class TestCompanyTaxPayment:
    def test_company_tax_payment_still_uses_company_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        response = _tax_payment(client, Decimal("1"), payment_method="company",
                                bank_account_id=bank_id)
        assert response.status_code == 200, response.text
        payment = _payment_row(db, _entity_id(response))

        assert payment.payment_method == "company"
        assert payment.bank_account_id == bank_id
        assert payment.bank_transaction_id is not None
        assert _bank_balance(client, bank_id) == Decimal("199.00")
        lines = _payment_lines(db, payment.id)
        assert ("222103", Decimal("1.00"), Decimal("0.00")) in lines
        assert ("1002", Decimal("0.00"), Decimal("1.00")) in lines
        assert _tax_status(db)["status"] == "已缴清"


class TestPartialTaxPayment:
    def test_partial_tax_payment_rejected_without_side_effects(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("2"))

        response = _tax_payment(client, Decimal("1"), payment_method="private_advance", advancer_name="虚构垫付人甲")
        assert response.status_code == 422, response.text
        assert _error_code(response) == "TAX_PAYMENT_AMOUNT_MISMATCH"
        assert db.query(models.Payment).count() == 0
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")


class TestPrivateAdvanceTaxPaymentReversal:
    def test_reversal_restores_tax_status_without_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))
        created = _tax_payment(client, Decimal("1"), payment_method="private_advance", advancer_name="虚构垫付人甲")
        assert created.status_code == 200, created.text
        payment_id = _entity_id(created)
        advance_id = _response_data(created)["personal_advance_id"]

        response = _reverse_payment(client, payment_id)
        assert response.status_code == 200, response.text

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)
        advance = _advance(db, advance_id)
        assert advance.is_reversed is True
        assert advance.remaining_amount == Decimal("0.00")
        status = _tax_status(db)
        assert status["status"] == "已申报未缴"
        assert status["paid_amount"] == Decimal("0.00")

        original_move = db.query(AccountMove).filter(
            AccountMove.source_type == "payment", AccountMove.source_id == payment_id,
            AccountMove.is_reversal == False,
        ).one()
        reversal_move = db.query(AccountMove).filter(
            AccountMove.is_reversal == True, AccountMove.reversed_entry_id == original_move.id,
        ).one()
        reversal_lines = _move_lines(db, reversal_move.id)
        assert ("222103", Decimal("0.00"), Decimal("1.00")) in reversal_lines
        assert ("2241", Decimal("1.00"), Decimal("0.00")) in reversal_lines

        report = client.get(
            "/api/financial-reports/balance-sheet?date=2026-10-31", headers=HEADERS)
        assert report.status_code == 200, report.text
        body = report.json()
        assert Decimal(str(body["monetary_funds"])) == Decimal("200.00")
        assert Decimal(str(body["other_payable"])) == Decimal("0.00")

        again = _tax_payment(client, Decimal("1"), payment_method="private_advance", advancer_name="虚构垫付人甲")
        assert again.status_code == 200, again.text
        again_advance_id = _response_data(again)["personal_advance_id"]
        assert again_advance_id != advance_id
        assert _advance(db, again_advance_id).repayment_status == "unpaid"
        assert _tax_status(db)["status"] == "已缴清"
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)


class TestCompanyTaxPaymentReversal:
    def test_reversal_returns_company_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))
        created = _tax_payment(client, Decimal("1"), payment_method="company",
                               bank_account_id=bank_id)
        assert created.status_code == 200, created.text
        payment_id = _entity_id(created)

        response = _reverse_payment(client, payment_id)
        assert response.status_code == 200, response.text

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        db.expire_all()
        assert db.query(models.BankTransaction).count() == 2
        assert _tax_status(db)["status"] == "已申报未缴"


class TestPrivateAdvanceWithBankRejected:
    def test_private_advance_cannot_target_company_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        _seed_vat(db, Decimal("1"))

        response = _tax_payment(
            client, Decimal("1"), payment_method="private_advance",
            advancer_name="虚构垫付人甲", bank_account_id=bank_id)
        assert response.status_code == 422, response.text
        assert _error_code(response) == "VALIDATION_ERROR"
        assert db.query(models.Payment).count() == 0
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")


class TestExpensePaidByPrivateAdvance:
    def test_expense_company_payable_paid_by_personal_funds(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        expense_id = _create_expense(client, Decimal("50"), "company")

        response = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "expense", "related_entity_type": "expense",
            "related_entity_id": expense_id, "amount": "50",
            "payment_method": "private_advance", "payment_date": "2026-10-05",
            "advancer_name": "虚构垫付人甲", "description": "虚构个人垫付费用",
        })
        assert response.status_code == 200, response.text
        payment = _payment_row(db, _entity_id(response))
        advance = _advance(db, _response_data(response)["personal_advance_id"])
        assert advance.settled_entity_type == "payment"
        assert advance.settled_entity_id == payment.id
        assert advance.debit_account_code == "2202"

        assert payment.payment_method == "private_advance"
        assert payment.bank_account_id is None
        assert payment.bank_transaction_id is None
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        lines = _payment_lines(db, payment.id)
        assert ("2202", Decimal("50.00"), Decimal("0.00")) in lines
        assert ("2241", Decimal("0.00"), Decimal("50.00")) in lines
        assert ("1002", Decimal("0.00"), Decimal("50.00")) not in lines

        expense = db.query(models.Expense).filter(models.Expense.id == expense_id).one()
        assert expense.payment_status == "paid"


class TestExpensePrivateAdvancePaymentReversal:
    def test_reversal_reopens_expense_without_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        expense_id = _create_expense(client, Decimal("50"), "company")
        created = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "expense", "related_entity_type": "expense",
            "related_entity_id": expense_id, "amount": "50",
            "payment_method": "private_advance", "payment_date": "2026-10-05",
            "advancer_name": "虚构垫付人甲",
        })
        assert created.status_code == 200, created.text
        payment_id = _entity_id(created)

        response = _reverse_payment(client, payment_id)
        assert response.status_code == 200, response.text

        db.expire_all()
        expense = db.query(models.Expense).filter(models.Expense.id == expense_id).one()
        assert expense.payment_status == "unpaid"
        assert expense.payment_id is None
        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)


class TestReimburseExpenseAdvance:
    def test_company_payment_clears_existing_2241_liability(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        expense_id = _create_expense(client, Decimal("50"), "private_advance")

        advance = client.get('/api/personal-advances', headers=HEADERS).json()['items'][0]
        assert advance['settled_entity_id'] == expense_id
        response = _repay(client, advance['id'], 50, '2026-10-05', bank_id)
        assert response.status_code == 200, response.text
        repayment_id = field(response.json(), "data", "repayment")['id']

        assert _bank_balance(client, bank_id) == Decimal("150.00")
        move = db.query(AccountMove).filter(
            AccountMove.source_type == 'personal_advance_repay',
            AccountMove.source_id == repayment_id,
            AccountMove.is_reversal == False,
        ).one()
        lines = _move_lines(db, move.id)
        assert ("2241", Decimal("50.00"), Decimal("0.00")) in lines
        assert ("1002", Decimal("0.00"), Decimal("50.00")) in lines
        assert not any(code == "2202" for code, _, _ in lines)


class TestDoublePrivateAdvanceRejected:
    def test_personal_advance_cannot_be_booked_twice(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        expense_id = _create_expense(client, Decimal("50"), "private_advance")

        response = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "expense", "related_entity_type": "expense",
            "related_entity_id": expense_id, "amount": "50",
            "payment_method": "private_advance", "payment_date": "2026-10-05",
            "advancer_name": "虚构垫付人甲",
        })
        assert response.status_code == 422, response.text
        assert _error_code(response) == "VALIDATION_ERROR"
        assert db.query(models.Payment).count() == 0
        _assert_no_bank_transactions(db)
        assert _bank_balance(client, bank_id) == Decimal("200.00")


class TestPurchaseOrderPaymentBoundaries:
    def test_company_order_paid_by_personal_funds(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        order_id = _create_purchase_order(db, Decimal("80"), "company")

        response = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "purchase", "related_entity_type": "purchase_order",
            "related_entity_id": order_id, "amount": "80",
            "payment_method": "private_advance", "payment_date": "2026-10-06",
            "advancer_name": "虚构垫付人甲",
        })
        assert response.status_code == 200, response.text
        payment = _payment_row(db, _entity_id(response))
        advance = _advance(db, _response_data(response)["personal_advance_id"])
        assert advance.settled_entity_type == "payment"
        assert advance.settled_entity_id == payment.id
        assert advance.debit_account_code == "2202"

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)
        lines = _payment_lines(db, payment.id)
        assert ("2202", Decimal("80.00"), Decimal("0.00")) in lines
        assert ("2241", Decimal("0.00"), Decimal("80.00")) in lines
        order = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).one()
        assert order.payment_status == "paid"


class TestPurchaseOrderAdvanceReimbursement:
    def test_company_repays_purchase_advance_via_advance_endpoint(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))
        order_id = _create_purchase_order(db, Decimal("80"), "private_advance")
        created = client.post("/api/personal-advances", json={
            "purchase_order_id": order_id, "advancer_name": "虚构垫付人甲",
            "amount": "80", "advance_date": "2026-10-06",
            "debit_account_code": "6601", "description": "补建采购垫付明细",
        }, headers=HEADERS)
        assert created.status_code == 200, created.text
        advance_id = _entity_id(created)

        db.expire_all()
        order = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.id == order_id).one()
        assert order.payment_status == "paid"
        payments_before = db.query(models.Payment).count()

        blocked = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "purchase", "related_entity_type": "purchase_order",
            "related_entity_id": order_id, "amount": "80",
            "payment_method": "company", "payment_date": "2026-10-06",
            "bank_account_id": bank_id,
        })
        assert blocked.status_code == 422, blocked.text
        error = blocked.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert PAID_IN_FULL_HINT in error["message"]
        details = error["data"]
        assert details["entity_type"] == "purchase_order"
        assert details["entity_id"] == order_id
        assert details["advance_id"] == advance_id
        assert Decimal(details["remaining"]) == Decimal("0")
        assert "垫付明细偿还接口" in error["ai_instruction"]
        db.expire_all()
        assert db.query(models.Payment).count() == payments_before
        assert _bank_balance(client, bank_id) == Decimal("200.00")

        repaid = _repay(client, advance_id, Decimal("80"), "2026-10-10", bank_id)
        assert repaid.status_code == 200, repaid.text
        assert _bank_balance(client, bank_id) == Decimal("120.00")
        db.expire_all()
        assert db.query(models.Payment).count() == payments_before


class TestSalaryPrivateAdvance:
    def test_salary_paid_by_personal_funds_does_not_use_bank(self, client, db):
        bank_id = _seed_bank(client, Decimal("200"))

        response = _payment(client, {

            "withholding_tax_amount": 0,
            "payment_type": "salary", "related_entity_type": "expense",
            "related_entity_id": 999, "amount": "100",
            "payment_method": "private_advance", "payment_date": "2026-10-10",
            "advancer_name": "虚构垫付人甲",
        })
        assert response.status_code == 200, response.text
        payment = _payment_row(db, _entity_id(response))
        advance = _advance(db, _response_data(response)["personal_advance_id"])
        assert advance.settled_entity_type == "payment"
        assert advance.settled_entity_id == payment.id
        assert advance.debit_account_code == "2211"

        assert _bank_balance(client, bank_id) == Decimal("200.00")
        _assert_no_bank_transactions(db)
        lines = _payment_lines(db, payment.id)
        assert ("2211", Decimal("100.00"), Decimal("0.00")) in lines
        assert ("2241", Decimal("0.00"), Decimal("100.00")) in lines


class TestVATPaymentWithoutDeclaredAmount:
    """#133 缺证回归：快照无实际申报数 → 缴款基准维持建议值 vat_payable_l1。"""

    def test_payment_without_declared_amount_uses_suggestion(self, client, db):
        """缺证回归：快照无实际申报数 → 仍按建议 71.29 校验，71.28 被拒。"""
        bank_id = _seed_bank(client, Decimal("200"))
        db.add(VATDeclaration(
            account_id=1, period="2026-Q3", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("7128.72"), output_tax_l1=Decimal("71.28"),
            input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("71.29"),
            carry_forward_l1=Decimal("0"),
            period_start=date(2026, 7, 1), period_end=date(2026, 9, 30),
        verification_status='pending',
        ))
        db.commit()

        wrong = _tax_payment(client, Decimal("71.28"), tax_period="2026-Q3",
                             bank_account_id=bank_id)
        assert wrong.status_code == 422, wrong.text
        assert _error_code(wrong) == "TAX_PAYMENT_AMOUNT_MISMATCH", \
            "无实际申报数时仍按建议值 71.29 等额校验"

        ok = _tax_payment(client, Decimal("71.29"), tax_period="2026-Q3",
                          bank_account_id=bank_id)
        assert ok.status_code == 200, ok.text
        assert _bank_balance(client, bank_id) == Decimal("128.71")

        status = _tax_status(db)
        assert status["status"] == "已缴清"
        assert status["declared_amount"] == Decimal("71.29")
        assert status["suggested_amount"] == Decimal("71.29")

class TestVATPaymentWithDeclaredAmount:
    """#133 缴款基准切换：有实际申报数（declared_vat_l1）→ 按实际数等额校验。"""

    def test_payment_with_declared_amount_uses_actual(self, client, db):
        """Golden：建议 71.29 vs 实际申报 71.28 → 按 71.28 等额通过，71.29 被拒；
        缴清后重复缴款仍拦（一属期一笔不变）。"""
        bank_id = _seed_bank(client, Decimal("200"))
        db.add(VATDeclaration(
            account_id=1, period="2026-Q1", taxpayer_type="small_scale",
            total_revenue_l1=Decimal("7128.72"), output_tax_l1=Decimal("71.28"),
            declared_vat_l1=Decimal("71.28"),
            input_tax_l1=Decimal("0"), vat_payable_l1=Decimal("71.29"),
            carry_forward_l1=Decimal("0"),
            period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
        verification_status='pending',
        ))
        db.commit()

        wrong = _tax_payment(client, Decimal("71.29"), tax_period="2026-Q1",
                             bank_account_id=bank_id)
        assert wrong.status_code == 422, wrong.text
        assert _error_code(wrong) == "TAX_PAYMENT_AMOUNT_MISMATCH"
        error_data = wrong.json().get("error", {}) or wrong.json().get("entity", {}).get("error", {})
        assert Decimal(str(error_data["data"]["remaining"])) == Decimal("71.28"), \
            "缴款基准应切换为实际申报数，差额不自动调平"

        ok = _tax_payment(client, Decimal("71.28"), tax_period="2026-Q1",
                          bank_account_id=bank_id)
        assert ok.status_code == 200, ok.text
        assert _bank_balance(client, bank_id) == Decimal("128.72")

        status = _tax_status(db, period="2026-Q1")
        assert status["status"] == "已缴清"
        assert status["declared_amount"] == Decimal("71.28")
        assert status["suggested_amount"] == Decimal("71.29")

        # 同 payload 重放会命中自动幂等键返回原付款；换新幂等键的新缴款请求才走重复校验
        duplicate = _tax_payment(client, Decimal("0.01"), tax_period="2026-Q1",
                                 description="虚构增值税重复缴款尝试",
                                 bank_account_id=bank_id)
        assert duplicate.status_code == 409, duplicate.text
        assert _error_code(duplicate) == "DUPLICATE_TAX_PAYMENT"
