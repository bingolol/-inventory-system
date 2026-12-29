"""银行流水「确认性质并生成凭证」（recognize）正式业务操作。

核心不变式（方案§3）：recognize 只给「已录流水」补总账侧利息/手续费凭证——
绝不新建银行流水、不改银行账户余额、不动流水行；金额/日期/账户/方向一律取
流水真相源，请求不可传入。凭证 source_type='bank_entry'（语义=「来源是一条
银行流水」，与 CreateBankEntry 落的凭证同键同义，红冲双冲与报表追溯同源）
+ source_id=流水id；account_moves 上 (source_type, source_id) where
source_type='bank_entry' AND is_reversal=0 的部分唯一索引做 DB 层兜底。

全部使用虚构数据与测试独立工作区，不触真实库。
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

import models
from helpers import get_entity_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from operation_result import EntityType

H = make_headers(operator="user", account_id=1)
HU = make_headers(operator="user", account_id=1)


def _recognize_url(tx_id):
    return f"/api/bank-transactions/{tx_id}/recognize"


def _seed_bank(client, balance):
    response = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "虚构测试银行",
        "account_number": f"6222{uuid.uuid4().hex[:8]}",
    }, headers=HU)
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
    }, headers=HU)
    assert response.status_code == 200, response.text
    return bank_id


def _record_flow(client, bank_id, tx_type, amount, tx_date="2026-07-01", reference_no=""):
    payload = {
        "bank_account_id": bank_id,
        "transaction_type": tx_type,
        "amount": str(amount),
        "transaction_date": tx_date,
    }
    if reference_no:
        payload["reference_no"] = reference_no
    response = client.post("/api/bank-transactions", json=payload, headers=HU)
    assert response.status_code == 200, response.text
    return get_entity_id(response.json())


def _bank_balance(client, bank_id):
    response = client.get("/api/bank-accounts", headers=HU)
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == bank_id)
    return Decimal(str(row["balance"]))


def _flow_count(db):
    return db.query(models.BankTransaction).count()


def _account_net(db, code_prefix):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(LedgerAccount.code.startswith(code_prefix)).all()
    return sum(
        (Decimal(str(line.debit_l2 or 0)) - Decimal(str(line.credit_l2 or 0))
         for line, _ in rows),
        Decimal("0"),
    )


def _active_move(db, tx_id):
    """该流水的正向利息/手续费凭证（source_type='bank_entry' + source_id=流水id）。"""
    return db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.BANK_ENTRY.value,
        AccountMove.source_id == tx_id,
        AccountMove.is_reversal == False,
    ).first()


def _move_lines(db, move_id):
    return db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move_id).all()


def _data(resp_json):
    """兼容 AI Gateway 包装与裸 OperationResult 两种响应形状。"""
    if isinstance(resp_json, dict) and isinstance(resp_json.get("entity"), dict):
        return resp_json["entity"].get("data", resp_json["entity"])
    return resp_json.get("data", resp_json)


def test_recognize_bank_fee_outflow_posts_voucher_without_touching_bank(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    db.expire_all()
    before_count = _flow_count(db)
    before_balance = _bank_balance(client, bank_id)
    before_bank_ledger = _account_net(db, "1002")
    before_fee_ledger = _account_net(db, "6603")

    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
        "basis": "虚构：银行扣费短信截图",
    }, headers=HU)
    assert response.status_code == 200, response.text
    data = _data(response.json())
    assert data["idempotent"] is False, "首次确认不是幂等返回"
    assert data["bank_transaction_id"] == tx_id

    db.expire_all()
    assert _flow_count(db) == before_count, "recognize 绝不能新建银行流水"
    assert _bank_balance(client, bank_id) == before_balance, \
        "recognize 只补凭证，银行账户余额不得变动"

    move = _active_move(db, tx_id)
    assert move is not None, "recognize 应生成利息/手续费凭证"
    assert move.move_type == EntityType.BANK_FEE_ENTRY.value
    assert data["move_id"] == move.id
    lines = _move_lines(db, move.id)
    debit_6603 = [line for line, acc in lines
                  if acc.code.startswith("6603") and Decimal(str(line.debit_l2)) > 0]
    credit_1002 = [line for line, acc in lines
                   if acc.code == "1002" and Decimal(str(line.credit_l2)) > 0]
    assert len(debit_6603) == 1 and len(credit_1002) == 1, \
        "手续费凭证必须借 6603 财务费用 / 贷 1002 银行存款"
    assert Decimal(str(debit_6603[0].debit_l2)) == Decimal("100")
    assert Decimal(str(credit_1002[0].credit_l2)) == Decimal("100")
    assert _account_net(db, "1002") == before_bank_ledger - Decimal("100"), \
        "总账银行存款应减少 100，与流水模块口径闭合"
    assert _account_net(db, "6603") == before_fee_ledger + Decimal("100"), \
        "财务费用借方增加 100"


def test_recognize_interest_income_inflow_posts_swapped_voucher(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "inflow", Decimal("50"))
    db.expire_all()
    before_count = _flow_count(db)
    before_balance = _bank_balance(client, bank_id)
    before_bank_ledger = _account_net(db, "1002")
    before_fee_ledger = _account_net(db, "6603")

    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "interest_income",
    }, headers=HU)
    assert response.status_code == 200, response.text

    db.expire_all()
    assert _flow_count(db) == before_count
    assert _bank_balance(client, bank_id) == before_balance
    move = _active_move(db, tx_id)
    assert move is not None
    lines = _move_lines(db, move.id)
    debit_1002 = [line for line, acc in lines
                  if acc.code == "1002" and Decimal(str(line.debit_l2)) > 0]
    credit_6603 = [line for line, acc in lines
                   if acc.code.startswith("6603") and Decimal(str(line.credit_l2)) > 0]
    assert len(debit_1002) == 1 and len(credit_6603) == 1, \
        "利息收入凭证必须借 1002 银行存款 / 贷 6603 财务费用（借贷互换）"
    assert Decimal(str(debit_1002[0].debit_l2)) == Decimal("50")
    assert Decimal(str(credit_6603[0].credit_l2)) == Decimal("50")
    assert _account_net(db, "1002") == before_bank_ledger + Decimal("50")
    assert _account_net(db, "6603") == before_fee_ledger - Decimal("50")


def test_voucher_amount_and_date_come_from_flow(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("88.66"), tx_date="2026-07-15")
    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 200, response.text
    db.expire_all()
    tx = db.query(models.BankTransaction).filter(models.BankTransaction.id == tx_id).first()
    move = _active_move(db, tx_id)
    assert Decimal(str(move.amount_total_l2)) == Decimal(str(tx.amount_l1)), \
        "凭证金额必须取流水真相源"
    assert move.date_l1 == tx.transaction_date_l1.date(), \
        "凭证日期必须取流水真相源"
    assert move.date_l1 == date(2026, 7, 15)
    data = _data(response.json())
    assert Decimal(str(data["amount"])) == Decimal(str(tx.amount_l1))
    assert data["date"] == "2026-07-15"


def test_request_cannot_supply_amount_or_account_fields(client):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
        "amount": "9999",
        "transaction_date": "2020-01-01",
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
    }, headers=HU)
    assert response.status_code == 422, \
        f"金额/日期/账户/方向只能取流水真相源，请求体不得携带: {response.text}"


def test_repeat_recognize_returns_same_voucher(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    db.expire_all()
    before_count = _flow_count(db)

    first = client.post(_recognize_url(tx_id), json={"entry_type": "bank_fee"}, headers=HU)
    assert first.status_code == 200, first.text
    second = client.post(_recognize_url(tx_id), json={"entry_type": "bank_fee"}, headers=HU)
    assert second.status_code == 200, second.text

    first_data = _data(first.json())
    second_data = _data(second.json())
    assert first_data["move_id"] == second_data["move_id"], "重复请求必须返回同一凭证"
    assert second_data["idempotent"] is True, "重复请求应标记幂等返回"
    assert first_data["idempotent"] is False
    db.expire_all()
    assert _flow_count(db) == before_count, "重复确认不得新建流水"
    assert db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.BANK_ENTRY.value,
        AccountMove.source_id == tx_id,
        AccountMove.is_reversal == False,
    ).count() == 1, "重复确认只落一张正向凭证"


def test_recognize_after_bank_entry_returns_same_voucher(client, db):
    """CreateBankEntry 已落凭证的流水再 recognize → 幂等返回原凭证，不新增记账。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    entry = client.post("/api/bank/entry", json={
        "entry_type": "bank_fee", "amount": "66",
        "transaction_date": "2026-07-02", "bank_account_id": bank_id,
        "description": "虚构银行手续费",
    }, headers=HU)
    assert entry.status_code == 200, entry.text
    tx_id = get_entity_id(entry.json())
    db.expire_all()
    existing_move = _active_move(db, tx_id)
    assert existing_move is not None, "CreateBankEntry 应已生成手续费凭证"
    before_count = _flow_count(db)

    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 200, response.text
    data = _data(response.json())
    assert data["move_id"] == existing_move.id, "同键空间已有凭证时返回原凭证"
    assert data["idempotent"] is True
    db.expire_all()
    assert _flow_count(db) == before_count
    assert db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.BANK_ENTRY.value,
        AccountMove.source_id == tx_id,
        AccountMove.is_reversal == False,
    ).count() == 1, "不得出现第二张正向凭证"


def test_flow_linked_to_business_source_rejected(client, db):
    """tx.source_type 非空（既有偿还路径产生的流水）→ 明确拒绝。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    advance = client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人",
        "amount": "12000",
        "advance_date": "2026-03-31",
        "debit_account_code": "6601",
        "description": "虚构垫付",
    }, headers=HU)
    assert advance.status_code == 200, advance.text
    advance_id = get_entity_id(advance.json())
    repaid = client.post(f"/api/personal-advances/{advance_id}/repay", json={
        "amount": "10000", "repayment_date": "2026-11-06", "bank_account_id": bank_id,
    }, headers=HU)
    assert repaid.status_code == 200, repaid.text
    db.expire_all()
    tx = db.query(models.BankTransaction).filter(
        models.BankTransaction.source_type.isnot(None),
    ).first()
    assert tx is not None, "前置：偿还路径产生的流水应带业务来源"

    response = client.post(_recognize_url(tx.id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 409, response.text
    assert "BANK_TRANSACTION_ALREADY_LINKED" in response.text, response.text
    db.expire_all()
    assert _active_move(db, tx.id) is None, "已有业务来源的流水不得再生成利息/手续费凭证"


def test_flow_linked_to_unallocated_repayment_rejected(client, db):
    """待分配偿还不写流水来源两列 → 须按「存在未冲销偿还关联」单查拒绝。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    client.post("/api/personal-advances", json={
        "advancer_name": "虚构垫付人", "amount": "12000",
        "advance_date": "2026-03-31", "debit_account_code": "6601",
        "description": "虚构垫付",
    }, headers=HU)
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("10000"), tx_date="2026-11-06")
    linked = client.post("/api/personal-advances/repayments/unallocated", json={
        "bank_transaction_id": tx_id,
    }, headers=HU)
    assert linked.status_code == 200, linked.text
    db.expire_all()
    tx = db.query(models.BankTransaction).filter(models.BankTransaction.id == tx_id).first()
    assert tx.source_type is None, "前置：待分配偿还关联不回写流水来源列"

    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 409, response.text
    assert "BANK_TRANSACTION_ALREADY_LINKED" in response.text, response.text
    db.expire_all()
    assert _active_move(db, tx_id) is None


def test_reversed_flow_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    reversed_resp = client.post(f"/api/bank-transactions/{tx_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text

    response = client.post(_recognize_url(tx_id), json={"entry_type": "bank_fee"}, headers=HU)
    assert response.status_code == 409, response.text
    assert "BANK_TRANSACTION_REVERSED" in response.text, response.text
    db.expire_all()
    assert _active_move(db, tx_id) is None


def test_wrong_ledger_flow_rejected(client, db):
    from engine_bank import BankEngine
    bank_id = _seed_bank(client, Decimal("50000"))
    other_bank = models.BankAccount(
        account_id=999, bank_name="虚构他账本银行",
        account_number="6222999999999999", balance_l4=Decimal("50000"),
    )
    db.add(other_bank)
    db.flush()
    other_tx = BankEngine(db, 999).record_transaction(
        bank_account_id=other_bank.id, transaction_type="outflow",
        amount=Decimal("100"), transaction_date=datetime(2026, 7, 1),
        business_kind="payment_receipt",
    )
    db.commit()
    response = client.post(_recognize_url(other_tx.id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 404, response.text
    assert "BANK_TRANSACTION_NOT_FOUND" in response.text, response.text


def test_direction_mismatch_rejected(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    outflow_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    inflow_id = _record_flow(client, bank_id, "inflow", Decimal("20"))

    resp = client.post(_recognize_url(outflow_id), json={
        "entry_type": "interest_income",
    }, headers=HU)
    assert resp.status_code == 409, resp.text
    assert "BANK_TRANSACTION_DIRECTION_MISMATCH" in resp.text, resp.text

    resp2 = client.post(_recognize_url(inflow_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert resp2.status_code == 409, resp2.text
    assert "BANK_TRANSACTION_DIRECTION_MISMATCH" in resp2.text, resp2.text

    db.expire_all()
    assert _active_move(db, outflow_id) is None
    assert _active_move(db, inflow_id) is None


def test_unknown_kind_rejected_with_legal_values(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "cashback",
    }, headers=HU)
    assert response.status_code == 422, response.text
    assert "BANK_ENTRY_KIND_INVALID" in response.text, response.text
    assert "interest_income" in response.text and "bank_fee" in response.text, \
        "合法值清单必须经 legal_values_text 渲染进消息"
    db.expire_all()
    assert _active_move(db, tx_id) is None


def test_reverse_then_rerecord_recognize_cycle(client, db):
    """冲红双冲兼容 + 冲红后同号重录可再 recognize（唯一索引 where 放行冲红凭证）。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    ref = f"RECOG{uuid.uuid4().hex[:8].upper()}"
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"), reference_no=ref)
    db.expire_all()
    before_fee_ledger = _account_net(db, "6603")
    before_bank_ledger = _account_net(db, "1002")

    first = client.post(_recognize_url(tx_id), json={"entry_type": "bank_fee"}, headers=HU)
    assert first.status_code == 200, first.text
    db.expire_all()
    original = _active_move(db, tx_id)
    assert _account_net(db, "6603") == before_fee_ledger + Decimal("100")

    reversed_resp = client.post(f"/api/bank-transactions/{tx_id}/reverse", headers=HU)
    assert reversed_resp.status_code == 200, reversed_resp.text
    db.expire_all()
    moves = db.query(AccountMove).filter(
        AccountMove.source_type == EntityType.BANK_ENTRY.value,
        AccountMove.source_id == tx_id,
    ).order_by(AccountMove.id.asc()).all()
    assert len(moves) == 2, "冲红应生成红字凭证，与原凭证同键共存"
    assert moves[0].id == original.id and moves[0].is_reversal is False
    assert moves[1].is_reversal is True and moves[1].reversed_entry_id == original.id
    assert _account_net(db, "6603") == before_fee_ledger, \
        "红字凭证应把财务费用冲回原值（双冲闭合）"
    assert _account_net(db, "1002") == before_bank_ledger, \
        "红字凭证应把银行存款冲回原值"
    mirror = db.query(models.BankTransaction).filter(
        models.BankTransaction.source_type == EntityType.REVERSAL.value,
        models.BankTransaction.source_id == tx_id,
    ).first()
    assert mirror is not None, "冲红应生成镜像流水"

    rerecorded = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "outflow",
        "amount": "100",
        "transaction_date": "2026-07-01",
        "reference_no": ref,
    }, headers=HU)
    assert rerecorded.status_code == 200, rerecorded.text
    new_tx_id = get_entity_id(rerecorded.json())
    again = client.post(_recognize_url(new_tx_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert again.status_code == 200, again.text
    db.expire_all()
    new_move = _active_move(db, new_tx_id)
    assert new_move is not None and new_move.id != original.id, \
        "重录流水是新的业务事实，可再次确认并生成新凭证"
    assert _account_net(db, "6603") == before_fee_ledger + Decimal("100")


def test_unique_index_blocks_duplicate_journal_row(client, db):
    """并发兜底：绕过应用层守卫直插同键第二行，唯一索引必须拦截（#331 同款形状）。"""
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("88"))
    response = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
    }, headers=HU)
    assert response.status_code == 200, response.text
    db.expire_all()
    original = _active_move(db, tx_id)

    dup = AccountMove(
        ledger_id=original.ledger_id,
        move_type=EntityType.BANK_FEE_ENTRY.value,
        date_l1=original.date_l1,
        state="posted",
        source_type=EntityType.BANK_ENTRY.value,
        source_id=tx_id,
        is_reversal=False,
    )
    db.add(dup)
    with pytest.raises(IntegrityError) as exc:
        db.flush()
    # 写保护在唯一索引之前拒绝冲突，索引仍须按指定列和条件独立生效。
    assert "已确认单据禁止改写或物理删除：account_moves" in str(exc.value)
    db.rollback()
    indexes = {idx["name"]: idx for idx in inspect(db.bind).get_indexes("account_moves")}
    index = indexes["uq_account_moves_bank_entry_active"]
    assert index["unique"] and index["column_names"] == ["source_type", "source_id"]
    assert str(index["dialect_options"]["sqlite_where"]) == "source_type = 'bank_entry' AND is_reversal = 0"


def test_ai_recognize_is_whitelisted(client, db):
    bank_id = _seed_bank(client, Decimal("50000"))
    tx_id = _record_flow(client, bank_id, "outflow", Decimal("100"))
    resp = client.post(_recognize_url(tx_id), json={
        "entry_type": "bank_fee",
    }, headers=H)
    assert resp.status_code == 200, resp.text
    assert "ENDPOINT_NOT_ALLOWED_FOR_AI" not in resp.text, resp.text
    db.expire_all()
    assert _active_move(db, tx_id) is not None
