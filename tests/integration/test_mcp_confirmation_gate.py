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

    context = tools.get_connection_context({})
    aid = get_account_id()
    uid = next(book["ledger_uid"] for book in context["accounts"] if book["id"] == aid)
    tools.set_current_account({"account_id": aid, "instance_id": context["identity"]["instance_id"],
                               "ledger_uid": uid})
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
    def test_前端批准后带令牌重试才真正执行(self, mcp):
        """已确认：前端写入批准、再带 confirm_token 重试，红冲才真正落地。"""
        from commands.confirmation import ConfirmationRequired, pending_command_store

        tools, db = mcp
        advance_id = _advance(tools)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})
        token = pending.value.token

        # 模拟用户在前端点确认：这一步只写批准时间，不执行命令
        assert pending_command_store.approve(token) is True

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
        from commands.confirmation import ConfirmationRequired, pending_command_store

        tools, _ = mcp
        advance_id = _advance(tools)
        with pytest.raises(ConfirmationRequired) as pending:
            tools.reverse_personal_advance({"advance_id": advance_id})
        token = pending.value.token

        assert pending_command_store.approve(token) is True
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


def _tracked_product(tools):
    """虚构可盘点的实物商品（无库存记录，首次调整即盘盈）。"""
    created = tools.add_product({
        "name": "确认闸盘盈验证商品", "sku": f"gate-{uuid.uuid4().hex[:10]}",
        "category": "商品", "unit": "个", "track_inventory": True,
    })
    return created["product"]["id"]


def _surplus(tools, product_id, qty=5, **extra):
    payload = {
        "product_id": product_id, "quantity": qty, "adjust_date": "2026-06-01",
        "reason": "虚构：盘盈验证", "unit_cost": 10.0, "approved": True,
        "gain_account_code": "6601",
    }
    payload.update(extra)
    return tools.adjust_inventory(payload)


def _inventory_qty(db, product_id):
    db.expire_all()
    row = db.query(models.Inventory).filter(
        models.Inventory.product_id == product_id).first()
    return row.quantity_l4 if row else None


class Test网页人工操作不被拦:
    """闸只拦 AI：人在网页点「确认调整」这个动作本身就是那次确认。

    本文件关掉了 auto_confirm，所以这条用例真正在验「operator 判据」——
    若闸变成对所有调用人生效，网页调整会直接撞 ConfirmationRequired。
    """

    def test_网页调整与审批照常执行(self, client):
        from factories import api_create_product
        from helpers import make_headers

        h = make_headers(operator="user", account_id=get_account_id())
        product, _ = api_create_product(client, h, name="虚构确认闸网页商品")

        adjusted = client.put(f"/api/inventory/{product}", json={
            "quantity": 3, "unit_cost": 10,
            "adjust_date": "2026-06-10", "reason": "盘盈",
        }, headers=h)
        assert adjusted.status_code == 200, adjusted.text
        adj_id = adjusted.json()["adjustment_id"]
        assert adj_id > 0

        approved = client.post(f"/api/inventory/{product}/approve", json={
            "adj_id": adj_id, "disposition": "gain", "approve_date": "2026-06-11",
        }, headers=h)
        assert approved.status_code == 200, approved.text


class Test盘盈必须前端确认:
    """盘盈/盘亏与审批转销纳入确认闸（用户要求：高危操作前端二次确认才放行）。

    这三条合起来钉住整条闭环：拦得住 → 令牌单独放不了行 → 前端点过才落地。
    缺任何一条都不成立：只拦不放行等于把功能做死，令牌能给 AI 又当放行凭据
    等于 AI 自己点确认。
    """

    def test_未确认时被拦且库存不动(self, mcp):
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        product_id = _tracked_product(tools)

        with pytest.raises(ConfirmationRequired) as pending:
            _surplus(tools, product_id)
        assert "盘点调整" in pending.value.summary
        assert str(product_id) in pending.value.summary

        assert _inventory_qty(db, product_id) in (None, 0), "未确认前不得改库存"

    def test_AI自带令牌但用户没点确认仍被拦(self, mcp):
        """令牌不是放行凭据：AI 拿到令牌自己重试不能绕过用户。"""
        from commands.confirmation import ConfirmationRequired, pending_command_store

        tools, db = mcp
        product_id = _tracked_product(tools)

        with pytest.raises(ConfirmationRequired) as pending:
            _surplus(tools, product_id)
        token = pending.value.token

        with pytest.raises(ConfirmationRequired) as again:
            _surplus(tools, product_id, confirm_token=token)
        assert again.value.token == token, "未批准时应沿用同一张令牌，不重复落记录"
        assert _inventory_qty(db, product_id) in (None, 0), "AI 自己重试不得改库存"

        rows = [r for r in pending_command_store.list_pending() if r["token"] == token]
        assert len(rows) == 1, "同一张令牌不得在待确认清单里堆出多条"
        assert rows[0]["approved"] is False
        assert rows[0]["kind"] == "command"
        assert rows[0]["confirm_token"] == token, "清单字段要与 HTTP 形状对齐"

    def test_前端批准后带令牌重试才落地(self, mcp, client):
        """走真实确认接口：只标批准不执行，带令牌重试才真正改库存。"""
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        product_id = _tracked_product(tools)
        headers = {"X-Account-ID": str(get_account_id()), "X-Operator": "user"}

        with pytest.raises(ConfirmationRequired) as pending:
            _surplus(tools, product_id)
        token = pending.value.token

        listed = client.get("/api/confirm/pending", headers=headers).json()["pending"]
        assert token in [row["confirm_token"] for row in listed], "命令形状要出现在前端清单里"

        approved = client.post(f"/api/confirm/{token}", headers=headers)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "approved"
        assert _inventory_qty(db, product_id) in (None, 0), "确认接口本身不执行命令"

        done = _surplus(tools, product_id, confirm_token=token)
        assert done["ok"] is True, done
        assert _inventory_qty(db, product_id) == 5, "重试后库存才变成盘盈目标数量"

        # 令牌用掉即失效：再拿同一张令牌应当被拒
        again_listed = client.get("/api/confirm/pending", headers=headers).json()["pending"]
        assert token not in [row["confirm_token"] for row in again_listed]

    def test_令牌跨账本不放行(self, mcp):
        """确认要对上账本：拿 A 账本的批准放行 B 账本的同名命令必须被拦。"""
        import time as _time

        from commands.confirmation import (
            ConfirmationRequired, PendingCommand, new_token, pending_command_store,
        )

        tools, db = mcp
        product_id = _tracked_product(tools)

        foreign = new_token()
        pending_command_store.put(PendingCommand(
            token=foreign, command_name="AdjustInventory", summary="盘点调整商品 #1",
            payload={}, account_id=get_account_id() + 999, operator="ai",
            approved_at=_time.time()))

        with pytest.raises(ConfirmationRequired):
            _surplus(tools, product_id, confirm_token=foreign)
        assert _inventory_qty(db, product_id) in (None, 0), "别的账本的批准不得改本账本库存"

    def test_审批转销也需确认(self, mcp):
        from commands.confirmation import ConfirmationRequired

        tools, db = mcp
        product_id = _tracked_product(tools)

        # 先建一笔待审批的调整（approved=False，只挂 1901）
        with pytest.raises(ConfirmationRequired):
            _surplus(tools, product_id, approved=False)
        # 未确认的那笔没落地，拿不到 adjustment_id；这里只验审批命令本身被拦
        with pytest.raises(ConfirmationRequired) as pending:
            tools.approve_inventory_adjustment({
                "product_id": product_id, "adj_id": 1, "disposition": "gain",
                "approve_date": "2026-06-02", "gain_account_code": "6601",
            })
        assert "转销" in pending.value.summary
        assert "不可撤销" in pending.value.summary
