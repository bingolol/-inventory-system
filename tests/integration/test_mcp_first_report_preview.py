"""An empty company's first local report and explanation are neither filing nor entries."""
import asyncio

from helpers import get_account_id, make_headers
from models_finance import Ledger
from tests.integration.test_report_first_open_blank import _session, facts


def test_first_local_report_and_note_use_readonly_prerequisites(client, db, tmp_path):
    code = "fictional-first-local-note"
    company = client.post(
        "/api/accounts", headers=make_headers(account_id=get_account_id()),
        json=dict(name="首日留底模拟账", code=code, type="company",
                  taxpayer_type="small_scale", urban_tax_rate_tier="county"),
    )
    assert company.status_code == 200
    aid = company.json()["id"]
    headers = make_headers(account_id=aid)
    assert not db.query(Ledger).filter_by(code=code).first()
    before = facts(db)
    fiscal_fields = ("submission_status", "income_tax_submission_status", "payment_status")

    async def scenario():
        june = dict(report_type="monthly", date="2026-06-30")
        july = dict(report_type="monthly", date="2026-07-31")
        mismatches = []
        async with _session(db, tmp_path) as call:
            ctx = await call("get_connection_context")
            assert ctx["current_account"] is None
            await call("set_current_account", account_id=aid, instance_id=ctx["identity"]["instance_id"])
            recent = await call("get_financial_report", **june)
            assert recent["account_id"] == aid and not recent["precheck"]["ready"]
            assert any(x["code"] == "ledger_missing" for x in recent["precheck"]["issues"])
            # “七月先留个底，不是六月。” Do not reuse June's reviewed data for July.
            wording = "六月试算：账簿未建，收入待补原始资料，不按零"
            args = dict(**june, basis_note=wording,
                        expected_fingerprint=recent["prepared_fingerprint"])
            for dry in (True, False):
                wrong = await call("save_report_version", **{**args, **july}, dry_run=dry)
                bad = await call("save_report_version", **{**args, "basis_note": "   "}, dry_run=dry)
                mismatches.append((dry, wrong.get("error", {}).get("code"),
                                   bad.get("error", {}).get("code")))
                assert facts(db) == before
            preview = await call("save_report_version", **args, dry_run=True)
            assert preview["dry_run"] and preview["request"]["basis_note"] == wording
            assert facts(db) == before
            # “好，就留六月这份。” Script makes the ordinary user-confirmation decision.
            saved = await call("save_report_version", **args, dry_run=False)
            assert preview["accounting_hint"] == saved["accounting_hint"]
            sid = saved["id"]
            seed = facts(db)
            assert seed[:-1] == before[:-1] and len(seed[-1]) == 1
            assert saved["posted_status"] == "unknown"
            assert all(saved[k] == "no_evidence" for k in fiscal_fields)
            draft = await call("save_explanation_draft", version_id=sid, target_key="income_statement:IS-1",
                               title="首日内部留底", body_plain="收入待补账簿和原始资料，暂不填。", dry_run=False)
            assert draft["status"] == "draft" and draft["revision"] == 1
            route = f"/api/report-explanations/{draft['id']}"
            ref = dict(explanation_id=draft["id"], expected_revision=draft["revision"])
            changed = client.patch(route, headers=headers, json={**ref, "body_plain": wording})
            assert changed.status_code == 200 and changed.json()["revision"] == 2
            pending = facts(db)
            valid_ref = {**ref, "expected_revision": 2}
        # A fresh actual MCP session needs the book again, not second copies of report/note.
        async with _session(db, tmp_path) as call:
            ctx = await call("get_connection_context")
            assert ctx["current_account"] is None
            await call("set_current_account", account_id=aid, instance_id=ctx["identity"]["instance_id"])
            for dry in (True, False):
                stale = await call("confirm_explanation_draft", **ref, dry_run=dry)
                mismatches.append((dry, stale.get("error", {}).get("code")))
                assert facts(db) == pending
            preview = await call("confirm_explanation_draft", **valid_ref, dry_run=True)
            assert preview["dry_run"] and preview["request"]["expected_revision"] == 2
            assert facts(db) == pending
            done = await call("confirm_explanation_draft", **valid_ref, dry_run=False)
            assert preview["accounting_hint"] == done["accounting_hint"]
            assert done["status"] == "confirmed" and done["body_plain"] == wording
            final = facts(db)
            assert final[:-3] == seed[:-3] and final[-2:] == seed[-2:]
            assert len(final[-3]) == 1 and final[-3][0] != pending[-3][0]
            for dry in (True, False):
                again = await call("confirm_explanation_draft", **valid_ref, dry_run=dry)
                mismatches.append((dry, again.get("error", {}).get("code")))
                assert facts(db) == final
            web = client.get(f"/api/report-versions/{sid}/status", headers=headers)
            assert web.status_code == 200
            state = await call("get_report_version", version_id=sid)
            assert dict((k, state[k]) for k in fiscal_fields) == dict((k, web.json()[k]) for k in fiscal_fields)
            assert all(state[k] == "no_evidence" for k in fiscal_fields)
            assert state["posted_status"] == "unknown" and state["posted_moves"] == []
            assert state["snapshot"] == saved["snapshot"] and state["differences"] == []
            trace = await call("get_number_trace", version_id=sid, statement="income_statement",
                               line="IS-1", column="period_amount")
            note, = trace["explanation_drafts"]
            assert note["id"] == done["id"] and note["status"] == "confirmed"
            assert trace["amount"] is None
            assert not db.query(Ledger).filter_by(code=code).first()
            assert facts(db) == final
            print("FIRST local monthly preview/formal:", mismatches,
                  "1 local snapshot, 1 confirmed text, no vouchers or filing; amount", trace["amount"])
        assert mismatches == [
            (True, "REPORT_VERSION_STALE", "REPORT_VERSION_INPUT_INVALID"),
            (False, "REPORT_VERSION_STALE", "REPORT_VERSION_INPUT_INVALID"),
            (True, "TODO_STALE"), (False, "TODO_STALE"),
            (True, "REPORT_CONTRACT_INVALID"), (False, "REPORT_CONTRACT_INVALID"),
        ]
    asyncio.run(scenario())
