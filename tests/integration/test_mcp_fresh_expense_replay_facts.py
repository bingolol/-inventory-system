"""隔离空账，仅普通公司应付；脚本映射中文意图，不测试真实助手对话。"""
import asyncio
from decimal import Decimal as D
import models
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance
from helpers import get_account_id, headers
from tests.integration.audit_transport_context import fresh

def _snapshot(db):
    tables = (models.Expense, models.Payment, models.ExpensePaymentAllocation,
              models.BankTransaction, models.BankAccount, models.PersonalAdvance,
              AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccountBalance)
    db.expire_all()
    return tuple(tuple(tuple(row) for row in db.execute(
        table.__table__.select().order_by(table.id))) for table in tables)

def _facts(**changes):
    return dict(dict(category="房租", functional_category="管理费用", amount="600.00",
                expense_date="2026-10-12", payment_method="company",
                description="虚构10月甲仓管理房租，尚未对外付款", request_id="new-ledger-first-rent"), **changes)

def test_empty_ledger_first_expense_then_correction(client, db, fresh_tables, tmp_path):
    before = _snapshot(db)
    assert not before[0] and not before[1] and not before[6] and not before[7]
    facts = _facts()

    async def exercise():
        async with fresh(db, tmp_path) as call:
            assert (await call("list_expenses"))["expenses"] == []
            print("虚构：10月12日甲仓房租600，算管理费用，还没付。先看看。", flush=True)
            preview = await call("create_expense", dict(facts, dry_run=True))
            assert preview["ok"] and preview["dry_run"] and D(str(preview["amount_with_tax"])) == 600
            assert preview["payment_status"] == "unpaid" and _snapshot(db) == before
            print("虚构：确认只挂公司应付，不要付款。", flush=True)
            first = await call("create_expense", facts)
            assert first["ok"] and D(str(first["amount"])) == 600
            row = first["result"]["data"]
            assert row["account_id"] == get_account_id() and row["payment_status"] == "unpaid"
            eid = row["id"]
            moves = (await call("list_journal_entries", {"move_type":"expense"}))["entries"]
            entry, = moves
            assert entry["state"] == "posted" and entry["source_id"] == eid
            assert sorted((l["account_code"], D(str(l["debit"])), D(str(l["credit"]))) for l in entry["lines"]) == [
                ("2202", D(0), D(600)), ("6601", D(600), D(0))]
            assert db.query(AccountMove).count() == 1 and db.query(AccountMoveLine).count() == 2
            sheet = (await call("get_balance_sheet", {"date":"2026-10-12"}))["balance_sheet"]
            assert D(str(sheet["accounts_payable"]["value"])) == 600
            frozen = _snapshot(db)
            assert frozen[1:6] == before[1:6]
        async with fresh(db, tmp_path) as call:
            items = (await call("list_expenses", {"category":"房租"}))["expenses"]
            item, = items
            assert item["id"] == eid and D(str(item["amount"])) == 600 and item["payment_status"] == "unpaid"
            same = await call("create_expense", dict(facts, amount=600))
            assert same["ok"] and same["result"]["data"]["id"] == eid and same["result"]["changes"].get("replayed")
            assert _snapshot(db) == frozen
            print("虚构：重新打开后，刚才那笔其实650，不是第二笔。先看原单。", flush=True)
            mismatches = []
            for change in ({"amount":"650.00"}, {"expense_date":"2026-10-13"}, {"category":"水电"}):
                for dry in (True, False):
                    out = await call("create_expense", dict(facts, dry_run=dry, **change))
                    assert _snapshot(db) == frozen
                    print("同号改口", change, dry, out.get("ok"), out.get("amount_with_tax", out.get("amount")),
                          out.get("result",{}).get("data",{}).get("amount"), out.get("error",{}).get("code"), flush=True)
                    if out.get("ok"):
                        mismatches.append((change, dry))
                    else:
                        assert out["error"]["code"] == "DUPLICATE_ENTRY"
                        assert out["error"]["data"]["expense_id"] == eid
                        assert "list_expenses" in out["error"]["ai_instruction"] and "不要换号" in out["error"]["ai_instruction"]
            existing = await call("create_expense", dict(facts, dry_run=True))
            web = client.get("/api/expenses", headers=headers(get_account_id()))
            assert web.status_code == 200 and web.json()["total"] == 1
            assert D(str(web.json()["amount_total"])) == 600 and web.json()["items"][0]["id"] == eid
            assert _snapshot(db) == frozen
            assert not mismatches, mismatches
            assert existing["status"] == "already_recorded" and "无需再次确认" in existing["message"]
            assert D(str(existing["amount_with_tax"])) == 600 and existing["expense_id"] == eid

    asyncio.run(exercise())


def test_web_replays_and_mcp_readback_is_scoped_to_selected_ledger(client, db, fresh_tables, tmp_path):
    """同笔网页重试照旧；切到另一个空账时不误认原号对应本账。"""
    from factories import ensure_default_account
    aid = get_account_id()
    other = aid + 12
    ensure_default_account(db, account_id=other, name="虚构乙库", code="fresh-expense-fake-other")
    before = _snapshot(db)
    facts = _facts(amount="251.23", request_id="fictional-web-first-expense")
    path = "/api/expenses"
    h = headers(aid)
    first = client.post(path, json=facts, headers=h)
    assert first.status_code == 200, first.text
    actual = first.json()
    eid = actual["entity_id"]
    assert D(str(actual["data"]["amount"])) == D("251.23")
    frozen = _snapshot(db)
    assert frozen[1:6] == before[1:6] and len(frozen[0]) == len(before[0]) + 1
    repeat = client.post(path, json=facts, headers=h)
    assert repeat.status_code == 200 and repeat.json()["entity_id"] == eid
    assert repeat.json()["changes"].get("replayed") and _snapshot(db) == frozen

    async def exercise():
        async with fresh(db, tmp_path) as call:
            exact = await call("create_expense", dict(facts, dry_run=True))
            assert exact["status"] == "already_recorded" and exact["expense_id"] == eid
            context = (await call("get_connection_context"))["identity"]
            for dry in (True, False):
                mismatch = await call("create_expense", dict(facts, amount="251.24", dry_run=dry))
                assert mismatch["error"]["code"] == "DUPLICATE_ENTRY"
                assert mismatch["error"]["data"]["expense_id"] == eid
            switched = await call("set_current_account", {"account_id":other, "instance_id":context["instance_id"]})
            assert switched["ok"] and switched["current_account_id"] == other
            assert (await call("list_expenses"))["expenses"] == []
            other_preview = await call("create_expense", dict(facts, dry_run=True))
            assert other_preview["ok"] and other_preview["dry_run"] and "expense_id" not in other_preview
            assert _snapshot(db) == frozen
            print("网页原样同号仍回原笔，MCP原账读回，另选空账不见原单，均未新增。", flush=True)
    asyncio.run(exercise())
