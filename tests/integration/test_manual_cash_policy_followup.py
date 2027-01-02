"""Pause-sensitive handlers must fail before even accessing a session."""
from types import SimpleNamespace

import pytest

from commands.finance_commands import (
    CreateCashFlowTransactionHandler, CreateOpeningBalanceHandler,
    DeleteCashFlowTransactionHandler, ReverseCashFlowTransactionHandler,
    ReverseJournalHandler, UpdateCashFlowTransactionHandler,
)
from errors import BusinessError, ErrorCode


class NoSession:
    def __getattr__(self, field):
        raise AssertionError(f"paused operation attempted session access: {field}")


@pytest.mark.parametrize("handler", [
    CreateCashFlowTransactionHandler, UpdateCashFlowTransactionHandler,
    DeleteCashFlowTransactionHandler, ReverseCashFlowTransactionHandler,
])
def test_manual_cash_gate_precedes_session_io(handler):
    with pytest.raises(BusinessError) as rejection:
        handler().handle(SimpleNamespace(), NoSession())
    assert rejection.value.code == ErrorCode.VALIDATION_ERROR
    assert "未开放" in rejection.value.message


def test_cash_cannot_enter_via_generic_voucher_or_nonzero_opening():
    # 通用冲红命令的入口闸按来源类型生效：现金流来源在碰数据库之前就拒绝
    with pytest.raises(BusinessError, match="未开放"):
        ReverseJournalHandler().handle(
            SimpleNamespace(source_type="cash_flow", source_id=5), NoSession())
    # 非银行来源不能通过凭证单边红冲；原业务正式更正不受此边界影响。
    with pytest.raises(BusinessError) as nonbank:
        ReverseJournalHandler().handle(
            SimpleNamespace(account_id=1, source_type="expense", source_id=5,
                            reversal_date=None, force=False), NoSession())
    assert nonbank.value.code == ErrorCode.JOURNAL_REVERSAL_INVALID
    # 允许核验银行原件，但不先承诺红冲成功，也不跳过真实原件检查。
    with pytest.raises(AssertionError, match="session access"):
        ReverseJournalHandler().handle(
            SimpleNamespace(account_id=1, source_type="receipt", source_id=5,
                            reversal_date=None, force=False), NoSession())
    with pytest.raises(BusinessError, match="未开放"):
        CreateOpeningBalanceHandler().handle(SimpleNamespace(cash_balance="1.00"), NoSession())


def test_bank_fee_missing_target_does_not_lookup_or_choose_first_account():
    from commands.bank_commands import CreateBankEntry, CreateBankEntryHandler

    cmd = CreateBankEntry(account_id=1, operator="test", entry_type="bank_fee", amount=2)
    with pytest.raises(BusinessError) as rejection:
        CreateBankEntryHandler().handle(cmd, NoSession())
    assert rejection.value.code == ErrorCode.TRUTH_SOURCE_FIELD_MISSING
    assert rejection.value.data["field"] == "bank_account_id"


def test_project_cash_and_inventory_cash_voucher_are_blocked_before_writes():
    from commands.project_commands import CreateProjectCostEntryHandler
    from engine_journal import JournalEngine
    from enums import ProjectCostChannel

    with pytest.raises(BusinessError, match="未开放"):
        CreateProjectCostEntryHandler().handle(
            SimpleNamespace(data=SimpleNamespace(channel=ProjectCostChannel.CASH)), NoSession())

    with pytest.raises(BusinessError, match="未开放"):
        JournalEngine(NoSession()).post(1, "receipt", {
            "amount": "3", "date": "2026-07-25", "source_model": "receipt", "source_id": 3,
        })


def test_project_cash_is_rejected_in_mcp_prepare(monkeypatch):
    from enums import ProjectCostChannel
    from mcp_server import tools

    monkeypatch.setattr(tools, "_project_payload", lambda *args: SimpleNamespace(channel=ProjectCostChannel.CASH))
    with pytest.raises(BusinessError, match="未开放"):
        tools._create_project_cost_entry_prepare({"channel": "cash", "dry_run": True})


def test_project_cash_replay_is_rejected_before_session_io():
    from commands.project_commands import CreateProjectCostEntry
    from enums import ProjectCostChannel

    # 不能仅靠同键历史记录绕过停用策略。
    cmd = CreateProjectCostEntry(account_id=1, operator="test",
        data=SimpleNamespace(channel=ProjectCostChannel.CASH, idempotency_key="same-old-key"))
    with pytest.raises(BusinessError, match="未开放") as rejection:
        cmd.replay_if_already_applied(NoSession())
    assert rejection.value.code == ErrorCode.VALIDATION_ERROR


def test_project_current_payable_replay_does_not_trigger_cash_gate():
    from commands.project_commands import CreateProjectCostEntry
    from enums import ProjectCostChannel

    cmd = CreateProjectCostEntry(account_id=1, operator="test",
        data=SimpleNamespace(channel=ProjectCostChannel.PAYABLE, idempotency_key=None))
    assert cmd.replay_if_already_applied(NoSession()) is None


def test_project_cash_same_payable_key_http_is_rejected_without_financial_effect(client, db, fresh_tables):
    import models
    from models_finance import AccountMove
    from helpers import make_headers

    headers = make_headers(account_id=1)
    project = client.post("/api/projects", headers=headers,
                          json={"name": "合成现金门禁", "status": "active"})
    assert project.status_code == 200, project.text
    payload = {"project_id": project.json()["data"]["id"], "entry_type": "outsource_services",
               "entry_date": "2026-06-10", "amount": "9.00",
               "withholding_tax_amount": "0", "channel": "payable",
               "idempotency_key": "cash-denied-even-on-replay"}
    first = client.post("/api/projects/cost-entries", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    db.expire_all()
    before = (db.query(models.ProjectCostEntry).count(), db.query(AccountMove).count(),
              db.query(models.BankTransaction).count())
    rejected = client.post("/api/projects/cost-entries", headers=headers, json={**payload, "channel": "cash"})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "未开放" in rejected.json()["error"]["message"]
    db.expire_all()
    assert (db.query(models.ProjectCostEntry).count(), db.query(AccountMove).count(),
            db.query(models.BankTransaction).count()) == before
    replay = client.post("/api/projects/cost-entries", headers=headers, json=payload)
    assert replay.status_code == 200 and replay.json()["entity_id"] == first.json()["entity_id"], replay.text
    db.expire_all()
    assert (db.query(models.ProjectCostEntry).count(), db.query(AccountMove).count(),
            db.query(models.BankTransaction).count()) == before
