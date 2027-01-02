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


def test_claim_reclaim_revoke_only_changes_typed_bank_source(client, db, fresh_tables):
    """正式认领入口不改变同数字主键的历史现金流水；正反都走真实报表 HTTP。"""
    from datetime import datetime
    from decimal import Decimal
    from models import CashFlowTransaction
    from models_finance import AccountMove, AccountMoveLine

    txn_id = _create_txn(client, amount=80, description="真实银行待确认",
                         reference="CLAIM-TYPED-COLLISION")
    # 已禁新录现金，合成已存历史是这里唯一需要直插的前置，不模拟认领写入。
    db.add(CashFlowTransaction(
        id=txn_id, account_id=1, type="inflow", amount_l1=Decimal("21.00"),
        flow_category_l2="operating", cash_flow_item_code_l2="CF01",
        transaction_date_l1=datetime(2026, 6, 19), description="历史现金货款",
        is_reversed=False,
    ))
    db.commit()
    cash_id = db.get(CashFlowTransaction, txn_id).id
    initial_bank = db.get(BankTransaction, txn_id)
    bank_facts = (initial_bank.account_id, initial_bank.bank_account_id, initial_bank.amount_l1,
                  initial_bank.transaction_type, initial_bank.transaction_date_l1,
                  initial_bank.cash_flow_item_code_l2, initial_bank.description, initial_bank.is_reversed)
    assert cash_id == txn_id

    def assert_report(bank_code):
        report = _statement(client)
        assert Decimal(str(report["cf_details"]["CF01"])) == Decimal("21.00")
        assert Decimal(str(report["cf_details"]["CF02"])) == (80 if bank_code == "CF02" else 0)
        assert Decimal(str(report["cf_details"]["CF14"])) == (80 if bank_code == "CF14" else 0)
        expected_sources = {
            code: refs for code, refs in (
                ("CF01", {("cash_flow", cash_id)}),
                (bank_code, {("bank_entry", txn_id)} if bank_code is not None else set()),
            ) if refs
        }
        assert {
            code: {(row["source_type"], int(row["source_id"])) for row in refs}
            for code, refs in report["detail_sources"].items()
        } == expected_sources
        assert {(row["source_type"], int(row["source_id"]))
                for row in report["classification_issues"]} == (
                    {("bank_entry", txn_id)} if bank_code is None else set())

    assert_report(None)
    claim_path = f"/api/bank-transactions/{txn_id}/classify"
    other = client.post("/api/accounts", json={
        "name": "现金流归类独立合成账", "type": "company", "code": "claim-owner-other",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
        "initial_effective_date": "2024-10-01",
    }, headers={"X-Account-ID": "1"})
    assert other.status_code == 200, other.text
    other_id = other.json()["id"]
    fact_counts = tuple(db.query(model).count() for model in (
        BankTransaction, CashFlowTransaction, AccountMove, AccountMoveLine))
    denied = client.post(claim_path, json={"cash_flow_item_code": "CF14", "basis": "错误账套"},
                         headers={"X-Account-ID": str(other_id)})
    assert denied.status_code == 404, denied.text
    assert denied.json()["error"]["code"] == "BANK_TRANSACTION_NOT_FOUND", denied.text
    db.expire_all()
    assert db.query(BankTransactionClassification).filter_by(bank_transaction_id=txn_id).count() == 0
    assert tuple(db.query(model).count() for model in (
        BankTransaction, CashFlowTransaction, AccountMove, AccountMoveLine)) == fact_counts
    assert_report(None)

    for code in ("CF02", "CF14"):
        response = client.post(claim_path, json={"cash_flow_item_code": code, "basis": "核对回单"},
                               headers={"X-Account-ID": "1"})
        assert response.status_code == 200, response.text
        assert_report(code)
    response = client.delete(claim_path, params={"reason": "撤销归类判断"},
                             headers={"X-Account-ID": "1"})
    assert response.status_code == 200, response.text
    assert_report(None)

    db.expire_all()
    cash = db.get(CashFlowTransaction, cash_id)
    assert (cash.account_id, cash.amount_l1, cash.type, cash.cash_flow_item_code_l2,
            cash.transaction_date_l1, cash.description, cash.is_reversed) == (
                1, Decimal("21.00"), "inflow", "CF01", datetime(2026, 6, 19), "历史现金货款", False)
    bank = db.get(BankTransaction, txn_id)
    assert (bank.account_id, bank.bank_account_id, bank.amount_l1,
            bank.transaction_type, bank.transaction_date_l1, bank.cash_flow_item_code_l2,
            bank.description, bank.is_reversed) == bank_facts
    assert tuple(db.query(model).count() for model in (
        BankTransaction, CashFlowTransaction, AccountMove, AccountMoveLine)) == fact_counts
    claims = db.query(BankTransactionClassification).filter_by(
        account_id=1, bank_transaction_id=txn_id).order_by(BankTransactionClassification.id).all()
    assert [(claim.cash_flow_item_code_l1, claim.is_active) for claim in claims] == [
        ("CF02", False), ("CF14", False)]
    assert "CF14" in claims[0].revoked_reason
    assert claims[1].revoked_reason == "撤销归类判断"
    assert all(claim.operator and claim.revoked_at is not None for claim in claims)
