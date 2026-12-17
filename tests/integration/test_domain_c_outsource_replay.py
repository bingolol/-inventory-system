"""空白假账，使用生产 MCP stdio 与本地 HTTP；只录实际未付的两项服务。"""
import asyncio
from decimal import Decimal

import models
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers
from tests.integration.audit_transport_context import fresh


def test_unpaid_outsource_replay(client, db, fresh_tables, tmp_path):
    headers = make_headers("user", account_id=get_account_id())
    create = client.post("/api/accounts", headers=headers, json={
        "name": "虚构新店服务账", "code": "SYN-C-SERVICE-REPLAY", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert create.status_code == 200
    aid = create.json()["id"]
    h = make_headers("user", account_id=aid)
    url = "/api/projects/cost-entries"

    def state():
        db.expire_all()
        return tuple(tuple(db.execute(t.__table__.select().order_by(t.id)).all()) for t in (
            models.ProjectCostEntry, models.AccountMove, models.AccountMoveLine, models.LedgerAccountBalance,
            models.Receipt, models.Payment, models.BankAccount, models.BankTransaction,
            models.Inventory, models.StockMove,
        ))

    def voucher(entry_id, project_id, partner_id, expected, day):
        db.expire_all()
        amount = Decimal(expected)
        entry = db.get(models.ProjectCostEntry, entry_id)
        assert entry.project_id == project_id and entry.amount_l1 == amount and entry.account_id == aid
        move = db.get(models.AccountMove, entry.voucher_ref)
        assert move.ledger_id == get_existing_ledger_id(db, aid) and move.state == "posted"
        assert move.source_type == "project_cost_entry" and move.source_id == entry.id
        assert move.date_l1.isoformat() == day
        assert {db.get(models.LedgerAccount, ln.ledger_account_id).code:
                (ln.debit_l2, ln.credit_l2, ln.partner_type, ln.partner_id)
                for ln in move.line_ids} == {"4001": (amount, 0, None, None), "2202": (0, amount, "supplier", partner_id)}
        return move.id

    async def bind(c):
        idn = (await c("get_connection_context"))["identity"]["instance_id"]
        assert (await c("set_current_account", dict(instance_id=idn, account_id=aid)))["current_account_id"] == aid

    async def exercise():
        async with fresh(db, tmp_path) as c:
            await bind(c)
            a, b = [(await c("create_project", {"name": name, "status": "active"}))["result"]["entity_id"]
                    for name in ("虚构仓库布线", "虚构门店布线")]
            p, q = [(await c("add_supplier", {"name": name}))["supplier"]["id"]
                    for name in ("虚构安防服务", "虚构综合布线")]
            facts = dict(project_id=a, entry_type="outsource_services", entry_date="2026-05-12", amount="178.36",
                         channel="payable", withholding_tax_amount="0", partner_type="supplier", partner_id=p,
                         notes="机柜理线", idempotency_key="FABRICATED-SERVICE-1")
            s0 = state()
            print("脚本中文：5月12日，仓库项目安装和理线178.36元，由安防公司完成，还没付。")
            for project in (a, b):
                preview = await c("create_project_cost_entry", dict(facts, project_id=project, dry_run=True))
                assert preview["ok"] and preview["dry_run"] and preview["project_id"] == project and state() == s0
            first = await c("create_project_cost_entry", facts)
            assert first["ok"] and "尚未付款" in first["result"]["ai_hint"]
        after_first = state()
        row = db.query(models.ProjectCostEntry).filter_by(account_id=aid).one()
        original, original_move = row.id, voucher(row.id, a, p, "178.36", "2026-05-12")
        conflicts = []
        async with fresh(db, tmp_path) as c:
            await bind(c)
            print("脚本中文：前一次没看回执。说错了，改成门店布线；分别测试项目、金额、日期、供方及备注。")
            for key, value in (("project_id", b), ("amount", "185.36"), ("entry_date", "2026-05-13"),
                               ("partner_id", q), ("notes", "机柜加装")):
                changed = {**facts, key: value}
                for dry in (True, False):
                    got = await c("create_project_cost_entry", dict(changed, dry_run=dry))
                    error = got.get("error", {})
                    print("ACTUAL", key, dry, got.get("ok"), got.get("project_id"), got.get("result", {}).get("summary"),
                          error.get("code"), flush=True)
                    if error.get("code") == "DUPLICATE_ENTRY":
                        assert error["data"]["project_id"] == a and error["data"]["entry_id"] == original
                        assert "虚构仓库布线" in error["message"] and "不要换键" in error["ai_instruction"]
                    else:
                        conflicts.append((key, dry))
                    assert state() == after_first
                resp = client.post(url, json=changed, headers=h)
                if resp.status_code != 409:
                    conflicts.append((key, "http", resp.status_code))
                assert state() == after_first
            probe = await c("create_project_cost_entry", dict(facts, dry_run=True))
            exact = await c("create_project_cost_entry", facts)
            assert exact["result"]["entity_id"] == original
            assert exact["result"]["data"]["voucher_ref"] == original_move
            assert exact["result"]["data"]["idempotent_replay"] and state() == after_first
            assert not conflicts, conflicts
            assert probe["already_recorded"] and probe["voucher_ref"] == original_move and Decimal(str(probe["amount_with_tax"])) == Decimal("178.36")
            print("另有第二笔独立服务：5月12日、同价，由原供方在门店完成，已明确不是原笔更正。")
            second = dict(facts, project_id=b, idempotency_key="FABRICATED-SERVICE-2", notes="门店新装")
            p2 = await c("create_project_cost_entry", dict(second, dry_run=True))
            assert p2["dry_run"] and not p2.get("already_recorded") and state() == after_first
            result = await c("create_project_cost_entry", second)
            assert result["ok"] and result["result"]["entity_id"] != original
            after_second = state()
            second_move = voucher(result["result"]["entity_id"], b, p, "178.36", "2026-05-12")
            assert second_move != original_move
            assert len(after_second[0]) - len(s0[0]) == len(after_second[1]) - len(s0[1]) == 2
            assert len(after_second[2]) - len(s0[2]) == 4 and after_second[4:] == s0[4:]
            assert (await c("create_project_cost_entry", second))["result"]["entity_id"] == result["result"]["entity_id"]
            ledger = get_existing_ledger_id(db, aid)
            balances = {code: (b.debit_total_l4, b.credit_total_l4)
                        for code, b in db.query(models.LedgerAccount.code, models.LedgerAccountBalance)
                        .join(models.LedgerAccountBalance).filter(models.LedgerAccount.ledger_id == ledger)
                        if b.debit_total_l4 or b.credit_total_l4}
            print("独立双笔合计应付356.72；实际科目", balances, flush=True)
            assert balances == {"4001": (Decimal("356.72"),0), "2202": (0,Decimal("356.72"))}
            assert state() == after_second
    asyncio.run(exercise())
