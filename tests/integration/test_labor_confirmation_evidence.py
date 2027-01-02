"""真实 HTTP / stdio 核验未确认用工证据不得解锁正式结转。

所有原业务由隔离账本公开入口建立；缺失/损坏历史用独立历史副本，
不是删改应用账库。检查原归集、资金、总账、库存、证据和审计逐行。
"""
import asyncio
from decimal import Decimal
import uuid

import pytest

import models
from account_codes import MAIN_BUSINESS_COST, PRODUCTION_COST
from enums import LaborEngagement
from models_facts import BusinessFactRecord
from models_finance import AccountMove, AccountMoveLine, LedgerAccount, LedgerAccountBalance
from operation_result import EntityType
from tests.helpers import get_account_id, headers
from test_support.auth import TEST_ADMIN_USERNAME

DAY = "2026-06-07"
PERIOD = "2026-06"
AMOUNT = Decimal("200.00")
SUBJECT = EntityType.PROJECT_COST_ENTRY.value
FINAL = LaborEngagement.ONE_OFF
PENDING = LaborEngagement.PENDING
FINANCE_TABLES = (
    models.Project, models.ProjectCostEntry, models.ProjectCostTransfer,
    models.ProjectCostTransferItem, models.PersonalAdvance, models.Payment,
    models.Receipt, models.BankAccount, models.BankTransaction, models.Inventory,
    models.StockMove, AccountMove, AccountMoveLine, LedgerAccountBalance,
)
EVIDENCE_TABLES = (BusinessFactRecord, models.OperationLog, models.AuditLog)


def _snapshot(db, tables=FINANCE_TABLES + EVIDENCE_TABLES):
    db.expire_all()
    return tuple(tuple(tuple(row) for row in db.execute(
        model.__table__.select().order_by(*model.__table__.primary_key.columns)))
        for model in tables)


def _post(client, path, payload, h):
    response = client.post(path, json=payload, headers=h)
    assert response.status_code == 200, response.text
    return response.json()


def _pending_labor(client, db):
    aid = get_account_id()
    h = headers(aid)
    key = uuid.uuid4().hex
    project = _post(client, "/api/projects",
                    {"name": "合成用工证据-" + key, "status": "active"}, h)
    project_id = project["data"]["id"]
    advance = _post(client, "/api/personal-advances", {
        "advancer_name": "虚构垫付人", "amount": str(AMOUNT), "advance_date": DAY,
        "debit_account_code": PRODUCTION_COST, "description": "合成待核用工实际支出",
    }, h)
    entry = _post(client, "/api/projects/cost-entries", {
        "project_id": project_id, "entry_type": "labor",
        "personal_advance_id": advance["entity_id"], "entry_date": DAY,
        "withholding_tax_amount": "0.00", "labor_engagement": PENDING,
        "labor_evidence_source": "user_statement",
        "labor_evidence_detail": "独立合成：已发生垫付，用工性质尚待核对",
        "idempotency_key": key,
    }, h)
    entry_id = entry["entity_id"]
    db.expire_all()
    assert _fact(db, aid, entry_id).value == PENDING
    assert _fact(db, aid, entry_id).confirmed is False
    return aid, h, project_id, entry_id


def _fact(db, aid, entry_id):
    db.expire_all()
    return db.query(BusinessFactRecord).filter_by(
        account_id=aid, subject_type=SUBJECT, subject_id=entry_id,
        fact_kind="labor_engagement").one_or_none()


def _fact_body(entry_id, *, value=FINAL):
    return {"as_of": DAY, "subject_type": SUBJECT, "subject_id": entry_id,
            "fact_kind": "labor_engagement", "value": value,
            "source_type": "system_query", "source_detail": "独立合成：初步线索，并未核实"}


def _confirm_body():
    return {"labor_engagement": FINAL, "labor_evidence_source": "user_statement",
            "labor_evidence_detail": "独立合成：本次实际核对为一次性劳务"}


def _transfer_body(project_id, entry_id):
    return {"project_id": project_id, "transfer_date": DAY, "entry_ids": [entry_id]}


def _assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code, response.text


def _pending_item(client, h, entry_id):
    response = client.get("/api/finance/month-close/preview",
                          params={"period": PERIOD}, headers=h)
    assert response.status_code == 200, response.text
    return next((i for i in response.json()["pending_items"]["items"]
                 if i["source_type"] == SUBJECT and i["detail"].get("entry_id") == entry_id
                 and "用工性质待核" in i["subject"]), None)


def _record_unconfirmed(client, db, aid, h, entry_id):
    body = _post(client, "/api/business-facts", {**_fact_body(entry_id), "confirmed": False}, h)
    assert body["fact"]["confirmed"] is False
    row = _fact(db, aid, entry_id)
    assert row.value == FINAL and row.confirmed is False
    return row.id


def _transfer_posted(client, db, h, project_id, entry_id):
    result = _post(client, "/api/projects/transfers", _transfer_body(project_id, entry_id), h)
    assert Decimal(str(result["data"]["amount"])) == AMOUNT
    assert result["data"]["entry_count"] == 1
    db.expire_all()
    batch = db.get(models.ProjectCostTransfer, result["data"]["transfer_id"])
    assert batch.project_id == project_id and batch.amount_l1 == AMOUNT
    items = db.query(models.ProjectCostTransferItem).filter_by(transfer_id=batch.id).all()
    assert [(i.project_cost_entry_id, i.amount_l1) for i in items] == [(entry_id, AMOUNT)]
    move = db.get(AccountMove, batch.voucher_ref)
    assert move.state == "posted" and move.source_id == batch.id and move.source_type == EntityType.PROJECT_TRANSFER.value
    lines = db.query(AccountMoveLine).filter_by(move_id=move.id).all()
    assert sorted((db.get(LedgerAccount, ln.ledger_account_id).code, ln.debit_l2, ln.credit_l2)
                  for ln in lines) == [(PRODUCTION_COST, Decimal("0.00"), AMOUNT),
                                       (MAIN_BUSINESS_COST, AMOUNT, Decimal("0.00"))]


@pytest.mark.parametrize("extra", [{}, {"confirmed": None}, {"confirmed": "true"}],
                         ids=["omitted", "null", "not-a-boolean"])
def test_confirmation_value_must_be_explicit_and_cannot_replace_pending_fact(client, db, extra):
    aid, h, _, entry_id = _pending_labor(client, db)
    before = _snapshot(db)
    response = client.post("/api/business-facts",
                           json={**_fact_body(entry_id), **extra}, headers=h)
    _assert_error(response, 422, "VALIDATION_ERROR")
    assert "confirmed" in response.json()["error"]["data"]["fields"]
    assert _snapshot(db) == before
    assert _fact(db, aid, entry_id).value == PENDING
    assert _fact(db, aid, entry_id).confirmed is False


def test_formal_value_without_confirmation_does_not_unlock_transfer_and_real_confirm_writes_once(client, db):
    aid, h, project_id, entry_id = _pending_labor(client, db)
    fact_id = _record_unconfirmed(client, db, aid, h, entry_id)
    before = _snapshot(db)
    listing = client.get("/api/business-facts", params={"as_of": DAY}, headers=h)
    assert listing.status_code == 200, listing.text
    assert any(r["subject_id"] == entry_id and r["subject_type"] == SUBJECT and r["value"] == FINAL
               for r in listing.json()["unconfirmed"])
    assert not any(r["subject_id"] == entry_id and r["subject_type"] == SUBJECT
                   for r in listing.json()["confirmed"])
    pending = _pending_item(client, h, entry_id)
    assert pending["detail"]["labor_engagement"] == FINAL
    assert pending["detail"]["confirmed"] is False
    assert pending["detail"]["recorded_confirmed"] is False
    assert pending["detail"]["fact_record_missing"] is False
    for payload in (_transfer_body(project_id, entry_id), {"project_id": project_id, "transfer_date": DAY}):
        _assert_error(client.post("/api/projects/transfers", json=payload, headers=h),
                      422, "PROJECT_LABOR_ENGAGEMENT_PENDING")
    assert _snapshot(db) == before

    finance_before = _snapshot(db, FINANCE_TABLES)
    logs_before = _snapshot(db, (models.OperationLog, models.AuditLog))
    body = _confirm_body()
    path = f"/api/projects/cost-entries/{entry_id}/confirm-labor"
    confirmed = _post(client, path, body, h)
    assert not confirmed["data"].get("idempotent_replay")
    assert confirmed["data"]["previous_value"] == FINAL
    actual = _fact(db, aid, entry_id)
    assert actual.id == fact_id and actual.confirmed is True
    assert actual.value == FINAL and actual.source_type == body["labor_evidence_source"]
    assert actual.source_detail == body["labor_evidence_detail"]
    assert _snapshot(db, FINANCE_TABLES) == finance_before
    logs_after = _snapshot(db, (models.OperationLog, models.AuditLog))
    # 原日志不得删除或改写，新增一条真正的专用用工确认操作。
    assert logs_after[0][:-1] == logs_before[0] and len(logs_after[0]) == len(logs_before[0]) + 1
    assert logs_after[1] == logs_before[1]
    last = db.query(models.OperationLog).order_by(models.OperationLog.id.desc()).first()
    assert last.account_id == aid and last.entity_type == SUBJECT and last.entity_id == entry_id
    assert last.operation == "update" and body["labor_evidence_detail"] in last.detail
    assert last.operator == actual.operator == TEST_ADMIN_USERNAME
    confirmed_snapshot = _snapshot(db)
    retry = _post(client, path, body, h)
    assert retry["data"]["idempotent_replay"] is True
    _assert_error(client.post(path, json={**body, "labor_evidence_detail": "合成改变原确认依据"},
                              headers=h), 422, "PROJECT_LABOR_CONFIRM_INVALID")
    assert _snapshot(db) == confirmed_snapshot
    assert _pending_item(client, h, entry_id) is None
    assert _snapshot(db) == confirmed_snapshot
    _transfer_posted(client, db, h, project_id, entry_id)


def _unproven_history(client, db, historical_change, expected_missing, expected_raw):
    aid, h, project_id, entry_id = _pending_labor(client, db)
    # 新独立历史副本，正式约束装回后由同一个实际 HTTP 入口读；原业务原件不动。
    db.load_history((_fact(db, aid, entry_id), historical_change))
    before = _snapshot(db)
    pending = _pending_item(client, h, entry_id)
    assert pending is not None and pending["detail"]["fact_record_missing"] is expected_missing
    assert pending["detail"]["confirmed"] is False
    assert pending["detail"]["recorded_confirmed"] is expected_raw
    _assert_error(client.post("/api/projects/transfers", json=_transfer_body(project_id, entry_id), headers=h),
                  422, "PROJECT_LABOR_ENGAGEMENT_PENDING")
    assert _snapshot(db) == before
    return aid, h, project_id, entry_id, before


def test_historical_missing_labor_record_requires_real_evidence(client, db):
    aid, h, project_id, entry_id, before = _unproven_history(client, db, None, True, None)
    # 专用确认只维护已有原记录，不能凭空造一条确认历史。
    path = f"/api/projects/cost-entries/{entry_id}/confirm-labor"
    _assert_error(client.post(path, json=_confirm_body(), headers=h),
                  422, "PROJECT_LABOR_CONFIRM_INVALID")
    assert _fact(db, aid, entry_id) is None and _snapshot(db) == before
    finance_before = _snapshot(db, FINANCE_TABLES)
    # 只在现有合法事实更正入口、显式确认+实际依据后恢复，不从历史值猜。
    corrected = _post(client, "/api/business-facts", {
        **_fact_body(entry_id), "source_type": "user_statement",
        "source_detail": "独立合成：重新核对原经办人及真实一次性劳务性质", "confirmed": True,
    }, h)
    assert corrected["fact"]["confirmed"] is True
    assert _fact(db, aid, entry_id).confirmed is True
    assert _snapshot(db, FINANCE_TABLES) == finance_before
    assert _pending_item(client, h, entry_id) is None
    _transfer_posted(client, db, h, project_id, entry_id)


def test_historical_confirmed_flag_without_basis_is_not_proof(client, db):
    aid, h, project_id, entry_id, _ = _unproven_history(
        client, db, {"value": FINAL, "confirmed": True, "source_detail": ""}, False, True)
    listing = client.get("/api/business-facts", params={"as_of": DAY}, headers=h)
    assert listing.status_code == 200, listing.text
    assert any(r["subject_type"] == SUBJECT and r["subject_id"] == entry_id for r in listing.json()["unconfirmed"])
    assert not any(r["subject_type"] == SUBJECT and r["subject_id"] == entry_id for r in listing.json()["confirmed"])
    finance_before = _snapshot(db, FINANCE_TABLES)
    original_fact_id = _fact(db, aid, entry_id).id
    real = _post(client, f"/api/projects/cost-entries/{entry_id}/confirm-labor", _confirm_body(), h)
    assert not real["data"].get("idempotent_replay")
    actual = _fact(db, aid, entry_id)
    assert actual.id == original_fact_id and actual.confirmed is True
    assert actual.source_detail == _confirm_body()["labor_evidence_detail"]
    assert _snapshot(db, FINANCE_TABLES) == finance_before
    assert _pending_item(client, h, entry_id) is None
    _transfer_posted(client, db, h, project_id, entry_id)

def test_pending_as_confirmed_or_wrong_subject_cannot_write(client, db):
    aid, h, project_id, entry_id = _pending_labor(client, db)
    nonlabor = _post(client, "/api/projects/cost-entries", {
        "project_id": project_id, "entry_type": "outsource_services", "amount": "25.00",
        "entry_date": DAY, "channel": "payable", "withholding_tax_amount": "0.00",
        "idempotency_key": "labor-negative-nonlabor-" + uuid.uuid4().hex,
    }, h)
    other = _post(client, "/api/accounts", {
        "name": "合成异账用工证据", "code": "labor-proof-other-" + uuid.uuid4().hex,
        "type": "company", "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
    }, h)
    other_h = headers(other["id"])
    before = _snapshot(db)
    _assert_error(client.post("/api/business-facts",
                              json={**_fact_body(entry_id, value=PENDING), "confirmed": True}, headers=h),
                  422, "FACT_INPUT_INVALID")
    _assert_error(client.post("/api/business-facts",
                              json={**_fact_body(nonlabor["entity_id"]), "confirmed": True}, headers=h),
                  422, "FACT_INPUT_INVALID")
    _assert_error(client.post("/api/business-facts",
                              json={**_fact_body(entry_id), "confirmed": True}, headers=other_h),
                  422, "FACT_INPUT_INVALID")
    _assert_error(client.post(f"/api/projects/cost-entries/{entry_id}/confirm-labor",
                              json=_confirm_body(), headers=other_h),
                  404, "PROJECT_COST_ENTRY_NOT_FOUND")
    assert _snapshot(db) == before
    assert _fact(db, aid, entry_id).confirmed is False


def test_mcp_real_preview_checks_unconfirmed_and_changed_evidence(client, db, tmp_path):
    from tests.integration.audit_transport_context import fresh

    aid, h, project_id, entry_id = _pending_labor(client, db)
    _record_unconfirmed(client, db, aid, h, entry_id)
    before = _snapshot(db)
    body = _confirm_body()

    async def exercise():
        async with fresh(db, tmp_path) as call:
            blocked = await call("transfer_project_cost", {
                **_transfer_body(project_id, entry_id), "dry_run": True})
            assert blocked["error"]["code"] == "PROJECT_LABOR_ENGAGEMENT_PENDING", blocked
            preview = await call("confirm_project_labor", {**body, "entry_id": entry_id, "dry_run": True})
            assert preview["ok"] and preview["dry_run"] and preview["entry_id"] == entry_id
            missing = await call("confirm_project_labor", {**body, "entry_id": 999999999, "dry_run": True})
            assert missing["error"]["code"] == "PROJECT_COST_ENTRY_NOT_FOUND", missing
            assert _snapshot(db) == before
    asyncio.run(exercise())
    assert _snapshot(db) == before
    _post(client, f"/api/projects/cost-entries/{entry_id}/confirm-labor", body, h)
    confirmed = _snapshot(db)

    async def exercise_confirmed():
        async with fresh(db, tmp_path) as call:
            wrong = await call("confirm_project_labor", {
                **body, "entry_id": entry_id, "labor_evidence_detail": "合成改变原依据", "dry_run": True})
            assert wrong["error"]["code"] == "PROJECT_LABOR_CONFIRM_INVALID", wrong
            preview = await call("transfer_project_cost", {
                **_transfer_body(project_id, entry_id), "dry_run": True})
            assert preview["ok"] and preview["dry_run"] and Decimal(str(preview["amount_with_tax"])) == AMOUNT
    asyncio.run(exercise_confirmed())
    assert _snapshot(db) == confirmed


def test_confirm_impact_cannot_modify_another_actual_fact(client, db, monkeypatch):
    """物理观察补齐 fact_kind 后仍只允许原归集原事实，额外实际 UPDATE 必须整笔回滚。"""
    from commands import project_commands

    aid, h, _, entry_id = _pending_labor(client, db)
    _, _, _, other_id = _pending_labor(client, db)
    original = project_commands.record_fact

    def extra_update(session, account_id, operator, **data):
        actual = original(session, account_id, operator, **data)
        other = session.query(BusinessFactRecord).filter_by(
            account_id=account_id, subject_type=SUBJECT,
            subject_id=other_id, fact_kind="labor_engagement").one()
        other.source_detail = "合成未声明变更，不能随本次确认提交"
        session.flush()
        return actual

    monkeypatch.setattr(project_commands, "record_fact", extra_update)
    before = _snapshot(db, FINANCE_TABLES + (BusinessFactRecord, models.AuditLog))
    log_rows = _snapshot(db, (models.OperationLog,))[0]
    response = client.post(f"/api/projects/cost-entries/{entry_id}/confirm-labor",
                           json=_confirm_body(), headers=h)
    _assert_error(response, 422, "RULE_VIOLATION")
    data = response.json()["error"]["data"]
    assert data["stage"] == "pre_commit"
    assert any(v["field"] == "business_fact_records" and v["rule_id"] == "UNDECLARED_OR_AMBIGUOUS_EFFECT"
               for v in data["violations"])
    assert _snapshot(db, FINANCE_TABLES + (BusinessFactRecord, models.AuditLog)) == before
    assert _fact(db, aid, entry_id).confirmed is False
    assert _fact(db, aid, other_id).confirmed is False
    after_logs = _snapshot(db, (models.OperationLog,))[0]
    assert after_logs[:-1] == log_rows and len(after_logs) == len(log_rows) + 1
    failed = db.query(models.OperationLog).order_by(models.OperationLog.id.desc()).first()
    assert (failed.account_id, failed.operation, failed.entity_type, failed.entity_id, failed.operator) == (
        aid, "failed", "pre_commit_check", 0, TEST_ADMIN_USERNAME)
    assert "RULE_VIOLATION" in failed.detail and "整笔回滚" in failed.detail
