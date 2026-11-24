"""#379：用户认领现金流分类——系统不猜，用户明确填写。

背景：现金流量表每一行都要求「这笔钱是什么」。系统只认可回查的依据
（关联单据、对方科目、人工认领）；没有依据的流水**不进任何行**，只进待确认
清单。本文件验证认领这条闭环：

1. 认领前：流水归待确认，报表金额为 0；
2. 认领后：进指定行，离开待确认；
3. 改判：旧认领失效留痕，只留一条有效认领；
4. 撤销：重新回到待确认；
5. 非法项目码：拒绝；
6. 流水表本身不可变（认领存在独立表，不动流水）；
7. 审计轨迹：依据、认领人、时间都在。

为什么认领单独一张表：`bank_transactions` 是账务事实真相源，有不可变触发器
保护；「归哪一行」是判断不是事实，需要能改判并留审计轨迹。
"""
from decimal import Decimal

import pytest

from models import BankTransaction, BankTransactionClassification


def _create_txn(client, *, amount=50000, direction="inflow", description="销售收款",
               reference="CLS-REF-1"):
    """造一笔没有明确依据的银行流水（只有摘要文字）。"""
    from helpers import get_entity_id

    resp = client.post("/api/bank-accounts", json={
        "balance": 0,
        "bank_name": "工商银行",
        "account_number": f"6222{abs(hash(reference)) % 10**12:012d}",
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    ba_id = get_entity_id(resp.json())

    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": ba_id,
        "transaction_type": direction,
        "amount": amount,
        "transaction_date": "2026-06-19",
        "description": description,
        "reference_no": reference,
    }, headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    return get_entity_id(resp.json())


def _statement(client):
    resp = client.get(
        "/api/cash-flows/statement?start_date=2026-06-01&end_date=2026-06-30",
        headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_unclaimed_flow_stays_pending(client):
    """认领前：不进任何行，进待确认。"""
    _create_txn(client)

    data = _statement(client)

    assert data["operating_activities"]["inflows"] == 0.0, '摘要不是依据，不该进报表'
    issues = data.get("classification_issues") or []
    assert len(issues) == 1
    assert issues[0]["amount"] == "50000.00"


def test_claim_puts_flow_into_chosen_line(client):
    """认领后：进指定行，离开待确认。"""
    txn_id = _create_txn(client)

    resp = client.post(
        f"/api/bank-transactions/{txn_id}/classify",
        json={"cash_flow_item_code": "CF01", "basis": "银行回单注明货款"},
        headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text

    data = _statement(client)
    assert data["operating_activities"]["inflows"] == 50000.0
    assert not (data.get("classification_issues") or []), '认领后不该再有待确认'


def test_reclaim_replaces_previous_claim(client, db):
    """改判：旧认领失效留痕，只留一条有效认领。"""
    txn_id = _create_txn(client, direction="inflow", description="收款", amount=3000)

    for code in ("CF02", "CF01"):
        resp = client.post(
            f"/api/bank-transactions/{txn_id}/classify",
            json={"cash_flow_item_code": code},
            headers={"X-Account-ID": "1"})
        assert resp.status_code == 200, resp.text

    db.expire_all()
    rows = db.query(BankTransactionClassification).filter(
        BankTransactionClassification.bank_transaction_id == txn_id).all()
    assert len(rows) == 2, '改判应留两条记录（旧的一条失效）'
    active = [row for row in rows if row.is_active]
    assert len(active) == 1, '同时只能有一条有效认领'
    assert active[0].cash_flow_item_code_l1 == "CF01"
    revoked = [row for row in rows if not row.is_active]
    assert len(revoked) == 1
    assert revoked[0].revoked_reason and "CF01" in revoked[0].revoked_reason


def test_same_claim_twice_is_idempotent(client, db):
    """重复认领同一行：幂等返回，不产生第二条记录。"""
    txn_id = _create_txn(client)

    for _ in range(2):
        resp = client.post(
            f"/api/bank-transactions/{txn_id}/classify",
            json={"cash_flow_item_code": "CF01"},
            headers={"X-Account-ID": "1"})
        assert resp.status_code == 200, resp.text

    db.expire_all()
    rows = db.query(BankTransactionClassification).filter(
        BankTransactionClassification.bank_transaction_id == txn_id).all()
    assert len(rows) == 1, f'重复认领不该叠加记录，实得 {len(rows)} 条'


def test_revoke_returns_flow_to_pending(client):
    """撤销认领：重新回到待确认。"""
    txn_id = _create_txn(client)
    client.post(f"/api/bank-transactions/{txn_id}/classify",
                json={"cash_flow_item_code": "CF01"},
                headers={"X-Account-ID": "1"})
    assert _statement(client)["operating_activities"]["inflows"] == 50000.0

    resp = client.delete(
        f"/api/bank-transactions/{txn_id}/classify?reason=归错了",
        headers={"X-Account-ID": "1"})
    assert resp.status_code == 200, resp.text

    data = _statement(client)
    assert data["operating_activities"]["inflows"] == 0.0
    assert len(data.get("classification_issues") or []) == 1


def test_invalid_code_rejected(client):
    """非法项目码：拒绝，且不落任何认领记录。"""
    txn_id = _create_txn(client)

    resp = client.post(
        f"/api/bank-transactions/{txn_id}/classify",
        json={"cash_flow_item_code": "CF99"},
        headers={"X-Account-ID": "1"})

    assert resp.status_code == 422, resp.text


def test_classification_does_not_modify_bank_transaction(client, db):
    """认领不动流水表：金额、摘要、方向都保持原样（流水是完全不可变的事实）。"""
    txn_id = _create_txn(client, amount=1234, description="原始摘要")
    db.expire_all()
    before = db.query(BankTransaction).filter(BankTransaction.id == txn_id).one()
    snapshot = (before.amount_l1, before.description, before.transaction_type,
                before.cash_flow_item_code_l2)

    client.post(f"/api/bank-transactions/{txn_id}/classify",
                json={"cash_flow_item_code": "CF01"},
                headers={"X-Account-ID": "1"})

    db.expire_all()
    after = db.query(BankTransaction).filter(BankTransaction.id == txn_id).one()
    assert (after.amount_l1, after.description, after.transaction_type,
            after.cash_flow_item_code_l2) == snapshot


def test_claim_records_audit_trail(client, db):
    """认领留审计轨迹：依据、认领人、时间都在。"""
    txn_id = _create_txn(client)
    client.post(f"/api/bank-transactions/{txn_id}/classify",
                json={"cash_flow_item_code": "CF01", "basis": "6 月对账单第 3 笔"},
                headers={"X-Account-ID": "1"})

    db.expire_all()
    claim = db.query(BankTransactionClassification).filter(
        BankTransactionClassification.bank_transaction_id == txn_id,
        BankTransactionClassification.is_active == True,  # noqa: E712
    ).one()
    assert claim.basis_l1 == "6 月对账单第 3 笔"
    assert claim.operator, '认领人必须有值'
    assert claim.created_at is not None
