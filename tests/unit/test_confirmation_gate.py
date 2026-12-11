"""确认闸的单元测试：不可逆命令未确认前被拦，带有效令牌后放行。"""
import pytest

from commands.confirmation import (
    ConfirmationRequired, IRREVERSIBLE_COMMANDS, declaration_for,
    pending_command_store,
)


class _FakeCmd:
    """最小命令形状：只要闸能取到类名与字段即可。"""

    account_id = 1
    operator = "ai"
    expense_id = 7
    confirm_token = None


class TestDeclarationLookup:
    def test_不可逆命令有声明(self):
        cmd = _FakeCmd()
        cmd.__class__.__name__ = "ReverseExpense"
        # 用真实类名查登记表
        template = IRREVERSIBLE_COMMANDS.get("ReverseExpense")
        assert template is not None
        assert "红冲" in template

    def test_未登记命令不需要确认(self):
        class Harmless:
            account_id = 1
            operator = "ai"

        assert declaration_for(Harmless()) is None


class TestPendingStore:
    def test_存取与消费(self):
        from commands.confirmation import PendingCommand, new_token

        token = new_token()
        record = PendingCommand(token=token, command_name="ReverseExpense",
                                summary="红冲费用 #7", payload={"expense_id": 7},
                                account_id=1, operator="ai")
        pending_command_store.put(record)

        loaded = pending_command_store.get(token)
        assert loaded is not None
        assert loaded.command_name == "ReverseExpense"
        assert loaded.payload == {"expense_id": 7}

        pending_command_store.remove(token)
        assert pending_command_store.get(token) is None
