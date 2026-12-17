"""Synthetic bank slips via the MCP stdio server and the web API.
Independent time basis: policy.business_date, Beijing; never infer Unix timestamps from a bank day.
"""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal

from helpers import get_account_id, make_headers
from tests.integration.test_mcp_bank_recognition_context import _bank_id, bank_session, snapshot

TOOL = "create_bank_transaction"
URL = "/api/bank-transactions"


def slip(bank, when, key):
    return dict(bank_account_id=bank, amount="57.16", transaction_type="inflow",
                transaction_date=when, client_request_id_l1=key, description="虚构对账单流入")


def web(client, facts):
    return client.post(URL, json=facts, headers=make_headers(account_id=get_account_id()))


def test_slip_calendar_vs_number(client, db, tmp_path):
    b = _bank_id(client)
    before = snapshot(db)

    async def test():
        observed = []
        async with bank_session(db, tmp_path) as call:
            for n, when in enumerate(["20260930", 20260930]):
                facts = slip(b, when, f"probe-num-mcp{n}")
                pre = await call(TOOL, **facts, dry_run=True)
                ans = await call(TOOL, **facts)
                response = web(client, slip(b, when, f"probe-num-http{n}"))
                print("AMBIGUOUS", type(when).__name__, "preview", pre.get("transaction_date"),
                      "MCP", ans.get("result", {}).get("transaction_date"), "HTTP",
                      response.status_code, response.json().get("transaction_date"))
                observed.append((pre.get("error", {}).get("code"), ans.get("error", {}).get("code"), response.status_code))
        assert observed == [("VALIDATION_ERROR", "VALIDATION_ERROR", 422)]*2
        assert snapshot(db) == before
    asyncio.run(test())


def test_slip_mcp_http_timezone_and_changed_fact(client, db, tmp_path):
    b = _bank_id(client)
    before = snapshot(db)
    when = "2026-09-30T16:04:01Z"  # 北京时间10月1日00:04:01
    facts = slip(b, when, "probe-midnight")

    async def test():
        async with bank_session(db, tmp_path) as call:
            preview = await call(TOOL, **facts, dry_run=True)
            assert snapshot(db) == before
            posted = await call(TOOL, **facts)
            row_id = posted["result"]["id"]
            after = snapshot(db)
            replay = web(client, facts)
            assert replay.status_code == 200 and replay.json()["id"] == row_id
            checks = []
            for dry in (True, False):
                ans = await call(TOOL, **{**facts, "amount": "57.61"}, dry_run=dry)
                checks.append(ans.get("error", {}).get("code"))
                assert snapshot(db) == after
            print("DATE", preview["transaction_date"], posted["result"]["transaction_date"],
                  replay.json()["transaction_date"], "changed amount preview/formal", checks)
            assert checks == ["DUPLICATE_ENTRY", "DUPLICATE_ENTRY"]
            assert preview["transaction_date"] == "2026-10-01"
            assert posted["result"]["transaction_date"].startswith("2026-10-01T00:04:01")
            old = await call(TOOL, **facts, dry_run=True)
            assert old["existing_transaction_id"] == row_id and old["transaction_date"] == "2026-10-01"
            assert (await call("list_bank_transactions", date_from="2026-09-30", date_to="2026-09-30"))["bank_transactions"] == []
            active = (await call("list_bank_transactions", date_from="2026-10-01", date_to="2026-10-01"))["bank_transactions"]
            assert len(active) == 1 and active[0]["id"] == row_id
            assert after[2:] == before[2:] and after[0][0][2] == Decimal("57.16")
            assert snapshot(db) == after
        # 第二笔独立事实由网页接口写，非重复上一笔。
        another = web(client, slip(b, when, "distinct-http"))
        assert another.status_code == 200 and another.json()["transaction_date"].startswith("2026-10-01T00:04:01")
        assert snapshot(db)[0][0][2] == Decimal("114.32")
    asyncio.run(test())


def test_slip_legacy_days_read_only(client, db, tmp_path):
    bank = _bank_id(client)

    async def test():
        epoch_day = datetime.fromtimestamp(20260930, timezone.utc).replace(tzinfo=None).isoformat()
        async with bank_session(db, tmp_path) as call:
            for n, (old_day, request_day) in enumerate([
                (epoch_day, "20260930"), ("2026-09-30T16:04:01", "2026-09-30T16:04:01Z"),
            ]):
                # Historical committed state via explicit, ordinary bank-local ISO date.
                historic = web(client, slip(bank, old_day, f"history-{n}"))
                assert historic.status_code == 200
                saved = historic.json()["id"]
                before = snapshot(db)
                request = slip(bank, request_day, f"history-{n}")
                seen = await call(TOOL, **request, dry_run=True)
                replay = await call(TOOL, **request)
                web_reply = web(client, request)
                assert web_reply.status_code == 200 and web_reply.json()["id"] == saved
                assert replay["result"]["id"] == saved and seen["existing_transaction_id"] == saved
                assert seen["transaction_date"] == old_day[:10] and "核对" in seen["message"]
                assert replay["result"]["transaction_date"].startswith(old_day[:10])
                assert "核对" in replay["accounting_hint"]
                assert snapshot(db) == before
                if n == 0:
                    # 旧版两天被误解析成同一天内相邻两秒。不按相同日期猜同一笔。
                    updated = {**request, "transaction_date": "20260929"}
                    for dry in (True, False):
                        refused = await call(TOOL, **updated, dry_run=dry)
                        assert refused["error"]["code"] == "DUPLICATE_ENTRY"
                    assert web(client, updated).status_code == 409
                    assert snapshot(db) == before
                print("LEGACY retained calendar date", old_day[:10], "no new entry")
    asyncio.run(test())
