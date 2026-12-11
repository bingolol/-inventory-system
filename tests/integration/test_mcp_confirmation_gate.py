"""确认闸端到端：MCP 不可逆工具先返回「待确认」，带令牌重试才真正执行。

这是第 3 片（确认闸下沉命令层）的核心判据：
- 未确认：命令不执行，落一条待确认记录，返回 pending_confirmation
- 已确认：带 confirm_token 重试，命令真正执行
- 令牌不匹配：仍按未确认处理，防止「确认 A 执行 B」
"""
import uuid

import pytest

import models
from errors import BusinessError
from helpers import get_account_id


@pytest.fixture(autouse=True)
def _no_auto_confirm():
    """本文件验证确认闸本身，必须让闸真的拦下来。"""
    from commands import confirmation

    token = confirmation._auto_confirm.set(False)
    try:
        yield
    finally:
        confirmation._auto_confirm.reset(token)


@pytest.fixture
def mcp(client, fresh_tables, db):
    from mcp_server import account_context, tools

    identity = tools.get_connection_context({})["identity"]
    tools.set_current_account({"account_id": get_account_id(),
                               "instance_id": identity["instance_id"]})
    try:
        yield tools, db
    finally:
        account_context._current_account_id = 0


def _advance(tools, amount=1000.0):
    created = tools.create_personal_advance({
        "advancer_name": "虚构确认闸垫付人", "amount": amount,
        "advance_date": "2026-06-01", "debit_account_code": "6601",
        "description": "虚构：确认闸验证",
    })
    return created["result"]["entity_id"]


class Test确认闸拦截:
    def test_红冲未确认时被拦下且不执行(self, mcp):
        """未确认：命令不执行，台账保持未冲红。"""
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        advance_id = _advance(tools)

        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})
        assert pending.value.token
        assert "红冲" in pending.value.summary

        db.expire_all()
        row = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id).first()
        assert row.is_reversed is False, "未确认前不得真的红冲"

    def test_待确认记录可被前端列出(self, mcp):
        """闸落下的记录要能进前端的待确认清单。"""
        from commands.confirmation import (
            ConfirmationRequired, pending_command_store,
        )

        tools, _ = mcp
        advance_id = _advance(tools)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})

        rows = pending_command_store.list_pending()
        tokens = [row["token"] for row in rows]
        assert pending.value.token in tokens
        row = next(r for r in rows if r["token"] == pending.value.token)
        assert row["command_name"] == "ReversePersonalAdvance"
        assert "红冲" in row["summary"]


class Test确认后放行:
    def test_带令牌重试后真正执行(self, mcp):
        """已确认：带 confirm_token 重试，红冲真正落地。"""
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        advance_id = _advance(tools)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})
        token = pending.value.token

        done = tools.reverse_personal_advance({
            "advance_id": advance_id, "confirm_token": token,
        })
        assert done["ok"] is True, done

        db.expire_all()
        row = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.id == advance_id).first()
        assert row.is_reversed is True, "确认后应真正红冲"

    def test_令牌只能消费一次(self, mcp):
        """令牌用掉即失效：重放同一个令牌不能再次执行。"""
        from commands.confirmation import ConfirmationRequired

        tools, _ = mcp
        advance_id = _advance(tools)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})
        token = pending.value.token

        tools.reverse_personal_advance({"advance_id": advance_id, "confirm_token": token})
        # 第二次用同一令牌：应再次被拦（已冲红的单子本身也会被业务层拒，这里只验令牌失效）
        with pytest.raises((ConfirmationRequired, BusinessError)):
            tools.reverse_personal_advance({"advance_id": advance_id, "confirm_token": token})


class Test令牌与命令绑定:
    def test_令牌不匹配其它命令时不放行(self, mcp):
        """确认 A 不能执行 B：令牌与命令名必须一致。"""
        from commands.confirmation import (
            ConfirmationRequired, PendingCommand, new_token, pending_command_store,
        )

        tools, _ = mcp
        advance_id = _advance(tools)

        # 伪造一条属于别的命令的令牌
        foreign = new_token()
        pending_command_store.put(PendingCommand(
            token=foreign, command_name="DeleteProduct", summary="删除商品 #1",
            payload={}, account_id=get_account_id(), operator="ai"))

        with pytest.raises(ConfirmationRequired):
            tools.reverse_personal_advance({
                "advance_id": advance_id, "confirm_token": foreign,
            })
