"""三月领料、四月又领料；三月转成本不应提前消费四月的归集行。"""
from decimal import Decimal as D

import pytest

import models
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers
from tests.integration.test_mcp_project_cost import (
    _key, _net, _product_id, _project_id, _stocked_product, _supplier_id, mcp,
)


def test_material_issue_dates_before_project_transfer(client, mcp):
    tools, db = mcp
    h = make_headers("user", account_id=get_account_id())
    product = _product_id(tools, "PROJECT-PARTS")
    _stocked_product(tools, _supplier_id(tools, "配件商"), product, 6, "17.35")
    project = _project_id(tools)
    ids = []
    for day, qty in (("2026-06-02", 2), ("2026-07-10", 3)):
        result = tools.create_project_issue(dict(
            project_id=project, product_id=product, issue_date=day, quantity=qty,
            idempotency_key=_key("two-deliveries")))
        ids.append(result["result"]["entity_id"])

    def snapshot():
        db.expire_all()
        tables = (models.ProjectCostEntry, models.ProjectCostTransfer,
                  models.ProjectCostTransferItem, models.Inventory, models.StockMove,
                  models.AccountMove, models.AccountMoveLine, models.LedgerAccountBalance)
        return [db.execute(t.__table__.select().order_by(t.id)).all() for t in tables]

    url = "/api/projects/transfers"
    first = dict(project_id=project, transfer_date="2026-06-30")
    before = snapshot()
    for request in (first, dict(first, entry_ids=ids[1:])):
        with pytest.raises(BusinessError) as rejected:
            tools.transfer_project_cost(dict(request, dry_run=True))
        assert rejected.value.code == ErrorCode.VALIDATION_ERROR
        assert rejected.value.data["later_entry_id"] == ids[1]
        assert rejected.value.data["later_date"] == "2026-07-10"
        assert snapshot() == before
        response = client.post(url, json=request, headers=h)
        assert response.status_code == 422 and "2026-07-10" in response.text
        assert snapshot() == before

    chosen = dict(first, entry_ids=ids[:1])
    with pytest.raises(BusinessError) as mismatch:
        tools.transfer_project_cost(dict(chosen, expected_amount="34.71", dry_run=True))
    assert mismatch.value.code == ErrorCode.PROJECT_TRANSFER_LEDGER_MISMATCH
    assert snapshot() == before

    for req, amount in ((chosen, "34.70"), (dict(project_id=project, transfer_date="2026-07-10"), "52.05")):
        before = snapshot()
        planned = tools.transfer_project_cost(dict(req, dry_run=True))
        assert planned["entry_count"] == 1 and D(str(planned["amount_with_tax"])) == D(amount)
        assert snapshot() == before
        response = client.post(url, json=req, headers=h)
        assert response.status_code == 200, response.text
        after = snapshot()
        prior = tools.transfer_project_cost(dict(req, dry_run=True))
        assert prior["status"] == "already_recorded" and "没有新增" in prior["message"]
        assert prior["transfer_id"] == response.json()["entity_id"]
        assert D(str(prior["amount_with_tax"])) == D(amount) and snapshot() == after
        repeated = client.post(url, json=req, headers=h)
        assert repeated.status_code == 200 and repeated.json()["data"]["idempotent_replay"]
        assert snapshot() == after

    assert _net(db, "4001") == (D("86.75"), D("86.75"))
    assert _net(db, "6401") == (D("86.75"), 0)


@pytest.mark.parametrize("kind", ["outsource_services", "labor"])
def test_project_payable_service_transfer_date(client, mcp, kind):
    tools, db = mcp
    project = _project_id(tools)
    h = make_headers("user", account_id=get_account_id())
    ids = []
    for day, amount in (("2026-06-07", "103.45"), ("2026-07-07", "68.59")):
        facts = dict(project_id=project, entry_type=kind, entry_date=day, amount=amount,
                     channel="payable", withholding_tax_amount="0", idempotency_key=_key("service"))
        if kind == "labor":
            facts.update(labor_engagement="一次性劳务", labor_evidence_source="user_statement",
                         labor_evidence_detail=f"虚构项目负责人于{day}确认系单次安装。")
        ids.append(tools.create_project_cost_entry(facts)["result"]["entity_id"])

    def snapshot():
        db.expire_all()
        tables = (models.ProjectCostEntry, models.ProjectCostTransfer, models.ProjectCostTransferItem,
                  models.AccountMove, models.AccountMoveLine, models.LedgerAccountBalance,
                  models.Payment, models.BankTransaction, models.PersonalAdvance)
        return [db.execute(t.__table__.select().order_by(t.id)).all() for t in tables]

    initial = snapshot()
    url = "/api/projects/transfers"
    early = dict(project_id=project, transfer_date="2026-06-30")
    for request in (early, dict(early, entry_ids=ids[1:])):
        with pytest.raises(BusinessError) as blocked:
            tools.transfer_project_cost(dict(request, dry_run=True))
        assert blocked.value.data["later_entry_id"] == ids[1]
        assert blocked.value.data["later_date"] == "2026-07-07"
        assert snapshot() == initial
        stopped = client.post(url, json=request, headers=h)
        assert stopped.status_code == 422 and "2026-07-07" in stopped.text
        assert snapshot() == initial

    for request, amount in [(dict(early, entry_ids=ids[:1]), "103.45"),
                            (dict(project_id=project, transfer_date="2026-07-07"), "68.59")]:
        plan = tools.transfer_project_cost(dict(request, dry_run=True))
        assert D(str(plan["amount_with_tax"])) == D(amount) and plan["entry_count"] == 1
        issued = client.post(url, json=request, headers=h)
        assert issued.status_code == 200, issued.text
        after = snapshot()
        replay = client.post(url, json=request, headers=h)
        assert replay.status_code == 200 and replay.json()["data"]["idempotent_replay"]
        assert snapshot() == after
    assert snapshot()[-3:] == initial[-3:]
    assert _net(db, "4001") == (D("172.04"), D("172.04"))
    assert _net(db, "6401") == (D("172.04"), 0)
    assert _net(db, "2202") == (0, D("172.04"))
