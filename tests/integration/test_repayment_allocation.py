"""偿还分配明细：一笔偿还拆多张垫付单、每张可部分（#305）。

核心不变式：分配只改明细归属——不产生凭证、不动 2241 总账、不新建银行流水；
advance.paid_amount_l4 / repayment_status 与 repayment.allocation_status 都由
分配明细活跃行派生；红冲偿还/撤销分配时分配回滚。全部使用虚构数据与测试独立
工作区，不触真实库。
"""
import uuid
from decimal import Decimal

import pytest

import models
from helpers import get_entity_id, make_headers, field
from models_finance import AccountMove
from operation_result import EntityType

H = make_headers(operator="user", account_id=1)
HU = make_headers(operator="user", account_id=1)

UNALLOCATED_URL = "/api/personal-advances/repayments/unallocated"


def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行",
        "account_number": f"6222{uuid.uuid4().hex[:8]}",
    }, headers=H)
    assert response.status_code == 200, response.text
    bank_id = get_entity_id(response.json())
    response = client.post("/api/opening-balances", json={
        "cash_balance": 0, "accounts_receivable": 0, "inventory_value": 0,
        "fixed_assets_original": 0, "accumulated_depreciation": 0,
        "intangible_assets_original": 0, "accumulated_amortization": 0,
        "accounts_payable": 0, "tax_payable": 0, "long_term_borrowings": 0,
        "retained_earnings": 0, "force": False,
        "date": "2026-01-01",
        "bank_balance": str(balance),
        "paid_in_capital": str(balance),
    }, headers=H)
    assert response.status_code == 200, response.text
    return bank_id


def _create_advance(client, amount, name="虚构垫付人", date="2026-03-31"):
    response = client.post("/api/personal-advances", json={
        "advancer_name": name,
        "amount": str(amount),
        "advance_date": date,
        "debit_account_code": "6601",
        "description": f"虚构垫付 {name}",
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _record_outflow(client, bank_id, amount, date="2026-11-06"):
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "outflow",
        "amount": str(amount),
        "transaction_date": date,
        "description": "虚构：公司账户转给垫付人偿还个人垫款，待分配",
    }, headers=HU)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _repayment_id(db, tx_id):
    """按银行流水取待分配偿还记录 ID"""
    return db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
        models.PersonalAdvanceRepayment.is_reversed == False,
    ).one().id


def _allocate(client, repayment_id, rows, expect=200):
    response = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations",
        json={"allocations": [{"advance_id": aid, "amount": str(amount)}
                               for aid, amount in rows]},
        headers=HU)
    if expect == 200:
        assert response.status_code == 200, response.text
    return response


def _err_code(resp):
    body = resp.json()
    return (body.get("entity") or body)["error"]["code"]


def _account_net(db, code_prefix):
    from models_finance import AccountMoveLine, LedgerAccount
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code.startswith(code_prefix)).all()
    return sum(
        (Decimal(str(line.debit_l2 or 0)) - Decimal(str(line.credit_l2 or 0))
         for line, _ in rows),
        Decimal("0"),
    )


def _advance_row(client, advance_id):
    response = client.get(f"/api/personal-advances/{advance_id}", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


def _totals(client):
    response = client.get("/api/personal-advances/totals", headers=H)
    assert response.status_code == 200, response.text
    return response.json()


# ═══════════════════════════════════════════════════════════
# ① 拆分主流程
# ═══════════════════════════════════════════════════════════

def test_split_allocation_updates_each_advance_and_zeroes_pending(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("7000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("5000"), "虚构垫付乙")
    advance_c = _create_advance(client, Decimal("3000"), "虚构垫付丙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    repayment_id = _repayment_id(db, tx_id)

    db.expire_all()
    before_payable = _account_net(db, "2241")
    before_moves = db.query(AccountMove).count()
    before_txs = db.query(models.BankTransaction).count()

    response = _allocate(client, repayment_id,
                         [(advance_a, Decimal("7000")), (advance_b, Decimal("2500")),
                          (advance_c, Decimal("500"))])

    db.expire_all()
    rows = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).all()
    assert sorted((r.advance_id, Decimal(str(r.amount_l1))) for r in rows) == [
        (advance_a, Decimal("7000")), (advance_b, Decimal("2500")), (advance_c, Decimal("500")),
    ], "分配明细逐行落库"
    for row in rows:
        assert row.source_type == EntityType.PERSONAL_ADVANCE_REPAYMENT.value
        assert row.source_id == repayment_id
        assert db.query(models.PersonalAdvanceRepayment).filter(
            models.PersonalAdvanceRepayment.id == row.source_id).first() is not None, \
            "来源引用必须查得回偿还记录原表"

    row_a = _advance_row(client, advance_a)
    row_b = _advance_row(client, advance_b)
    row_c = _advance_row(client, advance_c)
    assert Decimal(str(row_a["paid_amount"])) == Decimal("7000")
    assert row_a["repayment_status"] == "paid"
    assert Decimal(str(row_b["paid_amount"])) == Decimal("2500")
    assert row_b["repayment_status"] == "partial"
    assert Decimal(str(row_c["paid_amount"])) == Decimal("500")
    assert row_c["repayment_status"] == "partial"
    total_paid = sum(Decimal(str(row["paid_amount"]))
                     for row in (row_a, row_b, row_c))
    assert total_paid == Decimal("10000"), "各垫付单已还合计必须等于偿还金额"

    totals = _totals(client)
    assert Decimal(str(totals["pending_repayment_amount"])) == Decimal("0"), \
        "待分配额随分配推进归零"

    repayment = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id).one()
    assert repayment.allocation_status == "allocated"

    assert _account_net(db, "2241") == before_payable, "分配不得动 2241 总账"
    assert db.query(AccountMove).count() == before_moves, "分配不得产生新凭证"
    assert db.query(models.BankTransaction).count() == before_txs, \
        "分配不得新建银行流水"


def test_partial_allocation_decreases_pending_until_allocated(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("12000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    _allocate(client, repayment_id, [(advance_a, Decimal("4000"))])

    totals = _totals(client)
    assert Decimal(str(totals["pending_repayment_amount"])) == Decimal("6000"), \
        "部分分配后待分配额按剩余额递减"
    remaining_list = client.get(UNALLOCATED_URL, headers=H).json()
    assert [row["id"] for row in remaining_list] == [repayment_id], \
        "未分完的偿还仍在待分配清单"
    db.expire_all()
    repayment = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id).one()
    assert repayment.allocation_status == "pending"

    # 同一偿还对同一垫付单只允许一条活跃明细：补分第二档改分给另一张垫付单
    second = _allocate(client, repayment_id, [(advance_a, Decimal("6000"))], expect=None)
    assert second.status_code == 409, second.text
    assert _err_code(second) == "ALLOCATION_DUPLICATE", second.text

    _allocate(client, repayment_id, [(advance_b, Decimal("6000"))])

    db.expire_all()
    assert Decimal(str(_totals(client)["pending_repayment_amount"])) == Decimal("0")
    remaining_list = client.get(UNALLOCATED_URL, headers=H).json()
    assert remaining_list == [], "分完后出待分配清单"
    repayment = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id).one()
    assert repayment.allocation_status == "allocated"
    assert Decimal(str(_advance_row(client, advance_a)["paid_amount"])) == Decimal("4000")
    assert Decimal(str(_advance_row(client, advance_b)["paid_amount"])) == Decimal("6000")


# ═══════════════════════════════════════════════════════════
# ② 显式错误
# ═══════════════════════════════════════════════════════════

def test_allocate_sum_exceeding_repayment_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("12000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    response = _allocate(client, repayment_id,
                         [(advance_a, Decimal("6000")), (advance_b, Decimal("5000"))], expect=None)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "ALLOCATION_EXCEEDS_REPAYMENT", response.text
    db.expire_all()
    assert db.query(models.PersonalAdvanceRepaymentAllocation).count() == 0, \
        "被拒绝的分配不得落任何明细行"


def test_allocate_beyond_remaining_after_partial_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    first = _allocate(client, repayment_id, [(advance_a, Decimal("7000"))])
    assert first.status_code == 200, first.text

    second = _allocate(client, repayment_id, [(advance_a, Decimal("4000"))], expect=None)
    assert second.status_code == 422, second.text
    assert _err_code(second) == "ALLOCATION_EXCEEDS_REPAYMENT", second.text
    assert "3000" in second.text, "错误应给出剩余可分配额"


def test_allocate_over_advance_remaining_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("5000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    response = _allocate(client, repayment_id, [(advance_a, Decimal("7000"))], expect=None)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "ALLOCATION_EXCEEDS_ADVANCE_BALANCE", response.text
    assert "5000" in response.text, "错误应给出该垫付单未还余额"


def test_duplicate_allocation_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    first = _allocate(client, repayment_id, [(advance_a, Decimal("3000"))])
    assert first.status_code == 200, first.text

    second = _allocate(client, repayment_id, [(advance_a, Decimal("3000"))], expect=None)
    assert second.status_code == 409, second.text
    assert _err_code(second) == "ALLOCATION_DUPLICATE", second.text


def test_duplicate_advance_within_one_request_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    response = _allocate(client, repayment_id,
                         [(advance_a, Decimal("2000")), (advance_a, Decimal("3000"))], expect=None)
    assert response.status_code == 409, response.text
    assert _err_code(response) == "ALLOCATION_DUPLICATE", response.text


def test_allocate_reversed_repayment_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    reversed_resp = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    response = _allocate(client, repayment_id, [(advance_a, Decimal("1000"))], expect=None)
    assert response.status_code == 409, response.text
    assert _err_code(response) == "REPAYMENT_ALREADY_REVERSED", response.text


def test_allocate_reversed_advance_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    reversed_resp = client.post(f"/api/personal-advances/{advance_a}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    response = _allocate(client, repayment_id, [(advance_a, Decimal("1000"))], expect=None)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "VALIDATION_ERROR", response.text
    assert "冲红" in response.text, response.text


def test_allocate_missing_repayment_or_advance_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")

    missing_repayment = _allocate(client, 999999, [(advance_a, Decimal("1000"))], expect=None)
    assert missing_repayment.status_code == 404, missing_repayment.text
    assert _err_code(missing_repayment) == "ORDER_NOT_FOUND", missing_repayment.text

    tx_id = _record_outflow(client, bank_id, Decimal("1000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)
    missing_advance = _allocate(client, repayment_id, [(999999, Decimal("1000"))], expect=None)
    assert missing_advance.status_code == 404, missing_advance.text
    assert _err_code(missing_advance) == "ORDER_NOT_FOUND", missing_advance.text


# ═══════════════════════════════════════════════════════════
# ③ 直接偿还路径回归
# ═══════════════════════════════════════════════════════════

def test_direct_repay_writes_one_allocation_and_derives_ledger(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")

    repaid = client.post(f"/api/personal-advances/{advance_a}/repay", json={
        "amount": "5000", "repayment_date": "2026-11-07", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    repayment_id = repaid.json()["data"]["repayment"]["id"]

    db.expire_all()
    rows = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).all()
    assert len(rows) == 1, "直接偿还同轮落一条分配明细"
    assert rows[0].advance_id == advance_a
    assert Decimal(str(rows[0].amount_l1)) == Decimal("5000")

    row = _advance_row(client, advance_a)
    assert Decimal(str(row["paid_amount"])) == Decimal("5000")
    assert row["repayment_status"] == "partial"

    repayment = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id).one()
    assert repayment.allocation_status == "allocated", "直接偿还即全额分配"

    listed = client.get(f"/api/personal-advances/{advance_a}/repayments", headers=H).json()
    assert [row["id"] for row in listed] == [repayment_id], \
        "偿还明细列表按分配明细归属读出直接偿还"

    totals = _totals(client)
    assert Decimal(str(totals["paid_amount"])) == Decimal("5000")
    assert Decimal(str(totals["pending_repayment_amount"])) == Decimal("0"), \
        "直接偿还不进待分配额"

    repaid2 = client.post(f"/api/personal-advances/{advance_a}/repay", json={
        "amount": "7000", "repayment_date": "2026-11-08", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid2.status_code == 200, repaid2.text
    row = _advance_row(client, advance_a)
    assert Decimal(str(row["paid_amount"])) == Decimal("12000")
    assert row["repayment_status"] == "paid"


def test_reverse_direct_repayment_rolls_back_allocation(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    repaid = client.post(f"/api/personal-advances/{advance_a}/repay", json={
        "amount": "5000", "repayment_date": "2026-11-07", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    repayment_id = repaid.json()["data"]["repayment"]["id"]

    reversed_resp = client.post(
        f"/api/personal-advances/{advance_a}/repayments/{repayment_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    db.expire_all()
    allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id).one()
    assert allocation.is_reversed is True, "红冲偿还时分配明细回滚"
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_a).one()
    assert Decimal(str(advance.paid_amount_l4)) == Decimal("0")
    assert advance.repayment_status == "unpaid"

    listed = client.get(f"/api/personal-advances/{advance_a}/repayments", headers=H).json()
    assert listed == [], "回滚后的分配不再把偿还归属到该垫付单"


# ═══════════════════════════════════════════════════════════
# ④ 撤销分配 / 红冲待分配偿还的分配回滚
# ═══════════════════════════════════════════════════════════

def test_reverse_single_allocation_reopens_pending(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("7000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("5000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    created = _allocate(client, repayment_id,
                        [(advance_a, Decimal("7000")), (advance_b, Decimal("3000"))])
    allocations = created.json()["data"]["allocations"]
    allocation_a = next(row["id"] for row in allocations if row["advance_id"] == advance_a)

    reversed_resp = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations/{allocation_a}/reverse",
        headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    db.expire_all()
    row = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.id == allocation_a).one()
    assert row.is_reversed is True, "撤销分配保留审计轨迹，不物理删行"
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_a).one()
    assert Decimal(str(advance.paid_amount_l4)) == Decimal("0")
    assert advance.repayment_status == "unpaid"
    advance_b_row = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_b).one()
    assert Decimal(str(advance_b_row.paid_amount_l4)) == Decimal("3000"), "未撤销的分配不受影响"

    repayment = db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.id == repayment_id).one()
    assert repayment.allocation_status == "pending"
    assert Decimal(str(_totals(client)["pending_repayment_amount"])) == Decimal("7000"), \
        "撤销分配后待分配额回升"

    again = _allocate(client, repayment_id, [(advance_a, Decimal("7000"))])
    assert again.status_code == 200, "回滚后允许重新分配同一垫付单（唯一约束只限活跃行）"
    db.expire_all()
    active_a = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.advance_id == advance_a,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).all()
    assert len(active_a) == 1
    assert Decimal(str(_advance_row(client, advance_a)["paid_amount"])) == Decimal("7000")


def test_reverse_unallocated_repayment_rolls_back_all_allocations(client, db):
    from models_finance import AccountMove
    from operation_result import EntityType as ET
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("7000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("5000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)
    _allocate(client, repayment_id,
              [(advance_a, Decimal("7000")), (advance_b, Decimal("3000"))])

    db.expire_all()
    before_moves = db.query(AccountMove).filter(
        AccountMove.source_type == ET.PERSONAL_ADVANCE_REPAY.value,
        AccountMove.source_id == repayment_id,
    ).count()

    reversed_resp = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    db.expire_all()
    rows = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id).all()
    assert rows and all(row.is_reversed for row in rows), "红冲偿还回滚全部分配明细"
    for advance_id in (advance_a, advance_b):
        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id).one()
        assert Decimal(str(advance.paid_amount_l4)) == Decimal("0")
        assert advance.repayment_status == "unpaid"
    red_moves = db.query(AccountMove).filter(
        AccountMove.source_type == ET.PERSONAL_ADVANCE_REPAY.value,
        AccountMove.source_id == repayment_id,
        AccountMove.is_reversal == True,
    ).count()
    assert red_moves == 1, "红冲只落一张红字偿还凭证，分配回滚不另生凭证"


# ═══════════════════════════════════════════════════════════
# ⑤ 读侧钉子：守卫/推导改读分配明细
# ═══════════════════════════════════════════════════════════

def test_payment_reverse_guard_reads_allocations(client, db):
    """reversal_ops.reverse_single_payment 守卫改读分配明细（#305 读侧）。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    expense = client.post("/api/expenses", json={
        "payment_status": "unpaid", "category": "办公用品",
        "functional_category": "管理费用", "amount": "100.00",
        "expense_date": "2026-06-15", "payment_method": "company",
        "description": "虚构垫付守卫费用",
    }, headers=H)
    assert expense.status_code == 200, expense.text
    expense_id = field(expense.json(), "entity_id")
    payment = client.post("/api/payments", json={
        "withholding_tax_amount": 0, "payment_type": "expense",
        "related_entity_type": "expense", "related_entity_id": expense_id,
        "amount": "40.00", "payment_method": "private_advance",
        "advancer_name": "虚构垫付人甲", "payment_date": "2026-06-15T00:00:00",
        "description": "虚构垫付付款",
    }, headers=H)
    assert payment.status_code == 200, payment.text
    payment_id = field(payment.json(), "entity_id")
    advance_id = field(payment.json(), "data", "personal_advance_id")
    assert advance_id, payment.text

    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "40", "repayment_date": "2026-06-20", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    repayment_id = repaid.json()["data"]["repayment"]["id"]

    blocked = client.post(f"/api/payments/{payment_id}/reverse", headers=HU)
    assert blocked.status_code == 422, blocked.text
    assert "未冲红偿还" in blocked.text, blocked.text

    allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).one()
    rollback = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations/{allocation.id}/reverse",
        headers=HU)
    assert rollback.status_code == 200, rollback.text

    released = client.post(f"/api/payments/{payment_id}/reverse", headers=HU)
    assert released.status_code == 200, \
        "守卫读分配明细：回滚后无活跃分配行，付款红冲放行"
    db.expire_all()
    advance = db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.id == advance_id).one()
    assert advance.is_reversed is True


def test_business_fact_reimbursement_derives_from_allocations(client, db):
    """business_facts.derived_reimbursement 改读分配明细（#305 读侧）。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("7000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("7000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    def _derived():
        response = client.get("/api/business-facts", params={"as_of": "2026-12-31"}, headers=H)
        assert response.status_code == 200, response.text
        body = response.json()
        all_items = body.get("confirmed", []) + body.get("unconfirmed", [])             + body.get("conflicts", [])
        items = [item for item in all_items
                 if item.get("subject_type") == "personal_advance"
                 and item.get("subject_id") == advance_a]
        assert len(items) == 1, response.text
        return items[0]["derived"]

    before = _derived()
    assert before["value"] == "未报销"
    assert Decimal(str(before["paid"])) == Decimal("0")

    _allocate(client, repayment_id, [(advance_a, Decimal("7000"))])
    after = _derived()
    assert Decimal(str(after["paid"])) == Decimal("7000"), \
        "报销推导按分配明细活跃行取已还金额"
    assert after["value"] == "已报销"

    allocation_id = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).one().id
    client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations/{allocation_id}/reverse",
        headers=HU)
    reopened = _derived()
    assert Decimal(str(reopened["paid"])) == Decimal("0"), \
        "分配回滚后报销推导随之回落，差额显式存在不调平"


def test_purchase_cancel_guard_reads_allocations(client, db):
    """personal_advance_link 采购取消守卫改读分配明细（#305 读侧）。"""
    from tests.integration.test_purchase_personal_advance import (
        _intake_company_purchase_with_personal_settlement,
    )
    bank_id = _seed_bank(client, Decimal("5000"))
    order_id, advance_id = _intake_company_purchase_with_personal_settlement(client)
    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "113.00", "repayment_date": "2026-10-05", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    repayment_id = repaid.json()["data"]["repayment"]["id"]

    blocked = client.post(f"/api/purchases/{order_id}/cancel", headers=HU)
    assert blocked.status_code == 422, blocked.text
    assert "偿还" in blocked.text, blocked.text

    allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter(
        models.PersonalAdvanceRepaymentAllocation.repayment_id == repayment_id,
        models.PersonalAdvanceRepaymentAllocation.is_reversed == False,
    ).one()
    rollback = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations/{allocation.id}/reverse",
        headers=HU)
    assert rollback.status_code == 200, rollback.text

    cancelled = client.post(f"/api/purchases/{order_id}/cancel", headers=HU)
    assert cancelled.status_code == 200, \
        "守卫读分配明细：回滚后无活跃分配行，采购取消放行"


def test_month_end_pending_amount_follows_allocation_remainder(client, db):
    """月结待核：待分配偿还金额按剩余待分配额展示，随分配推进递减。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    advance_b = _create_advance(client, Decimal("12000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    def _pending_items():
        from commands.month_end_pending import collect_pending_items
        return collect_pending_items(db, 1, "2026-11", {"state": "not_started"})

    items = [item for item in _pending_items()["items"]
             if item["source_type"] == "personal_advance_repayment"]
    assert len(items) == 1
    assert Decimal(str(items[0]["amount"])) == Decimal("10000")

    _allocate(client, repayment_id, [(advance_a, Decimal("4000"))])
    items = [item for item in _pending_items()["items"]
             if item["source_type"] == "personal_advance_repayment"]
    assert len(items) == 1, "部分分配后仍待核"
    assert Decimal(str(items[0]["amount"])) == Decimal("6000"), \
        "月结待核金额按剩余待分配额展示"

    _allocate(client, repayment_id, [(advance_b, Decimal("6000"))])
    items = [item for item in _pending_items()["items"]
             if item["source_type"] == "personal_advance_repayment"]
    assert items == [], "分完后待核项消失"
