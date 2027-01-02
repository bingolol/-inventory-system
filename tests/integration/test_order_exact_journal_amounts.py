"""Exact order journal plans must reject balanced, real writer amount drift.

Only the actual JournalEngine instance is perturbed, never the plan, guard,
physical observation or source documents. Cases use the normal authorized HTTP
entry points; rejected transactions must restore every business row.
"""
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from commands.impact_contract import Operation
from domain.pre_commit_scope import IMPACT_FRAME_KEY
from engine_journal import JournalEngine
from factories import api_create_customer, api_create_product, api_create_supplier
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, headers
from models import AuditLog, Invoice, OperationLog, PurchaseOrder
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType
from policy import business_date as business_date_policy
from tests.integration.test_issue_83_future_date_suspension import _future_date, _sale_payload
from tests.integration.test_red_invoice_lines import _purchase_invoice, _post_red, _red_items, _sale_invoice
from tests.integration.test_purchase_invoice_vat import _switch_to_general
from tests.integration.test_source_history_protected_deletions import _snap
from tests.integration.test_zero_tax_sale_balance_effect import _sale_payload as _zero_invoice_payload

D = Decimal


def _debit_credit(debit, credit):
    return D(debit), D(credit)


def _purchase_payload(client, *, private=False):
    supplier, _ = api_create_supplier(client, headers())
    product, _ = api_create_product(client, headers())
    payload = {"supplier_id": supplier, "business_date": "2026-06-01", "purpose": "resale",
               "payment_method": "company", "payment_status": "unpaid", "idempotency_key": uuid4().hex,
               "items": [{"product_id": product, "quantity": 4, "unit_price": "25.00"}]}
    if private:
        payload.update(payment_method="private_advance", payment_status="paid",
                       advancer_name="合成实际垫付人", advance_date="2026-06-01")
    return product, payload


def _create(client, path, payload):
    response = client.post(path, headers=headers(), json=payload)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _scenario(client, db, monkeypatch, scenario):
    """Return the actual next HTTP request, source selector and independently expected lines."""
    purchase = "/api/purchases/no-invoice"
    sale_lines = {"1122": (101, 0), "6001": (0, 100), "222103": (0, 1), "6401": (50, 0), "1405": (0, 50)}
    if scenario in ("purchase", "private_purchase"):
        private = scenario == "private_purchase"
        _, payload = _purchase_payload(client, private=private)
        return purchase, payload, EntityType.PURCHASE_ORDER, "purchase_order", lambda data: data["purchase_id"], {
            "1405": (100, 0), "2241" if private else "2202": (0, 100)}
    if scenario in ("sale", "sale_return", "purchase_return"):
        product, payload = _purchase_payload(client)
        purchase_id = _create(client, purchase, payload)["purchase_id"]
        if scenario == "purchase_return":
            return (f"/api/purchases/{purchase_id}/return", {"return_date": "2026-06-10", "reason": "合成部分退货",
                    "idempotency_key": uuid4().hex, "items": [{"product_id": product, "quantity": 1}]},
                    EntityType.PURCHASE_RETURN, "purchase_return", lambda data: data["return_receipt"]["return_id"],
                    {"2202": (25, 0), "1405": (0, 25)})
        customer, _ = api_create_customer(client, headers())
        sale_payload = {"customer_id": customer, "business_date": "2026-06-05", "payment_status": "unpaid",
                        "idempotency_key": uuid4().hex, "items": [{"product_id": product, "quantity": 2,
                                                                     "gross_unit_price": "50.50"}]}
        if scenario == "sale":
            return "/api/sales/no-invoice", sale_payload, EntityType.SALE_ORDER, "sale_order", lambda data: data["sale_id"], sale_lines
        sale_id = _create(client, "/api/sales/no-invoice", sale_payload)["sale_id"]
        return (f"/api/sales/{sale_id}/return", {"return_date": "2026-06-10", "reason": "合成部分退货",
                "idempotency_key": uuid4().hex, "items": [{"product_id": product, "quantity": 1}]},
                EntityType.SALE_RETURN, "sale_return", lambda data: data["return_receipt"]["return_id"],
                {"1122": (0, D("50.50")), "6001": (50, 0), "222103": (D("0.50"), 0),
                 "1405": (25, 0), "6401": (0, 25)})
    if scenario == "deductible_purchase_return":
        _switch_to_general(client)
        supplier_name = f"合成认证专票供应商-{uuid4().hex[:8]}"
        supplier, _ = api_create_supplier(client, headers(), name=supplier_name)
        product, _ = api_create_product(client, headers())
        invoice = {"invoice_no": f"EXACT-VAT-{uuid4().hex[:10].upper()}", "direction": "in",
                   "invoice_type": "special", "certification_status": "certified",
                   "certification_date": "2026-06-15", "is_red_invoice": False,
                   "amount_with_tax": "339.00", "tax_amount": "39.00", "tax_rate": "0.13",
                   "counterparty_name": supplier_name, "seller_name": supplier_name, "buyer_name": "合成账本",
                   "partner_id": supplier, "issue_date": "2026-06-15", "business_date": "2026-06-15",
                   "purchase_order_action": "auto_create", "payment_method": "company", "purpose": "resale",
                   "items": [{"product_id": product, "quantity": 3, "unit_price": "100.00",
                              "tax_rate": "0.13", "tax_amount": "39.00", "amount_with_tax": "339.00"}]}
        invoice_result = _create(client, "/api/invoices/quick", invoice)
        order_id = invoice_result["related_order_id"]
        db.expire_all()
        blue = db.query(Invoice).filter_by(account_id=get_account_id(), related_order_type="purchase_order",
                                               related_order_id=order_id, is_red_invoice=False).one()
        order = db.query(PurchaseOrder).filter_by(account_id=get_account_id(), id=order_id).one()
        assert order.source_invoice_id == blue.id and not blue.is_reversed and blue.invoice_type == "special"
        assert blue.certification_status_l3 == "certified"
        assert business_date_policy.as_business_date(blue.certification_date_l3) == date(2026, 6, 15)
        assert blue.tax_amount_l1 == D("39.00") and blue.amount_with_tax_l1 == D("339.00")
        ledger_id = get_existing_ledger_id(db, get_account_id())
        move = db.query(AccountMove).filter_by(ledger_id=ledger_id, source_type="purchase_order",
                                               source_id=order_id, state="posted", is_reversal=False).one()
        assert _move_lines(db, move, ledger_id) == {"1405": (D("300"), D("0")),
            "222102": (D("39"), D("0")), "2202": (D("0"), D("339"))}
        db.rollback()
        return (f"/api/purchases/{order_id}/return", {"return_date": "2026-06-20", "reason": "合成实际认证专票退货",
                "idempotency_key": uuid4().hex, "items": [{"product_id": product, "quantity": 1}]},
                EntityType.PURCHASE_RETURN, "purchase_return", lambda data: data["return_receipt"]["return_id"],
                {"2202": (113, 0), "1405": (0, 100), "222102": (0, 13)})
    if scenario == "invoice_zero":
        payload = _zero_invoice_payload(client, D("0"), D("0"))
        return "/api/invoices/quick", payload, EntityType.SALE_ORDER, "sale_order", lambda data: data["related_order_id"], {
            "1122": (20, 0), "6001": (0, 20), "222103": (0, 0)}
    if scenario == "suspended_sale":
        day = _future_date(50)
        payload = _sale_payload(client, day)
        order_id = _create(client, "/api/invoices/quick", payload)["related_order_id"]
        assert db.query(AccountMove).filter_by(source_type="sale_order", source_id=order_id).count() == 0
        db.rollback()
        monkeypatch.setattr(business_date_policy, "_today", lambda: day + timedelta(days=1))
        return f"/api/sales/{order_id}/confirm-suspension", None, EntityType.SALE_ORDER, "sale_order", lambda _: order_id, {
            "1122": (1030, 0), "6001": (0, 1000), "222103": (0, 30), "6401": (100, 0), "1405": (0, 100)}
    if scenario == "red_sale_allowance":
        _switch_to_general(client)
        original, _ = _sale_invoice(client, db, quantity=3)
        red = _post_red(client, original, _red_items(original, [(0, 0, "-30.00", "-3.90", "-33.90")]),
                        change_type="allowance")
        assert red.status_code == 200, red.text
        red_id = red.json()["data"]["id"]
        return f"/api/invoices/{original.id}/reverse", {"red_invoice_id": red_id, "reason": "合成真实销售折让"}, EntityType.SALE_RETURN, "invoice", lambda _: red_id, {
            "1122": (0, D("33.90")), "6001": (30, 0), "222101": (D("3.90"), 0)}
    assert scenario == "red_purchase"
    original, _ = _purchase_invoice(client, db, quantities=(2,), invoice_type="ordinary")
    red = _post_red(client, original, _red_items(original, [(0, 1, "-100.00", "-13.00", "-113.00")]))
    assert red.status_code == 200, red.text
    red_id = red.json()["data"]["id"]
    return f"/api/invoices/{original.id}/reverse", {"red_invoice_id": red_id, "reason": "合成真实红票部分退货"}, EntityType.PURCHASE_RETURN, "invoice", lambda _: red_id, {
        "2202": (113, 0), "1405": (0, 113)}


def _move_lines(db, move, ledger_id):
    rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
        AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id).all()
    result = {code: (debit, credit) for code, debit, credit in rows}
    assert len(rows) == len(result)
    return result


def _audit_snapshot(db):
    db.expire_all()
    def rows(model):
        return tuple({column.key: deepcopy(getattr(row, column.key)) for column in model.__table__.columns}
                     for row in db.query(model).order_by(model.id).all())
    result = rows(OperationLog), rows(AuditLog)
    db.rollback()
    return result


def _assert_early_amount_rejection(scenario, error, posting_source_id, payload, before_audit, db):
    prior_operations, prior_mutations = before_audit
    operations, mutations = _audit_snapshot(db)
    assert mutations == prior_mutations
    if scenario == "private_purchase":
        assert error["code"] == "VALIDATION_ERROR", error
        assert error["data"] == {"purchase_order_id": posting_source_id,
            "details": f"采购单 #{posting_source_id} 的凭证未按个人垫付贷记 2241（2241 贷方 100.01，现金/银行贷方 0），不能生成垫付明细"}
        assert len(operations) == len(prior_operations) + 1
        assert operations[:-1] == prior_operations
        log = operations[-1]
        assert (log["operation"], log["entity_type"], log["entity_id"], log["account_id"]) == (
            "failed", "purchase_order", 0, get_account_id())
        assert log["operator"] == prior_operations[-1]["operator"]
        assert log["detail"] == (f"无票采购被拒绝：VALIDATION_ERROR；{error['message']}；"
                                 f"幂等键 {payload['idempotency_key']}，供应商 #{payload['supplier_id']}，{len(payload['items'])} 行")
    else:
        assert scenario in {"purchase_return", "red_purchase"}
        assert error["code"] == "TRUTH_SOURCE_FIELD_MISSING", error
        assert error["data"] == {"field": "purchase_return_source", "field_label": "采购退货原单及实际原凭证科目",
                                 "details": "实际退货凭证科目/往来人与原采购来源不匹配"}
        assert operations == prior_operations


def _verify_actual_plan_before_post(engine, ledger_id, expected, source_type, posting_type):
    # Read the real dispatcher-created frame; the test neither changes nor
    # supplies a plan, and reads no newly posted journal line for expectations.
    frame = engine.db.info[IMPACT_FRAME_KEY]
    assert frame.plan.scope.account_id == get_account_id() and frame.plan.scope.gl_ledger_id == ledger_id
    if posting_type is EntityType.PURCHASE_RETURN:
        assert frame.plan.command_name == ("PostRedInvoiceAdjustment" if source_type == "invoice" else "ReturnOrder")
    elif posting_type is EntityType.PURCHASE_ORDER:
        assert frame.plan.command_name == "CreateNoInvoicePurchase"
    actual = {}
    for permit in frame.plan.permits:
        if permit.table != "account_move_lines" or permit.operation is not Operation.INSERT:
            continue
        account_ref, = [ref for ref in permit.relation_refs if ref.table == "ledger_accounts"]
        with engine.db.no_autoflush:
            account = engine.db.query(LedgerAccount).filter_by(id=account_ref.id, ledger_id=ledger_id).one()
        assert permit.min_count == permit.max_count == 1 and account.code not in actual
        facts = dict(permit.expected_attrs)
        actual[account.code] = facts["debit_l2"], facts["credit_l2"]
    assert actual == expected
    return frame.plan.command_name


@pytest.mark.parametrize("scenario", ["purchase", "private_purchase", "sale", "invoice_zero", "suspended_sale",
                                      "sale_return", "purchase_return", "red_purchase", "red_sale_allowance",
                                      "deductible_purchase_return"])
@pytest.mark.parametrize("fault", [False, True], ids=["exact-posting", "balanced-wrong-cent"])
def test_order_journal_amounts_are_exact_and_wrong_writer_rolls_back(client, db, fresh_tables, monkeypatch, scenario, fault):
    path, payload, move_type, source_type, source_id, expected = _scenario(client, db, monkeypatch, scenario)
    expected = {code: _debit_credit(*amounts) for code, amounts in expected.items()}
    before = _snap(db)
    before_audit = _audit_snapshot(db)
    reached = []
    plans = []
    original_post = JournalEngine.post

    def faulty_post(engine, ledger_id, posting_type, source):
        if posting_type != move_type:
            return original_post(engine, ledger_id, posting_type, source)
        plans.append(_verify_actual_plan_before_post(engine, ledger_id, expected, source_type, move_type))
        if not fault:
            return original_post(engine, ledger_id, posting_type, source)
        old_build = engine.layout.build

        def faulty_build(kind, source_facts):
            lines, journal_code, validation = old_build(kind, source_facts)
            actual = {line["account_code"]: (line["debit"], line["credit"]) for line in lines}
            assert actual == expected
            debit_line = next(line for line in lines if line["debit"] > 0)
            if scenario == "deductible_purchase_return":
                # The original stock-cost credit remains correct. The legacy
                # return checker validates the cost and derives VAT from the
                # actual voucher; the independent plan must reject the extra tax.
                credit_line = next(line for line in lines if line["account_code"] == "222102")
                assert debit_line["account_code"] == "2202" and credit_line["credit"] == D("13")
            else:
                credit_line = next(line for line in lines if line["credit"] > 0)
            # Still balanced, same source, same partner and same account set.
            debit_line["debit"] += D("0.01")
            credit_line["credit"] += D("0.01")
            assert sum(line["debit"] for line in lines) == sum(line["credit"] for line in lines)
            reached.append((source["source_id"], debit_line["account_code"], debit_line["debit"],
                            credit_line["account_code"], credit_line["credit"]))
            return lines, journal_code, validation

        monkeypatch.setattr(engine.layout, "build", faulty_build)
        return original_post(engine, ledger_id, posting_type, source)

    monkeypatch.setattr(JournalEngine, "post", faulty_post)
    response = client.post(path, json=payload, headers=headers())
    assert len(plans) == 1, response.text
    if fault:
        assert len(reached) == 1, response.text
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        posting_source_id, debit_code, debit, credit_code, credit = reached[0]
        assert type(posting_source_id) is int and posting_source_id > 0
        assert debit == expected[debit_code][0] + D("0.01")
        assert credit == expected[credit_code][1] + D("0.01")
        if scenario in {"private_purchase", "purchase_return", "red_purchase"}:
            # These real two-line accounting cases necessarily trip the existing
            # stronger original-source check before the outer impact comparison.
            expected_early_code = ("VALIDATION_ERROR" if scenario == "private_purchase" else "TRUTH_SOURCE_FIELD_MISSING")
            assert error["code"] == expected_early_code, error
            _assert_early_amount_rejection(scenario, error, posting_source_id, payload, before_audit, db)
        else:
            assert error["code"] == "RULE_VIOLATION", error
            assert error["data"]["stage"] == "pre_commit", error
            assert any(item["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT" and item["field"] == "account_move_lines"
                       for item in error["data"]["violations"]), error
            if scenario == "deductible_purchase_return":
                assert (debit_code, debit, credit_code, credit) == ("2202", D("113.01"), "222102", D("13.01"))
                operations, mutations = _audit_snapshot(db)
                assert mutations == before_audit[1] and operations[:-1] == before_audit[0]
                assert len(operations) == len(before_audit[0]) + 1
                log = operations[-1]
                assert (log["operation"], log["entity_type"], log["entity_id"], log["account_id"]) == (
                    "failed", "pre_commit_check", 0, get_account_id())
                assert log["detail"] == "写入提交前检查被拒绝：RULE_VIOLATION；命令实际影响与已验证契约不一致，整笔回滚。；受影响范围："
            else:
                assert scenario in {"purchase", "sale", "invoice_zero", "suspended_sale", "sale_return", "red_sale_allowance"}
                assert credit_code != "222102"
        assert _snap(db) == before
    else:
        assert response.status_code == 200, response.text
        assert not reached
        db.expire_all()
        ledger_id = get_existing_ledger_id(db, get_account_id())
        move = db.query(AccountMove).filter_by(ledger_id=ledger_id, move_type=move_type,
            source_type=source_type, source_id=source_id(response.json()["data"]), state="posted", is_reversal=False).one()
        rows = db.query(LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2).join(
            AccountMoveLine, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
            AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == ledger_id).all()
        assert len(rows) == len(expected)
        assert {code: (debit, credit) for code, debit, credit in rows} == expected
        assert sum(debit for _, debit, _ in rows) == sum(credit for _, _, credit in rows)
        assert _snap(db) != before
