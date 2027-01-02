"""R2b 错误规范收尾：R2a 射程外登记的 raw 异常形状（Error-AP1）。

钉住的形状：
- cash_flow_check（services/accounting_checks.py）：异常出口 violations 只给
  语义化话术，不拼 str(e)；
- 银行流水列表（routers/bank_transactions.py）：序列化异常的 message 不带
  异常原文；
- 热备份（routers/backup.py）：备份失败的 message 不带异常原文；
- dispatch_safe（commands/base.py）：error_msg 缺省时用户可见面给语义化话术，
  异常原文走 inventory 日志通道，不进响应。
"""
import logging
import uuid

import pytest

from errors import BusinessError, ErrorCode
from helpers import make_headers

HEADERS = make_headers(operator="user")


def _unwrap_error(resp) -> dict:
    payload = resp.json()
    body = payload.get("entity") if isinstance(payload.get("entity"), dict) else payload
    if "error" in body:
        return body["error"]
    raise AssertionError(f"响应不是错误信封: {payload}")


class TestCashFlowCheckViolationSemantic:
    """C-1：cash_flow_check 异常出口 violations 语义化，不拼 str(e)"""

    def test_check_failure_hides_raw_exception(self, client, monkeypatch):
        from services import accounting_checks

        def boom(*args, **kwargs):
            raise RuntimeError("SECRET-CF-DRIFT: select * from account_move")

        monkeypatch.setattr(accounting_checks, "read_cash_flow_statement", boom)
        resp = client.get("/api/accounting/cash-flow",
                          params={"start_date": "2026-01-01", "end_date": "2026-01-31"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        payload = repr(resp.json())
        assert "SECRET-CF-DRIFT" not in payload, payload
        body = resp.json()
        body = body.get("entity", body) if isinstance(body.get("entity"), dict) else body
        assert body["valid"] is False
        assert body["violations"] == ["生成现金流量表失败"], body["violations"]


class TestBankTransactionListSemantic:
    """C-2：银行流水列表序列化失败的 message 不带异常原文"""

    def _seed_transaction(self, db):
        import models
        account = models.BankAccount(
            account_id=1, bank_name="R2B银行", account_number=f"R2B{uuid.uuid4().hex[:8]}",
            balance_l4=0,
        )
        db.add(account)
        db.flush()
        db.add(models.BankTransaction(is_reversed=False,
            account_id=1, bank_account_id=account.id, transaction_type="inflow",
            amount_l1=100, balance_after_l4=100,
            transaction_date_l1=__import__("datetime").datetime(2026, 6, 1),
            description="R2B 语义化取证", source_type="receipt", source_id=1,
            flow_category_l2="operating",
        ))
        db.commit()
        return account.id

    def test_list_serialization_failure_hides_raw_exception(self, client, db, monkeypatch):
        import routers.bank_transactions as bt

        bank_account_id = self._seed_transaction(db)

        class FakeOut:
            @classmethod
            def model_validate(cls, obj):
                raise RuntimeError("SECRET-BANK-DRIFT: bad decimal payload")

        monkeypatch.setattr(bt, "BankTransactionOut", FakeOut)
        resp = client.get("/api/bank-transactions",
                          params={"bank_account_id": bank_account_id}, headers=HEADERS)
        assert resp.status_code == 500, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.INTERNAL_ERROR.value
        assert "SECRET-BANK-DRIFT" not in repr(resp.json()), resp.text
        assert err["message"] == "银行流水数据格式异常", err["message"]


class TestBackupSemantic:
    """C-3：热备份失败的 message 不带异常原文"""

    def test_hot_backup_failure_hides_raw_exception(self, client, tmp_path, monkeypatch):
        import routers.backup as bk

        monkeypatch.setattr(bk, "BACKUP_ROOT", str(tmp_path))

        def boom(*args, **kwargs):
            raise RuntimeError("SECRET-BACKUP-DRIFT: db locked")

        monkeypatch.setattr(bk, "_backup_db", boom)
        resp = client.post("/api/backup/hot", headers=HEADERS)
        assert resp.status_code == 500, resp.text
        err = _unwrap_error(resp)
        assert err["code"] == ErrorCode.INTERNAL_ERROR.value
        assert "SECRET-BACKUP-DRIFT" not in repr(resp.json()), resp.text
        assert err["message"] == "热备份失败", err["message"]


@pytest.fixture
def signed_command_db(db):
    """直接派发探针也使用真实管理员令牌和账套授权。"""
    from factories import ensure_default_account
    from test_support.command_session import signed_in

    ensure_default_account(db, account_id=1)
    with signed_in(db, 1):
        yield db


class TestDispatchSafeSemantic:
    """C-4：dispatch_safe 缺省 error_msg 时用户可见面语义化，原文进日志不进响应"""

    @pytest.fixture
    def failing_command(self):
        from commands.base import Command, CommandHandler, NO_BUSINESS_DATE, register, _registry
        from test_support.command_impact import READ_ONLY_PROBE_IMPACT
        from commands.contract import (
            AuditRecord, CommandContract, ValidationCheck,
        )

        def _noop(cmd, db):
            return None

        class _R2bBoomCommand(Command):
            account_id: int = 1
            operator: str = "user"
            # 本探针只验证 dispatch_safe 的 ValueError 包装，不写入任何业务日期
            business_date_field = NO_BUSINESS_DATE
            contract = CommandContract(
                impact=READ_ONLY_PROBE_IMPACT,
                validation=(ValidationCheck("shape", _noop),),
                audit=lambda cmd, db, result: (
                    AuditRecord(operation="create", entity_type="probe",
                                entity_id=1, detail="探针审计"),),
            )

        @register(_R2bBoomCommand)
        class _R2bBoomHandler(CommandHandler):
            def handle(self, cmd, db):
                raise ValueError("SECRET-DISPATCH-DRIFT: row missing")

        try:
            yield _R2bBoomCommand
        finally:
            _registry.pop(_R2bBoomCommand, None)

    def test_default_error_msg_is_semantic_and_raw_goes_to_log(
            self, signed_command_db, failing_command, caplog):
        db = signed_command_db
        from commands.base import dispatch_safe

        with caplog.at_level(logging.ERROR, logger="inventory"):
            # 钉具体异常类型：裸 Exception 下 AttributeError 也算通过，
            # 而后面的 .data 断言会以 AttributeError 报错而非给出有用失败
            with pytest.raises(BusinessError) as exc:
                dispatch_safe(failing_command(account_id=1, operator="user"), db)
        assert exc.value.code is ErrorCode.VALIDATION_ERROR, exc.value.code
        details = exc.value.data.get("details")
        assert "SECRET-DISPATCH-DRIFT" not in details, details
        assert details == "操作失败，请检查输入数据", details
        assert exc.value.code == ErrorCode.VALIDATION_ERROR
        # 原文保留在 inventory 日志通道
        assert "SECRET-DISPATCH-DRIFT" in caplog.text, caplog.text

    def test_explicit_error_msg_still_wins(self, signed_command_db, failing_command):
        db = signed_command_db
        from commands.base import dispatch_safe

        with pytest.raises(BusinessError) as exc:
            dispatch_safe(failing_command(account_id=1, operator="user"), db, "指定话术原样透出")
        assert exc.value.code is ErrorCode.VALIDATION_ERROR, exc.value.code
        assert exc.value.data.get("details") == "指定话术原样透出", exc.value.data
