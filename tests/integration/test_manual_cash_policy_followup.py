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
    # 其他来源不被误拦：放行到凭证函数，由那里开始访问会话
    with pytest.raises(AssertionError, match="session access"):
        ReverseJournalHandler().handle(
            SimpleNamespace(account_id=1, source_type="expense", source_id=5,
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
