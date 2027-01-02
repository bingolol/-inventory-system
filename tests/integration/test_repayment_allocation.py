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
from tests.integration.test_unallocated_repayment import _repayment_business_snapshot
from tests.integration.test_cash_entry_parity import authenticated_cash_mcp, _set_account  # noqa: F401
from tests.integration.test_mcp_protocol_layer import _call, _payload
from tests.integration.test_mcp_device_pairing import safe_fake_vault  # noqa: F401

H = make_headers(operator="user", account_id=1)
HU = make_headers(operator="user", account_id=1)

UNALLOCATED_URL = "/api/personal-advances/repayments/unallocated"


def _seed_bank(client, balance, *, headers=H, explicit_bank_items=False):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行",
        "account_number": f"6222{uuid.uuid4().hex[:8]}",
    }, headers=headers)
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
        **({"bank_items": [{"bank_account_id": bank_id, "amount": str(balance)}]}
           if explicit_bank_items else {}),
    }, headers=headers)
    assert response.status_code == 200, response.text
    return bank_id


def _create_advance(client, amount, name="虚构垫付人", date="2026-03-31", *, headers=H):
    response = client.post("/api/personal-advances", json={
        "advancer_name": name,
        "amount": str(amount),
        "advance_date": date,
        "debit_account_code": "6601",
        "description": f"虚构垫付 {name}",
    }, headers=headers)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _record_outflow(client, bank_id, amount, date="2026-11-06", *, headers=HU):
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "outflow",
        "amount": str(amount),
        "transaction_date": date,
        "description": "虚构：公司账户转给垫付人偿还个人垫款，待分配",
    }, headers=headers)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _repayment_id(db, tx_id):
    """按银行流水取待分配偿还记录 ID"""
    return db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
        models.PersonalAdvanceRepayment.is_reversed == False,
    ).one().id


def _allocate(client, repayment_id, rows, expect=200, *, headers=HU):
    response = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/allocations",
        json={"allocations": [{"advance_id": aid, "amount": str(amount)}
                               for aid, amount in rows]},
        headers=headers)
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

    before = _repayment_business_snapshot(db)
    second = _allocate(client, repayment_id, [(advance_a, Decimal("3000"))], expect=None)
    assert second.status_code == 409, second.text
    assert _err_code(second) == "ALLOCATION_DUPLICATE", second.text
    error = second.json()["error"]
    assert error["data"]["reason_code"] == "active_existing"
    assert error["data"]["advance_no"] == _advance_row(client, advance_a)["advance_no"]
    assert "已有" in error["message"] and _repayment_business_snapshot(db) == before


def test_duplicate_advance_within_one_request_rejected(client, db, authenticated_cash_mcp):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    before = _repayment_business_snapshot(db)
    response = _allocate(client, repayment_id,
                         [(advance_a, Decimal("2000")), (advance_a, Decimal("3000"))], expect=None)
    assert response.status_code == 409, response.text
    assert _err_code(response) == "ALLOCATION_DUPLICATE", response.text
    error = response.json()["error"]
    assert error["data"]["reason_code"] == "within_request"
    assert error["data"]["advance_no"] == _advance_row(client, advance_a)["advance_no"]
    assert "重复填写" in error["message"] and "已有" not in error["message"]
    assert _repayment_business_snapshot(db) == before
    assert not db.query(models.PersonalAdvanceRepaymentAllocation).count()
    # 真正SDK tools/call同一请求，不冒充MCP预演成功；协议层亦复用原领域拒绝码。
    _set_account()
    protocol = _call("allocate_repayment", {"repayment_id": repayment_id,
        "allocations": [{"advance_id": advance_a, "amount": "2000.00"},
                        {"advance_id": advance_a, "amount": "3000.00"}]})
    body = _payload(protocol)
    assert protocol.isError and body["error"]["code"] == "ALLOCATION_DUPLICATE", body
    assert body["error"]["data"]["reason_code"] == "within_request"
    assert body["error"]["data"]["advance_no"] == error["data"]["advance_no"]
    assert _repayment_business_snapshot(db) == before
    # 正确合并后的真实同一偿还分配仍可完成，原5000金额不变。
    accepted = _allocate(client, repayment_id, [(advance_a, Decimal("5000"))])
    assert accepted.status_code == 200, accepted.text
    assert Decimal(str(_advance_row(client, advance_a)["paid_amount"])) == Decimal("5000")


def test_allocate_reversed_repayment_rejected(client, db, authenticated_cash_mcp):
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
    _set_account()
    _preview_and_execute_reject(client, db, _allocation_payload(repayment_id, (advance_a, 1000)),
                                "REPAYMENT_ALREADY_REVERSED", 409)


def test_allocate_reversed_advance_rejected(client, db, authenticated_cash_mcp):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    repayment_id = _repayment_id(db, tx_id)

    reversed_resp = client.post(f"/api/personal-advances/{advance_a}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    assert _advance_row(client, advance_a)["is_reversed"] is True
    before = _repayment_business_snapshot(db)
    response = _allocate(client, repayment_id, [(advance_a, Decimal("1000"))], expect=None)
    assert response.status_code == 422, response.text
    assert _err_code(response) == "VALIDATION_ERROR", response.text
    assert "冲红" in response.text, response.text
    assert _repayment_business_snapshot(db) == before
    _set_account()
    _preview_and_execute_reject(client, db, _allocation_payload(repayment_id, (advance_a, 1000)),
                                "VALIDATION_ERROR", 422)
    # 目标垫付原日期晚于已实际偿还同样拒绝，不得猜日期或改写原款。
    future_id = _create_advance(client, Decimal("1200"), "虚构较晚垫付", date="2026-11-07")
    before = _repayment_business_snapshot(db)
    too_late = _allocate(client, repayment_id, [(future_id, Decimal("1000"))], expect=None)
    assert too_late.status_code == 422 and _err_code(too_late) == "VALIDATION_ERROR", too_late.text
    assert "晚于" in too_late.text and _repayment_business_snapshot(db) == before
    _preview_and_execute_reject(client, db, _allocation_payload(repayment_id, (future_id, 1000)),
                                "VALIDATION_ERROR", 422)
    # 历史原状态缺证不等于未红冲；不能把 NULL 当成正常有效垫付。
    legacy_id = _create_advance(client, Decimal("1200"), "虚构历史状态待核")
    db.expire_all()
    legacy = db.get(models.PersonalAdvance, legacy_id)
    db.load_history((legacy, {"is_reversed": None}))
    assert db.get(models.PersonalAdvance, legacy_id).is_reversed is None
    before = _repayment_business_snapshot(db)
    unknown = _allocate(client, repayment_id, [(legacy_id, Decimal("1000"))], expect=None)
    assert unknown.status_code == 409 and _err_code(unknown) == "DATA_INTEGRITY_ERROR", unknown.text
    assert _repayment_business_snapshot(db) == before
    _preview_and_execute_reject(client, db, _allocation_payload(repayment_id, (legacy_id, 1000)),
                                "DATA_INTEGRITY_ERROR", 409)


def test_allocate_missing_repayment_or_advance_rejected(client, db):
    from factories import ensure_default_account
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_a = _create_advance(client, Decimal("12000"), "虚构垫付甲")
    before = _repayment_business_snapshot(db)
    missing_repayment = _allocate(client, 999999, [(advance_a, Decimal("1000"))], expect=None)
    assert missing_repayment.status_code == 404, missing_repayment.text
    assert _err_code(missing_repayment) == "ORDER_NOT_FOUND", missing_repayment.text
    assert _repayment_business_snapshot(db) == before

    tx_id = _record_outflow(client, bank_id, Decimal("1000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    repayment_id = _repayment_id(db, tx_id)
    before = _repayment_business_snapshot(db)
    missing_advance = _allocate(client, repayment_id, [(999999, Decimal("1000"))], expect=None)
    assert missing_advance.status_code == 404, missing_advance.text
    assert _err_code(missing_advance) == "ORDER_NOT_FOUND", missing_advance.text
    assert _repayment_business_snapshot(db) == before

    # Genuine other-ledger facts, not invented IDs: wrong selected-book IDs must
    # be indistinguishable from absent records and must never write either book.
    other = ensure_default_account(db, account_id=2, name="虚构独立偿还账", code="allocation-other")
    h2 = make_headers(account_id=other.id)
    foreign_bank = _seed_bank(client, Decimal("5000"), headers=h2)
    foreign_advance = _create_advance(client, Decimal("2000"), "虚构外账垫付", headers=h2)
    foreign_tx = _record_outflow(client, foreign_bank, Decimal("1000"), headers=h2)
    foreign_created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": foreign_tx}, headers=h2)
    assert foreign_created.status_code == 200, foreign_created.text
    db.expire_all()
    foreign_repayment = _repayment_id(db, foreign_tx)
    assert foreign_repayment != repayment_id and foreign_advance != advance_a
    before = _repayment_business_snapshot(db)
    for response in (_allocate(client, foreign_repayment, [(advance_a, Decimal("1000"))], expect=None),
                     _allocate(client, repayment_id, [(foreign_advance, Decimal("1000"))], expect=None)):
        assert response.status_code == 404 and _err_code(response) == "ORDER_NOT_FOUND", response.text
        assert "虚构外账垫付" not in response.text
    assert _repayment_business_snapshot(db) == before
    accepted = _allocate(client, foreign_repayment, [(foreign_advance, Decimal("1000"))], headers=h2)
    assert accepted.status_code == 200, accepted.text
    db.expire_all()
    assert db.get(models.PersonalAdvance, foreign_advance).paid_amount_l4 == Decimal("1000")
    assert db.get(models.PersonalAdvance, advance_a).paid_amount_l4 == 0

    # Persisted damaged bank-source link is not a user typo/404; old physical
    # source points outside this account, so it must still fail integrity protection.
    unlinked_foreign = _record_outflow(client, foreign_bank, Decimal("7"), headers=h2)
    db.expire_all()
    own = db.get(models.PersonalAdvanceRepayment, repayment_id)
    db.load_history((own, {"bank_transaction_id": unlinked_foreign}))
    before = _repayment_business_snapshot(db)
    damaged = _allocate(client, repayment_id, [(advance_a, Decimal("1000"))], expect=None)
    assert damaged.status_code == 409 and _err_code(damaged) == "DATA_INTEGRITY_ERROR", damaged.text
    assert _repayment_business_snapshot(db) == before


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
    history = client.get(f"/api/personal-advances/repayments/{repayment_id}/allocations", headers=H)
    assert history.status_code == 200, history.text
    assert len(history.json()) == len(rows)
    assert all(row["is_reversed"] and row["warnings"] == [] for row in history.json()), \
        "已完整冲销的原偿还仍可追溯，不继续提示当前收款归属风险"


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


# MCP read-only preflight: inspect actual SQL in the service, not just the final DB snapshot.
def _preview_call_no_dml(payload, db):
    import re
    from sqlalchemy import event
    from database import get_engine
    from ledger_authority import current_ledger_authority
    engine = get_engine()
    mutations = []
    non_readonly_business_reads = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if re.match(r"\s*(?:select|with)\b", statement, re.I) and re.search(
            r"\b(?:personal_advances|personal_advance_repayments|personal_advance_repayment_allocations|bank_transactions|account_moves|account_move_lines)\b",
            statement, re.I,
        ):
            authority = current_ledger_authority()
            if authority is None or not authority.read_only:
                non_readonly_business_reads.append(statement)
        if re.match(r"\s*(?:insert|update|delete|replace|create|drop|alter|truncate|begin\s+immediate)\b", statement, re.I) or (
            statement.lstrip().lower().startswith("with") and re.search(r"\b(?:insert|update|delete|replace)\b", statement, re.I)):
            mutations.append(statement)

    before = _repayment_business_snapshot(db)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = _call("allocate_repayment", {**payload, "dry_run": True})
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert not mutations, mutations
    assert not non_readonly_business_reads, non_readonly_business_reads
    assert _repayment_business_snapshot(db) == before
    body = _payload(result)
    assert body.get("status") != "pending_confirmation" and "confirm_token" not in body
    return result, body


def _preview_seed(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    a = _create_advance(client, Decimal("7000"), "预演垫付甲")
    b = _create_advance(client, Decimal("5000"), "预演垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    rid = _repayment_id(db, tx_id)
    move = db.query(AccountMove).filter_by(source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
        source_id=rid, state="posted", is_reversal=False).one()
    return bank_id, a, b, tx_id, rid, move.id


def _allocation_payload(rid, *rows):
    return {"repayment_id": rid, "allocations": [{"advance_id": a, "amount": str(amount)} for a, amount in rows]}


def _preview_and_execute_reject(client, db, payload, code, status):
    preview, pre = _preview_call_no_dml(payload, db)
    assert preview.isError and pre["error"]["code"] == code, pre
    before = _repayment_business_snapshot(db)
    formal = _call("allocate_repayment", payload)
    body = _payload(formal)
    assert formal.isError and body["error"]["code"] == code, body
    response = client.post(f"/api/personal-advances/repayments/{payload['repayment_id']}/allocations",
                           json={"allocations": payload["allocations"]}, headers=HU)
    assert response.status_code == status and _err_code(response) == code, response.text
    assert _repayment_business_snapshot(db) == before
    return pre["error"], body["error"]


def test_unanchored_recipient_advisory_never_changes_allocation_or_month_close(client, db, authenticated_cash_mcp):
    """Warnings follow the original source, not free text or completed assignment."""
    bank = _seed_bank(client, Decimal("50000"), explicit_bank_items=True)
    a = _create_advance(client, Decimal("7000"), "合成垫付甲")
    b = _create_advance(client, Decimal("8000"), "合成垫付乙")
    tx = _record_outflow(client, bank, Decimal("10000"))
    _set_account()

    before = _repayment_business_snapshot(db)
    creation_preview = _call("create_unallocated_repayment", {
        "bank_transaction_id": tx, "description": "收款人已确认（仅备注，非身份证据）", "dry_run": True})
    preview_body = _payload(creation_preview)
    assert not creation_preview.isError and preview_body["dry_run"], preview_body
    warnings = preview_body["warnings"]
    assert len(warnings) == 1
    assert all(word in warnings[0] for word in ("实际收款人", "代收授权", "未经系统核验", "人工核对", "不限制分配"))
    assert _repayment_business_snapshot(db) == before

    created = client.post(UNALLOCATED_URL, headers=HU, json={
        "bank_transaction_id": tx, "description": "收款人已确认（仅备注，非身份证据）"})
    assert created.status_code == 200, created.text
    repayment = created.json()["data"]["repayment"]
    rid = repayment["id"]
    assert repayment["advance_id"] is None and repayment["warnings"] == warnings
    before = _repayment_business_snapshot(db)
    replay = _call("create_unallocated_repayment", {"bank_transaction_id": tx})
    body = _payload(replay)
    assert not replay.isError and body["ok"], body
    assert body["result"]["data"]["repayment"]["id"] == rid and body["warnings"] == warnings
    assert _repayment_business_snapshot(db) == before

    def pending_risk(expected):
        http = client.get(UNALLOCATED_URL, headers=H)
        assert http.status_code == 200, http.text
        mcp = _call("list_unallocated_repayments", {})
        body = _payload(mcp)
        assert not mcp.isError and body["ok"], body
        rows = [row for row in http.json() if row["id"] == rid]
        remote_rows = [row for row in body["repayments"] if row["id"] == rid]
        if expected:
            assert len(rows) == len(remote_rows) == 1
            assert rows[0]["warnings"] == remote_rows[0]["warnings"] == warnings
            assert Decimal(str(remote_rows[0]["unallocated_amount"])) == expected
        else:
            assert rows == remote_rows == []
        assert Decimal(str(_totals(client)["pending_repayment_amount"])) == expected

    def month_preview(expected):
        before_read = _repayment_business_snapshot(db)
        response = client.get("/api/finance/month-close/preview?period=2026-11", headers=H)
        assert response.status_code == 200, response.text
        result = response.json()
        relevant = [row for row in result["pending_items"]["items"]
                    if row["source_type"] == "personal_advance_repayment"]
        if expected:
            assert len(relevant) == 1 and relevant[0]["detail"]["repayment_id"] == rid
            assert Decimal(str(relevant[0]["amount"])) == expected
        else:
            assert relevant == [], "提示不能延长既有待分配月结状态"
        assert _repayment_business_snapshot(db) == before_read
        return result["can_close"], result["blockers"]

    pending_risk(Decimal("10000"))
    gate = month_preview(Decimal("10000"))
    before_payable = _account_net(db, "2241")
    before = _repayment_business_snapshot(db)
    payload = _allocation_payload(rid, (a, 4000))
    result, plan = _preview_call_no_dml(payload, db)
    assert not result.isError and plan["warnings"] == warnings
    assert Decimal(str(plan["unallocated_after"])) == Decimal("6000")
    first = _allocate(client, rid, [(a, 4000)])
    assert first.json()["data"]["warnings"] == warnings
    pending_risk(Decimal("6000"))
    assert month_preview(Decimal("6000")) == gate
    payload = _allocation_payload(rid, (b, 6000))
    result, plan = _preview_call_no_dml(payload, db)
    assert not result.isError and plan["warnings"] == warnings
    formal = _call("allocate_repayment", payload)
    body = _payload(formal)
    assert not formal.isError and body["ok"] and body["warnings"] == warnings, body
    assert body["result"]["data"]["warnings"] == warnings
    pending_risk(Decimal("0"))
    assert month_preview(Decimal("0")) == gate
    assert _account_net(db, "2241") == before_payable
    # Original bank/GL/reconciliation/balance rows are byte-for-byte unchanged.
    assert _repayment_business_snapshot(db)[3:] == before[3:]
    assert Decimal(str(_advance_row(client, a)["paid_amount"])) == 4000
    assert Decimal(str(_advance_row(client, b)["paid_amount"])) == 6000
    assert db.get(models.PersonalAdvanceRepayment, rid).advance_id is None
    assert db.get(models.PersonalAdvanceRepayment, rid).allocation_status == "allocated"
    for aid in (a, b):
        history = client.get(f"/api/personal-advances/{aid}/repayments", headers=H)
        assert history.status_code == 200, history.text
        assert next(row for row in history.json() if row["id"] == rid)["warnings"] == warnings
    allocation_history = client.get(f"/api/personal-advances/repayments/{rid}/allocations", headers=H)
    assert allocation_history.status_code == 200, allocation_history.text
    assert sorted((row["advance_id"], Decimal(str(row["amount"]))) for row in allocation_history.json()) == [
        (a, Decimal(4000)), (b, Decimal(6000))]
    assert all(row["warnings"] == warnings for row in allocation_history.json())

    # Existing reversal changes only assignment; the warning is not an extra gate.
    allocation_id = next(row["id"] for row in allocation_history.json() if row["advance_id"] == a)
    undo = client.post(f"/api/personal-advances/repayments/{rid}/allocations/{allocation_id}/reverse", headers=HU)
    assert undo.status_code == 200, undo.text
    assert undo.json()["data"]["allocation"]["warnings"] == warnings
    pending_risk(Decimal("4000"))
    assert month_preview(Decimal("4000")) == gate
    assert _repayment_business_snapshot(db)[3:] == before[3:]


def test_mcp_allocation_preview_matches_real_sources_and_leaves_no_write(client, db, authenticated_cash_mcp):
    from services.accounting_periods import get_ledger
    bank_id, a, b, tx_id, rid, voucher_id = _preview_seed(client, db)
    _set_account()
    payload = _allocation_payload(rid, (a, 3000), (b, 2000))
    result, preview = _preview_call_no_dml(payload, db)
    assert not result.isError and preview["ok"] and preview["dry_run"], preview
    assert preview["preview_scope"] == "validated_plan"
    assert preview["repayment_id"] == rid and preview["bank_transaction_id"] == tx_id
    assert preview["voucher_id"] == voucher_id and preview["repayment_date"] == "2026-11-06"
    assert preview["account_id"] == 1 and preview["gl_ledger_id"] == get_ledger(db, 1).id
    assert Decimal(str(preview["unallocated_before"])) == Decimal("10000")
    assert Decimal(str(preview["requested_total"])) == Decimal("5000")
    assert Decimal(str(preview["unallocated_after"])) == Decimal("5000")
    assert preview["allocations_count"] == 2
    expected = {a: (3000, 7000, 4000), b: (2000, 5000, 3000)}
    for line in preview["allocations"]:
        aid = line["advance_id"]
        assert line["advance_date"] == "2026-03-31"
        assert line["advance_no"] == _advance_row(client, aid)["advance_no"]
        assert tuple(Decimal(str(line[key])) for key in ("amount", "remaining_before", "remaining_after")) == expected[aid]
    original_voucher_count = db.query(AccountMove).count()
    original_tx_count = db.query(models.BankTransaction).count()
    formal = _call("allocate_repayment", payload)
    body = _payload(formal)
    assert not formal.isError and body["ok"] and body.get("status") != "pending_confirmation", body
    data = body["result"]["data"]
    assert data["repayment_id"] == rid and Decimal(str(data["unallocated_amount"])) == Decimal("5000")
    assert {row["advance_id"]: Decimal(str(row["amount"])) for row in data["allocations"]} == {a: Decimal(3000), b: Decimal(2000)}
    db.expire_all()
    assert db.query(AccountMove).count() == original_voucher_count and db.query(models.BankTransaction).count() == original_tx_count
    assert db.get(models.PersonalAdvanceRepayment, rid).bank_transaction_id == tx_id
    assert db.get(AccountMove, voucher_id).source_id == rid
    assert db.get(models.BankAccount, bank_id).balance_l4 == Decimal("40000")
    assert Decimal(str(_advance_row(client, a)["paid_amount"])) == Decimal(3000)
    assert Decimal(str(_advance_row(client, b)["paid_amount"])) == Decimal(2000)
    _preview_and_execute_reject(client, db, payload, "ALLOCATION_DUPLICATE", 409)


def test_mcp_allocation_preview_rejects_actual_invalid_amounts_scope_and_source(client, db, authenticated_cash_mcp):
    from factories import ensure_default_account
    _, a, b, _tx, rid, _mid = _preview_seed(client, db)
    _set_account()
    for payload, code, status in (
        (_allocation_payload(rid, (a, 6000), (b, 5000)), "ALLOCATION_EXCEEDS_REPAYMENT", 422),
        (_allocation_payload(rid, (a, 8000)), "ALLOCATION_EXCEEDS_ADVANCE_BALANCE", 422),
        (_allocation_payload(rid, (a, 1000), (a, 1000)), "ALLOCATION_DUPLICATE", 409),
        (_allocation_payload(999999, (a, 1000)), "ORDER_NOT_FOUND", 404),
        (_allocation_payload(rid, (999999, 1000)), "ORDER_NOT_FOUND", 404),
    ):
        before, formal = _preview_and_execute_reject(client, db, payload, code, status)
        assert before["data"] == formal["data"]
    # Genuine second account and advance / bank outflow, not invented IDs.
    other = ensure_default_account(db, account_id=2, name="预演对照外账", code="allocation-preview-other")
    h2 = make_headers(account_id=other.id)
    foreign_bank = _seed_bank(client, Decimal("5000"), headers=h2)
    foreign_advance = _create_advance(client, Decimal("2000"), "外账预演人", headers=h2)
    foreign_tx = _record_outflow(client, foreign_bank, Decimal("1000"), headers=h2)
    returned = client.post(UNALLOCATED_URL, json={"bank_transaction_id": foreign_tx}, headers=h2)
    assert returned.status_code == 200, returned.text
    db.expire_all()
    foreign_rid = _repayment_id(db, foreign_tx)
    unlinked = _record_outflow(client, foreign_bank, Decimal("7"), headers=h2)
    _preview_and_execute_reject(client, db, _allocation_payload(rid, (foreign_advance, 1000)), "ORDER_NOT_FOUND", 404)
    _preview_and_execute_reject(client, db, _allocation_payload(foreign_rid, (a, 1000)), "ORDER_NOT_FOUND", 404)
    # Historically corrupted persisted source is not an input typo.
    db.expire_all()
    db.load_history((db.get(models.PersonalAdvanceRepayment, rid), {"bank_transaction_id": unlinked}))
    _preview_and_execute_reject(client, db, _allocation_payload(rid, (a, 1000)), "DATA_INTEGRITY_ERROR", 409)


@pytest.mark.parametrize("closed_month", ["2026-03", "2026-11"])
def test_mcp_allocation_preview_rejects_either_real_period_closed(client, db, authenticated_cash_mcp, closed_month):
    from tests.integration.test_month_end_shared_check_485 import _post_close
    _, a, _, _, rid, _ = _preview_seed(client, db)
    db.rollback()
    closed = _post_close(client, period=closed_month)
    assert closed.status_code == 200 and closed.json()["status"] == "ok", closed.text
    _set_account()
    pre, formal = _preview_and_execute_reject(client, db, _allocation_payload(rid, (a, 1000)), "PERIOD_CLOSED", 409)
    assert pre["data"]["period"] == formal["data"]["period"] == closed_month


def test_mcp_allocation_preview_cannot_claim_write_intent_from_read_pairing(client, db, monkeypatch, safe_fake_vault):
    from collections import defaultdict
    from routers import auth
    from tests.integration.test_mcp_device_pairing import _login, _pending, _approve, _select
    _, a, _, _, rid, _ = _preview_seed(client, db)
    monkeypatch.setattr(auth, "_login_attempts", defaultdict(list))
    owner = _login(client)
    book = next(row for row in client.get("/api/accounts", headers=H).json() if row["id"] == 1)
    pair = _pending(client, book, owner, mode="read")
    assert _approve(client, book, owner, pair).status_code == 200
    _select(monkeypatch, pair)
    payload = _allocation_payload(rid, (a, 1000))
    preview, body = _preview_call_no_dml(payload, db)
    assert preview.isError and body["error"]["code"] == "ACCOUNT_ACCESS_DENIED", body
    assert body["error"]["data"]["reason_code"] == "mcp_read_only"
    before = _repayment_business_snapshot(db)
    formal = _call("allocate_repayment", payload)
    result = _payload(formal)
    assert formal.isError and result["error"]["code"] == "ACCOUNT_ACCESS_DENIED", result
    assert result["error"]["data"]["reason_code"] == "mcp_read_only"
    assert _repayment_business_snapshot(db) == before


def _seed_unassigned_direct_origin(client, db):
    """Use the real direct repayment and actual reversal of its assignment."""
    bank = _seed_bank(client, Decimal("50000"), explicit_bank_items=True)
    original = _create_advance(client, Decimal("12000"), "合成直付原垫付人")
    other_person = _create_advance(client, Decimal("12000"), "另一合成垫付人")
    same_name = _create_advance(client, Decimal("12000"), "合成直付原垫付人")
    payment = client.post(f"/api/personal-advances/{original}/repay", json={
        "amount": "5000", "repayment_date": "2026-11-07", "bank_account_id": bank,
        "request_id": "direct-origin-actual-repayment",
    }, headers=HU)
    assert payment.status_code == 200, payment.text
    rid = payment.json()["data"]["repayment"]["id"]
    db.expire_all()
    row = db.get(models.PersonalAdvanceRepayment, rid)
    assert row.advance_id == original and row.amount_l1 == Decimal("5000")
    bank_transaction_id = row.bank_transaction_id
    actual_tx = db.get(models.BankTransaction, bank_transaction_id)
    assert (actual_tx.source_type, actual_tx.source_id) == (EntityType.PERSONAL_ADVANCE_REPAYMENT.value, rid)
    move = db.query(AccountMove).filter_by(source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
        source_id=rid, state="posted", is_reversal=False).one()
    voucher_id = move.id
    allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter_by(
        repayment_id=rid, advance_id=original, is_reversed=False).one()
    allocation_id = allocation.id
    assert allocation.amount_l1 == Decimal("5000")
    reversed_assignment = client.post(
        f"/api/personal-advances/repayments/{rid}/allocations/{allocation_id}/reverse", headers=HU)
    assert reversed_assignment.status_code == 200, reversed_assignment.text
    db.expire_all()
    assert db.get(models.PersonalAdvanceRepaymentAllocation, allocation_id).is_reversed
    assert db.get(models.PersonalAdvanceRepayment, rid).advance_id == original
    assert db.get(models.PersonalAdvanceRepayment, rid).allocation_status == "pending"
    assert Decimal(str(_advance_row(client, original)["paid_amount"])) == 0
    return bank, original, other_person, same_name, rid, allocation_id, bank_transaction_id, voucher_id


def test_direct_repayment_only_reassigns_to_proven_original_target(client, db, authenticated_cash_mcp):
    from tests.integration.test_red_invoice_lines import _business_rows

    bank, original, other_person, same_name, rid, old_allocation, tx, move = _seed_unassigned_direct_origin(client, db)
    _set_account()
    before = dict(_business_rows(db))
    for rows, wrong_id in (
        ([(other_person, 5000)], other_person),
        ([(same_name, 5000)], same_name),
        ([(original, 2000), (other_person, 3000)], other_person),
    ):
        # Same amount, same name, or a partly correct batch cannot prove other targets.
        payload = _allocation_payload(rid, *rows)
        preview_error, formal_error = _preview_and_execute_reject(client, db, payload, "VALIDATION_ERROR", 422)
        for error in (preview_error, formal_error):
            assert error["data"]["reason_code"] == "original_repayment_anchor_mismatch", error
            assert error["data"]["original_advance_id"] == original
            assert error["data"]["requested_advance_id"] == wrong_id
        assert dict(_business_rows(db)) == before

    # The actual old source survives the revoked allocation. Reassigning the
    # original target, including partial assignment, remains lawful.
    payload = _allocation_payload(rid, (original, 3000))
    preview_result, preview = _preview_call_no_dml(payload, db)
    assert not preview_result.isError and preview["ok"] and preview["dry_run"], preview
    assert preview["bank_transaction_id"] == tx and preview["voucher_id"] == move
    assert preview["warnings"] == [], "有原始垫付单锚点不属于未绑定原单的风险提示"
    assert Decimal(str(preview["unallocated_before"])) == Decimal("5000")
    assert Decimal(str(preview["unallocated_after"])) == Decimal("2000")
    accepted = _call("allocate_repayment", payload)
    body = _payload(accepted)
    assert not accepted.isError and body["ok"] and body.get("status") != "pending_confirmation", body
    assert Decimal(str(body["result"]["data"]["unallocated_amount"])) == Decimal("2000")
    assert body["warnings"] == body["result"]["data"]["warnings"] == []
    after = dict(_business_rows(db))
    mutable = {"personal_advances", "personal_advance_repayments", "personal_advance_repayment_allocations"}
    assert {key: value for key, value in after.items() if key not in mutable} == {
        key: value for key, value in before.items() if key not in mutable}
    assert db.get(models.BankAccount, bank).balance_l4 == Decimal("45000")
    assert db.get(AccountMove, move).source_id == rid
    assert db.get(models.BankTransaction, tx).source_id == rid
    assert db.get(models.PersonalAdvanceRepayment, rid).advance_id == original
    assert db.get(models.PersonalAdvance, original).paid_amount_l4 == Decimal("3000")
    assert db.get(models.PersonalAdvance, same_name).paid_amount_l4 == 0
    assert db.get(models.PersonalAdvance, other_person).paid_amount_l4 == 0
    listed = client.get(f"/api/personal-advances/repayments/{rid}/allocations", headers=H)
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert len(rows) == 2
    assert all(item["warnings"] == [] for item in rows)
    pending = client.get(UNALLOCATED_URL, headers=H)
    assert pending.status_code == 200, pending.text
    assert next(item for item in pending.json() if item["id"] == rid)["warnings"] == []
    old = next(item for item in rows if item["id"] == old_allocation)
    assert old["is_reversed"] and old["advance_id"] == original and Decimal(str(old["amount"])) == 5000
    active = [item for item in rows if not item["is_reversed"]]
    assert len(active) == 1 and active[0]["advance_id"] == original and Decimal(str(active[0]["amount"])) == 3000


def test_direct_repayment_foreign_target_is_not_disclosed_or_written(client, db, authenticated_cash_mcp):
    from tests.integration.test_red_invoice_lines import _business_rows

    _, original, _, _, rid, _, _, _ = _seed_unassigned_direct_origin(client, db)
    other = client.post("/api/accounts", json={
        "name": "合成偿还外账", "code": "direct-origin-foreign", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert other.status_code == 200, other.text
    other = other.json()
    headers = {**make_headers(account_id=other["id"]), "X-Ledger-UID": other["ledger_uid"]}
    foreign = _create_advance(client, Decimal("12000"), "秘密合成外账垫付人", headers=headers)
    assert foreign != original
    _set_account()
    before = _business_rows(db)
    payload = _allocation_payload(rid, (foreign, 5000))
    errors = _preview_and_execute_reject(client, db, payload, "ORDER_NOT_FOUND", 404)
    for error in errors:
        assert "秘密合成外账垫付人" not in str(error), error
    assert _business_rows(db) == before
    # The valid same-account target remains available through the HTTP path.
    good = _allocate(client, rid, [(original, Decimal("5000"))])
    assert good.status_code == 200, good.text
    db.expire_all()
    assert db.get(models.PersonalAdvance, original).paid_amount_l4 == Decimal("5000")
    assert db.get(models.PersonalAdvance, foreign).paid_amount_l4 == 0


def test_direct_repayment_missing_original_assignment_evidence_fails_closed(client, db, authenticated_cash_mcp):
    from tests.integration.test_red_invoice_lines import _business_rows

    _, original, _, _, rid, old_allocation, _, _ = _seed_unassigned_direct_origin(client, db)
    # Simulate an imported older damaged copy explicitly; no app writes or guesses.
    old = db.get(models.PersonalAdvanceRepaymentAllocation, old_allocation)
    db.load_history((old, {"source_id": rid + 1000000}))
    _set_account()
    before = _business_rows(db)
    payload = _allocation_payload(rid, (original, 5000))
    errors = _preview_and_execute_reject(client, db, payload, "DATA_INTEGRITY_ERROR", 409)
    for error in errors:
        assert "完整原次分配证据" in error["data"]["details"], error
    assert _business_rows(db) == before
    listed = client.get(f"/api/personal-advances/repayments/{rid}/allocations", headers=H)
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["is_reversed"] and listed.json()[0]["source_id"] == rid + 1000000
