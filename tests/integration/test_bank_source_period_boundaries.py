"""HTTP bank source and closed-period regression; synthetic ledgers only."""

from decimal import Decimal as D
import pytest
from helpers import make_headers, get_entity_id


def call(client, method, path, aid=None, **kwargs):
    response = client.request(method, "/api" + path, headers=make_headers(account_id=aid or 1), **kwargs)
    assert response.status_code == 200, response.text
    return response.json()


def account(client, code, kind):
    return call(
        client,
        "POST",
        "/accounts",
        json={
            "name": "合成测试" + code,
            "type": kind,
            "code": code,
            "taxpayer_type": "small_scale",
            "urban_tax_rate_tier": "city",
            "initial_effective_date": "2024-10-01",
        },
    )["id"]


import models
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount


def seed(client, aid, cost="50.00"):
    def p(path, data):
        return call(client, "POST", path, aid, json=data)

    b = p("/bank-accounts", {"bank_name": "合成审计银行", "account_number": "AUDIT-BANK", "balance": 0})["id"]
    pid = get_entity_id(
        p(
            "/products",
            dict(
                name="合成商品",
                sku="AUDIT-SKU",
                min_stock=0,
                initial_stock=0,
                unit="件",
                purchase_price=50,
                sale_price=100,
                track_inventory=True,
                category="测试",
            ),
        )
    )
    sid = get_entity_id(p("/suppliers", dict(name="合成供应商", confirm_duplicate_name=True)))
    cid = get_entity_id(p("/customers", dict(name="合成客户", confirm_duplicate_name=True)))
    order = p(
        "/purchases/no-invoice",
        dict(
            supplier_id=sid,
            business_date="2026-08-01",
            payment_method="company",
            payment_status="unpaid",
            purpose="resale",
            evidence="合成签收",
            idempotency_key="audit-p",
            items=[dict(product_id=pid, quantity=10, unit_price=cost)],
        ),
    )["data"]["purchase_id"]
    sale = p(
        "/sales/no-invoice",
        dict(
            customer_id=cid,
            business_date="2026-08-02",
            payment_status="unpaid",
            idempotency_key="audit-s",
            items=[dict(product_id=pid, quantity=2, gross_unit_price="100.00")],
        ),
    )["data"]["sale_id"]
    r = get_entity_id(
        p(
            "/receipts",
            dict(
                sale_order_id=sale,
                amount="200",
                receipt_date="2026-08-03",
                receipt_method="company",
                bank_account_id=b,
                idempotency_key="audit-r",
            ),
        )
    )
    return b, order, sale, r


def get(client, aid, path, **params):
    return call(client, "GET", path, aid, params=params)


def post(client, aid, path, **body):
    return client.post("/api" + path, headers=make_headers(account_id=aid), json=body)


def reverse(client, aid, path):
    return client.post("/api" + path + "/reverse", headers=make_headers(account_id=aid))


def flows(db, aid, b):
    db.expire_all()
    return (
        db.query(models.BankTransaction)
        .filter_by(account_id=aid, bank_account_id=b)
        .order_by(models.BankTransaction.id)
        .all()
    )


def snapshot(client, db, aid, b):
    db.expire_all()
    owner = db.get(models.Account, aid)
    lid = db.query(Ledger).filter_by(code=owner.code).one().id
    rows = (
        db.query(AccountMove, AccountMoveLine, LedgerAccount)
        .join(AccountMoveLine, AccountMoveLine.move_id == AccountMove.id)
        .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
        .filter(AccountMove.ledger_id == lid, AccountMove.state == "posted", LedgerAccount.code.like("1002%"))
        .all()
    )
    gl = sum((line.debit_l2 - line.credit_l2 for _, line, _ in rows), D(0))
    balance = db.get(models.BankAccount, b).balance_l4
    profit = get(client, aid, "/financial-reports/income-statement", start_date="2026-08-01", end_date="2026-08-31")[
        "net_profit"
    ]
    closed = get(client, aid, "/finance/month-close/preview", period="2026-08")["closed_state"]["closed"]
    journal = [
        (move.id, move.source_type, str(move.date_l1), str(line.debit_l2 - line.credit_l2)) for move, line, _ in rows
    ]
    txs = [
        (
            x.id,
            x.source_type,
            x.source_id,
            x.transaction_type,
            str(x.amount_l1),
            str(x.transaction_date_l1),
            x.is_reversed,
        )
        for x in flows(db, aid, b)
    ]
    all_lines = (
        db.query(AccountMove, AccountMoveLine)
        .join(AccountMoveLine, AccountMoveLine.move_id == AccountMove.id)
        .filter(AccountMove.ledger_id == lid)
        .order_by(AccountMove.id, AccountMoveLine.id)
        .all()
    )
    gl_lines = [
        (
            move.id,
            move.source_type,
            move.source_id,
            str(move.date_l1),
            move.state,
            move.is_reversal,
            move.reversed_entry_id,
            line.id,
            line.ledger_account_id,
            str(line.debit_l2),
            str(line.credit_l2),
        )
        for move, line in all_lines
    ]
    claims = [
        (x.id, x.bank_transaction_id, x.cash_flow_item_code_l1, x.is_active)
        for x in db.query(models.BankTransactionClassification)
        .filter_by(account_id=aid)
        .order_by(models.BankTransactionClassification.id)
    ]
    repayments = [
        (x.id, x.bank_transaction_id, str(x.amount_l1), x.is_reversed)
        for x in db.query(models.PersonalAdvanceRepayment)
        .filter_by(account_id=aid)
        .order_by(models.PersonalAdvanceRepayment.id)
    ]
    return dict(
        bank=str(balance),
        gl=str(gl),
        profit=profit,
        closed=closed,
        journal=journal,
        txs=txs,
        gl_lines=gl_lines,
        claims=claims,
        repayments=repayments,
    )


def state(label, client, db, aid, b):
    return snapshot(client, db, aid, b)


@pytest.mark.parametrize("mode", ["interest-reverse", "late-interest", "receipt-reverse"])
def test_closed_period_no_rewrite(client, db, mode):
    aid = account(client, "AUD-CLOSED", "company")
    b, o, s, r = seed(client, aid, "120.00")
    if mode == "interest-reverse":
        assert (
            post(
                client,
                aid,
                "/bank/entry",
                entry_type="interest_income",
                amount="18",
                transaction_date="2026-08-10",
                bank_account_id=b,
            ).status_code
            == 200
        )
        interest = flows(db, aid, b)[-1]
        assert interest.account_id == aid and interest.bank_account_id == b
        assert interest.amount_l1 == D("18.00") and interest.transaction_type == "inflow"
    else:
        receipt = db.get(models.Receipt, r)
        tx_row = flows(db, aid, b)[-1]
        assert receipt.account_id == aid and receipt.bank_transaction_id == tx_row.id
        assert (tx_row.source_type, tx_row.source_id, tx_row.amount_l1) == ("receipt", r, D("200.00"))
    tx = flows(db, aid, b)[-1].id
    c = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert c.status_code == 200, c.text
    before = state("CLOSED_BEFORE", client, db, aid, b)
    assert before["closed"]
    if mode == "interest-reverse":
        res = reverse(client, aid, f"/bank-transactions/{tx}")
        assert res.status_code == 409, res.text
        assert res.json()["error"]["code"] == "PERIOD_CLOSED", res.text
    elif mode == "receipt-reverse":
        control = reverse(client, aid, f"/receipts/{r}")
        assert control.status_code == 409, control.text
        assert control.json()["error"]["code"] == "PERIOD_CLOSED", control.text
        assert before == state("RECEIPT_PERIOD_BLOCKED", client, db, aid, b)
        res = reverse(client, aid, f"/bank-transactions/{tx}")
        assert res.status_code == 409, res.text
        assert res.json()["error"]["code"] == "BANK_TRANSACTION_ALREADY_LINKED", res.text
    else:
        control = post(
            client,
            aid,
            "/bank/entry",
            entry_type="interest_income",
            amount="88",
            transaction_date="2026-08-10",
            bank_account_id=b,
        )
        assert mode == "late-interest"
        assert control.status_code == 409, control.text
        assert control.json()["error"]["code"] == "PERIOD_CLOSED", control.text
        assert before == state("LATE_ENTRY_BLOCKED", client, db, aid, b)
        entry = post(
            client,
            aid,
            "/bank-transactions",
            bank_account_id=b,
            transaction_type="inflow",
            amount="88",
            transaction_date="2026-08-10",
            description="合成迟到回单",
            client_request_id_l1="audit-late",
        )
        # A fresh manual bank transaction is itself a financial write. It
        # must not be inserted after close and then left pending recognition.
        assert entry.status_code == 409, entry.text
        assert entry.json()["error"]["code"] == "PERIOD_CLOSED", entry.text
        res = entry
    after = state("CLOSED_AFTER", client, db, aid, b)
    assert res.status_code >= 400 and before == after, (before, after)


def _assert_actual_cash_mirror(client, db, aid, bank_id, tx_id, before, after):
    """The receipt/payment reversal keeps the original bank row immutable.

    Unlike a standalone bank reversal, its economic state is proven by the
    unique negative source document + opposite bank movement + reversed
    original journal and the same public source authority, not a raw flag.
    """
    from finance_integration import get_existing_ledger_id

    original_tx = db.get(models.BankTransaction, tx_id)
    assert original_tx.account_id == aid and original_tx.bank_account_id == bank_id
    assert original_tx.source_type in {"receipt", "payment"}
    assert next(row for row in before["txs"] if row[0] == tx_id) == next(
        row for row in after["txs"] if row[0] == tx_id)
    assert len(after["txs"]) == len(before["txs"]) + 1
    model = models.Receipt if original_tx.source_type == "receipt" else models.Payment
    label = "收款" if original_tx.source_type == "receipt" else "付款"
    original = db.get(model, original_tx.source_id)
    assert original.account_id == aid and original.bank_transaction_id == tx_id
    reverse_doc = db.query(model).filter_by(account_id=aid,
        description=f"冲销{label} #{original.id}").one()
    assert reverse_doc.amount_l1 == -original.amount_l1
    assert (reverse_doc.settled_entity_type, reverse_doc.settled_entity_id) == (
        original.settled_entity_type, original.settled_entity_id)
    mirror = db.get(models.BankTransaction, reverse_doc.bank_transaction_id)
    assert mirror.account_id == aid and mirror.bank_account_id == bank_id
    assert mirror.id != tx_id and mirror.source_type == original_tx.source_type
    assert mirror.source_id == reverse_doc.id and mirror.amount_l1 == original_tx.amount_l1
    assert mirror.transaction_type == ("outflow" if original_tx.transaction_type == "inflow" else "inflow")
    assert mirror.transaction_date_l1 == original_tx.transaction_date_l1

    ledger_id = get_existing_ledger_id(db, aid)
    origin_move = db.query(AccountMove).filter_by(ledger_id=ledger_id,
        source_type=original_tx.source_type, source_id=original.id,
        is_reversal=False, state="posted").one()
    reverse_move = db.query(AccountMove).filter_by(ledger_id=ledger_id,
        reversed_entry_id=origin_move.id, is_reversal=True, state="posted").one()
    assert sorted((row.ledger_account_id, row.debit_l2, row.credit_l2) for row in origin_move.line_ids) == sorted(
        (row.ledger_account_id, row.credit_l2, row.debit_l2) for row in reverse_move.line_ids)
    dto = get(client, aid, "/bank-transactions", bank_account_id=bank_id, page_size=100)
    actual = next(row for row in dto["items"] if row["id"] == tx_id)["source_authority"]
    assert actual["status"] == "reversed", actual
    assert actual["reversal_transaction_id"] == mirror.id
    assert {"entity_type": original_tx.source_type, "entity_id": original.id} in actual["source_refs"]
    assert actual["actions"]["reverse"]["allowed"] is False


@pytest.mark.parametrize("mode", ["flow-then-receipt", "receipt-then-flow", "flow-then-payment", "interest-mirror"])
def test_single_economic_reverse(client, db, mode):
    aid = account(client, "AUD-REVERSE", "company")
    if mode == "interest-mirror":
        b = call(
            client,
            "POST",
            "/bank-accounts",
            aid,
            json={"bank_name": "合成利息银行", "account_number": "AUD-INTEREST", "balance": 0},
        )["id"]
        assert (
            post(
                client,
                aid,
                "/bank/entry",
                entry_type="interest_income",
                amount="60",
                transaction_date="2026-08-06",
                bank_account_id=b,
            ).status_code
            == 200
        )
        first = flows(db, aid, b)[-1].id
        assert reverse(client, aid, f"/bank-transactions/{first}").status_code == 200
        mid = state("FIRST_INTEREST_REVERSE", client, db, aid, b)
        mirror = flows(db, aid, b)[-1].id
        assert mirror != first
        assert reverse(client, aid, f"/bank-transactions/{mirror}").status_code == 409
        assert mid == state("MIRROR_BLOCKED", client, db, aid, b)
        expectation = D(0)
    else:
        b, o, s, r = seed(client, aid, "120.00")
        receipt = db.get(models.Receipt, r)
        receipt_tx = flows(db, aid, b)[0]
        tx = receipt_tx.id
        assert receipt.account_id == aid and receipt.bank_transaction_id == tx
        assert (receipt_tx.source_type, receipt_tx.source_id, receipt_tx.amount_l1) == ("receipt", r, D("200.00"))
        if mode == "flow-then-payment":
            pay = get_entity_id(
                call(
                    client,
                    "POST",
                    "/payments",
                    aid,
                    json=dict(
                        payment_type="purchase",
                        related_entity_type="purchase_order",
                        related_entity_id=o,
                        amount="100",
                        withholding_tax_amount=0,
                        payment_date="2026-08-04",
                        payment_method="company",
                        bank_account_id=b,
                        idempotency_key="audit-pay",
                    ),
                )
            )
            tx = flows(db, aid, b)[-1].id
            payment = db.get(models.Payment, pay)
            payment_tx = db.get(models.BankTransaction, tx)
            assert payment.account_id == aid and payment.bank_transaction_id == tx
            assert (payment_tx.source_type, payment_tx.source_id, payment_tx.amount_l1) == ("payment", pay, D("100.00"))
            assert db.get(models.BankAccount, b).balance_l4 == D("100.00")
            paths = [f"/bank-transactions/{tx}", f"/payments/{pay}"]
            expectation = D(200)
        elif mode == "flow-then-receipt":
            assert not receipt_tx.is_reversed and db.get(models.BankAccount, b).balance_l4 == D("200.00")
            paths = [f"/bank-transactions/{tx}", f"/receipts/{r}"]
            expectation = D(0)
        else:
            assert mode == "receipt-then-flow"
            assert not receipt_tx.is_reversed and db.get(models.BankAccount, b).balance_l4 == D("200.00")
            paths = [f"/receipts/{r}", f"/bank-transactions/{tx}"]
            expectation = D(0)
        for path in paths:
            before = state("BEFORE", client, db, aid, b)
            response = reverse(client, aid, path)
            if path.startswith("/bank-transactions"):
                assert response.status_code == 409, response.text
                assert response.json()["error"]["code"] == "BANK_TRANSACTION_ALREADY_LINKED"
                assert before == state("BLOCKED", client, db, aid, b)
            else:
                assert response.status_code == 200, response.text
                canonical_result = state("CANONICAL_REVERSED", client, db, aid, b)
                assert D(canonical_result["bank"]) == D(canonical_result["gl"]) == expectation
                _assert_actual_cash_mirror(client, db, aid, b, tx, before, canonical_result)
    final = state("REVERSE_FINAL", client, db, aid, b)
    assert D(final["bank"]) == D(final["gl"]) == expectation, (mode, final)
    close = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert close.status_code == 200, close.text
    assert close.json()["closed_state"]["closed"] is True


@pytest.mark.parametrize("mode", ["fee-first", "repay-first"])
def test_mutually_exclusive_recognition(client, db, mode):
    aid = account(client, "AUD-RECOGNITION", "company")
    b, o, s, r = seed(client, aid, "120.00")
    call(
        client,
        "POST",
        "/personal-advances",
        aid,
        json=dict(
            advancer_name="合成人员",
            amount="50",
            advance_date="2026-08-04",
            debit_account_code="6601",
            description="合成垫付",
        ),
    )
    tx = call(
        client,
        "POST",
        "/bank-transactions",
        aid,
        json=dict(
            bank_account_id=b,
            transaction_type="outflow",
            amount="50",
            transaction_date="2026-08-05",
            description="合成支出",
            client_request_id_l1="audit-out",
        ),
    )["id"]

    def fee():
        return post(client, aid, f"/bank-transactions/{tx}/recognize", entry_type="bank_fee")

    def repay():
        return post(
            client, aid, "/personal-advances/repayments/unallocated", bank_transaction_id=tx, description="合成偿还"
        )

    ops = (fee, repay) if mode == "fee-first" else (repay, fee)
    a = ops[0]()
    assert a.status_code == 200
    before = state("RECOGNITION_BEFORE", client, db, aid, b)
    second = ops[1]()
    final = state("RECOGNITION_AFTER", client, db, aid, b)
    close = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert second.status_code >= 400 and before == final and D(final["bank"]) == D(final["gl"]) == 150, (
        mode,
        before,
        final,
    )


def test_positive_receipt_only_reverse(client, db):
    aid = account(client, "AUD-REVERSE-CONTROL", "company")
    b, o, s, r = seed(client, aid, "120.00")
    response = reverse(client, aid, f"/receipts/{r}")
    assert response.status_code == 200
    final = state("CONTROL_FINAL", client, db, aid, b)
    assert D(final["bank"]) == D(final["gl"]) == 0
    closed = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert closed.status_code == 200


def test_unallocated_repayment_bank_reverse_preserves_agreement(client, db):
    aid = account(client, "AUD-REPAY-REVERSE", "company")
    b, o, s, r = seed(client, aid, "120.00")
    call(
        client,
        "POST",
        "/personal-advances",
        aid,
        json=dict(
            advancer_name="合成人员",
            amount="50",
            advance_date="2026-08-04",
            debit_account_code="6601",
            description="合成垫付",
        ),
    )
    tx = call(
        client,
        "POST",
        "/bank-transactions",
        aid,
        json=dict(
            bank_account_id=b,
            transaction_type="outflow",
            amount="50",
            transaction_date="2026-08-05",
            description="合成支出",
            client_request_id_l1="audit-out",
        ),
    )["id"]
    first = post(
        client, aid, "/personal-advances/repayments/unallocated", bank_transaction_id=tx, description="合成偿还"
    )
    assert first.status_code == 200
    before = state("BEFORE_REPAYMENT_BANK_REVERSAL", client, db, aid, b)
    assert D(before["bank"]) == D(before["gl"]) == 150
    response = reverse(client, aid, f"/bank-transactions/{tx}")
    after = state("AFTER_REPAYMENT_BANK_REVERSAL", client, db, aid, b)
    if response.status_code >= 400:
        assert before == after
    else:
        assert D(after["bank"]) == D(after["gl"]) == 200


def test_original_evidence_import_remains_open_closed_posting_and_replay(client, db):
    aid = account(client, "BANK-BOUNDARY", "company")
    b, _, _, _ = seed(client, aid, "120.00")
    body = dict(
        bank_account_id=b,
        transaction_type="inflow",
        amount="18",
        transaction_date="2026-08-10",
        client_request_id_l1="boundary-idempotent",
    )
    tx = call(client, "POST", "/bank-transactions", aid, json=body)["id"]
    recog = f"/bank-transactions/{tx}/recognize"
    first = post(client, aid, recog, entry_type="interest_income")
    assert first.status_code == 200, first.text
    classify = f"/bank-transactions/{tx}/classify"
    assert post(client, aid, classify, cash_flow_item_code="CF03", basis="合成回单").status_code == 200
    closed = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert closed.status_code == 200, closed.text
    before = snapshot(client, db, aid, b)
    replay = post(client, aid, "/bank-transactions", **body)
    assert replay.status_code == 200 and replay.json()["id"] == tx
    replay_recog = post(client, aid, recog, entry_type="interest_income")
    assert replay_recog.status_code == 200 and replay_recog.json()["data"]["move_id"] == first.json()["data"]["move_id"]
    assert post(client, aid, classify, cash_flow_item_code="CF03", basis="合成回单").status_code == 200
    assert post(client, aid, classify, cash_flow_item_code="CF01").status_code == 409
    assert client.delete("/api" + classify, headers=make_headers(account_id=aid)).status_code == 409
    assert before == snapshot(client, db, aid, b)

    # Documentary statement import and matching stay available, even for a closed period.
    # A newly supplied fee is only evidence; it may not produce a closed-period voucher.
    statement = post(
        client,
        aid,
        "/bank/statement",
        bank_account_id=b,
        period_start="2026-08-01",
        period_end="2026-08-31",
        opening_balance="0",
        closing_balance="215",
        basis_source_type="user_statement",
        basis_source_detail="合成回单原件",
        basis_confirmed=True,
        lines=[
            dict(transaction_date="2026-08-03", amount="200", description="收款"),
            dict(transaction_date="2026-08-10", amount="18", description="利息"),
            dict(transaction_date="2026-08-12", amount="-3", description="银行手续费"),
        ],
    )
    assert statement.status_code == 200, statement.text
    reconciled = client.post("/api/bank/reconcile", params={"period": "2026-08"}, headers=make_headers(account_id=aid))
    assert reconciled.status_code == 200, reconciled.text
    recid = reconciled.json()["id"]
    from models_bank import ReconciliationItem

    items=db.query(ReconciliationItem).filter_by(reconciliation_id=recid,resolved=False).all()
    assert items and all(item.action is None and item.fee_kind is None for item in items)
    for item in items:
        if not item.item_type.startswith("bank_"):continue
        confirmed=post(client,aid,f"/bank/reconciliation/{recid}/items/{item.id}/confirm-fee",
            statement_line_id=item.source_ids[0],fee_kind="interest_income" if item.direction=="in" else "bank_fee",
            basis="合成原件确切性质")
        assert confirmed.status_code==409,confirmed.text
    generated = post(client, aid, f"/bank/reconciliation/{recid}/generate-entry")
    assert generated.status_code == 200 and generated.json()["generated"]==0, generated.text
    assert before == snapshot(client, db, aid, b)

    # New month remains writable and earlier closed month remains closed.
    next_tx = post(
        client,
        aid,
        "/bank-transactions",
        **{**body, "transaction_date": "2026-09-01", "client_request_id_l1": "boundary-sept"},
    )
    assert next_tx.status_code == 200, next_tx.text
    assert (
        post(
            client, aid, f"/bank-transactions/{next_tx.json()['id']}/recognize", entry_type="interest_income"
        ).status_code
        == 200
    )
    assert snapshot(client, db, aid, b)["closed"] is True
    reopened = post(client, aid, "/finance/month-close/reopen", period="2026-08", reason="核对合成原件")
    assert reopened.status_code == 200, reopened.text
    assert reverse(client, aid, f"/bank-transactions/{tx}").status_code == 200
    assert snapshot(client, db, aid, b)["closed"] is False


@pytest.mark.parametrize("mode", ["interest", "receipt"])
def test_generic_voucher_reverse_cannot_undo_bank_side_only(client, db, mode):
    aid = account(client, "BANK-JOURNAL", "company")
    b, _, _, receipt = seed(client, aid, "120.00")
    if mode == "interest":
        response = post(
            client,
            aid,
            "/bank/entry",
            entry_type="interest_income",
            amount="18",
            transaction_date="2026-08-10",
            bank_account_id=b,
        )
        assert response.status_code == 200, response.text
        tx = flows(db, aid, b)[-1].id
        source, sid = "bank_entry", tx
        interest = db.get(models.BankTransaction, tx)
        assert interest.account_id == aid and interest.bank_account_id == b
        assert interest.amount_l1 == D("18.00") and interest.transaction_type == "inflow"
        canonical = f"/bank-transactions/{tx}"
        expected_balance = D("200.00")
    else:
        source, sid = "receipt", receipt
        original_receipt = db.get(models.Receipt, receipt)
        original_tx = db.get(models.BankTransaction, original_receipt.bank_transaction_id)
        assert original_receipt.account_id == aid and original_tx.bank_account_id == b
        assert (original_tx.source_type, original_tx.source_id, original_tx.amount_l1) == ("receipt", receipt, D("200.00"))
        canonical = f"/receipts/{receipt}"
        expected_balance = D("0.00")
    owner = db.get(models.Account, aid)
    lid = db.query(Ledger).filter_by(code=owner.code).one().id
    original = (
        db.query(AccountMove).filter_by(ledger_id=lid, source_type=source, source_id=sid, is_reversal=False).one()
    )
    before = snapshot(client, db, aid, b)
    response = reverse(client, aid, f"/finance/journal/moves/{original.id}")
    after_attempt = snapshot(client, db, aid, b)
    assert response.status_code >= 400 and before == after_attempt, (
        response.status_code,
        {k: before[k] for k in ("bank", "gl", "profit")},
        {k: after_attempt[k] for k in ("bank", "gl", "profit")},
        response.text,
    )
    assert reverse(client, aid, canonical).status_code == 200
    after = snapshot(client, db, aid, b)
    assert D(after["bank"]) == D(after["gl"]) == expected_balance


@pytest.mark.parametrize("complete", [True, False])
def test_generic_voucher_repair_requires_complete_mirror_evidence(client, db, complete):
    aid = account(client, "BANK-HISTORY", "company")
    b, _, _, rid = seed(client, aid, "120.00")
    from test_support.journal_bypass import seed_unposted_cash_reversal

    if complete:
        seed_unposted_cash_reversal(db, aid, rid)
    else:
        # Construct the incomplete historical record at insertion, never edit or
        # disable immutability on an existing posted record.
        doc = db.query(models.Receipt).filter_by(account_id=aid, id=rid).one()
        db.add(
            models.Receipt(
                account_id=aid,
                receipt_type=doc.receipt_type,
                receipt_method=doc.receipt_method,
                source_type=doc.source_type,
                source_id=doc.source_id,
                settled_entity_type=doc.settled_entity_type,
                settled_entity_id=doc.settled_entity_id,
                receipt_date_l1=doc.receipt_date_l1,
                amount_l1=-doc.amount_l1,
                bank_account_id=doc.bank_account_id,
                bank_transaction_id=None,
                description=f"冲销收款 #{rid}",
            )
        )
    db.commit()
    owner = db.get(models.Account, aid)
    lid = db.query(Ledger).filter_by(code=owner.code).one().id
    original = (
        db.query(AccountMove).filter_by(ledger_id=lid, source_type="receipt", source_id=rid, is_reversal=False).one()
    )
    # The repair proof itself is a read-only service: run it against the actual
    # original plus persisted historical mirror, independently of claim actions.
    from errors import BusinessError, ErrorCode
    from services.bank_reversal_evidence import require_bank_voucher_reversal_evidence
    from tests.integration.test_ledger_identity import _physical_snapshot

    proof_before = _physical_snapshot(db.get_bind())
    if complete:
        assert require_bank_voucher_reversal_evidence(db, aid, "receipt", rid, original) is None
    else:
        with pytest.raises(BusinessError) as denied:
            require_bank_voucher_reversal_evidence(db, aid, "receipt", rid, original)
        assert denied.value.code == ErrorCode.JOURNAL_REVERSAL_INVALID
    assert _physical_snapshot(db.get_bind()) == proof_before

    before = snapshot(client, db, aid, b)
    response = reverse(client, aid, f"/finance/journal/moves/{original.id}")
    after = snapshot(client, db, aid, b)
    if complete:
        assert response.status_code == 200, response.text
        assert D(after["bank"]) == D(after["gl"]) == 0
        assert before["txs"] == after["txs"]
    else:
        assert response.status_code == 422 and response.json()["error"]["code"] == "JOURNAL_REVERSAL_INVALID", (
            response.text
        )
        assert before == after


def test_legacy_closed_raw_transactions_cannot_be_recognized_or_allocated(client, db):
    # A historical ledger may already contain raw rows from an older unsafe version.
    # Construct the persisted closed state directly (a modern month-close would correctly
    # reject the existing bank/GL discrepancy). All subsequent operations use HTTP.
    aid = account(client, "BANK-LEGACY", "company")
    b, _, _, _ = seed(client, aid, "120.00")
    incoming = post(
        client,
        aid,
        "/bank-transactions",
        bank_account_id=b,
        amount="8",
        transaction_type="inflow",
        transaction_date="2026-08-08",
    )
    outgoing = post(
        client,
        aid,
        "/bank-transactions",
        bank_account_id=b,
        amount="8",
        transaction_type="outflow",
        transaction_date="2026-08-08",
    )
    assert incoming.status_code == outgoing.status_code == 200
    first, second = incoming.json()["id"], outgoing.json()["id"]
    from services.accounting_periods import get_ledger, mark_period_closed

    mark_period_closed(db, get_ledger(db, aid).id, "2026-08")
    db.commit()
    before = snapshot(client, db, aid, b)
    assert before["closed"]
    for path, body in [
        (f"/bank-transactions/{first}/recognize", dict(entry_type="interest_income")),
        (f"/bank-transactions/{second}/recognize", dict(entry_type="bank_fee")),
        ("/personal-advances/repayments/unallocated", dict(bank_transaction_id=second, description="合成偿还")),
    ]:
        response = post(client, aid, path, **body)
        assert response.status_code == 409 and response.json()["error"]["code"] == "PERIOD_CLOSED", response.text
        assert before == snapshot(client, db, aid, b)


def test_direct_repayment_cannot_write_closed_month_and_exact_replay_survives(client, db):
    aid = account(client, "BANK-DIRECT-REPAY", "company")
    b, _, _, _ = seed(client, aid, "120.00")
    advanced = post(
        client,
        aid,
        "/personal-advances",
        advancer_name="合成垫付款人",
        amount="50",
        advance_date="2026-08-04",
        debit_account_code="6601",
        description="合成银行偿还",
    )
    assert advanced.status_code == 200, advanced.text
    advance_id = get_entity_id(advanced.json())
    path = f"/personal-advances/{advance_id}/repay"
    facts = dict(amount="10", repayment_date="2026-08-10", bank_account_id=b, request_id="repay-before-close")
    first = post(client, aid, path, **facts)
    assert first.status_code == 200, first.text
    closed = post(client, aid, "/finance/month-close", period="2026-08", require_confirm=True)
    assert closed.status_code == 200, closed.text
    before = snapshot(client, db, aid, b)
    replay = post(client, aid, path, **facts)
    assert replay.status_code == 200, replay.text
    assert snapshot(client, db, aid, b) == before
    blocked = post(client, aid, path, **{**facts, "request_id": "repay-after-close"})
    after_attempt = snapshot(client, db, aid, b)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "PERIOD_CLOSED", (
        blocked.status_code,
        {k: before[k] for k in ("bank", "gl", "profit", "closed")},
        {k: after_attempt[k] for k in ("bank", "gl", "profit", "closed")},
        blocked.text,
    )
    assert after_attempt == before
    next_month = post(client, aid, path, **{**facts, "repayment_date": "2026-09-01", "request_id": "repay-september"})
    assert next_month.status_code == 200, next_month.text


def test_historical_payment_mirror_voucher_only_repair_remains_legal(client, db):
    aid = account(client, "BANK-PAY-HISTORY", "company")
    b, purchase, _, _ = seed(client, aid, "120.00")
    payment = get_entity_id(
        call(
            client,
            "POST",
            "/payments",
            aid,
            json=dict(
                payment_type="purchase",
                related_entity_type="purchase_order",
                related_entity_id=purchase,
                amount="100",
                withholding_tax_amount=0,
                payment_date="2026-08-04",
                payment_method="company",
                bank_account_id=b,
                idempotency_key="historical-payment",
            ),
        )
    )
    from test_support.journal_bypass import seed_unposted_cash_reversal

    seed_unposted_cash_reversal(db, aid, payment, payment=True)
    db.commit()
    owner = db.get(models.Account, aid)
    lid = db.query(Ledger).filter_by(code=owner.code).one().id
    original = (
        db.query(AccountMove)
        .filter_by(ledger_id=lid, source_type="payment", source_id=payment, is_reversal=False)
        .one()
    )
    before = snapshot(client, db, aid, b)
    assert D(before["bank"]) == 200 and D(before["gl"]) == 100
    repaired = reverse(client, aid, f"/finance/journal/moves/{original.id}")
    assert repaired.status_code == 200, repaired.text
    after = snapshot(client, db, aid, b)
    assert D(after["bank"]) == D(after["gl"]) == 200
    assert before["txs"] == after["txs"]
