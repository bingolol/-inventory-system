"""历史订单、收付款原单与实际凭证及核销逐笔一致，等额互换仍阻断月结。"""
from datetime import date
import logging
from decimal import Decimal

import pytest

from factories import api_create_bank_account, api_create_customer, api_create_product, api_create_supplier
from helpers import get_entity_id, make_headers
from models import Account, BankTransaction, Invoice, Payment, PersonalAdvance, PurchaseOrder, Receipt, SaleOrder
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, Ledger, LedgerAccount
from services.observation_period import CONDITION_OBJECT_MISMATCH, classify_item_condition
from tests.integration.test_purchase_invoice_linked_advance_result import _physical, _snapshot as _physical_rows
from test_support.reconciliation_fixtures import _h, _no_invoice_sale, _receipt
from tests.integration.test_independent_reconciliation_475 import _no_invoice_purchase, _payment
from tests.integration.test_payment_installments import _seed_bank
from tests.integration.test_sale_items_edit import _seed_stock
from tests.integration.test_misposting_trace_496 import (
    _close, _july_sale_and_invoice_receipt, _preview, _reconcile, _replay, _repost_sale_voucher, _reverse_move,
)

pytestmark = pytest.mark.integration
logger = logging.getLogger(__name__)


@pytest.fixture(autouse=True)
def _fresh(fresh_tables):
    yield


def _assert_month(client, cause, wrong_ids, amount, month="2026-06"):
    day = month + "-30"
    report = client.get("/api/financial-reports/balance-sheet", headers=_h(), params={"date": day})
    assert report.status_code == 200, report.text
    assert report.json()["balanced"] is True
    result = _reconcile(client, day)
    rows = [r for r in result["items"] if r["root_cause"] == cause]
    history = _replay(client, month)["months"][-1]
    preview = _preview(client, month)
    close = _close(client, month)
    actual = (len(rows), preview["can_close"], close.status_code)
    assert actual == (len(wrong_ids), not wrong_ids, 422 if wrong_ids else 200)
    assert {r["source_document"]["id"] for r in rows} == set(wrong_ids)
    assert all(classify_item_condition(r) == CONDITION_OBJECT_MISMATCH for r in rows)
    assert all(r["related_vouchers"] and r["difference_amount"] == amount for r in rows)
    assert {r["key"] for r in rows} == {
        r["key"] for r in history["items"] if r["root_cause"] == cause}
    assert _preview(client, month)["closed_state"]["closed"] is (not wrong_ids)
    return rows


def _purchases(client, suppliers):
    product, _ = api_create_product(client, _h())
    return [_no_invoice_purchase(client, supplier, product, 2, "101.00", date_str=day)
            for supplier, day in zip(suppliers, ["2026-06-02", "2026-06-03"])]


@pytest.mark.parametrize("wrong", [0, 1, 2], ids=["clean", "one", "swap"])
def test_purchase_supplier_identity(client, db, wrong):
    suppliers = [api_create_supplier(client, _h())[0] for _ in range(2)]
    orders = _purchases(client, suppliers)
    if wrong:
        db.load_history(*[(db.get(PurchaseOrder, oid), {"supplier_id": suppliers[1 - i]})
                          for i, oid in enumerate(orders[:wrong])])
    evidence = [r for r in _reconcile(client, "2026-06-30")["object_results"]
                if r["category"] == "order_voucher_partner"]
    assert {r["source_id"]: (r["outcome"], r["expected"], r["actual"]) for r in evidence} == {
        oid: ("difference", "202.00", "0.00") if oid in orders[:wrong]
        else ("matched", "202.00", "202.00") for oid in orders}
    rows = _assert_month(client, "order_voucher_partner_mismatch", orders[:wrong], "202.00")
    assert {r["source_document"]["id"]: (r["expected_value"], r["actual_value"]) for r in rows} == {
        oid: (f"供应商 #{suppliers[1 - i]}", f"供应商 #{suppliers[i]}")
        for i, oid in enumerate(orders[:wrong])}


def _cash_pair(client, kind, *, same_partner=False, amounts=("50.00", "50.00")):
    bank = _seed_bank(client)
    receipt = kind == "receipt"
    create_partner = api_create_customer if receipt else api_create_supplier
    first = create_partner(client, _h())[0]
    partners = [first, first if same_partner else create_partner(client, _h())[0]]
    if receipt:
        product = _seed_stock(client)
        orders = [_no_invoice_sale(client, product, 2, "101.00", customer_id=customer)
                  for customer in partners]
    else:
        orders = _purchases(client, partners)
    register = _receipt if receipt else _payment
    cash = [register(client, oid, bank, amount) for oid, amount in zip(orders, amounts)]
    return orders, cash


@pytest.mark.parametrize("kind", ["receipt", "payment"])
@pytest.mark.parametrize("wrong,same", [(0, False), (1, False), (2, False), (2, True)],
                         ids=["clean", "one", "swap", "same_partner"])
def test_cash_is_matched_to_designated_order(client, db, kind, wrong, same):
    orders, cash = _cash_pair(client, kind, same_partner=same)
    receipt = kind == "receipt"
    model = Receipt if receipt else Payment
    order_kind = "sale_order" if receipt else "purchase_order"
    if wrong:
        db.load_history(*[(db.get(model, ident), {"settled_entity_id": orders[1 - i]})
                          for i, ident in enumerate(cash[:wrong])])
    rows = _assert_month(client, "settlement_target_mismatch", cash[:wrong], "50.00")
    for row in rows:
        i = cash.index(row["source_document"]["id"])
        assert row["source_document"]["kind"] == kind
        assert row["category"] == "settlement_target"
        assert row["expected_value"].endswith(f"#{orders[1 - i]}")
        assert row["actual_value"].endswith(f"#{orders[i]}")
        assert {(kind, cash[i]), (order_kind, orders[i])} <= {
            (v["source_type"], v["source_id"]) for v in row["related_vouchers"]}


@pytest.mark.parametrize("kind", ["receipt", "payment"])
def test_only_the_ledger_links_were_swapped(client, db, kind):
    orders, cash = _cash_pair(client, kind, same_partner=True)
    links = db.query(AccountPartialReconcile).order_by(AccountPartialReconcile.id).all()
    assert len(links) == 2
    field = "debit_move_id" if kind == "receipt" else "credit_move_id"
    db.load_history(*[(row, {field: getattr(links[1 - i], field)}) for i, row in enumerate(links)])
    rows = _assert_month(client, "settlement_target_mismatch", cash, "50.00")
    for row in rows:
        i = cash.index(row["source_document"]["id"])
        assert row["expected_value"].endswith(f"#{orders[i]}")
        assert row["actual_value"].endswith(f"#{orders[1 - i]}")


def _targets(client, day):
    result = _reconcile(client, day)
    return [row for row in result["object_results"] if row["category"] == "settlement_target"]


def test_receipt_before_cutoff_and_advance_are_not_misposted(client):
    _, cash = _cash_pair(client, "receipt", amounts=("250.00", "50.00"))
    assert _targets(client, "2026-06-10") == []
    checks = {r["source_id"]: (r["outcome"], r["expected"], r["actual"])
              for r in _targets(client, "2026-06-30")}
    assert checks == {cash[0]: ("uncovered", "250.00", "202.00"),
                      cash[1]: ("matched", "50.00", "50.00")}
    _assert_month(client, "settlement_target_mismatch", [], "50.00")


def test_invoice_receipt_source_and_order_are_traceable(client, db):
    order, customer, invoice = _july_sale_and_invoice_receipt(client, db)
    # Independently verify the actual invoice, cash and GL source before judging the report.
    db.expire_all()
    original = db.get(Invoice, invoice)
    sale = db.get(SaleOrder, order)
    assert (original.account_id, original.related_order_type, original.related_order_id) == (
        sale.account_id, "sale_order", sale.id)
    assert sale.customer_id == customer and sale.total_price_l1 == Decimal("101.00")
    receipt = db.query(Receipt).filter_by(account_id=sale.account_id,
                                          settled_entity_type="invoice", settled_entity_id=invoice).one()
    assert receipt.amount_l1 == Decimal("1.00")
    assert (receipt.source_type, receipt.source_id) == ("bank_entry", receipt.bank_transaction_id)
    flow = db.get(BankTransaction, receipt.bank_transaction_id)
    assert flow.transaction_type == "inflow"
    assert (flow.account_id, flow.bank_account_id, flow.source_type, flow.source_id,
            flow.amount_l1) == (sale.account_id, receipt.bank_account_id, "receipt", receipt.id, Decimal("1.00"))
    move = db.query(AccountMove).filter_by(source_type="receipt", source_id=receipt.id,
                                            state="posted", is_reversal=False).one()
    sale_move = db.query(AccountMove).filter_by(source_type="sale_order", source_id=order,
                                                 state="posted", is_reversal=False).one()
    assert move.ledger_id == sale_move.ledger_id
    assert db.get(Ledger, move.ledger_id).account_uid == db.get(Account, sale.account_id).ledger_uid
    debit, = [line for line in sale_move.line_ids if line.partner_type == "customer"
              and line.partner_id == customer and line.debit_l2 == Decimal("101.00")]
    credit, = [line for line in move.line_ids if line.partner_type == "customer"
               and line.partner_id == customer and line.credit_l2 == Decimal("1.00")]
    allocation, = db.query(AccountPartialReconcile).filter_by(
        ledger_id=move.ledger_id, debit_move_id=debit.id, credit_move_id=credit.id).all()
    assert allocation.amount_l2 == Decimal("1.00")
    assert db.get(LedgerAccount, debit.ledger_account_id).code == "1122"
    assert db.get(LedgerAccount, credit.ledger_account_id).code == "1122"
    before = _physical_rows(db)
    rows = _targets(client, "2026-07-31")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "matched", rows
    refs = {(r["source_type"], r["source_id"]) for r in rows[0]["source_refs"]}
    assert {("invoice", str(invoice)), ("sale_order", str(order)),
            ("receipt", str(rows[0]["source_id"]))} <= refs
    party, = [r for r in _reconcile(client, "2026-07-31")["object_results"]
              if r["category"] == "settlement_voucher_partner"]
    assert party["outcome"] == "matched"
    assert {("invoice", str(invoice)), ("sale_order", str(order)),
            ("receipt", str(rows[0]["source_id"]))} <= {
                (r["source_type"], r["source_id"]) for r in party["source_refs"]}
    assert _physical_rows(db) == before


def test_invoice_receipt_scope_rejects_foreign_original_without_writes(client, db):
    order, _, invoice = _july_sale_and_invoice_receipt(client, db)
    original = db.get(Invoice, invoice)
    assert original.related_order_id == order and original.account_id == 1
    original_account_id = original.account_id
    db.rollback()
    created = client.post("/api/accounts", headers=_h(), json={
        "name": "独立核销范围账本", "code": "OTHER-RECEIPT-SCOPE", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    })
    assert created.status_code == 200, created.text
    other = created.json()["id"]
    assert other != original_account_id
    headers = make_headers(account_id=other)
    bank, _ = api_create_bank_account(client, headers)
    valid_read = client.get("/api/bank-accounts", headers=headers)
    assert valid_read.status_code == 200, valid_read.text
    assert {row["id"] for row in valid_read.json()["items"]} == {bank}
    before = _physical_rows(db)
    rejected = client.post("/api/receipts", headers=headers, json={
        "receipt_type": "sale", "related_entity_type": "invoice", "related_entity_id": invoice,
        "receipt_date": "2026-07-21", "amount": "1.00", "receipt_method": "company",
        "bank_account_id": bank, "idempotency_key": "foreign-invoice-scope-refusal",
    })
    assert rejected.status_code == 404, rejected.text
    assert rejected.json()["error"]["code"] == "ORDER_NOT_FOUND", rejected.text
    assert _physical_rows(db) == before


def test_only_confirmed_split_after_original_is_settled_is_allowed(client, db):
    from tests.integration import test_ar_ap_settlement_api as ar

    _, name = ar._customer(client, "核销跨单确认")
    product = ar._service(client, "核销跨单确认")
    bank = ar._bank_account(client)
    other = ar._sale(client, name, product, issue_date="2026-05-01")
    sale = ar._sale(client, name, product, issue_date="2026-06-01")
    receipt = ar._receipt(client, sale, "150.00", "2026-06-20", bank_account_id=bank)
    ar._make_historic_unreconciled(db, receipt)
    before = _targets(client, ar.AS_OF)
    assert [(r["outcome"], r["actual"]) for r in before] == [("uncovered", None)]
    party_before, = [r for r in _reconcile(client, ar.AS_OF)["object_results"]
                     if r["category"] == "settlement_voucher_partner"]
    assert (party_before["outcome"], party_before["actual"]) == ("matched", "150.00")
    plan = ar._plan_payload(client)
    row, = [r for r in plan["receipts"] if r["receipt_id"] == receipt]
    assert [a["sale_order_id"] for a in row["allocations"]] == [sale, other]
    payload = {
        "as_of": ar.AS_OF, "plan_hash": plan["plan_hash"],
        "confirmations": [ar._confirmation(row, sale_order_id=a["sale_order_id"], amount=a["amount"])
                          for a in row["allocations"]],
    }
    applied = client.post("/api/finance/receivable-reconciliation/apply", json=payload, headers=_h())
    assert applied.status_code == 200, applied.text
    after = _targets(client, ar.AS_OF)
    assert [(r["outcome"], r["actual"]) for r in after] == [("matched", "150.00")]
    party_after, = [r for r in _reconcile(client, ar.AS_OF)["object_results"]
                    if r["category"] == "settlement_voucher_partner"]
    assert (party_after["outcome"], party_after["actual"]) == ("matched", "150.00")
    assert not [item for item in _reconcile(client, ar.AS_OF)["items"]
                if item["category"] == "settlement_target"]
    links = db.query(AccountPartialReconcile).order_by(AccountPartialReconcile.id).all()
    assert len(links) == 2
    db.load_history((links[0], {"debit_move_id": links[1].debit_move_id}),
                    (links[1], {"debit_move_id": links[0].debit_move_id}))
    wrong, = [item for item in _reconcile(client, ar.AS_OF)["items"]
              if item["category"] == "settlement_target"]
    assert wrong["difference_amount"] == "101.00"


def test_earlier_mismatch_requires_positive_evidence_for_the_same_receipt(client, db):
    """三个月的历史快照。冲红错凭证后仍须有指向指定单据的新核销，才算已更正。"""
    orders, cash = _cash_pair(client, "receipt", same_partner=True)
    db.load_history((db.get(Receipt, cash[0]), {"settled_entity_id": orders[1]}))
    original = db.query(AccountMove).filter_by(source_type="receipt", source_id=cash[0]).one()
    _reverse_move(db, original, date(2026, 7, 12), source_id=original.id)
    customer = db.get(SaleOrder, orders[1]).customer_id
    replacement = _repost_sale_voucher(db, original, date(2026, 8, 12), partner_type="customer",
                                        partner_id=customer, source_id=original.id)
    target = db.query(AccountMove).filter_by(source_type="sale_order", source_id=orders[1]).one()
    debit, = [line for line in target.line_ids if line.debit_l2 > 0 and line.partner_type == "customer"]
    credit, = [line for line in replacement.line_ids if line.credit_l2 > 0 and line.partner_type == "customer"]
    db.add(AccountPartialReconcile(ledger_id=original.ledger_id, debit_move_id=debit.id,
                                   credit_move_id=credit.id, amount_l2=credit.credit_l2))
    db.commit()

    june = _replay(client, "2026-06")["months"][-1]
    missed, = [r for r in june["items"] if r["category"] == "settlement_target"]
    assert missed["source_document"]["id"] == cash[0] and missed["difference_amount"] == "50.00"
    july = _replay(client, "2026-07")["months"][-1]
    pending, = [r for r in july["items"] if r["key"] == missed["key"]]
    assert pending["lifecycle"] == "unreviewed"
    assert pending["last_confirmed_amount"] == "50.00"
    assert pending["current_difference_amount"] is None
    assert _preview(client, "2026-07")["can_close"] is False
    august = _replay(client, "2026-08")["months"][-1]
    corrected, = [r for r in august["corrected_items"] if r["key"] == missed["key"]]
    evidence = corrected["resolution_evidence"]
    assert evidence["basis"] == "object_evidence"
    assert evidence["expected"] == evidence["actual"] == "50.00"
    assert evidence["as_of"] == "2026-08-31"

# ── 采购应付独立范围：资产/费用来源与实际出资渠道分离 ──

_AP_D = Decimal
_AP_SCOPE_KINDS = [
    ("company", {}),
    ("individual_business", {"vat_filing_cycle": "monthly", "income_tax_method": "audit"}),
    ("individual_business", {"vat_filing_cycle": "quarterly", "income_tax_method": "audit"}),
]


def _ap_scope_request(client, method, path, headers, expected=200, **kwargs):
    response = client.request(method, "/api" + path, headers=headers, **kwargs)
    assert response.status_code == expected, response.text
    return response.json()


def _ap_scope_setup(client, kind="company", config=None, *, code="AP-SOURCE-SCOPE"):
    account = _ap_scope_request(client, "POST", "/accounts", make_headers(account_id=1), json={
        "name": "虚构应付来源验收", "code": code, "type": kind, "taxpayer_type": "small_scale",
        "urban_tax_rate_tier": "city", "initial_effective_date": "2025-01-01", **(config or {}),
    })
    h = make_headers(account_id=account["id"])
    bank = _ap_scope_request(client, "POST", "/bank-accounts", h, json={
        "bank_name": "虚构应付验收银行", "account_number": code, "balance": 0,
    })["id"]
    opening = dict.fromkeys((
        "cash_balance", "accounts_receivable", "inventory_value", "fixed_assets_original",
        "accumulated_depreciation", "intangible_assets_original", "accumulated_amortization",
        "accounts_payable", "tax_payable", "long_term_borrowings", "retained_earnings",
    ), 0)
    opening.update(date="2025-01-01", bank_balance="10000.00", paid_in_capital="10000.00", force=False)
    _ap_scope_request(client, "POST", "/opening-balances", h, json=opening)
    if kind == "company":
        for quarter in (1, 2):
            _ap_scope_request(client, "POST", f"/accounts/{account['id']}/qualification-facts", h, json={
                "caliber": "prepayment", "year": 2025, "quarter": quarter, "employee_count": 1,
                "asset_input_value": "10000", "asset_input_unit": "元",
                "industry_restricted": False, "industry_source": "虚构行业依据",
                "small_micro_declared": True, "source_file": "仅合成季度表",
                "source_location": "第3页", "verify_status": "qualified",
            })
    return account["id"], h, bank


def _ap_scope_purchase(client, h, *, code="PO-AP", method="company", day="2025-05-01"):
    supplier, _ = api_create_supplier(client, h, name="虚构购货供应商-" + code)
    product, _ = api_create_product(client, h, name="虚构耗材-" + code)
    payload = {
        "supplier_id": supplier, "business_date": day, "payment_method": method,
        "payment_status": "unpaid",
        "purpose": "resale", "idempotency_key": code, "evidence": "虚构签收单",
        "items": [{"product_id": product, "quantity": 4, "unit_price": "100.00"}],
    }
    # This particular private purchase is fully paid by the identified person on
    # the purchase day. The company owes the person, not the supplier.
    if method == "private_advance":
        payload.update(payment_status="paid", advancer_name="虚构采购垫付人", advance_date=day)
    result = _ap_scope_request(client, "POST", "/purchases/no-invoice", h, json=payload)
    return result["data"]["purchase_id"], supplier


def _ap_scope_expense(client, h, amount="500.00", day="2025-05-02"):
    return get_entity_id(_ap_scope_request(client, "POST", "/expenses", h, json={
        "payment_status": "unpaid", "category": "房租", "functional_category": "管理费用",
        "amount": amount, "expense_date": day, "payment_method": "company",
        "description": "仅合成房租应付",
    }))


def _ap_scope_asset(client, h, *, code="SCOPE-FA", day="2025-05-05"):
    return get_entity_id(_ap_scope_request(client, "POST", "/fixed-assets", h, json={
        "depreciation_method": "年限平均法", "accumulated_depreciation": 0,
        "status": "在用", "asset_code": code, "name": "虚构设备", "category": "电子设备",
        "original_value": "1200.00", "salvage_rate": "0", "useful_life": 12,
        "start_date": day, "tax_rate": "0", "payment_method": "company",
    }))


def _ap_scope_pay(client, h, kind, entity_id, amount, bank, *, method="company", day="2025-05-05"):
    payload = {
        "payment_type": "expense" if kind == "expense" else "purchase",
        "related_entity_type": kind, "related_entity_id": entity_id, "amount": amount,
        "payment_method": method, "withholding_tax_amount": 0, "payment_date": day,
        "description": "虚构付款",
    }
    if method == "private_advance":
        payload["advancer_name"] = "虚构垫付人"
    else:
        payload["bank_account_id"] = bank
    return get_entity_id(_ap_scope_request(client, "POST", "/payments", h, json=payload))


def _ap_scope_holdings(client, h, day="2025-05-31"):
    return _ap_scope_request(client, "GET", "/financial-reports/balance-sheet", h, params={"date": day})


def _ap_scope_reconcile(client, h, day="2025-05-31"):
    return _ap_scope_request(client, "GET", "/accounting/independent-reconciliation", h, params={"as_of": day})


def _ap_scope_payable_differences(result):
    return [row for row in result["items"]
            if row["category"] in {"gl_payable_balance", "payable_by_supplier"}]


def _ap_scope_supplier_check(result, supplier):
    return next(row for row in result["object_results"]
                if row["category"] == "payable_by_supplier" and row["source_id"] == supplier)


def _ap_scope_journal(db, ledger_code, source_kind, source_id, *, reversal=False):
    db.expire_all()
    ledger = db.query(Ledger).filter_by(code=ledger_code).one()
    move = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type=source_kind,
                                          source_id=source_id, is_reversal=reversal, state="posted").one()
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return move, {a.code: (_AP_D(str(line.debit_l2)), _AP_D(str(line.credit_l2)), line.partner_type, line.partner_id)
                  for line, a in rows}


@pytest.mark.parametrize("kind,config", _AP_SCOPE_KINDS)
def test_asset_paid_by_person_after_four_closed_months(client, db, kind, config):
    code = "AP-SOURCE-MAY"
    aid, h, bank = _ap_scope_setup(client, kind, config, code=code)
    for month in range(1, 5):
        prior = _ap_scope_request(client, "POST", "/finance/month-close", h, json={
            "period": f"2025-{month:02}", "require_confirm": True,
        })
        assert prior["closed_state"]["closed"]
    order, supplier = _ap_scope_purchase(client, h)
    _ap_scope_expense(client, h)
    asset = _ap_scope_asset(client, h)
    payment = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, method="private_advance")
    original, original_lines = _ap_scope_journal(db, code, "fixed_asset", asset)
    paid, payment_lines = _ap_scope_journal(db, code, "payment", payment)
    assert str(original.date_l1) == str(paid.date_l1) == "2025-05-05"
    assert original_lines["2202"][:2] == (_AP_D(0), _AP_D(1200))
    assert payment_lines["2202"][:2] == (_AP_D(1200), _AP_D(0))
    assert payment_lines["2241"][:2] == (_AP_D(0), _AP_D(1200))
    assert payment_lines["2202"][2:] == original_lines["2202"][2:]
    row = db.query(Payment).filter_by(account_id=aid, id=payment).one()
    assert (row.settled_entity_type, row.settled_entity_id, row.payment_method,
            row.bank_account_id, row.bank_transaction_id) == ("fixed_asset", asset, "private_advance", None, None)
    assert db.query(PurchaseOrder).filter_by(account_id=aid, id=order).one().supplier_id == supplier
    bs = _ap_scope_holdings(client, h)
    assert tuple(_AP_D(str(bs[k])) for k in ("accounts_payable", "other_payable", "monetary_funds", "fixed_assets_net")) == (
        _AP_D(900), _AP_D(1200), _AP_D(10000), _AP_D(1200))
    assert bs["balanced"] is True
    report = _ap_scope_reconcile(client, h)
    preview = _ap_scope_request(client, "GET", "/finance/month-close/preview", h, params={"period": "2025-05"})
    close = client.post("/api/finance/month-close", headers=h, json={"period": "2025-05", "require_confirm": True})
    diffs = _ap_scope_payable_differences(report)
    logger.info("AP-SCOPE kind=%s config=%s journals=%s %s %s balance=%s diff=%s preview=%s close=%s",
          kind, config, original_lines["2202"][:2], payment_lines["2202"][:2],
          payment_lines["2241"][:2], bs["accounts_payable"],
          [(r["expected_value"], r["actual_value"], r["difference_amount"]) for r in diffs],
          preview["can_close"], close.status_code)
    assert (diffs, preview["can_close"], close.status_code) == ([], True, 200), close.text
    assert close.json()["closed_state"]["closed"] is True
    supplier_result = _ap_scope_supplier_check(report, supplier)
    assert (supplier_result["outcome"], supplier_result["expected"], supplier_result["actual"]) == (
        "matched", "400.00", "400.00")



def _ap_scope_assert_clean_supplier(client, h, supplier, expected):
    result = _ap_scope_reconcile(client, h)
    assert _ap_scope_payable_differences(result) == []
    evidence = _ap_scope_supplier_check(result, supplier)
    assert (evidence["outcome"], evidence["expected"], evidence["actual"]) == (
        "matched", expected, expected)
    return result


def _ap_scope_ap_skips(result):
    return result["sections"]["funds_counterparties"]["coverage"]["skipped"]


def test_company_bank_asset_and_expense_payments_keep_purchase_scope(client, db):
    code = "AP-MIXED-BANK"
    _, h, bank = _ap_scope_setup(client, code=code)
    order, supplier = _ap_scope_purchase(client, h)
    expense = _ap_scope_expense(client, h)
    asset = _ap_scope_asset(client, h)
    asset_payment = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank)
    _ap_scope_pay(client, h, "purchase_order", order, "100.00", bank)
    _ap_scope_pay(client, h, "expense", expense, "50.00", bank)
    _, lines = _ap_scope_journal(db, code, "payment", asset_payment)
    assert lines["2202"][:2] == (_AP_D(1200), _AP_D(0))
    assert lines["1002"][:2] == (_AP_D(0), _AP_D(1200))
    report = _ap_scope_assert_clean_supplier(client, h, supplier, "300.00")
    other = next(r for r in _ap_scope_ap_skips(report) if r["object"] == "应付账款其他来源核对")
    assert "固定资产付款 -1200.00" in other["reason"]
    assert "费用付款 -50.00" in other["reason"]
    assert not other.get("categories")
    bs = _ap_scope_holdings(client, h)
    assert tuple(_AP_D(str(bs[k])) for k in ("accounts_payable", "other_payable", "monetary_funds")) == (
        _AP_D(750), _AP_D(0), _AP_D(8650))
    preview = _ap_scope_request(client, "GET", "/finance/month-close/preview", h, params={"period": "2025-05"})
    assert preview["can_close"] is True
    assert _ap_scope_request(client, "POST", "/finance/month-close", h, json={
        "period": "2025-05", "require_confirm": True,
    })["closed_state"]["closed"] is True


@pytest.mark.parametrize("origin,method,ap,other,bank_left", [
    ("company", "private_advance", "300.00", "100.00", "10000.00"),
    ("company", "company", "300.00", "0.00", "9900.00"),
])
def test_purchase_payable_scope_follows_original_order_not_payment_channel(
    client, db, origin, method, ap, other, bank_left,
):
    code = "AP-PURCHASE-CHANNEL"
    _, h, bank = _ap_scope_setup(client, code=code)
    order, supplier = _ap_scope_purchase(client, h, method=origin)
    payment = _ap_scope_pay(client, h, "purchase_order", order, "100.00", bank, method=method)
    _, original_lines = _ap_scope_journal(db, code, "purchase_order", order)
    _, payment_lines = _ap_scope_journal(db, code, "payment", payment)
    debit_code = "2241" if origin == "private_advance" else "2202"
    credit_code = "2241" if method == "private_advance" else "1002"
    assert original_lines[debit_code][:2] == (_AP_D(0), _AP_D(400))
    assert payment_lines[debit_code][:2] == (_AP_D(100), _AP_D(0))
    assert payment_lines[credit_code][:2] == (_AP_D(0), _AP_D(100))
    _ap_scope_assert_clean_supplier(client, h, supplier, ap)
    bs = _ap_scope_holdings(client, h)
    assert tuple(_AP_D(str(bs[k])) for k in ("accounts_payable", "other_payable", "monetary_funds")) == (
        _AP_D(ap), _AP_D(other), _AP_D(bank_left))


@pytest.mark.parametrize("method", ["company", "private_advance"])
def test_asset_payment_reversal_preserves_other_source_and_purchase_supplier(client, db, method):
    code = "AP-ASSET-REVERSE"
    aid, h, bank = _ap_scope_setup(client, code=code)
    _, supplier = _ap_scope_purchase(client, h)
    _ap_scope_expense(client, h)
    asset = _ap_scope_asset(client, h)
    payment = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, method=method)
    _ap_scope_assert_clean_supplier(client, h, supplier, "400.00")
    _ap_scope_request(client, "POST", f"/payments/{payment}/reverse", h)
    original, plus = _ap_scope_journal(db, code, "payment", payment)
    reversal, minus = _ap_scope_journal(db, code, "payment", payment, reversal=True)
    counter = "2241" if method == "private_advance" else "1002"
    assert reversal.reversed_entry_id == original.id
    assert plus["2202"][:2] == minus["2202"][:2][::-1] == (_AP_D(1200), _AP_D(0))
    assert plus[counter][:2] == minus[counter][:2][::-1] == (_AP_D(0), _AP_D(1200))
    db.expire_all()
    rows = db.query(Payment).filter_by(account_id=aid, settled_entity_type="fixed_asset",
                                       settled_entity_id=asset).all()
    assert sorted(_AP_D(str(p.amount_l1)) for p in rows) == [-_AP_D(1200), _AP_D(1200)]
    report = _ap_scope_assert_clean_supplier(client, h, supplier, "400.00")
    assert any("固定资产付款 0.00" in r["reason"] for r in _ap_scope_ap_skips(report))
    bs = _ap_scope_holdings(client, h)
    assert tuple(_AP_D(str(bs[k])) for k in ("accounts_payable", "other_payable", "monetary_funds")) == (
        _AP_D(2100), _AP_D(0), _AP_D(10000))


def test_known_asset_payment_does_not_suppress_purchase_supplier_difference(client, db):
    aid, h, bank = _ap_scope_setup(client, code="AP-ASSET-WRONG-PARTY")
    order, supplier = _ap_scope_purchase(client, h)
    other, _ = api_create_supplier(client, h, name="虚构其他供应商")
    asset = _ap_scope_asset(client, h)
    _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank)
    row = db.query(PurchaseOrder).filter_by(account_id=aid, id=order).one()
    db.load_history((row, {"supplier_id": other}))
    report = _ap_scope_reconcile(client, h)
    differences = [r for r in _ap_scope_payable_differences(report) if r["category"] == "payable_by_supplier"]
    assert {r["source_document"]["id"] for r in differences} == {supplier, other}
    assert not [r for r in _ap_scope_payable_differences(report) if r["category"] == "gl_payable_balance"]
    assert _ap_scope_request(client, "GET", "/finance/month-close/preview", h,
                    params={"period": "2025-05"})["can_close"] is False
    _ap_scope_request(client, "POST", "/finance/month-close", h, expected=422,
             json={"period": "2025-05", "require_confirm": True})


def test_historical_generic_payment_reversal_uses_original_payment_source_id(client, db):
    code = "AP-HISTORY-REVERSE"
    _, h, bank = _ap_scope_setup(client, code=code)
    order, supplier = _ap_scope_purchase(client, h)
    payment = _ap_scope_pay(client, h, "purchase_order", order, "100.00", bank)
    _ap_scope_request(client, "POST", f"/payments/{payment}/reverse", h)
    original, _ = _ap_scope_journal(db, code, "payment", payment)
    reversal, _ = _ap_scope_journal(db, code, "payment", payment, reversal=True)
    assert reversal.reversed_entry_id == original.id
    # Synthetic old reversal includes a generic source reference; original move is still linked.
    db.load_history((reversal, {"source_type": "reverse_entry", "source_id": 987654}))
    _ap_scope_assert_clean_supplier(client, h, supplier, "400.00")
    assert _AP_D(str(_ap_scope_holdings(client, h)["accounts_payable"])) == _AP_D(400)


@pytest.mark.parametrize("missing", ["no_object", "foreign_asset"])
def test_unverified_payment_source_is_not_claimed_as_supplier_match(client, db, missing):
    aid, h, bank = _ap_scope_setup(client, code="AP-UNKNOWN-SOURCE")
    order, supplier = _ap_scope_purchase(client, h)
    asset = _ap_scope_asset(client, h)
    payment = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank)
    if missing == "foreign_asset":
        other_aid, other_h, _ = _ap_scope_setup(client, code="AP-FOREIGN-SOURCE")
        other_asset = _ap_scope_asset(client, other_h, code="FOREIGN-FA")
        independent_identity = other_aid != aid and other_asset != asset
        change = {"settled_entity_id": other_asset}
    else:
        independent_identity = True
        change = {"settled_entity_type": None, "settled_entity_id": None}
    assert independent_identity
    row = db.query(Payment).filter_by(account_id=aid, id=payment).one()
    db.load_history((row, change))
    report = _ap_scope_reconcile(client, h)
    skipped = _ap_scope_ap_skips(report)
    assert any(r["object"] == "应付账款未核来源" and r.get("categories") == ["gl_payable_balance"]
               and r.get("kind") == "key_fact_missing" for r in skipped)
    assert any(r["object"] == "应付账款分供应商核对" and r.get("categories") == ["payable_by_supplier"]
               for r in skipped)
    assert not [r for r in report["object_results"]
                if r["category"] == "payable_by_supplier" and r["source_id"] == supplier]
    assert db.query(PurchaseOrder).filter_by(account_id=aid, id=order).one().supplier_id == supplier
    preview = _ap_scope_request(client, "GET", "/finance/month-close/preview", h,
                                params={"period": "2025-05"})
    assert preview["can_close"] is False



def test_original_personal_purchase_repaid_via_advances_not_purchase_ap(client, db):
    code = "AP-PRIVATE-ORIGIN"
    aid, h, bank = _ap_scope_setup(client, code=code)
    order, supplier = _ap_scope_purchase(client, h, method="private_advance")
    voucher, original_lines = _ap_scope_journal(db, code, "purchase_order", order)
    assert original_lines["2241"][:2] == (_AP_D(0), _AP_D(400))
    assert original_lines["1405"][:2] == (_AP_D(400), _AP_D(0))
    advance = db.query(PersonalAdvance).filter_by(account_id=aid, settled_entity_type="purchase_order",
                                                  settled_entity_id=order, is_reversed=False).one()
    assert advance.advancer_name == "虚构采购垫付人"
    assert advance.advance_date_l1.date().isoformat() == "2025-05-01"
    assert advance.amount_l1 is None and advance.amount_l2 == _AP_D(400)
    assert advance.debit_account_code == "1405" and advance.paid_amount_l4 == _AP_D(0)
    assert not db.query(AccountMove).filter_by(ledger_id=voucher.ledger_id,
        source_type="personal_advance", source_id=advance.id).all()
    advance_id = advance.id
    before = _physical_rows(db)
    # Direct ordinary payment is not the legal route for an already personal-funded order.
    rejected = client.post("/api/payments", headers=h, json={
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": order, "amount": "100.00", "payment_method": "company",
        "withholding_tax_amount": 0, "payment_date": "2025-05-05", "bank_account_id": bank,
    })
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    # A modern correctly linked purchase is fully paid by the identified person;
    # the refusal must give the actual advance to repay, not tell the user to re-create it.
    assert error["code"] == "VALIDATION_ERROR" and error["data"]["advance_id"] == advance_id
    assert error["data"]["entity_type"] == "purchase_order" and error["data"]["entity_id"] == order
    assert _AP_D(error["data"]["paid"]) == _AP_D(400) and _AP_D(error["data"]["remaining"]) == _AP_D(0)
    assert f"垫付单 #{advance_id}" in error["message"] and "偿还" in error["message"]
    assert "垫付明细" in error["ai_instruction"] and error["ai_instruction"].startswith("STOP_RETRYING.")
    assert _physical_rows(db) == before
    # Modern creation already linked the actual advance, and must reject a
    # second manual registration even with identical true purchase facts.
    duplicate = client.post("/api/personal-advances", headers=h, json={
        "debit_account_code": "1405", "advancer_name": "虚构采购垫付人",
        "amount": "400.00", "advance_date": "2025-05-01", "purchase_order_id": order,
    })
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "DUPLICATE_ENTRY", duplicate.text
    assert _physical_rows(db) == before
    repayment = _ap_scope_request(client, "POST", f"/personal-advances/{advance_id}/repay", h, json={
        "amount": "100.00", "repayment_date": "2025-05-05", "bank_account_id": bank,
        "request_id": "AP-PRIVATE-ORIGIN-REPAY",
    })
    assert get_entity_id(repayment)
    db.expire_all()
    assert db.get(PersonalAdvance, advance_id).paid_amount_l4 == _AP_D(100)
    frozen = _physical_rows(db)
    replay = _ap_scope_request(client, "POST", f"/personal-advances/{advance_id}/repay", h, json={
        "amount": "100.00", "repayment_date": "2025-05-05", "bank_account_id": bank,
        "request_id": "AP-PRIVATE-ORIGIN-REPAY",
    })
    assert get_entity_id(repayment) == get_entity_id(replay)
    assert _physical_rows(db) == frozen
    _ap_scope_assert_clean_supplier(client, h, supplier, "0.00")
    bs = _ap_scope_holdings(client, h)
    assert tuple(_AP_D(str(bs[k])) for k in ("accounts_payable", "other_payable", "monetary_funds")) == (
        _AP_D(0), _AP_D(300), _AP_D(9900))




def test_historical_private_purchase_missing_advance_rejects_ordinary_payment(client, db):
    """Retain the original no-advance refusal in a separate physical history copy."""
    code = "AP-HISTORICAL-PRIVATE-ORIGIN"
    aid, h, bank = _ap_scope_setup(client, code=code)
    order, supplier = _ap_scope_purchase(client, h, method="private_advance")
    purchase = db.query(PurchaseOrder).filter_by(account_id=aid, id=order).one()
    voucher, original_lines = _ap_scope_journal(db, code, "purchase_order", order)
    assert purchase.supplier_id == supplier and purchase.payment_status == "paid"
    assert original_lines["2241"][:2] == (_AP_D(0), _AP_D(400))
    advance = db.query(PersonalAdvance).filter_by(account_id=aid, settled_entity_type="purchase_order",
                                                  settled_entity_id=order, is_reversed=False).one()
    assert advance.amount_l2 == _AP_D(400)
    original_engine = db.get_bind()
    original_rows = _physical_rows(db)
    # Model the historical missing source without touching the original real
    # synthetic purchase or guessing a valid present-day private purchase.
    db.load_history((advance, None), (purchase, {"payment_status": "unpaid"}))
    assert db.get_bind() is not original_engine
    assert _physical(original_engine) == original_rows
    assert db.query(PersonalAdvance).filter_by(account_id=aid, settled_entity_type="purchase_order",
                                               settled_entity_id=order).count() == 0
    assert db.get(AccountMove, voucher.id).id == voucher.id
    # The copied physical database has a new guarded connection factory.
    # Establish the real authenticated selection before the zero-write snapshot.
    read = client.get("/api/bank-accounts", headers=h)
    assert read.status_code == 200, read.text
    observed_bank, = [row for row in read.json()["items"] if row["id"] == bank]
    assert observed_bank["account_id"] == aid and _AP_D(observed_bank["balance"]) == _AP_D(10000)
    before = _physical_rows(db)
    rejected = client.post("/api/payments", headers=h, json={
        "payment_type": "purchase", "related_entity_type": "purchase_order",
        "related_entity_id": order, "amount": "100.00", "payment_method": "company",
        "withholding_tax_amount": 0, "payment_date": "2025-05-05", "bank_account_id": bank,
    })
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "VALIDATION_ERROR", rejected.text
    assert "垫付明细" in error["message"] and "缺少" in error["message"]
    assert error["data"]["entity_id"] == order and error["data"]["entity_type"] == "purchase_order"
    assert _AP_D(error["data"]["remaining"]) == _AP_D(400)
    assert error["ai_instruction"].startswith("STOP_RETRYING.")
    assert _physical_rows(db) == before
    assert _physical(original_engine) == original_rows


def test_unknown_later_payment_source_cannot_clear_earlier_supplier_mismatch(client, db):
    aid, h, bank = _ap_scope_setup(client, code="AP-PREVIOUS-MISMATCH")
    order, original_supplier = _ap_scope_purchase(client, h)
    wrong_supplier, _ = api_create_supplier(client, h, name="虚构历史串户供应商")
    original = db.query(PurchaseOrder).filter_by(account_id=aid, id=order).one()
    db.load_history((original, {"supplier_id": wrong_supplier}))
    earlier = _ap_scope_reconcile(client, h)
    assert {r["source_document"]["id"] for r in _ap_scope_payable_differences(earlier)
            if r["category"] == "payable_by_supplier"} == {original_supplier, wrong_supplier}
    asset = _ap_scope_asset(client, h, day="2025-06-05")
    payment = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, day="2025-06-05")
    row = db.query(Payment).filter_by(account_id=aid, id=payment).one()
    db.load_history((row, {"settled_entity_type": None, "settled_entity_id": None}))
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-06",
    })
    may, june = history["months"]
    may_keys = {r["key"] for r in may["items"] if r["category"] == "payable_by_supplier"}
    assert len(may_keys) == 2
    june_rows = [r for r in june["items"] if r["key"] in may_keys]
    assert {r["key"] for r in june_rows} == may_keys
    assert all(r["lifecycle"] == "unreviewed" for r in june_rows)
    assert not [r for r in june["corrected_items"] if r["key"] in may_keys]
    preview = _ap_scope_request(client, "GET", "/finance/month-close/preview", h, params={"period": "2025-06"})
    assert preview["can_close"] is False
    _ap_scope_request(client, "POST", "/finance/month-close", h, expected=422,
                      json={"period": "2025-06", "require_confirm": True})


def test_history_purchase_scope_difference_is_not_full_payable_difference(client, db):
    """合成旧付款金额与凭证有差异：采购范围20差额不可冒充总2202差额。"""
    aid, h, bank = _ap_scope_setup(client, code="AP-HISTORY-SCOPE")
    order_id, _ = _ap_scope_purchase(client, h)
    _ap_scope_expense(client, h)
    asset = _ap_scope_asset(client, h)
    _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, method="private_advance")
    payment = _ap_scope_pay(client, h, "purchase_order", order_id, "100.00", bank)
    old = db.query(Payment).filter_by(account_id=aid, id=payment).one()
    db.load_history((old, {"amount_l1": _AP_D("80.00")}))
    # Independent purchase expectation: 400-80=320. Actual purchase GL 400-100=300.
    report = _ap_scope_reconcile(client, h)
    difference = next(r for r in report["items"] if r["category"] == "gl_payable_balance")
    assert (difference["expected_value"], difference["actual_value"],
            difference["difference_amount"], difference["difference_direction"]) == (
        "320.00", "300.00", "20.00", "understated")
    # Real full 2202 also includes 500 unpaid expense, while asset 1200 is fully settled.
    assert _AP_D(str(_ap_scope_holdings(client, h)["accounts_payable"])) == _AP_D("800")
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-05",
    })
    may = history["months"][0]
    full = next(r for r in may["balances"] if r["key"] == "payable")
    assert full["closing"] == "800.00"
    assert full["checked"] is False
    assert full["expected_closing"] is None
    assert full["closing_difference"] is None
    assert full["evidence_identity"] == "not_checked"
    history_diff = next(r for r in may["items"] if r["category"] == "gl_payable_balance")
    assert history_diff["difference_amount"] == "20.00"
    assert history_diff["difference_direction"] == "understated"


def test_history_nonpurchase_sources_do_not_clear_purchase_difference(client, db):
    aid, h, bank = _ap_scope_setup(client, code="AP-HISTORY-UNKNOWN")
    order_id, _ = _ap_scope_purchase(client, h)
    payment = _ap_scope_pay(client, h, "purchase_order", order_id, "100.00", bank)
    old = db.query(Payment).filter_by(account_id=aid, id=payment).one()
    db.load_history((old, {"amount_l1": _AP_D("80.00")}))
    # Two mismatched originals can cancel at aggregate level in the next month.
    june_payment = _ap_scope_pay(client, h, "purchase_order", order_id, "100.00", bank, day="2025-06-05")
    db.load_history((db.query(Payment).filter_by(account_id=aid, id=june_payment).one(),
                     {"amount_l1": _AP_D("120.00")}))
    # A different unknown source cannot prove that earlier difference corrected.
    asset = _ap_scope_asset(client, h, day="2025-06-05")
    extra = _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, day="2025-06-05")
    db.load_history((db.query(Payment).filter_by(account_id=aid, id=extra).one(),
                     {"settled_entity_type": None, "settled_entity_id": None}))
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-06",
    })
    may, june = history["months"]
    assert any(r["category"] == "gl_payable_balance" for r in may["items"])
    assert any(r["category"] == "gl_payable_balance" for r in june["items"])
    assert not any(r["category"] == "gl_payable_balance" for r in june["corrected_items"])


def test_equal_aggregate_cannot_clear_offsetting_payment_source_discrepancies(client, db):
    aid, h, bank = _ap_scope_setup(client, code="AP-OFFSETTING-SOURCE")
    order_id, _ = _ap_scope_purchase(client, h)
    may_payment = _ap_scope_pay(client, h, "purchase_order", order_id, "100.00", bank, day="2025-05-05")
    june_payment = _ap_scope_pay(client, h, "purchase_order", order_id, "100.00", bank, day="2025-06-05")
    # Synthetic historical corruption, opposite amounts offset only in the aggregate.
    db.load_history((db.query(Payment).filter_by(account_id=aid, id=may_payment).one(),
                     {"amount_l1": _AP_D("80.00")}),
                    (db.query(Payment).filter_by(account_id=aid, id=june_payment).one(),
                     {"amount_l1": _AP_D("120.00")}))
    may_report = _ap_scope_reconcile(client, h, day="2025-05-31")
    june_report = _ap_scope_reconcile(client, h, day="2025-06-30")
    old = next(row for row in may_report["items"] if row["category"] == "gl_payable_balance")
    assert old["difference_amount"] == "20.00"
    assert not any(row["category"] == "gl_payable_balance" for row in june_report["items"])
    assert len([row for row in june_report["items"] if row["category"] == "payment_voucher"]) >= 2
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-06"})
    may, june = history["months"]
    retained = next(row for row in june["items"] if row["key"] == old["key"])
    assert retained["lifecycle"] == "unreviewed"
    assert retained["last_confirmed_amount"] == "20.00"
    assert retained["current_difference_amount"] is None
    assert not any(row["key"] == old["key"] for row in june["corrected_items"])
    assert any(row["key"] == old["key"] for row in may["items"])


def test_known_partial_payable_coverage_is_review_pending_not_full_pass(client, db):
    _, h, bank = _ap_scope_setup(client, code="AP-NORMAL-PARTIAL-SCOPE")
    _order, supplier = _ap_scope_purchase(client, h)
    _ap_scope_expense(client, h)
    asset = _ap_scope_asset(client, h)
    _ap_scope_pay(client, h, "fixed_asset", asset, "1200.00", bank, method="private_advance")
    report = _ap_scope_assert_clean_supplier(client, h, supplier, "400.00")
    evidence = next(r for r in report["object_results"] if r["category"] == "gl_payable_balance")
    assert (evidence["expected"], evidence["actual"], evidence["outcome"], evidence["balance_scope"]) == (
        "400.00", "400.00", "matched", "purchase_sources_only")
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-05",
    })
    month = history["months"][0]
    full = next(row for row in month["balances"] if row["key"] == "payable")
    assert full["closing"] == "900.00"
    assert full["checked"] is False
    assert full["scope_gap"] is True
    assert full["expected_closing"] is None
    assert month["status"] == "needs_review"
    assert not month["items"]
    # 全科目待核不误阻正常采购和个人代付（仍通过现有月结真实入口）。
    assert _ap_scope_request(client, "GET", "/finance/month-close/preview", h,
                             params={"period": "2025-05"})["can_close"] is True
    assert _ap_scope_request(client, "POST", "/finance/month-close", h, json={
        "period": "2025-05", "require_confirm": True,
    })["closed_state"]["closed"] is True


def test_equal_payable_aggregate_cannot_clear_offsetting_order_vouchers(client, db):
    aid, h, _bank = _ap_scope_setup(client, code="AP-OFFSET-ORDER")
    may_id, _ = _ap_scope_purchase(client, h, code="PO-MAY", day="2025-05-01")
    june_id, _ = _ap_scope_purchase(client, h, code="PO-JUNE", day="2025-06-01")
    # Deliberately synthesize old source discrepancies, retaining actual original vouchers.
    db.load_history((db.query(PurchaseOrder).filter_by(account_id=aid, id=may_id).one(),
                     {"total_price_l1": _AP_D("420.00")}),
                    (db.query(PurchaseOrder).filter_by(account_id=aid, id=june_id).one(),
                     {"total_price_l1": _AP_D("380.00")}))
    may = _ap_scope_reconcile(client, h, day="2025-05-31")
    old, = [r for r in may["items"] if r["category"] == "gl_payable_balance"]
    assert (old["expected_value"], old["actual_value"], old["difference_amount"]) == (
        "420.00", "400.00", "20.00")
    june = _ap_scope_reconcile(client, h, day="2025-06-30")
    wrong = [r for r in june["items"] if r["category"] == "order_voucher_amount"]
    assert {r["source_document"]["id"] for r in wrong} == {may_id, june_id}
    aggregate, = [r for r in june["object_results"] if r["category"] == "gl_payable_balance"]
    assert aggregate["expected"] == aggregate["actual"] == "800.00"
    assert aggregate["outcome"] == "uncovered"
    history = _ap_scope_request(client, "GET", "/accounting/history-replay", h, params={
        "start_month": "2025-05", "end_month": "2025-06"})
    retained, = [r for r in history["months"][1]["items"] if r["key"] == old["key"]]
    assert retained["lifecycle"] == "unreviewed"
    assert retained["last_confirmed_amount"] == "20.00"
    assert not any(r["key"] == old["key"] for r in history["months"][1]["corrected_items"])
