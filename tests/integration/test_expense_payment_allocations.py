"""费用付款分摊：一张付款覆盖多张费用，逐条定向核销与逐张状态重算。"""
import uuid
from decimal import Decimal

from sqlalchemy import func

from helpers import get_entity_id, make_headers
from models import Expense, Payment, PersonalAdvance
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

H = make_headers(operator="user", account_id=1)

RENT_DATES = [
    "2025-12-31", "2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30",
    "2026-05-31", "2026-06-30", "2026-07-31", "2026-08-31", "2026-09-30",
]


def _create_expense(client, amount, expense_date, category="房租"):
    response = client.post("/api/expenses", json={
        "payment_method": 'company', "payment_status": 'unpaid',
        "category": category, "functional_category": "管理费用",
        "amount": amount, "expense_date": expense_date,
        "description": f"虚构分摊费用-{uuid.uuid4().hex[:8]}",
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _create_rent_expenses(client):
    return [_create_expense(client, "1300.00", day) for day in RENT_DATES]


def _seed_bank(client, balance="1000.00"):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构分摊银行", "account_number": "6222600000000099",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0, "fixed_assets_original": 0, "accumulated_depreciation": 0, "intangible_assets_original": 0, "accumulated_amortization": 0, "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0, "retained_earnings": 0, "force": False,
        "date": "2026-01-01", "bank_balance": balance, "paid_in_capital": balance,
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _pay(client, primary_id, amount, allocations=None, **overrides):
    payload = {
        "withholding_tax_amount": 0,
        "payment_type": "expense", "related_entity_type": "expense",
        "related_entity_id": primary_id, "amount": amount,
        "payment_method": "private_advance", "advancer_name": "陈洪亮",
        "payment_date": "2026-09-30", "description": "虚构季度房租个人垫付",
    }
    if allocations is not None:
        payload["expense_allocations"] = allocations
    payload.update(overrides)
    return client.post("/api/payments", json=payload, headers=H)


def _expense(client, expense_id):
    response = client.get("/api/expenses?page=1&page_size=100", headers=H)
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["items"] if row["id"] == expense_id)


def _move_lines(db, source_type, source_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, f"缺少 {source_type} #{source_id} 的凭证"
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return [(line, account) for line, account in rows]


def _lines_on(rows, code):
    return [line for line, account in rows if account.code == code]


def _payable_balance(db):
    debit, credit = db.query(
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
    ).join(LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id).filter(
        LedgerAccount.code == "2202",
    ).one()
    return (Decimal(str(credit)) - Decimal(str(debit))).quantize(Decimal("0.01"))


def _balance_sheet(client, day):
    response = client.get(
        f"/api/financial-reports/balance-sheet?date={day}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _payment_todos(client, as_of="2026-10-24"):
    response = client.get("/api/business-todos", params={"as_of": as_of}, headers=H)
    assert response.status_code == 200, response.text
    return [task for task in response.json()["items"]
            if task["kind"] == "unreconciled"
            and task["source"].get("entity_type") in ("payment", "receipt")]


def _allocations(client, payment_id):
    response = client.get(f"/api/payments/{payment_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()["expense_allocations"]


def _allocation_rows(db, payment_id):
    from models import ExpensePaymentAllocation
    return db.query(ExpensePaymentAllocation).filter(
        ExpensePaymentAllocation.payment_id == payment_id).all()


def test_quarterly_rent_personal_advance_settles_each_month(client, db):
    """10 张 1,300 房租 + 1 笔 13,000 个人垫付分摊：1 付款、10 分摊、10 核销。"""
    expense_ids = _create_rent_expenses(client)
    allocations = [{"expense_id": eid, "amount": "1300.00"} for eid in expense_ids]

    response = _pay(client, expense_ids[0], "13000.00", allocations=allocations)
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())

    returned = _allocations(client, payment_id)
    assert [(row["expense_id"], Decimal(str(row["amount"]))) for row in returned] == [
        (eid, Decimal("1300.00")) for eid in expense_ids]
    assert db.query(AccountMove).filter(
        AccountMove.source_type == "payment",
        AccountMove.source_id == payment_id,
        AccountMove.is_reversal == False,
    ).count() == 1

    for expense_id in expense_ids:
        row = _expense(client, expense_id)
        assert row["payment_status"] == "paid", row
        assert db.get(Expense, expense_id).payment_id == payment_id
        credits = [line for line in _lines_on(_move_lines(db, "expense", expense_id), "2202")
                   if Decimal(str(line.credit_l2 or 0)) > 0]
        assert len(credits) == 1
        assert credits[0].partner_type == "expense"
        assert credits[0].partner_id == expense_id
        assert Decimal(str(credits[0].amount_residual_l2)) == Decimal("0.00")
        assert credits[0].reconciled is True

    payment_rows = _move_lines(db, "payment", payment_id)
    debits = _lines_on(payment_rows, "2202")
    assert sorted((line.partner_type, line.partner_id, Decimal(str(line.debit_l2)))
                  for line in debits) == sorted(
        ("expense", eid, Decimal("1300.00")) for eid in expense_ids)
    assert all(Decimal(str(line.amount_residual_l2)) == Decimal("0.00")
               and line.reconciled for line in debits)
    credits_2241 = [line for line in _lines_on(payment_rows, "2241")
                    if Decimal(str(line.credit_l2 or 0)) > 0]
    assert len(credits_2241) == 1
    assert Decimal(str(credits_2241[0].credit_l2)) == Decimal("13000.00")
    assert credits_2241[0].partner_type == "advancer"

    assert _payable_balance(db) == Decimal("0.00")
    assert len(_allocation_rows(db, payment_id)) == 10
    assert db.query(Payment).count() == 1
    advance = db.query(PersonalAdvance).filter(
        PersonalAdvance.settled_entity_type == "payment",
        PersonalAdvance.settled_entity_id == payment_id,
    ).one()
    assert advance.advancer_name == "陈洪亮"
    assert Decimal(str(advance.amount_l1)) == Decimal("13000.00")
    assert advance.is_reversed is False

    sheet = _balance_sheet(client, "2026-10-24")
    assert Decimal(str(sheet["accounts_payable"])) == Decimal("0.00")
    assert Decimal(str(sheet["other_payable"])) == Decimal("13000.00")
    assert _payment_todos(client) == []


def test_single_expense_private_advance_payment_reconciles_payable(client, db):
    """不传分摊的单张费用个人垫付付款：2202 借贷用同一费用往来键定向核销。"""
    expense_id = _create_expense(client, "1300.00", "2026-09-30")

    response = _pay(client, expense_id, "1300.00")
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())

    credits = [line for line in _lines_on(_move_lines(db, "expense", expense_id), "2202")
               if Decimal(str(line.credit_l2 or 0)) > 0]
    assert len(credits) == 1
    assert (credits[0].partner_type, credits[0].partner_id) == ("expense", expense_id)
    assert credits[0].reconciled is True
    debits = [line for line in _lines_on(_move_lines(db, "payment", payment_id), "2202")
              if Decimal(str(line.debit_l2 or 0)) > 0]
    assert len(debits) == 1
    assert (debits[0].partner_type, debits[0].partner_id) == ("expense", expense_id)
    assert debits[0].reconciled is True
    assert _payable_balance(db) == Decimal("0.00")
    assert _payment_todos(client) == []


def test_rent_expenses_are_payable_before_quarter_payment(client, db):
    """跨期：付款前的应付按各月计提累计，付款日一次结清。"""
    _create_rent_expenses(client)

    first_quarter = _balance_sheet(client, "2026-03-31")
    assert Decimal(str(first_quarter["accounts_payable"])) == Decimal("5200.00")
    assert Decimal(str(first_quarter["other_payable"])) == Decimal("0.00")

    before_payment = _balance_sheet(client, "2026-09-29")
    assert Decimal(str(before_payment["accounts_payable"])) == Decimal("11700.00")


def test_payment_covering_five_expenses_leaves_others_unpaid(client, db):
    """部分分摊：一笔 6,500 只能结清被分摊的 5 张，其余保持未付。"""
    expense_ids = _create_rent_expenses(client)
    allocations = [{"expense_id": eid, "amount": "1300.00"} for eid in expense_ids[:5]]

    response = _pay(client, expense_ids[0], "6500.00", allocations=allocations)
    assert response.status_code == 200, response.text

    for expense_id in expense_ids[:5]:
        assert _expense(client, expense_id)["payment_status"] == "paid"
    for expense_id in expense_ids[5:]:
        assert _expense(client, expense_id)["payment_status"] == "unpaid"
    assert _payable_balance(db) == Decimal("6500.00")


def test_allocation_below_expense_amount_marks_expense_partial(client, db):
    """单张费用只分摊一部分：费用为 partial，剩余应付继续保留。"""
    expense_id = _create_expense(client, "1300.00", "2026-09-30")

    response = _pay(client, expense_id, "500.00",
                    allocations=[{"expense_id": expense_id, "amount": "500.00"}])
    assert response.status_code == 200, response.text

    row = _expense(client, expense_id)
    assert row["payment_status"] == "partial", row
    credits = [line for line in _lines_on(_move_lines(db, "expense", expense_id), "2202")
               if Decimal(str(line.credit_l2 or 0)) > 0]
    assert Decimal(str(credits[0].amount_residual_l2)) == Decimal("800.00")
    assert credits[0].reconciled is False
    assert _payable_balance(db) == Decimal("800.00")

    rest = _pay(client, expense_id, "800.00",
                allocations=[{"expense_id": expense_id, "amount": "800.00"}])
    assert rest.status_code == 200, rest.text
    assert _expense(client, expense_id)["payment_status"] == "paid"
    assert _payable_balance(db) == Decimal("0.00")


def test_allocation_validation_rejects_bad_input(client, db):
    """总额不符、重复费用、超剩余、主费用不在分摊、非费用付款、已冲红费用全部阻断。"""
    first = _create_expense(client, "1300.00", "2026-08-31")
    second = _create_expense(client, "1300.00", "2026-09-30")

    mismatch = _pay(client, first, "999.00",
                    allocations=[{"expense_id": first, "amount": "1300.00"}])
    assert mismatch.status_code == 422, mismatch.text
    assert "分摊" in mismatch.text and "总额" in mismatch.text, mismatch.text

    duplicated = _pay(client, first, "2600.00", allocations=[
        {"expense_id": first, "amount": "1300.00"},
        {"expense_id": first, "amount": "1300.00"},
    ])
    assert duplicated.status_code == 422, duplicated.text
    assert "重复" in duplicated.text, duplicated.text

    over = _pay(client, first, "1300.01",
                allocations=[{"expense_id": first, "amount": "1300.01"}])
    assert over.status_code == 422, over.text
    assert "超过剩余应付" in over.text, over.text

    not_primary = _pay(client, first, "1300.00",
                       allocations=[{"expense_id": second, "amount": "1300.00"}])
    assert not_primary.status_code == 422, not_primary.text
    assert "related_entity_id" in not_primary.text, not_primary.text

    wrong_type = _pay(client, first, "1300.00",
                      allocations=[{"expense_id": first, "amount": "1300.00"}],
                      payment_type="salary")
    assert wrong_type.status_code == 422, wrong_type.text
    assert "费用付款" in wrong_type.text, wrong_type.text

    assert client.post(f"/api/expenses/{second}/reverse", headers=H).status_code == 200
    reversed_expense = _pay(client, second, "1300.00",
                            allocations=[{"expense_id": second, "amount": "1300.00"}])
    assert reversed_expense.status_code == 422, reversed_expense.text
    assert "冲红" in reversed_expense.text, reversed_expense.text

    from models import ExpensePaymentAllocation
    assert db.query(Payment).count() == 0
    assert db.query(ExpensePaymentAllocation).count() == 0


def test_allocation_payment_replay_is_idempotent(client, db):
    """同一分摊付款重试只落一笔；分摊明细与垫付明细不重复。"""
    expense_ids = [_create_expense(client, "1000.00", "2026-09-30") for _ in range(2)]
    allocations = [
        {"expense_id": expense_ids[0], "amount": "600.00"},
        {"expense_id": expense_ids[1], "amount": "400.00"},
    ]

    first = _pay(client, expense_ids[0], "1000.00", allocations=allocations)
    assert first.status_code == 200, first.text
    first_id = get_entity_id(first.json())

    replay = _pay(client, expense_ids[0], "1000.00", allocations=allocations)
    assert replay.status_code == 200, replay.text
    assert get_entity_id(replay.json()) == first_id
    assert replay.json()["_idempotent"] is True
    assert db.query(Payment).count() == 1
    assert len(_allocation_rows(db, first_id)) == 2
    assert db.query(PersonalAdvance).filter(
        PersonalAdvance.settled_entity_type == "payment",
        PersonalAdvance.settled_entity_id == first_id).count() == 1


def test_same_total_different_split_is_a_new_payment(client, db):
    """同日同额但分摊不同不是重复付款，按新付款处理。"""
    expense_ids = [_create_expense(client, "1000.00", "2026-09-30") for _ in range(2)]

    first = _pay(client, expense_ids[0], "1000.00", allocations=[
        {"expense_id": expense_ids[0], "amount": "600.00"},
        {"expense_id": expense_ids[1], "amount": "400.00"},
    ])
    assert first.status_code == 200, first.text

    second = _pay(client, expense_ids[0], "1000.00", allocations=[
        {"expense_id": expense_ids[0], "amount": "400.00"},
        {"expense_id": expense_ids[1], "amount": "600.00"},
    ])
    assert second.status_code == 200, second.text
    assert get_entity_id(second.json()) != get_entity_id(first.json())
    assert db.query(Payment).count() == 2

    for expense_id in expense_ids:
        assert _expense(client, expense_id)["payment_status"] == "paid"
    assert _payable_balance(db) == Decimal("0.00")


def test_same_idempotency_key_with_different_split_is_rejected(client, db):
    """显式幂等键不能重放另一组分摊。"""
    expense_ids = [_create_expense(client, "1000.00", "2026-09-30") for _ in range(2)]

    first = _pay(client, expense_ids[0], "1000.00", idempotency_key="fictitious-rent-split",
                 allocations=[
                     {"expense_id": expense_ids[0], "amount": "600.00"},
                     {"expense_id": expense_ids[1], "amount": "400.00"},
                 ])
    assert first.status_code == 200, first.text

    conflict = _pay(client, expense_ids[0], "1000.00", idempotency_key="fictitious-rent-split",
                    allocations=[
                        {"expense_id": expense_ids[0], "amount": "400.00"},
                        {"expense_id": expense_ids[1], "amount": "600.00"},
                    ])
    assert conflict.status_code == 409, conflict.text
    assert "已被另一笔付款使用" in conflict.text, conflict.text
    assert db.query(Payment).count() == 1


def test_company_payment_can_allocate_multiple_expenses(client, db):
    """公司银行付款同样支持分摊：一笔付款结清多张费用并走银行流水。"""
    bank_id = _seed_bank(client, "5000.00")
    expense_ids = [_create_expense(client, "1000.00", "2026-09-30") for _ in range(2)]

    response = _pay(client, expense_ids[0], "2000.00", payment_method="company",
                    advancer_name=None, bank_account_id=bank_id,
                    allocations=[{"expense_id": eid, "amount": "1000.00"}
                                 for eid in expense_ids])
    assert response.status_code == 200, response.text
    payment_id = get_entity_id(response.json())

    payment = db.get(Payment, payment_id)
    assert payment.bank_transaction_id is not None
    credits = [line for line in _lines_on(_move_lines(db, "payment", payment_id), "1002")
               if Decimal(str(line.credit_l2 or 0)) > 0]
    assert len(credits) == 1
    assert Decimal(str(credits[0].credit_l2)) == Decimal("2000.00")
    for expense_id in expense_ids:
        assert _expense(client, expense_id)["payment_status"] == "paid"
    assert _payable_balance(db) == Decimal("0.00")


def test_reversing_expense_with_active_allocation_is_blocked(client, db):
    """费用已被分摊付款核销时不能先冲费用，必须先冲红付款。"""
    expense_id = _create_expense(client, "1300.00", "2026-09-30")
    payment = _pay(client, expense_id, "500.00",
                   allocations=[{"expense_id": expense_id, "amount": "500.00"}])
    assert payment.status_code == 200, payment.text
    payment_id = get_entity_id(payment.json())

    blocked = client.post(f"/api/expenses/{expense_id}/reverse", headers=H)
    assert blocked.status_code == 422, blocked.text
    assert "分摊付款" in blocked.text, blocked.text

    assert client.post(f"/api/payments/{payment_id}/reverse", headers=H).status_code == 200
    allowed = client.post(f"/api/expenses/{expense_id}/reverse", headers=H)
    assert allowed.status_code == 200, allowed.text


def test_reversing_allocated_payment_reopens_every_expense(client, db):
    """冲红分摊付款：逐张恢复未付、2202 恢复应付、2241 负债清零并保留镜像分摊。"""
    expense_ids = _create_rent_expenses(client)
    allocations = [{"expense_id": eid, "amount": "1300.00"} for eid in expense_ids]
    created = _pay(client, expense_ids[0], "13000.00", allocations=allocations)
    assert created.status_code == 200, created.text
    payment_id = get_entity_id(created.json())

    reversed_response = client.post(f"/api/payments/{payment_id}/reverse", headers=H)
    assert reversed_response.status_code == 200, reversed_response.text

    for expense_id in expense_ids:
        row = _expense(client, expense_id)
        assert row["payment_status"] == "unpaid", row
        assert db.get(Expense, expense_id).payment_id is None
        credits = [line for line in _lines_on(_move_lines(db, "expense", expense_id), "2202")
                   if Decimal(str(line.credit_l2 or 0)) > 0]
        assert Decimal(str(credits[0].amount_residual_l2)) == Decimal("1300.00")
        assert credits[0].reconciled is False

    assert _payable_balance(db) == Decimal("13000.00")
    sheet = _balance_sheet(client, "2026-10-24")
    assert Decimal(str(sheet["accounts_payable"])) == Decimal("13000.00")
    assert Decimal(str(sheet["other_payable"])) == Decimal("0.00")

    advance = db.query(PersonalAdvance).filter(
        PersonalAdvance.settled_entity_type == "payment",
        PersonalAdvance.settled_entity_id == payment_id,
    ).one()
    assert advance.is_reversed is True

    reversal_payment = db.query(Payment).filter(
        Payment.account_id == 1,
        Payment.amount_l1 < 0,
        Payment.description == f"冲销付款 #{payment_id}",
    ).one()
    mirror = _allocation_rows(db, reversal_payment.id)
    assert len(mirror) == 10
    assert all(Decimal(str(row.amount_l1)) == Decimal("-1300.00") for row in mirror)

    paid_again = _pay(client, expense_ids[0], "13000.00", allocations=allocations)
    assert paid_again.status_code == 200, paid_again.text
    for expense_id in expense_ids:
        assert _expense(client, expense_id)["payment_status"] == "paid"
    assert _payable_balance(db) == Decimal("0.00")
