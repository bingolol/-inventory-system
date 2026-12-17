"""个人银行卡餐费：方向和金额为不同事实；正数金额汇总，不能双重取负或静默舍入。"""
import asyncio
from decimal import Decimal as D

import pytest
from helpers import make_headers
from tests.integration.test_mcp_personal_direction_checked import (
    TX, CHANGE, new_personal, personal_session, state,
)

MEAL = {**TX, "description": "虚构私人银行卡午餐"}
CREATE = "create_personal_txn"


def test_correction_requires_positive_cents_and_confirmed_direction(client, db, tmp_path):
    """“那笔午餐，明细写的 -62.08。我实付62.08。” 确定支出，不应把支出写成负金额。"""
    aid = new_personal(db, 226)
    fields = ({"amount": "-62.08"}, {"amount": "62.085"}, {"amount": "0"})
    async def scenario():
        async with personal_session(db, tmp_path, aid) as call:
            outcomes = []
            for change in fields:
                txid = (await call(CREATE, **MEAL))["result"]["id"]
                before = state(db)
                draft = await call(CHANGE, tx_id=txid, dry_run=True, **change)
                assert before == state(db)
                actual = await call(CHANGE, tx_id=txid, dry_run=False, **change)
                details = (await call("list_personal_transactions"))["personal_transactions"]
                print("MEAL", change, "preview", draft.get("dry_run"), "wrote", actual.get("ok"),
                      "balance", details["sum_balance"])
                outcomes.append((bool(draft.get("error")), bool(actual.get("error")), before == state(db)))
            assert outcomes == [(True, True, True)] * len(fields)
            # “更正为支出62.08，摘要日期照旧。” 原编号重试不多记。
            corrected = await call(CHANGE, tx_id=txid, amount="62.08", dry_run=True)
            assert corrected["amount_with_tax"] == 62.08 and corrected["type"] == "expense"
            assert corrected["date"] == MEAL["date"] and state(db) == before
            result = await call(CHANGE, tx_id=txid, amount="62.08", dry_run=False)
            assert result["ok"]
            after = state(db)
            assert after[1:] == before[1:]
            retry = await call(CHANGE, tx_id=txid, amount="62.08", dry_run=False)
            assert retry["error"]["code"] == "ORDER_NOT_FOUND" and state(db) == after
            checked = (await call("list_personal_transactions"))["personal_transactions"]
            assert checked["total"] == 3 and checked["sum_expense"] == 198.48
            assert checked["sum_balance"] == -198.48 and checked["sum_income"] == 0
            assert all(t["type"] == "expense" and t["category"] == "餐饮" for t in checked["items"])
            print("MEAL VERIFIED", checked["total"], "net", checked["sum_balance"])
    asyncio.run(scenario())


@pytest.mark.parametrize("value", ["-62.08", "62.085", "0"])
def test_web_correction_matches_creation_amount(client, db, value):
    aid = new_personal(db, 226)
    headers = make_headers(account_id=aid)
    created = client.post("/api/personal", json=MEAL, headers=headers).json()
    before = state(db)
    route = "/api/personal/" + str(created["id"])
    rejected = client.put(route, json={"amount": value}, headers=headers)
    print("WEB MEAL", value, "status", rejected.status_code, "stored", rejected.json().get("amount"))
    assert rejected.status_code == 422 and before == state(db)
    changed = client.put(route, json={"amount": "62.08"}, headers=headers)
    assert changed.status_code == 200
    assert D(str(changed.json()["amount"])) == D("62.08")
    assert state(db)[1:] == before[1:]


def test_new_personal_preview_uses_direction_rules(client, db, tmp_path):
    """收入不能记在仅适用支出的分类；先核实一项，明示的日期和金额不用再问。"""
    aid = new_personal(db, 226)
    before = state(db)
    async def scenario():
        async with personal_session(db, tmp_path, aid) as call:
            received = {**MEAL, "type": "income"}
            errors = []
            for dry in (True, False):
                reply = await call(CREATE, dry_run=dry, **received)
                errors.append(reply.get("error", {}).get("code"))
                assert state(db) == before
            print("PERSONAL CREATE incompatible category", errors)
            assert errors == ["PERSONAL_CATEGORY_INVALID"] * 2
            # “不是收入，是支出餐饮。” 只预演。
            draft = await call(CREATE, dry_run=True, **MEAL)
            assert draft["dry_run"] and draft["category"] == "餐饮" and state(db) == before
    asyncio.run(scenario())
