"""银行流水直录幂等回归（#306）：同请求号只落一条、余额只累计一次、不同键两笔都落。"""
import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from helpers import make_headers
from models import BankAccount, BankTransaction

HEADERS = make_headers()
USER_HEADERS = make_headers(operator="user")


def _tag():
    return uuid.uuid4().hex[:8]


def _bank_account(client):
    resp = client.post("/api/bank-accounts", json={
        "bank_name": "流水幂等银行", "account_number": f"TXNIDEM{_tag()}", "balance": 0,
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    bank_id = resp.json()["id"]
    # 建一笔初始流入，让账户余额非零，流出用例不至于触发透支校验
    resp = client.post("/api/bank-transactions", json={
        "bank_account_id": bank_id,
        "transaction_type": "inflow",
        "amount": "5000.00",
        "transaction_date": "2026-01-01T00:00:00",
        "description": "流水幂等测试资金",
    }, headers=USER_HEADERS)
    assert resp.status_code in (200, 201), resp.text
    return bank_id


def _txn_payload(bank_id, *, amount="300.00", txn_type="inflow",
                 date="2026-06-15T00:00:00", description="虚构直录流水", key="__unset__"):
    payload = {
        "bank_account_id": bank_id,
        "transaction_type": txn_type,
        "amount": amount,
        "transaction_date": date,
        "description": description,
    }
    if key != "__unset__":
        payload["client_request_id_l1"] = key
    return payload


def _balance(db, bank_id):
    row = db.query(BankAccount).filter(BankAccount.id == bank_id).one()
    db.refresh(row)
    return Decimal(str(row.balance_l4))


class TestBankTransactionIdempotency:
    def test_same_key_returns_first_result_without_second_row(self, client, db):
        """①同键重复提交：只落一条、余额只累计一次、第二次响应=首次结果。"""
        bank_id = _bank_account(client)
        payload = _txn_payload(bank_id, key="TXN-IDEM-SAME-001")

        first = client.post("/api/bank-transactions", json=payload, headers=USER_HEADERS)
        second = client.post("/api/bank-transactions", json=payload, headers=USER_HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        first_body = first.json()
        second_body = second.json()
        assert first_body["id"] == second_body["id"]
        assert second_body == first_body

        rows = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == bank_id,
            BankTransaction.amount_l1 == Decimal("300.00"),
        ).all()
        assert len(rows) == 1
        assert rows[0].client_request_id_l1 == "TXN-IDEM-SAME-001"
        # 余额只累计一次：初始 5000 + 一笔 300
        assert _balance(db, bank_id) == Decimal("5300.00")

    def test_same_day_same_amount_different_keys_creates_two_rows(self, client, db):
        """②同日同额同账户不同键两笔：两笔都落（钉死「不误拦真实两笔」）。"""
        bank_id = _bank_account(client)

        first = client.post("/api/bank-transactions", json=_txn_payload(
            bank_id, key="TXN-IDEM-DUP-A"), headers=USER_HEADERS)
        second = client.post("/api/bank-transactions", json=_txn_payload(
            bank_id, key="TXN-IDEM-DUP-B"), headers=USER_HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        assert first.json()["id"] != second.json()["id"]

        rows = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == bank_id,
            BankTransaction.amount_l1 == Decimal("300.00"),
        ).all()
        assert len(rows) == 2
        assert _balance(db, bank_id) == Decimal("5600.00")

    def test_missing_key_keeps_legacy_behavior(self, client, db):
        """③缺键：不做重试判定，兼容旧行为——同载荷提交两次落两条。"""
        bank_id = _bank_account(client)
        payload = _txn_payload(bank_id)  # 不带 client_request_id_l1

        first = client.post("/api/bank-transactions", json=payload, headers=USER_HEADERS)
        second = client.post("/api/bank-transactions", json=payload, headers=USER_HEADERS)

        assert first.status_code in (200, 201), first.text
        assert second.status_code in (200, 201), second.text
        assert first.json()["id"] != second.json()["id"]
        rows = db.query(BankTransaction).filter(
            BankTransaction.bank_account_id == bank_id,
            BankTransaction.amount_l1 == Decimal("300.00"),
        ).all()
        assert len(rows) == 2
        assert all(row.client_request_id_l1 is None for row in rows)

    def test_same_key_with_different_content_is_rejected(self, client, db):
        """同键撞到不同内容：按重复提交拒绝（照 Payment 幂等键口径），不覆盖原流水。"""
        bank_id = _bank_account(client)

        first = client.post("/api/bank-transactions", json=_txn_payload(
            bank_id, key="TXN-IDEM-CONFLICT"), headers=USER_HEADERS)
        assert first.status_code in (200, 201), first.text
        first_id = first.json()["id"]

        conflict = client.post("/api/bank-transactions", json=_txn_payload(
            bank_id, amount="999.00", key="TXN-IDEM-CONFLICT"), headers=USER_HEADERS)

        assert conflict.status_code == 409, conflict.text
        rows = db.query(BankTransaction).filter(
            BankTransaction.client_request_id_l1 == "TXN-IDEM-CONFLICT",
        ).all()
        assert len(rows) == 1
        assert rows[0].id == first_id

    def test_unique_index_blocks_duplicate_row(self, db):
        """同账本同请求号不可替换，另核实唯一索引覆盖非空请求号。"""
        from sqlalchemy import inspect

        db.add(BankAccount(id=990001, account_id=1, bank_name="索引兜底银行",
                           account_number="UQ-IDX-990001", balance_l4=Decimal("0.00")))
        db.flush()
        base = dict(
            account_id=1,
            bank_account_id=990001,
            transaction_type="inflow",
            amount_l1=Decimal("100.00"),
            balance_after_l4=Decimal("100.00"),
            transaction_date_l1=datetime(2026, 6, 15),
            description="唯一索引兜底",
            flow_category_l2="operating",
            is_reversed=False,
        )
        db.add(BankTransaction(client_request_id_l1="idx-txn-001", **base))
        db.flush()
        db.add(BankTransaction(client_request_id_l1="idx-txn-001", **base))
        with pytest.raises(IntegrityError) as exc_info:
            db.flush()
        assert "已确认单据禁止改写或物理删除：bank_transactions" in str(exc_info.value)
        db.rollback()
        indexes = {idx["name"]: idx for idx in inspect(db.bind).get_indexes("bank_transactions")}
        index = indexes["uq_bank_transactions_account_client_request_l1"]
        assert index["unique"] and index["column_names"] == ["account_id", "client_request_id_l1"]
        assert str(index["dialect_options"]["sqlite_where"]) == "client_request_id_l1 IS NOT NULL"
