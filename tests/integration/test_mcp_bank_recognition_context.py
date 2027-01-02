"""Synthetic stdio MCP: two similar bank outflows; only one fee to classify.
The Chinese turns are agent-selected scenarios, not speech or Codex evaluation.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from decimal import Decimal

from mcp import ClientSession
from mcp.client.stdio import stdio_client
import models
from helpers import get_account_id
from models_finance import (
    AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance,
)
from tests.integration.test_mcp_bank_recurring_qualification import _bank_id, _fund_bank

DAY = "2026-09-17"
FEE = Decimal("7.50")
ENTRY = "recognize_bank_transaction"


@asynccontextmanager
async def bank_session(db, folder):
    from test_support.auth import test_auth_headers
    from test_support.mcp_stdio import isolated_mcp_parameters

    auth = test_auth_headers(account_id=get_account_id(), db=db)
    params = isolated_mcp_parameters(db, auth, folder)
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(name, **args):
                reply = await session.call_tool(name, args)
                return json.loads(reply.content[0].text)

            context = await call("get_connection_context")
            assert context["current_account"] is None, context
            assert (await call("list_bank_transactions"))["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED"
            book = next(row for row in context["accounts"] if row["id"] == get_account_id())
            selection = dict(account_id=book["id"], instance_id=context["identity"]["instance_id"])
            wrong = "0" * 32 if book["ledger_uid"] != "0" * 32 else "1" * 32
            denied = await call("set_current_account", **selection, ledger_uid=wrong)
            assert denied["error"]["code"] == "LEDGER_IDENTITY_MISMATCH", denied
            assert (await call("get_connection_context"))["current_account"] is None
            bound = await call("set_current_account", **selection, ledger_uid=book["ledger_uid"])
            assert bound["current_account"]["ledger_uid"] == book["ledger_uid"], bound
            yield call


def snapshot(db):
    db.expire_all()
    return (
        [(b.id, b.account_id, b.balance_l4) for b in db.query(models.BankAccount).order_by(models.BankAccount.id)],
        [(t.id, t.account_id, t.bank_account_id, t.amount_l1, t.transaction_type, t.reference_no,
          t.source_type, t.source_id) for t in db.query(models.BankTransaction).order_by(models.BankTransaction.id)],
        [(m.id, m.ledger_id, m.source_type, m.source_id, m.state, m.date_l1) for m in db.query(AccountMove).order_by(AccountMove.id)],
        [(l.id, l.move_id, l.ledger_account_id, l.debit_l2, l.credit_l2)
         for l in db.query(AccountMoveLine).order_by(AccountMoveLine.id)],
        [(s.ledger_account_id, s.balance_l4, s.debit_total_l4, s.credit_total_l4)
         for s in db.query(LedgerAccountBalance).order_by(LedgerAccountBalance.id)],
        (db.query(models.Payment).count(), db.query(models.Receipt).count()),
    )


def gl_balance(db, code):
    owner = db.get(models.Account, get_account_id())
    ledger = db.query(Ledger).filter_by(code=owner.code).one()
    acct = db.query(LedgerAccount).filter_by(ledger_id=ledger.id, code=code).one()
    return db.query(LedgerAccountBalance).filter_by(ledger_account_id=acct.id).one().balance_l4


async def seed_two(call, bank, db):
    ids = []
    for tail in ["4182", "7305"]:
        facts = dict(bank_account_id=bank, transaction_type="outflow", amount="7.50",
                     transaction_date=DAY, description="虚构银行批量扣款",
                     reference_no="SYNTH-BANK-FEE-" + tail, client_request_id_l1="probe-" + tail)
        before = snapshot(db)
        assert (await call("create_bank_transaction", **facts, dry_run=True))["dry_run"]
        assert snapshot(db) == before
        created = await call("create_bank_transaction", **facts)
        assert created.get("ok"), created
        ids.append(created["result"]["id"])
        after = snapshot(db)
        assert (await call("create_bank_transaction", **facts))["result"]["id"] == ids[-1]
        assert snapshot(db) == after
    assert ids[0] != ids[1]
    assert db.get(models.BankAccount, bank).balance_l4 == Decimal("85")
    assert gl_balance(db, "1002") == Decimal("100")
    return ids


def test_existing_outflow_uses_only_the_confirmed_reference(client, db, tmp_path):
    bank = _bank_id(client)
    _fund_bank(client, "100", bank)
    other = _bank_id(client)

    async def scenario():
        async with bank_session(db, tmp_path) as call:
            ids = await seed_two(call, bank, db)
            steady = snapshot(db)
            # “9月17号公司行的7块5是手续费，补一下凭证。” 同日同户同金额同摘要，只问尾号。
            filters = dict(bank_account_id=bank, date_from=DAY, date_to=DAY)
            rows = (await call("list_bank_transactions", **filters))["bank_transactions"]
            assert len(rows) == 2 and all(r["amount"] == 7.5 and r["transaction_type"] == "outflow" for r in rows)
            assert snapshot(db) == steady
            # “回单尾号4182那笔，另一笔不动。先看看。” 不按序号猜。
            matched = [r for r in rows if r.get("reference_suffix") == "4182"]
            assert [r["id"] for r in matched] == [ids[0]]
            assert "SYNTH-BANK-FEE-" not in json.dumps(rows)
            tx_id = matched[0]["id"]
            facts = dict(bank_transaction_id=tx_id, entry_type="bank_fee", basis="虚构手续费回单")
            preview = await call(ENTRY, **facts, dry_run=True)
            assert preview["dry_run"] and preview["bank_transaction_id"] == tx_id
            assert preview["bank_account_id"] == bank and preview["transaction_date"] == DAY
            assert preview["reference_suffix"] == "4182" and preview["amount_with_tax"] == 7.5
            assert preview["transaction_type"] == "outflow" and preview["existing_move_id"] is None
            assert snapshot(db) == steady
            # “对，补这笔。” 只有一张凭证，资金不再扣；不接触另一笔。
            result = await call(ENTRY, **facts)
            assert result.get("ok"), result
            after = snapshot(db)
            assert after[:2] == steady[:2] and after[-1] == steady[-1]
            assert len(after[2]) == len(steady[2]) + 1 and len(after[3]) == len(steady[3]) + 2
            assert db.get(models.BankAccount, other).balance_l4 == 0
            assert gl_balance(db, "1002") == Decimal("92.50") and gl_balance(db, "6603") == FEE
            ledger = db.query(Ledger).filter_by(code=db.get(models.Account, get_account_id()).code).one()
            move = db.query(AccountMove).filter_by(ledger_id=ledger.id, source_type="bank_entry", source_id=tx_id).one()
            assert move.date_l1.isoformat() == DAY and move.state == "posted"
            mid = move.id
        # “刚才那笔记成没有？” 重连后回看原始银行事实、凭证；不凭 source_type 为空断言没记。
        async with bank_session(db, tmp_path) as call:
            check = await call(ENTRY, **facts, dry_run=True)
            assert check["existing_move_id"] == mid
            entries = (await call("list_journal_entries", source_model="bank_entry",
                                  date_from=DAY, date_to=DAY))["entries"]
            assert len(entries) == 1 and entries[0]["id"] == mid and entries[0]["source_id"] == tx_id
            assert sorted((r["account_code"], r["debit"], r["credit"]) for r in entries[0]["lines"]) == [
                ("1002", 0, 7.5), ("6603", 7.5, 0)]
            assert snapshot(db) == after
            # 显式测试相同请求的服务端重放，不是未知时自动发起。
            replay = await call(ENTRY, **facts)
            assert replay.get("ok") and snapshot(db) == after
    asyncio.run(scenario())


def test_preview_wrong_direction_must_match_formal_rejection(client, db, tmp_path):
    bank = _bank_id(client)
    _fund_bank(client, "100", bank)

    async def scenario():
        async with bank_session(db, tmp_path) as call:
            ids = await seed_two(call, bank, db)
            steady = snapshot(db)
            answers = []
            for dry in [True, False]:
                answer = await call(ENTRY, bank_transaction_id=ids[0], entry_type="interest_income", dry_run=dry)
                answers.append(answer.get("error", {}).get("code"))
                assert snapshot(db) == steady
            assert answers == ["BANK_TRANSACTION_DIRECTION_MISMATCH"] * 2
    asyncio.run(scenario())
