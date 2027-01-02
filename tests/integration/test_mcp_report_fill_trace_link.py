"""A saved list's trace link must open that version via MCP without manual repair.

Chinese directions below are synthetic decisions. Production SDK stdio, internal
database and web read API only. No filings, uploads, user sessions or internet.
"""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy import text

import models
from finance_integration import get_existing_ledger_id
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, LedgerAccountBalance
from models_reporting import ReportEvidence, ReportExplanationDraft, ReportSourceLink, ReportVersion


@asynccontextmanager
async def _session(db, tmp_path):
    path = db.get_bind().url.database
    assert Path(path).name.startswith("test_integration_")
    boot = (
        "import asyncio, sys; sys.path.insert(0, 'backend'); import workspace; "
        "workspace.get_db_path = lambda: sys.argv[1]; "
        "from mcp_server import server; asyncio.run(server.main())"
    )
    params = StdioServerParameters(
        command=sys.executable, args=["-B", "-c", boot, path],
        cwd=str(Path(__file__).resolve().parents[2]),
        env={"INVENTORY_WORKSPACE": str(tmp_path), "PYTHONUTF8": "1"},
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(tool_name, **args):
                reply = await session.call_tool(tool_name, args)
                return json.loads(reply.content[0].text)

            ctx = await call("get_connection_context")
            bound = await call("set_current_account", account_id=get_account_id(),
                               instance_id=ctx["identity"]["instance_id"])
            assert "error" not in bound
            yield call


def _facts(db):
    db.expire_all()
    db.rollback()
    tables = (models.Invoice, models.InvoiceItem, models.SaleOrder, models.Receipt,
              models.BankAccount, models.BankTransaction, AccountMove, AccountMoveLine,
              LedgerAccountBalance, ReportEvidence, ReportExplanationDraft, ReportSourceLink,
              ReportVersion)
    return tuple(tuple(tuple(row) for row in db.execute(
        text(f"SELECT * FROM {table.__tablename__} ORDER BY id"))) for table in tables)


def _income_row(filled):
    row, = [r for r in filled["rows"]
            if r["line_code"] == "IS-1" and r["column"] == "period_amount"]
    return row


def test_saved_fill_link_uses_exact_version_and_unsaved_link_keeps_anchor(client, db, tmp_path):
    aid = get_account_id()
    selection = dict(report_type="monthly", date="2026-08-31")
    name = "虚构华宇公司"

    async def scenario():
        async with _session(db, tmp_path) as call:
            await call("add_customer", name=name)
            service = await call("add_product", name="虚构设备维护", sku="SYN-TAX-08",
                                 category="服务", unit="次", track_inventory=False)
            pid = service["product"]["id"]

            async def invoice(day, number, qty, price, tax):
                net = Decimal(price) * qty
                total = net + Decimal(tax)
                sale = dict(
                    customer_name=name, sale_date=day, issue_date=day, invoice_no=number,
                    invoice_type="ordinary", payment_method="company",
                    amount_with_tax=str(total), tax_amount=tax,
                    items=[dict(product_id=pid, quantity=qty, unit_price=price,
                                tax_rate="0.01", tax_amount=tax)],
                )
                before = _facts(db)
                preview = await call("create_sale_order_with_invoice", **sale, dry_run=True)
                assert preview["dry_run"] and _facts(db) == before
                result = await call("create_sale_order_with_invoice", **sale, dry_run=False)
                assert result["ok"]
                order = db.get(models.SaleOrder, result["sale_order_id"])
                assert order.account_id == aid and order.payment_status == "unpaid"
                assert order.total_price_l1 == total
                post = db.query(AccountMove).filter_by(
                    ledger_id=get_existing_ledger_id(db, aid),
                    source_type="sale_order", source_id=order.id).one()
                assert post.date_l1.isoformat() == day and post.state == "posted"
                lines = sorted((db.get(LedgerAccount, line.ledger_account_id).code,
                                line.debit_l2, line.credit_l2) for line in post.line_ids)
                assert lines == [("1122", total, 0), ("222103", 0, Decimal(tax)),
                                 ("6001", 0, net)]
                return result["invoice_id"]

            async def save(report, note):
                args = dict(**selection, basis_note=note,
                            expected_fingerprint=report["prepared_fingerprint"])
                before = _facts(db)
                assert (await call("save_report_version", **args, dry_run=True))["dry_run"]
                assert before == _facts(db)
                result = await call("save_report_version", **args, dry_run=False)
                assert result["account_id"] == aid and result["basis_note"] == note
                assert not result["stale"] and not result["differences"]
                assert _facts(db)[:-2] == before[:-2]
                return result["id"]

            # “8月正式票面第一笔，保存初版。” “还有一张8月的，按原票补进去。”
            original = await invoice("2026-08-07", "SYN-ORIG-08", 2, "115.50", "2.31")
            old = await call("get_financial_report", **selection)
            first = await save(old, "按8月账簿留初版")
            added = await invoice("2026-08-14", "SYN-ADD-08", 1, "49.00", "0.49")
            before = _facts(db)
            assert [len(t) for t in before[:4]] == [2, 2, 2, 0]
            assert len(before[5]) == 0 and len(before[6]) == 2 and len(before[7]) == 6
            stale = await call("save_report_version", **selection, basis_note="仍按旧口径",
                               expected_fingerprint=old["prepared_fingerprint"], dry_run=False)
            assert stale["error"]["code"] == "REPORT_VERSION_STALE" and _facts(db) == before
            # “先告诉我差多少，别改旧表。” 真正查回正式版本。
            previous = await call("get_report_version", version_id=first)
            assert previous["stale"] and previous["snapshot_sha256"] == old["prepared_fingerprint"]
            change, = [r for r in previous["differences"] if r["statement"] == "income_statement"
                       and str(r["line_no"]) == "1" and r["column"] == "period_amount"]
            assert (change["saved_amount"], change["current_amount"], change["difference"]) == (
                "231.00", "280.00", "49.00")
            updated = await call("get_financial_report", **selection)
            assert updated["prepared_fingerprint"] != old["prepared_fingerprint"]
            assert _facts(db) == before
            # “这49元确认是漏的一笔，按8月账簿另存一版。”
            second = await save(updated, "8月按补录后两张原票保存复核版")
            assert first != second
            before = _facts(db)
            assert len(before[-1]) == 2 and len(before[9]) == 0
            # “清单上营业收入这格，打开看下差的到底是哪张，别重记。”
            latest = await call("get_report_fill_list", version_id=second)
            assert 'version_id' in latest, str(latest)[:450]
            assert latest["version_id"] == second and latest["compare_version_id"] == first
            row = _income_row(latest)
            assert row["changed"] and (row["old_value"], row["suggested_value"],
                                        row["difference"]) == ("231.00", "280.00", "49.00")
            original_list = await call("get_report_fill_list", version_id=first)
            live = await call("get_report_fill_list", anchor_key=latest["anchor_key"])
            assert live["version_id"] is None and live["compare_version_id"] == second
            assert _facts(db) == before
            for report, version, revenue in (
                (live, None, "280.00"), (latest, second, "280.00"),
                (original_list, first, "231.00"),
            ):
                link = _income_row(report)["trace"]
                trace = await call("get_number_trace", **link)
                assert "error" not in trace, trace.get("error")
                assert trace["version_id"] == version and trace["amount"] == revenue
                assert trace["anchor_key"] == latest["anchor_key"]
                assert trace["report_fingerprint"] == report["snapshot_sha256"]
                assert _facts(db) == before
                if version is not None:
                    refs = {int(r["source_id"]): r["display_ref"] for r in trace["source_links"]
                            if r["source_type"] == "invoice"}
                    expected = {original: "SYN-ORIG-08"}
                    if version == second:
                        expected[added] = "SYN-ADD-08"
                    assert refs == expected
                    assert trace["coverage_status"] == "unknown" and trace["components"] == []
                    assert trace["difference"]["amount"] is None
                    captured = [Decimal(str(r["amount"])) for r in trace["source_links"]
                                if r["source_type"] == "invoice"]
                    # 版本持久化链接存票面价税合计，不是利润表不含税的组成金额。
                    assert sorted(captured) == ([Decimal("49.49"), Decimal("233.31")]
                                                 if version == second else [Decimal("233.31")])
                    web = client.get(f"/api/report-versions/{version}/trace",
                                     params={"statement": "income_statement", "line": "IS-1",
                                             "column": "period_amount"},
                                     headers=make_headers(account_id=aid))
                    assert web.status_code == 200
                    assert web.json()["amount"] == revenue
                    assert web.json()["source_links"] == trace["source_links"]
                else:
                    assert Decimal(trace["difference"]["amount"]) == 0
                    assert sorted(Decimal(c["amount"]) for c in trace["components"]) == [49, 231]
                assert _facts(db) == before
            # 第一次与重复读取都不写报表、凭证、收付款或来源链。
            assert _income_row(await call("get_report_fill_list", version_id=second)) == row
            assert _facts(db) == before

    asyncio.run(scenario())
