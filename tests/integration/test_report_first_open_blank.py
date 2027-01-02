"""Fresh company: not selecting an account, not having books, and known zero are different."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from mcp import ClientSession
from mcp.client.stdio import stdio_client
from sqlalchemy import text

import models
from instance_identity import get_runtime_identity
from test_support.auth import test_auth_headers as authenticated_test_headers
from test_support.mcp_stdio import isolated_mcp_parameters
from helpers import get_account_id, make_headers
from models_finance import AccountMove, AccountMoveLine, LedgerAccountBalance
from models_reporting import ReportEvidence, ReportExplanationDraft, ReportSourceLink, ReportVersion

from models_reporting import ReportWarning, ReportEvidenceReview
from models_finance import (Ledger, LedgerAccount, EntityQualificationFact, VATDeclaration,
                            SurchargeDeclaration, IncomeTaxDeclaration, TaxPaymentRegistration)

@asynccontextmanager
async def _session(db, tmp_path):
    # Same physical isolated DB and genuine authenticated session as other
    # real stdio integration scenarios; startup must not assume a selection.
    auth = authenticated_test_headers(account_id=get_account_id(), db=db)
    params = isolated_mcp_parameters(db, auth, tmp_path)
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()

            async def call(tool_name, **args):
                reply = await session.call_tool(tool_name, args)
                return json.loads(reply.content[0].text)

            yield call


async def _select_book(call, context, aid, uid):
    assert context["identity"] == get_runtime_identity()
    discovered = next(row for row in context["accounts"] if row["id"] == aid)
    assert discovered["ledger_uid"] == uid
    bound = await call("set_current_account", account_id=aid,
                       instance_id=context["identity"]["instance_id"], ledger_uid=uid)
    assert bound["current_account"]["id"] == aid
    assert bound["current_account"]["ledger_uid"] == uid


def _legacy_metadata_only_book(db, *, name, code):
    """Historical fixture only: current CreateAccount always initializes GL."""
    from crud.base import create_account
    from finance_integration import get_existing_ledger
    from workspace import get_test_run_id, get_workspace_root

    assert get_test_run_id()
    path = Path(db.get_bind().url.database).resolve()
    assert path.is_relative_to(Path(get_workspace_root()).resolve() / "tmp")
    assert path.name.startswith("test_integration_")
    # Reuse the existing integration fixture's metadata/tax-history constructor
    # without invoking the formal new-account command. No real ledger is erased.
    account = create_account(
        db, name=name, code=code, type="company", taxpayer_type="small_scale",
        urban_tax_rate_tier="county", initial_effective_date=date(2026, 1, 1),
    )
    db.commit()
    assert account.gl_ownership_verified and account.ledger_uid
    assert get_existing_ledger(db, account.id) is None
    assert not db.query(Ledger).filter_by(account_uid=account.ledger_uid).first()
    return account.id, account.ledger_uid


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
    # A real newly-created company has a standard, known-zero GL now.
    aid0 = get_account_id()
    created = client.post("/api/accounts", headers=make_headers(account_id=aid0),
                          json={"name": "虚构标准空账簿", "code": "fictional-june-initialized",
                                "type": "company", "taxpayer_type": "small_scale",
                                "urban_tax_rate_tier": "county", "initial_effective_date": "2026-01-01"})
    assert created.status_code == 200, created.text
    normal = created.json()
    ledger = db.query(Ledger).filter_by(account_uid=normal["ledger_uid"]).one()
    assert db.query(LedgerAccount).filter_by(ledger_id=ledger.id).count() > 0
    assert not db.query(AccountMove).filter_by(ledger_id=ledger.id).count()
    initialized = client.get("/api/financial-reports/cwbb-xqykjzz",
                             headers=make_headers(account_id=normal["id"]),
                             params={"report_type": "monthly", "date": "2026-06-30"})
    assert initialized.status_code == 200, initialized.text
    assert not any(row["code"] == "ledger_missing" for row in initialized.json()["precheck"]["issues"])
    assert initialized.json()["balance_sheet"][0]["end_amount"] == 0
    assert initialized.json()["income_statement"][0]["period_amount"] == 0

    # Distinct historical company, verified identity but no initialized GL.
    name = "虚构六月首次建账"
    code = "fictional-june-blank"
    aid, uid = _legacy_metadata_only_book(db, name=name, code=code)
    assert aid not in (aid0, normal["id"])
    assert uid != normal["ledger_uid"]
    headers = make_headers(account_id=aid)
    def get(endpoint, **params):
        reply = client.get("/api/"+endpoint, headers=headers, params=params)
        assert reply.status_code == 200, reply.text
        return reply.json()
    selection = dict(report_type="monthly", date="2026-06-30")
    anchor = "monthly:2026-06-01:2026-06-30"
    assert not db.query(Ledger).filter_by(account_uid=uid).first()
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
            await _select_book(call, ctx, aid, uid)
            q = get(f"accounts/{aid}/qualification", ref_date="2026-06-30")
            assert q["status"] == "pending_review" and q["sources"] == [] and q["missing_fields"]
            assert all(q[key] is None for key in ("employee_count", "total_assets", "small_micro_declared"))
            report = await call("get_financial_report", **selection)
            web = get("financial-reports/cwbb-xqykjzz", **selection)
            assert report["account_id"] == aid and report["taxpayer_name"] == name
            assert web["prepared_fingerprint"] == report["prepared_fingerprint"]
            assert not report["precheck"]["ready"]
            assert "ledger_missing" in [x["code"] for x in report["precheck"]["issues"]]
            for key, columns in (("balance_sheet", ("end_amount", "start_amount")),
                                 ("income_statement", ("cumulative_amount", "period_amount"))):
                assert all(row[column] is None for row in report[key] for column in columns)
            listing = await call("get_report_fill_list", anchor_key=anchor)
            assert listing["version_id"] is None and listing["compare_version_id"] is None
            assert listing["rows"] and all(r["suggested_value"] is None for r in listing["rows"])
            for line, column in (("IS-1", "period_amount"), ("BS-36", "end_amount")):
                entry, = [r for r in listing["rows"] if r["line_code"] == line and r["column"] == column]
                assert entry["pending"]
                trace = await call("get_number_trace", **entry["trace"])
                assert "error" not in trace and trace["amount"] is None
            tax = await call("check_tax", period="2026-06")
            web_tax = get("tax/check", period="2026-06")
            assert web_tax["checks"] == tax["checks"] and not tax["all_passed"]
            assert not tax["invoice_lines"] and len(tax["checks"]) == 8
            for row in tax["checks"]:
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
            after = facts(db)
            assert "error" not in record, record.get("error")
            assert len(after[-1]) == 1 and before[:-2] == after[:-2]
            read = await call("get_report_version", version_id=record["id"])
            api = get(f"report-versions/{record['id']}/status")
            assert (read["posted_status"], read["posting_note"]) == (api["posted_status"], api["posting_note"])
            assert read["submission_status"] == read["income_tax_submission_status"] == "no_evidence"
            assert read["payment_status"] == "no_evidence" and read["confirmed_income_tax_paid"] is None
            assert read["posted_moves"] == [] and read["tax_due"] == [] and facts(db) == after
            assert read["posted_status"] == record["posted_status"] == "unknown"
            assert api["status_chain"] == read["status_chain"]
            assert next(row for row in read["status_chain"] if row["key"] == "posted")["state"] == "unknown"
            assert "没有应缴税款" not in read["posting_note"] and "待核" in read["posting_note"]
    asyncio.run(scenario())
