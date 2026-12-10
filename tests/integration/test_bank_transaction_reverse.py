"""银行流水 HTTP 红冲端点行为（#302）。

照现有命令全射程：手录流水无凭证 → 镜像流水冲红；AI 侧 HTTP 写通道已关闭（403）。
"""
from decimal import Decimal
import uuid

import models
from operation_result import EntityType


class TestBankTransactionReverse:
    def _create_manual_tx(self, client):
        client.headers["X-Account-ID"] = "1"
        acct = client.post("/api/bank-accounts", json={
            "bank_name": "测试银行",
            "account_number": f"6222{uuid.uuid4().hex[:8]}",
            "balance": 0,
        })
        assert acct.status_code == 200, acct.text
        bank_id = acct.json()["id"]
        tx = client.post("/api/bank-transactions", json={
            "bank_account_id": bank_id,
            "transaction_type": "inflow",
            "amount": 100,
            "transaction_date": "2026-07-01",
        })
        assert tx.status_code == 200, tx.text
        return bank_id, tx.json()["id"]

    def test_user_reverse_creates_mirror_flow(self, client, db):
        _, tx_id = self._create_manual_tx(client)
        resp = client.post(f"/api/bank-transactions/{tx_id}/reverse")
        assert resp.status_code == 200, resp.text
        mirror = db.query(models.BankTransaction).filter(
            models.BankTransaction.source_type == EntityType.REVERSAL.value,
            models.BankTransaction.source_id == tx_id,
        ).first()
        assert mirror is not None, "红冲应生成镜像流水"
        assert mirror.transaction_type == "outflow"
        assert Decimal(str(mirror.amount_l1)) == Decimal("100.0")

    def test_repeat_reverse_idempotent(self, client, db):
        _, tx_id = self._create_manual_tx(client)
        assert client.post(f"/api/bank-transactions/{tx_id}/reverse").status_code == 200
        assert client.post(f"/api/bank-transactions/{tx_id}/reverse").status_code == 200
        mirrors = db.query(models.BankTransaction).filter(
            models.BankTransaction.source_type == EntityType.REVERSAL.value,
            models.BankTransaction.source_id == tx_id,
        ).all()
        assert len(mirrors) == 1, "重复红冲只落一笔镜像流水"

    def test_ai_reverse_over_http_is_blocked(self, client):
        """AI 侧 HTTP 写通道已关闭：红冲这类危险写对 ai 直接 403，不走确认闸。

        系统只接受前端（X-Operator: user）与 MCP 两个入口；AI 要红冲流水
        请走 MCP 的 reverse_bank_transaction 工具，不再经 HTTP 确认闸。
        """
        _, tx_id = self._create_manual_tx(client)
        resp = client.post(f"/api/bank-transactions/{tx_id}/reverse",
                           headers={"X-Operator": "ai"})
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "ENDPOINT_NOT_ALLOWED_FOR_AI"
        assert "MCP" in resp.json()["error"]["ai_instruction"]

    def test_interest_entry_reverse_creates_mirror_flow(self, client, db):
        client.headers["X-Account-ID"] = "1"
        acct = client.post("/api/bank-accounts", json={
            "bank_name": "测试银行",
            "account_number": f"6222{uuid.uuid4().hex[:8]}",
            "balance": 0,
        })
        assert acct.status_code == 200, acct.text
        bank_id = acct.json()["id"]
        entry = client.post("/api/bank/entry", json={
            "entry_type": "interest_income", "amount": 50,
            "transaction_date": "2026-07-01", "bank_account_id": bank_id,
        })
        assert entry.status_code == 200, entry.text
        fee_tx = db.query(models.BankTransaction).filter(
            models.BankTransaction.bank_account_id == bank_id,
        ).order_by(models.BankTransaction.id.desc()).first()
        assert fee_tx is not None, "利息入账应生成银行流水"
        resp = client.post(f"/api/bank-transactions/{fee_tx.id}/reverse")
        assert resp.status_code == 200, resp.text
        mirror = db.query(models.BankTransaction).filter(
            models.BankTransaction.source_type == EntityType.REVERSAL.value,
            models.BankTransaction.source_id == fee_tx.id,
        ).first()
        assert mirror is not None, "利息红冲应生成镜像流水"