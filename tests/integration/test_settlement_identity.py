"""历史订单、收付款原单与实际凭证及核销逐笔一致，等额互换仍阻断月结。"""
from datetime import date

import pytest

from factories import api_create_customer, api_create_product, api_create_supplier
from models import Payment, PurchaseOrder, Receipt, SaleOrder
from models_finance import AccountMove, AccountPartialReconcile
from services.observation_period import CONDITION_OBJECT_MISMATCH, classify_item_condition
from test_support.reconciliation_fixtures import _h, _no_invoice_sale, _receipt
from tests.integration.test_independent_reconciliation_475 import _no_invoice_purchase, _payment
from tests.integration.test_payment_installments import _seed_bank
from tests.integration.test_sale_items_edit import _seed_stock
from tests.integration.test_misposting_trace_496 import (
    _close, _july_sale_and_invoice_receipt, _preview, _reconcile, _replay, _repost_sale_voucher, _reverse_move,
)

pytestmark = pytest.mark.integration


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
    order, _, invoice = _july_sale_and_invoice_receipt(client, db)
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
