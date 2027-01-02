"""待分配偿还凭证：关联已有银行流水生成 dr 2241 / cr 1002（#304）。

核心不变式：绝不新建银行支出。流水是已发生的银行事实，偿还凭证只补总账侧，
银行余额与流水条数都必须原样不动；垫付台账不推进，差额显式挂「待分配偿还款」。
全部使用虚构数据与测试独立工作区，不触真实库。
"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest

import models
from helpers import get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, LedgerAccountBalance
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


def _create_advance(client, amount, description):
    response = client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人",
        "amount": str(amount),
        "advance_date": "2026-03-31",
        "debit_account_code": "6601",
        "description": description,
    }, headers=H)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _record_outflow(client, bank_id, amount, date="2026-11-06"):
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "outflow",
        "amount": str(amount),
        "transaction_date": date,
        "description": "虚构：公司账户转给垫付人偿还个人垫款，暂不分配到具体垫付单",
    }, headers=HU)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _account_net(db, code_prefix):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code.startswith(code_prefix)).all()
    return sum(
        (Decimal(str(line.debit_l2 or 0)) - Decimal(str(line.credit_l2 or 0))
         for line, _ in rows),
        Decimal("0"),
    )


def _bank_balance(client, bank_id):
    response = client.get("/api/bank-accounts", headers=H)
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == bank_id)
    return Decimal(str(row["balance"]))


def _pending_repayment(db, tx_id):
    return db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
    ).first()


def test_links_existing_outflow_without_creating_bank_transaction(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("7000"), "虚构垫付甲")
    _create_advance(client, Decimal("5000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))

    db.expire_all()
    before_count = db.query(models.BankTransaction).count()
    before_balance = _bank_balance(client, bank_id)
    before_payable = _account_net(db, "2241")

    response = client.post(UNALLOCATED_URL, json={
        "bank_transaction_id": tx_id,
        "description": "虚构：待分配偿还",
    }, headers=HU)
    assert response.status_code == 200, response.text

    db.expire_all()
    assert db.query(models.BankTransaction).count() == before_count, \
        "关联已有流水绝不能新建银行支出"
    assert _bank_balance(client, bank_id) == before_balance, "银行余额不得被重复扣减"

    repayment = _pending_repayment(db, tx_id)
    assert repayment is not None
    assert repayment.advance_id is None, "待分配偿还不指定垫付单"
    assert Decimal(str(repayment.amount_l1)) == Decimal("10000")
    assert _account_net(db, "2241") == before_payable + Decimal("10000"), \
        "借 2241 应使其他应付款净借方增加 10000（负债减少）"


def test_voucher_debits_2241_credits_1002(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    db.expire_all()
    before_bank_ledger = _account_net(db, "1002")

    response = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert response.status_code == 200, response.text

    move = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.PERSONAL_ADVANCE_REPAY.value,
    ).order_by(AccountMove.id.desc()).first()
    assert move is not None, "应生成偿还凭证"
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    debit_2241 = [line for line, acc in rows
                  if acc.code.startswith("2241") and Decimal(str(line.debit_l2)) > 0]
    credit_1002 = [line for line, acc in rows
                   if acc.code == "1002" and Decimal(str(line.credit_l2)) > 0]
    assert len(debit_2241) == 1, "凭证必须借 2241 其他应付款"
    assert len(credit_1002) == 1, "凭证必须贷 1002 银行存款"
    assert Decimal(str(debit_2241[0].debit_l2)) == Decimal("10000")
    assert Decimal(str(credit_1002[0].credit_l2)) == Decimal("10000")
    db.expire_all()
    assert _account_net(db, "1002") == before_bank_ledger - Decimal("10000"), \
        "总账银行存款应闭合到流水模块余额"


def test_amount_and_date_come_from_transaction_not_request(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"), date="2026-11-06")

    response = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert response.status_code == 200, response.text
    db.expire_all()
    tx = db.query(models.BankTransaction).filter(models.BankTransaction.id == tx_id).first()
    repayment = _pending_repayment(db, tx_id)
    assert Decimal(str(repayment.amount_l1)) == Decimal(str(tx.amount_l1))
    assert repayment.repayment_date_l1 == tx.transaction_date_l1
    assert repayment.bank_account_id == tx.bank_account_id


def test_request_cannot_supply_amount(client):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    response = client.post(UNALLOCATED_URL, json={
        "bank_transaction_id": tx_id, "amount": "9999",
    }, headers=HU)
    assert response.status_code == 422, \
        f"金额只能取流水真相源，请求体不得携带金额: {response.text}"


@pytest.mark.parametrize("extra_field, value, label", [
    pytest.param("amount", "9999", "金额", id="amount"),
    pytest.param("repayment_date", "2026-01-01", "日期", id="repayment_date"),
    pytest.param("bank_account_id", 999, "银行账户", id="bank_account_id"),
])
def test_request_cannot_supply_truth_source_fields(client, extra_field, value, label):
    """金额/日期/银行账户一律取流水真相源，请求体携带即 422。

    原来只有金额一档（test_request_cannot_supply_amount），
    但 1860 的名字承诺的是「金额与日期都取自流水」——日期方向从未构造反例。
    schema 用 extra="forbid"，三个字段都该被拒。
    """
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    response = client.post(UNALLOCATED_URL, json={
        "bank_transaction_id": tx_id, extra_field: value,
    }, headers=HU)
    assert response.status_code == 422, \
        f"{label}只能取流水真相源，请求体不得携带: {response.text}"


def test_repeat_submit_is_idempotent(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    db.expire_all()
    before_count = db.query(models.BankTransaction).count()

    first = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert first.status_code == 200, first.text
    second = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert second.status_code == 200, second.text

    db.expire_all()
    assert db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
    ).count() == 1, "重复提交只落一条偿还记录"
    assert db.query(models.BankTransaction).count() == before_count, "重复提交不得新建流水"
    assert db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.PERSONAL_ADVANCE_REPAY.value,
        AccountMove.is_reversal == False,
    ).count() == 1, "重复提交只落一张凭证"


def test_advance_ledger_untouched_and_pending_exposed(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("7000"), "虚构垫付甲")
    _create_advance(client, Decimal("5000"), "虚构垫付乙")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text

    totals = client.get("/api/personal-advances/totals", headers=H).json()
    assert Decimal(str(totals["remaining_amount"])) == Decimal("12000"), \
        "待分配偿还不得推进垫付台账"
    assert Decimal(str(totals["pending_repayment_amount"])) == Decimal("10000"), \
        "待分配偿还款必须显式展示"
    assert Decimal(str(totals["remaining_after_pending"])) == Decimal("2000"), \
        "扣除待分配偿还后的净额必须显式给出，不自动调平台账"
    db.expire_all()
    assert all(
        Decimal(str(a.paid_amount_l4)) == Decimal("0")
        for a in db.query(models.PersonalAdvance).all()
    ), "待分配形态下任何垫付单的已还金额都不得变动"


def test_inflow_transaction_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    response = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id, "transaction_type": "inflow",
        "amount": "10000", "transaction_date": "2026-11-06",
    }, headers=HU)
    assert response.status_code == 200, response.text
    tx_id = get_entity_id(response.json())
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    # 钉 409：>= 400 时 500 也算过，分不出业务拒绝与服务器炸了
    assert resp.status_code == 409, resp.text
    assert "BANK_TRANSACTION_NOT_OUTFLOW" in resp.text, resp.text
    db.expire_all()
    assert db.query(models.PersonalAdvanceRepayment).count() == 0


def test_reversed_transaction_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    reversed_resp = client.post(f"/api/bank-transactions/{tx_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert resp.status_code == 409, resp.text
    assert "BANK_TRANSACTION_REVERSED" in resp.text, resp.text
    db.expire_all()
    assert db.query(models.PersonalAdvanceRepayment).count() == 0


def test_transaction_with_business_source_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_id = _create_advance(client, Decimal("12000"), "虚构垫付")
    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "10000", "repayment_date": "2026-11-06", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    db.expire_all()
    tx = db.query(models.BankTransaction).filter(
        models.BankTransaction.source_type == EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
    ).first()
    assert tx is not None
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx.id}, headers=HU)
    assert resp.status_code == 409, resp.text
    assert "BANK_TRANSACTION_ALREADY_LINKED" in resp.text, resp.text
    db.expire_all()
    assert db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.advance_id.is_(None),
    ).count() == 0, "已有业务来源的流水不得再挂待分配偿还"


def test_missing_transaction_rejected(client):
    _seed_bank(client, Decimal("50000"))
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": 999999}, headers=HU)
    assert resp.status_code == 404, resp.text
    assert "BANK_TRANSACTION_NOT_FOUND" in resp.text, resp.text


def test_other_account_transaction_rejected(client, db):
    from engine_bank import BankEngine
    _seed_bank(client, Decimal("50000"))
    other_bank = models.BankAccount(
        account_id=999, bank_name="虚构他账本银行",
        account_number="6222999999999999", balance_l4=Decimal("50000"),
    )
    db.add(other_bank)
    db.flush()
    other_tx = BankEngine(db, 999).record_transaction(
        bank_account_id=other_bank.id, transaction_type="outflow",
        amount=Decimal("10000"), transaction_date=datetime(2026, 11, 6),
        business_kind="payment_receipt",
    )
    db.commit()
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": other_tx.id}, headers=HU)
    assert resp.status_code == 404, resp.text
    assert "BANK_TRANSACTION_NOT_FOUND" in resp.text, resp.text


def test_ai_create_is_whitelisted(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    resp = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=H)
    assert resp.status_code == 200, resp.text
    assert "ENDPOINT_NOT_ALLOWED_FOR_AI" not in resp.text, resp.text
    db.expire_all()
    assert _pending_repayment(db, tx_id) is not None


def test_ai_reverse_over_http_is_blocked(client, db):
    """AI 侧 HTTP 写通道已关闭：红冲对 ai 直接 403，不再走 HTTP 确认闸。

    系统只接受前端（user）与 MCP 两个入口；AI 要红冲待分配偿还请走 MCP 的
    reverse_unallocated_repayment 工具。
    """
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    repayment_id = _pending_repayment(db, tx_id).id
    resp = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/reverse",
        headers={"X-Account-ID": "1", "X-Operator": "ai"})
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"


def test_reverse_keeps_bank_flow_and_reopens_ledger_gap(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    repayment_id = _pending_repayment(db, tx_id).id
    before_count = db.query(models.BankTransaction).count()
    before_balance = _bank_balance(client, bank_id)
    payable_after_voucher = _account_net(db, "2241")

    resp = client.post(
        f"/api/personal-advances/repayments/{repayment_id}/reverse", headers=HU)
    assert resp.status_code == 200, resp.text

    db.expire_all()
    assert db.query(models.BankTransaction).count() == before_count, \
        "红冲待分配偿还不得镜像流水：银行钱确实出去了，只是凭证撤销"
    assert _bank_balance(client, bank_id) == before_balance
    assert _account_net(db, "2241") == payable_after_voucher - Decimal("10000"), \
        "凭证红冲后 2241 回到未偿还状态，与流水模块的差额重新显式存在"
    assert _pending_repayment(db, tx_id).is_reversed is True


def _repayment_business_snapshot(db):
    db.expire_all()
    return tuple(tuple(db.execute(model.__table__.select().order_by(*model.__table__.primary_key.columns)).all())
                 for model in (models.PersonalAdvance, models.PersonalAdvanceRepayment,
                               models.PersonalAdvanceRepaymentAllocation, models.BankAccount,
                               models.BankTransaction, AccountMove, AccountMoveLine,
                               AccountPartialReconcile, LedgerAccountBalance))


def test_reverse_is_idempotent(client, db):
    from errors import ErrorCode
    from factories import ensure_default_account
    from services.accounting_periods import get_ledger

    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    repayment_id = _pending_repayment(db, tx_id).id
    ledger_id = get_ledger(db, 1).id
    original = db.query(AccountMove).filter_by(ledger_id=ledger_id,
        source_type=EntityType.PERSONAL_ADVANCE_REPAY.value, source_id=repayment_id,
        is_reversal=False, state="posted").one()
    original_id, original_date = original.id, original.date_l1
    first_balance = _bank_balance(client, bank_id)
    first_count = db.query(models.BankTransaction).count()
    before_2241, before_1002 = _account_net(db, "2241"), _account_net(db, "1002")
    url = f"/api/personal-advances/repayments/{repayment_id}/reverse"
    first = client.post(url, headers=HU)
    assert first.status_code == 200, first.text
    db.expire_all()
    assert _pending_repayment(db, tx_id).is_reversed is True
    assert not db.get(models.BankTransaction, tx_id).is_reversed
    assert db.get(AccountMove, original_id).state == "posted"
    reversal = db.query(AccountMove).filter_by(ledger_id=ledger_id,
        reversed_entry_id=original_id, source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
        source_id=repayment_id, is_reversal=True, state="posted").one()
    assert reversal.date_l1 == original_date
    assert Decimal(str(reversal.amount_total_l2)) == Decimal("10000")
    assert _account_net(db, "2241") == before_2241 - Decimal("10000")
    assert _account_net(db, "1002") == before_1002 + Decimal("10000")
    assert _bank_balance(client, bank_id) == first_balance
    assert db.query(models.BankTransaction).count() == first_count
    after = _repayment_business_snapshot(db)
    second = client.post(url, headers=HU)
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == ErrorCode.REPAYMENT_ALREADY_REVERSED.value
    assert _repayment_business_snapshot(db) == after
    assert db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.PERSONAL_ADVANCE_REPAY.value,
        AccountMove.is_reversal == True,
    ).count() == 1, "重复红冲只落一张红字凭证"

    # 真实另一账套选择不能把他账已冲状态冒充本账幂等回执。
    other = ensure_default_account(db, account_id=2, name="虚构他账本", code="reversal_other")
    after_other = _repayment_business_snapshot(db)
    foreign = client.post(url, headers=make_headers(account_id=other.id))
    assert foreign.status_code == 409, foreign.text
    assert foreign.json()["error"]["code"] == ErrorCode.DATA_INTEGRITY_ERROR.value
    assert _repayment_business_snapshot(db) == after_other


def test_reverse_with_false_historical_flag_stays_integrity_error(client, db):
    """历史坏账只标记已冲、没有原券反向证据，不能声称是正常重复请求。"""
    from errors import ErrorCode
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    created = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert created.status_code == 200, created.text
    db.expire_all()
    repayment = _pending_repayment(db, tx_id)
    repayment_id = repayment.id
    db.load_history((repayment, {"is_reversed": True, "reversed_at": datetime(2026, 11, 6)}))
    assert db.query(AccountMove).filter_by(source_type=EntityType.PERSONAL_ADVANCE_REPAY.value,
                                          source_id=repayment_id, is_reversal=True).count() == 0
    before = _repayment_business_snapshot(db)
    blocked = client.post(f"/api/personal-advances/repayments/{repayment_id}/reverse", headers=HU)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == ErrorCode.DATA_INTEGRITY_ERROR.value
    assert _repayment_business_snapshot(db) == before


def test_reversed_repayment_frees_transaction_for_relink(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    db.expire_all()
    repayment_id = _pending_repayment(db, tx_id).id
    client.post(f"/api/personal-advances/repayments/{repayment_id}/reverse", headers=HU)

    again = client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    assert again.status_code == 200, again.text
    db.expire_all()
    assert db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.bank_transaction_id == tx_id,
        models.PersonalAdvanceRepayment.is_reversed == False,
    ).count() == 1


def test_linked_outflow_classified_as_financing_cf16(client, db):
    from services.report_statements import read_cash_flow_statement
    bank_id = _seed_bank(client, Decimal("50000"))
    _create_advance(client, Decimal("12000"), "虚构垫付")
    tx_id = _record_outflow(client, bank_id, Decimal("10000"))
    client.post(UNALLOCATED_URL, json={"bank_transaction_id": tx_id}, headers=HU)
    db.expire_all()

    result = read_cash_flow_statement(db, 1, "2026-01-01", "2026-12-31")
    assert Decimal(str(result["financing_activities"]["outflows"])) == Decimal("10000"), \
        "偿还个人垫付按 #216 归筹资活动，不得算进经营"
    assert Decimal(str(result["operating_activities"]["outflows"])) == Decimal("0"), \
        "待分配偿还不得落在支付其他与经营活动有关的现金"
    assert not any(
        issue.get("entity_id") == tx_id or issue.get("source_id") == tx_id
        for issue in result["classification_issues"]
    ), "已关联偿还的流水分类有据可查，不应再落显式缺口"


def test_legacy_repayment_also_financing(client, db):
    from services.report_statements import read_cash_flow_statement
    bank_id = _seed_bank(client, Decimal("50000"))
    advance_id = _create_advance(client, Decimal("12000"), "虚构垫付")
    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "10000", "repayment_date": "2026-11-06", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    db.expire_all()
    result = read_cash_flow_statement(db, 1, "2026-01-01", "2026-12-31")
    assert Decimal(str(result["financing_activities"]["outflows"])) == Decimal("10000"), \
        "既有偿还路径同样归筹资：分类器与 enums 的 #216 口径必须一致"