"""Actual direct repayment evidence and capacity are shared by the MCP preview and write."""
import json
import logging
from decimal import Decimal

import pytest

import models
from helpers import get_account_id, get_entity_id, make_headers
from models_finance import AccountMove
from test_support.auth import test_auth_headers as authenticated_test_headers
from tests.integration.test_purchase_invoice_linked_advance_result import (
    _key, _physical, _snapshot, _lines, _voucher, _purchase,
)
from tests.integration.test_purchase_advance_reversal_source import _call, _other_account, _history

pytestmark=pytest.mark.integration
logger = logging.getLogger(__name__)


def _bank(client, aid, *, opening=False):
    h = make_headers(account_id=aid)
    result = client.post("/api/bank-accounts", headers=h, json={
        "bank_name": "独立虚构银行", "account_number": _key("synthetic"), "balance": 0})
    assert result.status_code == 200, result.text
    bank = get_entity_id(result.json())
    if opening:
        fields = ("cash_balance", "accounts_receivable", "inventory_value", "fixed_assets_original",
                  "accumulated_depreciation", "intangible_assets_original", "accumulated_amortization",
                  "accounts_payable", "tax_payable", "long_term_borrowings", "retained_earnings")
        result = client.post("/api/opening-balances", headers=h, json={
            **dict.fromkeys(fields, 0), "date": "2026-01-01", "bank_balance": "500.00",
            "paid_in_capital": "500.00", "force": False,
            "bank_items": [{"bank_account_id": bank, "amount": "500.00"}]})
        assert result.status_code == 200, result.text
    return bank


@pytest.mark.parametrize("case", ["original", "missing_voucher", "wrong_bank_amount", "overpay",
                                  "overallocated_history", "foreign_bank", "wrong_advance"])
def test_repayment_preview_and_write_require_same_actual_original_and_capacity(client, db, fresh_tables, monkeypatch, case):
    aid = get_account_id()
    bank = _bank(client, aid, opening=True)
    h, _, order, _, _, advance = _purchase(client, db, "private_advance")
    assert order.account_id == aid
    adid = advance.id
    facts = {"amount": "50.00", "repayment_date": "2026-06-05", "bank_account_id": bank, "request_id": _key("PA-PROOF")}
    url = f"/api/personal-advances/{adid}/repay"
    posted = client.post(url, headers=h, json=facts)
    assert posted.status_code == 200, posted.text
    rep = posted.json()["data"]["repayment"]
    db.expire_all()
    rid = rep["id"]
    source_move = _voucher(db, aid, "personal_advance_repay", rid)
    assert _lines(db, source_move) == {"2241": Decimal(50), "1002": Decimal(-50)}
    tx = db.get(models.BankTransaction, rep["bank_transaction_id"])
    assert (tx.account_id, tx.bank_account_id, tx.amount_l1, tx.source_id) == (aid, bank, 50, rid)
    assert db.get(models.PersonalAdvance, adid).paid_amount_l4 == 50
    assert db.get(models.BankAccount, bank).balance_l4 == 450
    original_engine = db.get_bind()
    historical = None
    if case == "missing_voucher":
        mid = source_move.id
        historical = _history(db, (source_move, {"source_id": None}))
        assert db.get(AccountMove, mid).source_id is None
    elif case == "wrong_bank_amount":
        tid = tx.id
        historical = _history(db, (tx, {"amount_l1": Decimal(49)}))
        assert db.get(models.BankTransaction, tid).amount_l1 == 49
    elif case == "overpay":
        actual_advance = db.get(models.PersonalAdvance, adid)
        assert actual_advance.amount_l1 is None and actual_advance.amount_l2 == Decimal(100)
        assert actual_advance.paid_amount_l4 == Decimal(50)
        allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter_by(
            account_id=aid, repayment_id=rid, advance_id=adid, is_reversed=False).one()
        assert allocation.amount_l1 == Decimal("50.00")
        advance_no = actual_advance.advance_no
        facts = {**facts, "amount": "50.01", "request_id": _key("PA-OVERPAY")}
        assert Decimal(facts["amount"]) > actual_advance.amount_l2 - allocation.amount_l1
    elif case == "overallocated_history":
        allocation = db.query(models.PersonalAdvanceRepaymentAllocation).filter_by(
            account_id=aid, repayment_id=rid, advance_id=adid, is_reversed=False).one()
        assert allocation.amount_l1 == Decimal("50.00")
        allocation_id = allocation.id
        historical = _history(db, (allocation, {"amount_l1": Decimal("100.01")}))
        assert db.get(models.PersonalAdvanceRepaymentAllocation, allocation_id).amount_l1 == Decimal("100.01")
        assert db.get(models.PersonalAdvance, adid).amount_l2 == Decimal("100.00")
        facts = {**facts, "amount": "0.01", "request_id": _key("PA-BAD-ALLOCATION")}
    elif case == "foreign_bank":
        other = _other_account(client, aid)
        foreign = _bank(client, other)
        assert db.get(models.BankAccount, foreign).account_id == other
        facts = {**facts, "bank_account_id": foreign, "request_id": _key("PA-FOREIGN")}
    elif case == "wrong_advance":
        # An actual different account has its own genuine private purchase.
        other = _other_account(client, aid)
        # Use the same existing debt identity under an explicitly different ledger,
        # rather than invent a second model key; it must not appear in that book.
        assert other != aid
        h = make_headers(account_id=other)
        aid = other
        facts = {**facts, "bank_account_id": _bank(client, other), "request_id": _key("PA-FOREIGN-ADV")}
        assert db.get(models.BankAccount, facts["bank_account_id"]).account_id == other
        assert db.get(models.PersonalAdvance, adid).account_id != other
    else:
        assert case == "original"
        assert db.get(models.PersonalAdvance, adid).paid_amount_l4 == Decimal(50)
        assert db.get(models.BankTransaction, tx.id).source_id == rid
    auth = authenticated_test_headers(db=db, account_id=aid)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN", auth["Authorization"].split(" ", 1)[1])
    monkeypatch.delenv("MCP_ACCOUNT_ID", raising=False)
    from mcp_server import account_context
    account_context.init_default_account()
    try:
        discovered = _call("get_connection_context", {})
        account = next(x for x in discovered["accounts"] if x["id"] == aid)
        selected = _call("set_current_account", {"account_id": aid, "instance_id": discovered["identity"]["instance_id"], "ledger_uid": account["ledger_uid"]})
        assert selected["ok"]
        before = _snapshot(db)
        preview = _call("repay_personal_advance", {**facts, "advance_id": adid, "dry_run": True})
        assert _snapshot(db) == before, preview
        formal = _call("repay_personal_advance", {**facts, "advance_id": adid, "dry_run": False})
        assert _snapshot(db) == before, formal
        response = client.post(url, headers=h, json=facts)
        after = _snapshot(db)
        observed = {"case": case, "preview": preview, "formal": formal, "http": response.status_code,
                    "http_code": response.json().get("error", {}).get("code"), "unchanged": before == after}
        logger.info("REPAYMENT_SOURCE_PROBE=%s", json.dumps(observed, default=str, ensure_ascii=False, sort_keys=True))
        if historical is not None:
            assert case in {"missing_voucher", "wrong_bank_amount", "overallocated_history"}
            assert _physical(historical[0]) == historical[1]
            assert db.get_bind() is not original_engine
        else:
            assert case in {"original", "overpay", "foreign_bank", "wrong_advance"}
            assert db.get_bind() is original_engine
        if case == "original":
            assert preview["status"] == "already_recorded" and preview["repayment_id"] == rid
            assert formal["result"]["entity_id"] == rid and formal["result"]["changes"]["replayed"]
            assert response.status_code == 200 and response.json()["entity_id"] == rid and response.json()["changes"]["replayed"]
        else:
            expected, status = {
                "foreign_bank": ("BANK_ACCOUNT_NOT_FOUND", 404),
                "overpay": ("VALIDATION_ERROR", 422),
                "missing_voucher": ("DATA_INTEGRITY_ERROR", 409),
                "wrong_bank_amount": ("DATA_INTEGRITY_ERROR", 409),
                "overallocated_history": ("DATA_INTEGRITY_ERROR", 409),
                "wrong_advance": ("DATA_INTEGRITY_ERROR", 409),
            }[case]
            assert (preview.get("error", {}).get("code"), formal.get("error", {}).get("code"),
                    observed["http_code"]) == (expected, expected, expected), observed
            assert response.status_code == status, observed
        assert before == after, observed
        if case == "overallocated_history":
            for body in (preview, formal, response.json()):
                error = body["error"]
                assert error["action"] == "contact_admin"
                assert "实际已分配金额 100.01 超出有效范围（0 至 100.00）" in error["data"]["details"]
        if case == "overpay":
            # A valid source with 50.00 remaining requires correcting the user's
            # amount, not a red reversal or administrator intervention.
            expected_details = (f"偿还金额 50.01 超过未还余额 50.00。"
                                f"垫付单 {advance_no} 总额 100.00，已还 50.00。")
            expected_instruction = (f"STOP_RETRYING. 垫付单 #{adid} 最大可偿还金额为 50.00，"
                                    "请减少偿还金额。")
            for body in (preview, formal, response.json()):
                error = body["error"]
                assert error["action"] == "user_input"
                assert error["data"]["details"] == expected_details
                assert error["message"] == "字段验证失败: " + expected_details
                assert error["ai_instruction"] == expected_instruction

            # Corrected new actual amount equals the true remaining debt. One
            # real MCP write must close it, with the same HTTP replay and no
            # alteration to the original repayment or its financial source.
            corrected = {**facts, "amount": "50.00", "request_id": _key("PA-EXACT-REMAINING")}
            accepted = _call("repay_personal_advance", {**corrected, "advance_id": adid, "dry_run": True})
            assert accepted["ok"] and accepted["dry_run"] and accepted["amount_with_tax"] == 50
            assert accepted["advance_id"] == adid and accepted["bank_account_id"] == bank
            assert _snapshot(db) == before
            result = _call("repay_personal_advance", {**corrected, "advance_id": adid, "dry_run": False})
            assert result["ok"] and result["result"]["success"], result
            new_rid = result["result"]["entity_id"]
            assert new_rid != rid
            db.expire_all()
            new_repayment = db.get(models.PersonalAdvanceRepayment, new_rid)
            assert new_repayment.advance_id == adid and new_repayment.amount_l1 == Decimal("50.00")
            new_move = _voucher(db, aid, "personal_advance_repay", new_rid)
            assert new_move.id != source_move.id
            assert _lines(db, new_move) == {"2241": Decimal(50), "1002": Decimal(-50)}
            new_tx = db.get(models.BankTransaction, new_repayment.bank_transaction_id)
            assert (new_tx.account_id, new_tx.bank_account_id, new_tx.amount_l1, new_tx.source_id) == (aid, bank, 50, new_rid)
            assert new_tx.id != tx.id
            actual_rows = db.query(models.PersonalAdvanceRepayment).filter_by(
                account_id=aid, advance_id=adid).all()
            assert {(row.id, row.amount_l1, row.is_reversed) for row in actual_rows} == {
                (rid, Decimal("50.00"), False), (new_rid, Decimal("50.00"), False)}
            allocations = db.query(models.PersonalAdvanceRepaymentAllocation).filter_by(
                account_id=aid, advance_id=adid, is_reversed=False).all()
            assert {(row.repayment_id, row.amount_l1) for row in allocations} == {
                (rid, Decimal("50.00")), (new_rid, Decimal("50.00"))}
            assert _lines(db, source_move) == {"2241": Decimal(50), "1002": Decimal(-50)}
            assert db.get(models.BankTransaction, tx.id).amount_l1 == Decimal("50.00")
            paid = db.get(models.PersonalAdvance, adid)
            assert (paid.paid_amount_l4, paid.repayment_status) == (Decimal("100.00"), "paid")
            assert db.get(models.BankAccount, bank).balance_l4 == Decimal("400.00")
            settled = _snapshot(db)
            repeated = client.post(url, headers=h, json=corrected)
            assert repeated.status_code == 200 and repeated.json()["entity_id"] == new_rid
            assert repeated.json()["changes"]["replayed"], repeated.text
            readback = _call("repay_personal_advance", {**corrected, "advance_id": adid, "dry_run": True})
            assert readback["status"] == "already_recorded" and readback["repayment_id"] == new_rid
            assert _snapshot(db) == settled
    finally:
        account_context.init_default_account()



def test_new_repayment_preview_only_reads_actual_remaining_then_receipt_replays(client, db, fresh_tables, monkeypatch):
    aid=get_account_id()
    bank=_bank(client,aid,opening=True)
    h,_,order,_,_,advance=_purchase(client,db,"private_advance")
    adid=advance.id
    assert order.account_id==aid
    auth=authenticated_test_headers(db=db,account_id=aid)
    monkeypatch.setenv("INVENTORY_MCP_ACCESS_TOKEN",auth["Authorization"].split(" ",1)[1])
    monkeypatch.delenv("MCP_ACCOUNT_ID",raising=False)
    from mcp_server import account_context
    account_context.init_default_account()
    try:
        discovered=_call("get_connection_context",{})
        book=next(row for row in discovered["accounts"] if row["id"]==aid)
        chosen=_call("set_current_account",{"account_id":aid,"instance_id":discovered["identity"]["instance_id"],"ledger_uid":book["ledger_uid"]})
        assert chosen["ok"]
        facts={"advance_id":adid,"amount":"50.00","repayment_date":"2026-06-05",
               "bank_account_id":bank,"request_id":_key("NEW-PA")}
        before=_snapshot(db)
        preview=_call("repay_personal_advance",{**facts,"dry_run":True})
        assert (preview["ok"],preview["dry_run"],preview["amount_with_tax"],preview["advance_id"],preview["bank_account_id"])==(True,True,50,adid,bank)
        assert preview.get("status")!="already_recorded" and _snapshot(db)==before
        posted=_call("repay_personal_advance",{**facts,"dry_run":False})
        assert posted["ok"] and posted["result"]["success"],posted
        result=posted["result"]; rid=result["entity_id"]
        db.expire_all()
        move=_voucher(db,aid,"personal_advance_repay",rid)
        assert _lines(db,move)=={"2241":Decimal(50),"1002":Decimal(-50)}
        paid=db.get(models.PersonalAdvance,adid)
        assert paid.paid_amount_l4==Decimal(50) and paid.repayment_status=="partial"
        tx=db.get(models.BankTransaction,result["data"]["repayment"]["bank_transaction_id"])
        assert tx.account_id==aid and tx.bank_account_id==bank and tx.amount_l1==50 and tx.source_id==rid
        assert db.get(models.BankAccount,bank).balance_l4==450
        steady=_snapshot(db)
        repeat=client.post(f"/api/personal-advances/{adid}/repay",headers=h,
                           json={key:value for key,value in facts.items() if key!="advance_id"})
        assert repeat.status_code==200 and repeat.json()["entity_id"]==rid and repeat.json()["changes"]["replayed"]
        assert _snapshot(db)==steady
    finally:
        account_context.init_default_account()
