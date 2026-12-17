"""Fresh company: not selecting an account, not having books, and known zero are different."""
import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sqlalchemy import text

import models
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccountBalance
from models_reporting import ReportEvidence, ReportExplanationDraft, ReportSourceLink, ReportVersion

from models_reporting import ReportWarning, ReportEvidenceReview
from models_finance import (Ledger, LedgerAccount, EntityQualificationFact, VATDeclaration,
                            SurchargeDeclaration, IncomeTaxDeclaration, TaxPaymentRegistration)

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

            yield call


def facts(db):
    db.expire_all()
    db.rollback()
    tables = (models.Account, models.TaxpayerTypeHistory, Ledger, LedgerAccount, LedgerAccountBalance,
              models.Receipt, models.Payment, models.BankAccount, models.BankTransaction,
              AccountMove, AccountMoveLine, EntityQualificationFact, VATDeclaration,
              SurchargeDeclaration, IncomeTaxDeclaration, TaxPaymentRegistration,
              models.Invoice, models.SaleOrder, models.OpeningBalance,
              ReportEvidence, ReportEvidenceReview, ReportWarning, ReportExplanationDraft, ReportSourceLink, ReportVersion)
    return tuple(tuple(tuple(row) for row in db.execute(
        text(f"SELECT * FROM {table.__tablename__} ORDER BY id"))) for table in tables)


def test_read_uninitialized_book_is_not_a_zero_or_a_filing(client, db, tmp_path):
    # Explicitly create a new empty book through the ordinary local API.
    aid0 = get_account_id()
    name = "虚构六月首次建账"
    code = "fictional-june-blank"
    created = client.post("/api/accounts", headers=make_headers(account_id=aid0),
                          json={"name": name, "code": code, "type": "company",
                                "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county"})
    assert created.status_code == 200, created.text
    aid = created.json()["id"]
    assert aid != aid0
    headers = make_headers(account_id=aid)
    def get(endpoint, **params):
        reply = client.get("/api/"+endpoint, headers=headers, params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()
    selection = dict(report_type="monthly", date="2026-06-30")
    anchor = "monthly:2026-06-01:2026-06-30"
    assert not db.query(Ledger).filter_by(code=code).first()
    assert get(f"accounts/{aid}/qualification-facts") == []
    assert get("report-versions")["items"] == []
    baseline = facts(db)
    assert all(not table for table in baseline[-6:])
    assert all(not table for table in baseline[9:11]+baseline[12:19])
    async def scenario():
        async with _session(db, tmp_path) as call:
            before = facts(db)
            assert before == baseline
            # “我新开的那个账，先看下这六月到底报了没。” No guessing a new book.
            ctx = await call("get_connection_context")
            assert ctx["current_account"] is None
            absent = await call("get_financial_report", **selection)
            assert absent["error"]["code"] == "ACCOUNT_SELECTION_REQUIRED", absent.get("error")
            assert facts(db) == before
            assert "error" not in await call("set_current_account", account_id=aid,
                                             instance_id=ctx["identity"]["instance_id"])
            q = get(f"accounts/{aid}/qualification", ref_date="2026-06-30")
            assert q["status"] == "pending_review" and q["sources"] == [] and q["missing_fields"]
            assert all(q[key] is None for key in ("employee_count", "total_assets", "small_micro_declared"))
            print("BLANK qualification", q["status"], q["missing_fields"])
            report = await call("get_financial_report", **selection)
            web = get("financial-reports/cwbb-xqykjzz", **selection)
            print("BLANK precheck", report.get("precheck"), report.get("error"))
            assert report["account_id"] == aid and report["taxpayer_name"] == name
            assert web["prepared_fingerprint"] == report["prepared_fingerprint"]
            assert not report["precheck"]["ready"]
            assert "ledger_missing" in [x["code"] for x in report["precheck"]["issues"]]
            for key, columns in (("balance_sheet", ("end_amount", "start_amount")),
                                 ("income_statement", ("cumulative_amount", "period_amount"))):
                assert all(row[column] is None for row in report[key] for column in columns)
            listing = await call("get_report_fill_list", anchor_key=anchor)
            print("BLANK fill", listing.get("counts"), listing.get("error"))
            assert listing["version_id"] is None and listing["compare_version_id"] is None
            assert listing["rows"] and all(r["suggested_value"] is None for r in listing["rows"])
            for line, column in (("IS-1", "period_amount"), ("BS-36", "end_amount")):
                entry, = [r for r in listing["rows"] if r["line_code"] == line and r["column"] == column]
                assert entry["pending"]
                trace = await call("get_number_trace", **entry["trace"])
                print("BLANK trace", line, trace.get("amount"), trace.get("status"), trace.get("error"))
                assert "error" not in trace and trace["amount"] is None
            tax = await call("check_tax", period="2026-06")
            web_tax = get("tax/check", period="2026-06")
            assert web_tax["checks"] == tax["checks"] and not tax["all_passed"]
            assert not tax["invoice_lines"] and len(tax["checks"]) == 8
            for row in tax["checks"]:
                print("BLANK tax", row["key"], row["book_exact"], row["declared_exact"], row["status"])
                assert row["status"] == "no_data" and row["declared_exact"] is row["diff_exact"] is None
                if row["key"] in ("sales","input_vat","output_vat"):
                    assert float(row["book_exact"]) == 0
                else:
                    assert row["book_exact"] is None
            missing = await call("get_report_version", version_id=1)
            assert missing["error"]["code"] == "REPORT_VERSION_NOT_FOUND"
            assert get("report-versions")["items"] == [] and facts(db) == before
            # “按现在还没初始化的情况留一份试算，别给我报，也别付款。”
            args = dict(**selection, basis_note="仅演示尚未初始化的待核项目，不视为零报表",
                        expected_fingerprint=report["prepared_fingerprint"])
            dry = await call("save_report_version", **args, dry_run=True)
            assert dry.get("dry_run") and facts(db) == before
            record = await call("save_report_version", **args, dry_run=False)
            print("BLANK saved", record.get("error"), record.get("posted_status"), record.get("posting_note"),
                  record.get("submission_status"), record.get("payment_status"))
            after = facts(db)
            assert "error" not in record, record.get("error")
            assert len(after[-1]) == 1 and before[:-2] == after[:-2]
            read = await call("get_report_version", version_id=record["id"])
            api = get(f"report-versions/{record['id']}/status")
            assert (read["posted_status"], read["posting_note"]) == (api["posted_status"], api["posting_note"])
            assert read["submission_status"] == read["income_tax_submission_status"] == "no_evidence"
            assert read["payment_status"] == "no_evidence" and read["confirmed_income_tax_paid"] is None
            assert read["posted_moves"] == [] and read["tax_due"] == [] and facts(db) == after
            print("BLANK confirmed no saved filing or payment, no move. Status", read["posted_status"], read["posting_note"])
            assert read["posted_status"] == record["posted_status"] == "unknown"
            assert api["status_chain"] == read["status_chain"]
            assert next(row for row in read["status_chain"] if row["key"] == "posted")["state"] == "unknown"
            print("BLANK_CHAIN", json.dumps(api["status_chain"], ensure_ascii=False))
            assert "没有应缴税款" not in read["posting_note"] and "待核" in read["posting_note"]
    asyncio.run(scenario())
