"""Local report snapshots append versions; read back without guessing an unknown result."""
import asyncio
from decimal import Decimal

from helpers import get_account_id, make_headers
from mcp_server.tools import TOOL_TEMPLATES
from tests.integration.test_report_first_open_blank import _session, facts


def test_report_snapshot_retry_must_use_readback_not_another_save(client, db, tmp_path):
    orig = get_account_id()
    rp = "/api/report-versions"
    created = client.post("/api/accounts", headers=make_headers(account_id=orig), json={
        "name": "留底回执模拟账", "code": "synthetic-review-snapshots", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert created.status_code == 200, created.text
    aid = created.json()["id"]
    hdr = make_headers(account_id=aid)
    fiscal = ("submission_status", "income_tax_submission_status", "payment_status")
    period = dict(report_type="monthly", date="2026-09-30")
    anchor = "monthly:2026-09-01:2026-09-30"
    note = "九月已记未收服务票，第一次内部留底"
    separate = "九月同一已记未收服务票，另存复核说明"
    advice = []

    def list_versions(account=aid):
        got = client.get(rp, headers=make_headers(account_id=account))
        assert got.status_code == 200, got.text
        return got.json()["items"]

    async def bind(call):
        ctx = await call("get_connection_context")
        assert ctx["current_account"] is None
        bound = await call("set_current_account", account_id=aid,
                           instance_id=ctx["identity"]["instance_id"])
        assert bound["current_account"]["id"] == aid

    async def recent(call):
        fill = await call("get_report_fill_list", anchor_key=anchor)
        assert fill["version_id"] is None and fill["anchor_key"] == anchor
        revenue = [row for row in fill["rows"] if row["line_code"] == "IS-1"
                   and row["column"] == "period_amount"]
        assert len(revenue) == 1 and Decimal(revenue[0]["suggested_value"]) == Decimal("116.00")
        return fill["compare_version_id"]

    async def scenario():
        async with _session(db, tmp_path) as call:
            await bind(call)
            # Controlled data fixture: one explicitly unpaid fake service invoice, 2×58+1.16.
            customer = "留底模拟客户"
            created_customer = await call("add_customer", name=customer)
            assert created_customer.get("ok")
            service = await call("add_product", name="留底模拟调试", sku="SYNTH-REPORT-958",
                                 category="服务", unit="次", track_inventory=False)
            invoice = await call("create_sale_order_with_invoice", customer_name=customer,
                                 sale_date="2026-09-15", issue_date="2026-09-15",
                                 invoice_no="SYNTH-REPORT-915", invoice_type="ordinary",
                                 payment_method="company", amount_with_tax="117.16", tax_amount="1.16",
                                 items=[dict(product_id=service["product"]["id"], quantity=2,
                                             unit_price="58.00", tax_amount="1.16", tax_rate="0.01")])
            assert invoice.get("ok"), invoice.get("error")
            seed = facts(db)
            assert len(seed[9]) == 1 and not any(seed[5:9]) and not any(seed[13:16])
            source = await call("get_financial_report", **period)
            assert source["account_id"] == aid
            args = dict(**period, expected_fingerprint=source["prepared_fingerprint"], basis_note=note)
            assert await recent(call) is None and list_versions() == [] and facts(db) == seed
            preview = await call("save_report_version", **args, dry_run=True)
            assert preview["dry_run"] and facts(db) == seed
            advice.append(preview["accounting_hint"])
            # Simulate not using the first reply; this is not a transport failure simulation.
            await call("save_report_version", **args, dry_run=False)
        async with _session(db, tmp_path) as call:
            await bind(call)
            # “刚才那份存上了吗？” Resolve from only the reviewed account and month.
            first_id = await recent(call)
            first = await call("get_report_version", version_id=first_id)
            assert first["basis_note"] == note and first["snapshot_sha256"] == args["expected_fingerprint"]
            assert first["date"] == period["date"] and first["account_id"] == aid
            persisted = facts(db)
            assert len(persisted[-1]) == 1 and persisted[:-2] == seed[:-2]
            assert list_versions()[0]["id"] == first_id and len(list_versions()) == 1
            assert facts(db) == persisted
            # Explicitly exercise a raw technical resend in this isolated test to document the contract.
            retry = await call("save_report_version", **args, dry_run=False)
            retry_id = retry["id"]
            assert retry_id != first_id and retry["basis_note"] == first["basis_note"]
            assert retry["snapshot_sha256"] == first["snapshot_sha256"]
            assert await recent(call) == retry_id
            # Deliberately request a separate snapshot with a different basis via the real web backend.
            added = client.post(rp, headers=hdr, json={**args, "basis_note": separate})
            assert added.status_code == 200, added.text
            separate_id = added.json()["id"]
            assert separate_id not in (first_id, retry_id)
            assert await recent(call) == separate_id
            latest = await call("get_report_version", version_id=separate_id)
            # Here the newest record would not identify the original request. Fingerprint is not a key.
            assert latest["basis_note"] == separate and latest["basis_note"] != note
            assert latest["snapshot_sha256"] == first["snapshot_sha256"]
            assert all(latest[k] == first[k] == "no_evidence" for k in fiscal)
            assert [row["id"] for row in list_versions()] == [separate_id, retry_id, first_id]
            assert list_versions(orig) == []
            original = await call("get_report_version", version_id=first_id)
            assert original["snapshot"] == retry["snapshot"] == latest["snapshot"] == first["snapshot"]
            assert original["basis_note"] == note and original["differences"] == latest["differences"] == []
            after = facts(db)
            assert len(after[-1]) == 3 and after[:-2] == seed[:-2]
            assert after[-1][0] == persisted[-1][0]
            assert len(after[-2]) > len(seed[-2])  # fixed versions save their local source links
            print("REPLAY local report", first_id, retry_id, separate_id,
                  "same fingerprint, original retained; income 116.00, no new accounting or filing facts")
            words = (await call("get_tool_map"))["tool_map"]
            desc = next(t["description"] for t in TOOL_TEMPLATES if t["name"] == "save_report_version")
            assert all(k in desc for k in ("每次正式保存都新增版本", "回执不明不要重发",
                                           "compare_version_id", "仅是最近版本"))
            assert "回执不明先查" in advice[0] and "回执不明先查" in retry["accounting_hint"]
            assert "回执不明先核对已存版本" in words and "compare_version_id" in words
            assert facts(db) == after
    asyncio.run(scenario())
