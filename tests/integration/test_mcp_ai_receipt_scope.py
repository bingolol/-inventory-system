"""AI 收款工具必须按已核实账户和原始单据办理；历史记录只能读回。"""
import asyncio
from datetime import datetime
from decimal import Decimal
from uuid import uuid4
import json

import pytest

import models
from factories import ensure_default_account
from helpers import get_account_id, uniq
from mcp_server import server
from tests.integration.test_atomic_no_invoice_receipt import _sizes, setup  # noqa: F401


def _receipt_call(params, dry_run):
    ret = asyncio.run(server.call_tool("create_receipt", {**params, "dry_run": dry_run}))
    text = ret[0] if isinstance(ret, list) else ret.content[0]
    return json.loads(text.text)


def _sale_receipt_input(client, setup):
    payload, headers, _ = setup
    sale = {**payload["sale"], "payment_status": "unpaid"}
    placed = client.post("/api/sales/no-invoice", json=sale, headers=headers)
    assert placed.status_code == 200, placed.text
    return {
        "sale_order_id": placed.json()["data"]["sale_id"], "receipt_date": payload["receipt_date"],
        "amount": payload["amount"], "receipt_method": "company", "idempotency_key": uniq("receipt-guard"),
    }


@pytest.mark.parametrize("dry_run", [True, False])
def test_receipt_tool_blocks_default_bank_and_private_collection_before_new_writes(client, db, setup, dry_run):
    payload, _, _ = setup
    facts = _sale_receipt_input(client, setup)
    before = _sizes(db)
    for value in (None, True, 1.0, "1", 0, -1):
        response = _receipt_call({**facts, "bank_account_id": value}, dry_run)
        assert response["error"]["data"]["field"] == "bank_account_id"
        assert _sizes(db) == before
    err = _receipt_call({**facts, "receipt_method": "private_advance",
                         "bank_account_id": payload["bank_account_id"]}, dry_run)
    assert "个人代收" in err["error"]["ai_instruction"]
    assert _sizes(db) == before


def test_bank_mismatch_on_legacy_same_key_conflicts_without_a_new_write(client, db, setup):
    payload, headers, another_bank = setup
    facts = _sale_receipt_input(client, setup)
    # Static legacy record, never invoke the stopped new-receipt path.
    original = models.Receipt(
        account_id=get_account_id(), receipt_type="sale",
        settled_entity_type="sale_order", settled_entity_id=facts["sale_order_id"],
        amount_l1=Decimal(facts["amount"]), receipt_date_l1=datetime.fromisoformat(facts["receipt_date"]),
        receipt_method="private_advance", bank_account_id=payload["bank_account_id"],
        idempotency_key=f'key:{facts["idempotency_key"]}',
    )
    db.add(original)
    db.commit()
    receipt_id, original_bank = original.id, original.bank_account_id
    before = _sizes(db)
    request = {**facts, "receipt_method": "private_advance", "bank_account_id": another_bank}
    for dry_run in (True, False):
        rejected = _receipt_call(request, dry_run)["error"]
        assert rejected["code"] == "DUPLICATE_ENTRY"
        assert rejected["data"]["field"] == "bank_account_id"
        assert rejected["data"]["receipt_id"] == receipt_id
        assert rejected["data"]["original_bank_account_id"] == original_bank
    same = {**request, "bank_account_id": original_bank}
    for dry_run in (True, False):
        # The stopped private-collection row was never backed by a real
        # bank/GL original. It must not look like a verified receipt.
        assert _receipt_call(same, dry_run)["error"]["code"] == "DATA_INTEGRITY_ERROR"
    assert _sizes(db) == before

    from helpers import get_entity_id
    real = {**_sale_receipt_input(client, setup), "bank_account_id": original_bank}
    posted = client.post("/api/receipts", headers=headers, json=real)
    assert posted.status_code == 200, posted.text
    real_id = get_entity_id(posted.json())
    before_real = _sizes(db)
    assert _receipt_call(real, True)["receipt_id"] == real_id
    assert _receipt_call(real, False)["result"]["entity_id"] == real_id
    assert _sizes(db) == before_real


def _new_invoice(db, aid, **overrides):
    data = {
        "account_id": aid, "invoice_no": f"RECEIPT-PROOF-{uuid4().hex}", "direction": "out",
        "invoice_type": "ordinary", "counterparty_name": "模拟发票客户",
        "issue_date_l1": datetime(2026, 6, 3), "amount_without_tax_l1": Decimal("226"),
        "tax_amount_l1": Decimal("0"), "amount_with_tax_l1": Decimal("226"),
        "certification_status_l3": "n_a", "is_red_invoice": False,
        "change_type_l1": "normal", "review_status_l1": "not_required", "is_reversed": False,
    }
    row = models.Invoice(**{**data, **overrides})
    db.add(row)
    db.flush()
    return row.id


def test_invoice_receipt_tool_requires_verified_in_book_live_outgoing_target(client, db, setup):
    payload, _, _ = setup
    aid = get_account_id()
    other_aid = aid + 1000
    ensure_default_account(db, account_id=other_aid, code=uniq("isolated-other"))
    order = _sale_receipt_input(client, setup)["sale_order_id"]
    valid = _new_invoice(db, aid, related_order_id=order, related_order_type="sale_order")
    no_link = _new_invoice(db, aid)
    unrelated = _new_invoice(db, other_aid)
    incoming = _new_invoice(db, aid, direction="in")
    reversed_id = _new_invoice(db, aid, is_reversed=True)
    db.commit()
    before = _sizes(db)
    facts = {
        "amount": payload["amount"], "receipt_date": payload["receipt_date"], "receipt_method": "company",
        "bank_account_id": payload["bank_account_id"], "receipt_type": "sale", "related_entity_type": "invoice",
    }
    for target, code in [(no_link, "ORDER_INVALID_STATE"), (unrelated, "ORDER_NOT_FOUND"), (20304050, "ORDER_NOT_FOUND"),
                         (incoming, "ORDER_INVALID_STATE"), (reversed_id, "ORDER_INVALID_STATE")]:
        for dry_run in (True, False):
            reply = _receipt_call({**facts, "related_entity_id": target}, dry_run)
            assert reply["error"]["code"] == code
            assert _sizes(db) == before

    # 不能因快捷字段与发票数字编号恰好相同就把它变成销售核销。
    conflict = _receipt_call({**facts, "related_entity_id": valid, "sale_order_id": valid}, True)
    assert conflict["error"]["code"] == "VALIDATION_ERROR"
    assert _sizes(db) == before
    correct = {**facts, "related_entity_id": valid, "idempotency_key": uniq("valid-invoice")}
    assert _receipt_call(correct, True)["bank_account_id"] == payload["bank_account_id"]
    written = _receipt_call(correct, False)["result"]["data"]
    assert written["related_entity_type"] == "invoice" and written["related_entity_id"] == valid
    assert _sizes(db)[1:3] == (before[1] + 1, before[2] + 1)
