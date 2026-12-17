"""普通首次启用：新公司的两个空账本、虚构银行卡；真 MCP stdio 和隔离库。"""
import asyncio
from decimal import Decimal

import models
from factories import ensure_default_account
from helpers import get_account_id, make_headers
from tests.integration.test_mcp_bank_recognition_context import snapshot
from tests.integration.test_mcp_page_book_context import isolated_session

REGISTER = "add_bank_account"
SETUP = "setup_basic_data"
DEPOSIT = "create_bank_transaction"
BANK = {"bank_name": "虚构公司行", "account_number": "SYNTH-NEW-8605"}


def state(db):
    bank = snapshot(db)
    return (bank, db.query(models.Customer).count(), db.query(models.OpeningBalance).count())


async def bind(call, aid):
    ctx = await call("get_connection_context")
    checked = await call("set_current_account", account_id=aid, instance_id=ctx["identity"]["instance_id"])
    assert checked.get("ok") and checked["current_account"]["id"] == aid


def test_start_blank_without_any_guess(client, db, fresh_tables):
    company = get_account_id()
    alternate = company + 178
    ensure_default_account(db, account_id=alternate, code="syn-second-corp", name="虚构乙账本")
    db.commit()
    blank = state(db)
    assert not blank[0][0] and not blank[0][1] and not blank[-1]

    async def run():
        async with isolated_session(db) as call:
            # “开个银行账户，先别入账。” 有两套账，先明确所属账本；
            # “甲公司，虚构公司行。” 账号仍缺；不编号码、不重复询问银行名称。
            unbound = []
            for dry in [True, False]:
                item = await call(REGISTER, **BANK, dry_run=dry)
                unbound.append(item.get("error", {}).get("code"))
                assert state(db) == blank
            await bind(call, company)
            assert (await call("list_bank_accounts"))["bank_accounts"] == []
            assert (await call("list_bank_transactions"))["bank_transactions"] == []
            attempts = [(REGISTER, {"bank_name": BANK["bank_name"]}),
                        (SETUP, {"bank_account": {"bank_name": BANK["bank_name"]}}),
                        (REGISTER, {**BANK, "balance": "1200.00"})]
            errors = []
            for tool, facts in attempts:
                for dry in [True, False]:
                    answer = await call(tool, **facts, dry_run=dry)
                    errors.append(answer.get("error", {}).get("code"))
                    assert state(db) == blank
            print("FIRST missing ledger", unbound, "missing account or positive opening", errors)
            assert unbound == ["ACCOUNT_SELECTION_REQUIRED"]*2
            assert all(errors)
    asyncio.run(run())


def test_batch_bank_never_drops_supplied_opening(client, db, fresh_tables):
    before = state(db)

    async def run():
        async with isolated_session(db) as call:
            await bind(call, get_account_id())
            # “把客户和公司卡一起建，卡上原来有1200。” 不能当作开新卡零余额成功，先说明期初流程。
            args = dict(customers=["虚构营业部"], bank_account={**BANK, "balance": "1200.00"})
            draft = await call(SETUP, **args, dry_run=True)
            assert state(db) == before
            answer = await call(SETUP, **args, dry_run=False)
            outcomes = [i.get("error", {}).get("code") for i in (draft, answer)]
            print("FIRST batch supplied 1200", outcomes, "stored balances", [str(a[2]) for a in state(db)[0][0]],
                  "additional customers", state(db)[1] - before[1])
            assert outcomes == ["VALIDATION_ERROR", "VALIDATION_ERROR"]
            assert state(db) == before
    asyncio.run(run())


def test_blank_bank_reconnect_find_one_and_read_unverified(client, db, fresh_tables):
    # 按普通网页 API 新建空白公司账本，再通过 MCP 首次登记银行。主账套作为隔离对照。
    old = get_account_id()
    label = "虚构首次启用公司"
    result = client.post("/api/accounts", headers=make_headers("user", account_id=old), json={
        "name": label, "code": "SYN-D-BANK", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert result.status_code == 200
    aid = result.json()["id"]
    assert aid != old
    before = state(db)
    assert not before[0][0] and not before[0][1] and not before[-1]

    async def run():
        async with isolated_session(db) as call:
            ctx = await call("get_connection_context")
            assert [a["id"] for a in ctx["accounts"] if a["name"] == label] == [aid]
            await bind(call, aid)
            preview = await call(REGISTER, **BANK, dry_run=True)
            assert preview["dry_run"] and state(db) == before
            # “只建卡，不知道实际期初。” 不得把账内缓存当成银行原始余额。
            created = await call(REGISTER, **BANK)
            target = created["bank_account"]["id"]
            after = state(db)
            assert after[0][0] == [(target, aid, Decimal("0.00"))]
            assert after[0][1:] == before[0][1:] and after[1:] == before[1:]
            assert (await call("list_bank_transactions"))["bank_transactions"] == []
        async with isolated_session(db) as call:
            await bind(call, aid)
            options = (await call("list_bank_accounts"))["bank_accounts"]
            assert [x["id"] for x in options] == [target]
            assert state(db) == after
            # “刚刚是不是建过了？” 正常只读查到就答；这里另验技术性原样重发不会再建。
            outcomes = []
            for tool, facts in [(REGISTER, BANK), (SETUP, {"bank_account":BANK, "customers":["虚构备用"]})]:
                for dry in [True, False]:
                    response = await call(tool, **facts, dry_run=dry)
                    outcomes.append(response.get("error", {}).get("code"))
            print("FIRST same bank after reconnect", outcomes, "accounts", len(state(db)[0][0]))
            assert all(outcomes) and state(db) == after
            # “收到一笔45.20元转账。” 尚缺到账日和明确收款户。
            bare = dict(transaction_type="inflow", amount="45.20", client_request_id_l1="SYN-FIRST")
            for extra in [{"bank_account_id":target}, {"transaction_date":"2026-10-08"}]:
                for dry in [True, False]:
                    invalid = await call(DEPOSIT, **bare, **extra, dry_run=dry)
                    assert invalid.get("error") and state(db) == after
            # “10月8日进公司行尾号8605，只有这条银行流水，先不生成业务凭证。”
            facts = {**bare, "bank_account_id":target, "transaction_date":"2026-10-08"}
            assert (await call(DEPOSIT, **facts, dry_run=True))["dry_run"] and state(db) == after
            result = (await call(DEPOSIT, **facts))["result"]
            assert Decimal(str(result["amount"])) == Decimal("45.20")
            assert result["balance_status"] == "no_basis" and result["balance_after"] is None
            once = state(db)
            assert once[0][0] == [(target, aid, Decimal("45.20"))]
            assert len(once[0][1]) == 1 and once[0][2:] == before[0][2:]
            replay = await call(DEPOSIT, **facts)
            assert replay["result"]["id"] == result["id"] and state(db) == once
            assert "未核实" in preview["accounting_hint"]
            await bind(call, old)
            assert (await call("list_bank_accounts"))["bank_accounts"] == []
            assert (await call("list_bank_transactions"))["bank_transactions"] == []
            assert state(db) == once
            print("FIRST new HTTP book, MCP confirmed slip +45.20; actual balance unverified; one bank, one slip, zero business vouchers; other book unchanged")
    asyncio.run(run())

def test_first_cards_distinguish_numbers_and_books(client, db, fresh_tables):
    company = get_account_id()
    alternate = company + 178
    ensure_default_account(db, account_id=alternate, code="syn-second-corp", name="虚构乙账本")
    db.commit()
    before = state(db)
    async def run():
        async with isolated_session(db) as call:
            await bind(call, company)
            one = await call(SETUP, bank_account=BANK, customers=["虚构营业部"], dry_run=True)
            assert one.get("dry_run") and state(db) == before
            original = (await call(SETUP, bank_account=BANK, customers=["虚构营业部"]))["result"]["bank_account"]["id"]
            single = state(db)
            assert single[1] == before[1]+1 and single[-1] == 0
            for dry in (True, False):
                repeated = await call(REGISTER, dry_run=dry, **BANK)
                assert repeated["error"]["code"] == "DUPLICATE_ENTRY"
                assert BANK["account_number"] not in str(repeated["error"])
                assert repeated["error"]["data"]["bank_account_id"] == original and state(db) == single
            second = await call(REGISTER, **{**BANK, "account_number": "SYNTH-OTHER-8605"})
            assert second["bank_account"]["id"] != original
            assert len((await call("list_bank_accounts"))["bank_accounts"]) == 2
            await bind(call, alternate)
            assert not (await call("list_bank_accounts"))["bank_accounts"]
            third = await call(REGISTER, **BANK)
            assert third["bank_account"]["account_id"] == alternate
            assert len((await call("list_bank_accounts"))["bank_accounts"]) == 1
            after = state(db)
            assert len(after[0][0]) == 3 and all(b[2]==0 for b in after[0][0])
            assert after[0][1:] == before[0][1:] and after[1:] == single[1:]
            print("FIRST two books and same last four digits book1=2 book2=1, no postings")
    asyncio.run(run())


def test_batch_blank_bank_is_not_omission(client, db, fresh_tables):
    before = state(db)
    async def run():
        async with isolated_session(db) as call:
            await bind(call, get_account_id())
            # “准备把客户和银行一起建，银行资料还没提供。” 若明确要开户，不应只存客户却报全部完成。
            customer = {"customers": ["虚构待建档客户"]}
            statuses = []
            for dry in (True, False):
                result = await call(SETUP, **customer, bank_account={}, dry_run=dry)
                statuses.append(result.get("error", {}).get("code"))
            print("FIRST empty requested bank", statuses, "extra customers", state(db)[1]-before[1])
            assert statuses == ["VALIDATION_ERROR"]*2 and state(db) == before
            # “那先只建客户。” 此时不传银行，不用再问账号。
            draft = await call(SETUP, **customer, dry_run=True)
            assert draft["dry_run"] and state(db) == before
            done = await call(SETUP, **customer, dry_run=False)
            assert done.get("ok") and done["result"]["bank_account"] is None
            after = state(db)
            assert after[1] == before[1]+1 and after[0] == before[0] and after[2] == before[2]
            print("FIRST explicitly customer only: one customer, zero banks")
    asyncio.run(run())
