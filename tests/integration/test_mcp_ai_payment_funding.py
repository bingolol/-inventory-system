"""AI 付款必须核实真实资金来源，不误报原回执为更正。"""
import asyncio
import json
from decimal import Decimal

import pytest

import models
from factories import ensure_default_account
from helpers import get_account_id, get_entity_id, uniq
from mcp_server import server
from models_finance import AccountMove
from tests.integration.test_cash_entry_parity import (
    HEADERS, _create_expense, _payment_payload, _seed_bank, _set_account,
    authenticated_cash_mcp,  # noqa: F401 - pytest fixture shared with calendar dates
)


def _invoke(**params):
    response = asyncio.run(server.call_tool("create_payment", params))
    blocks = response if isinstance(response, list) else response.content
    return json.loads(blocks[0].text)


def _snapshot(db, *bank_ids):
    db.expire_all()
    return (
        db.query(models.Payment).count(),
        db.query(models.BankTransaction).count(),
        db.query(AccountMove).count(),
        tuple(db.get(models.BankAccount, value).balance_l4 for value in bank_ids),
    )


@pytest.fixture
def scenario(client, db, authenticated_cash_mcp):
    first = _seed_bank(client)
    actual = _seed_bank(client)
    other = get_account_id() + 200
    ensure_default_account(db, account_id=other, name="虚构付款第二账本", code=uniq("payment-other"))
    foreign = models.BankAccount(account_id=other, bank_name="虚构别账付款账户",
                                 account_number=uniq("payment-foreign"), balance_l4=Decimal("0"))
    db.add(foreign)
    db.commit()
    expense = _create_expense(client, amount="100.00")
    _set_account()
    return _payment_payload(expense, idempotency_key=uniq("ai-payment")), (first, actual, foreign.id)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(("target", "error_code"), [
    (None, "PAYMENT_BANK_FIELD_MISSING"), (True, "VALIDATION_ERROR"), ("1", "VALIDATION_ERROR"),
    (0, "VALIDATION_ERROR"), ("foreign", "PAYMENT_BANK_NOT_IN_BOOK"),
])
def test_missing_invalid_or_foreign_company_bank_never_writes(db, scenario, dry_run, target, error_code):
    facts, bank_ids = scenario
    before = _snapshot(db, *bank_ids)
    target = bank_ids[-1] if target == "foreign" else target
    error = _invoke(**facts, dry_run=dry_run, bank_account_id=target)["error"]
    assert error["code"] == error_code and error["data"]["field"] == "bank_account_id"
    assert "本次未新增付款" in error["message"]
    assert _snapshot(db, *bank_ids) == before


def test_selected_company_bank_matches_preview_bank_ledger_and_replay(db, scenario):
    facts, bank_ids = scenario
    first, selected, foreign = bank_ids
    before = _snapshot(db, *bank_ids)
    preview = _invoke(**facts, bank_account_id=selected, dry_run=True)
    assert preview["dry_run"] and preview["bank_account_id"] == selected
    assert preview["bank_account_name"] and "1002" in preview["accounting_hint"]
    assert _snapshot(db, *bank_ids) == before

    posted = _invoke(**facts, bank_account_id=selected)
    saved = posted["result"]["data"]
    payment_id = posted["result"]["entity_id"]
    flow = db.get(models.BankTransaction, saved["bank_transaction_id"])
    assert saved["bank_account_id"] == flow.bank_account_id == selected
    assert flow.source_type == "payment" and flow.source_id == payment_id
    after = _snapshot(db, *bank_ids)
    assert after[:3] == tuple(int(n) + 1 for n in before[:3])
    assert after[3] == (before[3][0], before[3][1] - Decimal("40"), before[3][2])

    assert _invoke(**facts, bank_account_id=selected, dry_run=True)["status"] == "already_recorded"
    assert _invoke(**facts, bank_account_id=selected)["result"]["_idempotent"]
    for dry_run in (True, False):
        conflict = _invoke(**facts, bank_account_id=first, dry_run=dry_run)["error"]
        assert conflict["code"] == "DUPLICATE_ENTRY"
        assert conflict["data"]["payment_id"] == payment_id
        assert conflict["data"]["original_bank_account_id"] == selected
        assert "不要" in conflict["ai_instruction"] and "换键重录" in conflict["ai_instruction"]
    assert _snapshot(db, first, selected, foreign) == after


def test_private_advance_preview_and_result_do_not_debit_bank(db, scenario):
    facts, bank_ids = scenario
    facts.update(payment_method="private_advance", advancer_name="虚构经办人")
    before = _snapshot(db, *bank_ids)
    preview = _invoke(**facts, dry_run=True)
    assert preview["bank_account_id"] is None and preview["advancer_name"] == "虚构经办人"
    assert "2241" in preview["accounting_hint"] and "不扣公司银行账户" in preview["accounting_hint"]
    assert _snapshot(db, *bank_ids) == before

    result = _invoke(**facts)
    assert result["result"]["data"]["personal_advance_id"] is not None
    assert "不扣公司银行账户" in result["accounting_hint"]
    after = _snapshot(db, *bank_ids)
    assert after[0] == before[0] + 1 and after[1] == before[1] and after[3] == before[3]


def test_original_http_payment_can_still_be_read_without_a_new_write(client, db, scenario):
    facts, bank_ids = scenario
    # 原单按现行规则带扣款账户登记；读取侧要不带账户也回执原单
    legacy = client.post("/api/payments", headers=HEADERS,
                         json={**facts, "bank_account_id": bank_ids[0]})
    assert legacy.status_code == 200, legacy.text
    original_id = get_entity_id(legacy.json())
    saved_bank = db.get(models.Payment, original_id).bank_account_id
    before = _snapshot(db, *bank_ids)
    preview = _invoke(**facts, dry_run=True)
    assert preview["status"] == "already_recorded" and preview["payment_id"] == original_id
    assert preview["bank_account_id"] == saved_bank
    assert "确认无误后" not in preview["message"]
    assert _invoke(**facts)["result"]["data"]["id"] == original_id
    rejected = client.post("/api/payments", headers=HEADERS,
                           json={**facts, "bank_account_id": bank_ids[1]})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["data"]["field"] == "bank_account_id"
    assert _snapshot(db, *bank_ids) == before


def test_two_verified_distinct_same_amount_payments_do_not_reuse_original(db, scenario):
    facts, bank_ids = scenario
    before = _snapshot(db, *bank_ids)
    a = _invoke(**facts, bank_account_id=bank_ids[1])
    facts["idempotency_key"] = uniq("separate-proved-payment")
    b = _invoke(**facts, bank_account_id=bank_ids[1])
    assert a["result"]["entity_id"] != b["result"]["entity_id"]
    after = _snapshot(db, *bank_ids)
    assert after[:3] == tuple(int(n) + 2 for n in before[:3])
    assert after[3][1] == before[3][1] - Decimal("80")
