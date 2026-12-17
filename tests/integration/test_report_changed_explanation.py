"""Report text may change on the web after an assistant preview; confirm only what was seen.
Synthetic account, isolated HTTP + real stdio. No filings or business entries.
"""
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
    tables = (models.Receipt, models.Payment, models.BankAccount, models.BankTransaction,
              AccountMove, AccountMoveLine, LedgerAccountBalance, ReportEvidence,
              ReportSourceLink, ReportVersion, ReportExplanationDraft)
    return tuple(tuple(tuple(row) for row in db.execute(
        text(f"SELECT * FROM {table.__tablename__} ORDER BY id"))) for table in tables)


def test_web_edit_invalidates_the_old_report_explanation_confirmation(client, db, tmp_path):
    headers = make_headers(account_id=get_account_id())
    selection = dict(report_type="monthly", date="2026-07-31")
    confirm = "confirm_explanation_draft"
    target = "income_statement:IS-1"

    async def scenario():
        async with _session(db, tmp_path) as call:
            report = await call("get_financial_report", **selection)
            version = await call("save_report_version", **selection, basis_note="七月账簿试算",
                                 expected_fingerprint=report["prepared_fingerprint"], dry_run=False)
            original = _facts(db)
            changed = []
            for index, (field, value) in enumerate([
                ("body_plain", "待查服务回单，不代表已申报。"),
                ("title", "七月收入核对说明（待复核）"),
                ("body_markdown", "请复核**原件及日期**。"),
            ]):
                # “给这格留个说明草稿，先不确认。”
                draft = dict(version_id=version["id"], target_key=target,
                             title=f"七月收入说明{index + 1}", **({field: "待核对。"} if field != "title" else {}))
                added = await call("save_explanation_draft", **draft, dry_run=False)
                assert added["status"] == "draft"
                reference = dict(explanation_id=added["id"], expected_revision=added["revision"])
                endpoint = f"/api/report-explanations/{added['id']}"
                seen = _facts(db)
                # 助手已预演旧稿，用户随后在网页补充文字。
                assert (await call(confirm, **reference, dry_run=True))["dry_run"]
                assert _facts(db) == seen
                updated = client.patch(endpoint, json={**reference, field: value}, headers=headers)
                assert updated.status_code == 200
                current = updated.json()
                assert current["status"] == "draft" and current[field] == value
                after_edit = _facts(db)
                assert after_edit[:-1] == seen[:-1] == original[:-1]
                # 同一编号，先前版本的确认不能确认后改的字。
                if field == "title":
                    response = client.post(endpoint + "/confirm", json=reference, headers=headers)
                    error = "TODO_STALE" if response.status_code == 409 and "TODO_STALE" in response.text else None
                else:
                    response = await call(confirm, **reference, dry_run=False)
                    error = response.get("error", {}).get("code")
                changed.append((field, added["revision"], current["revision"], error))
                print("EDIT", changed[-1], "status after prior confirm",
                      db.get(ReportExplanationDraft, added["id"]).status)
                if error != "TODO_STALE":
                    continue
                assert _facts(db) == after_edit
                assert current["revision"] == added["revision"] + 1
                old_save = client.patch(endpoint, json={**reference, field: "旧稿。"}, headers=headers)
                assert old_save.status_code == 409 and "TODO_STALE" in old_save.text
                assert _facts(db) == after_edit
                # 重新读取同一版和同一行，向用户复述新文字，旧值不能沿用。
                trace = await call("get_number_trace", version_id=version["id"],
                                   statement="income_statement", line="IS-1", column="period_amount")
                row, = [x for x in trace["explanation_drafts"] if x["id"] == added["id"]]
                assert row["status"] == "draft" and row[field] == value
                fresh = dict(explanation_id=row["id"], expected_revision=row["revision"])
                unchanged = client.patch(endpoint, json={**fresh, field: value}, headers=headers)
                assert unchanged.status_code == 200 and unchanged.json()["revision"] == row["revision"]
                assert _facts(db) == after_edit
                # “确认刚改的新稿，不动报表数字。”
                done = await call(confirm, **fresh, dry_run=False)
                assert done["status"] == "confirmed" and done[field] == value
                final = _facts(db)
                assert final[:-1] == original[:-1] and len(final[-1]) == index + 1
                replay = await call(confirm, **fresh, dry_run=False)
                assert replay["error"]["code"] == "REPORT_CONTRACT_INVALID"
                assert _facts(db) == final
            assert [r[3] for r in changed] == ["TODO_STALE"] * 3
            print("Only fresh confirmations accepted; replays and stale edits had no effect.")

    asyncio.run(scenario())
