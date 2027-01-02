"""Public HTTP bank source facts and contention regressions; owned synthetic workspace."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from tests.integration.test_bank_source_period_boundaries import account, call, post, reverse, seed, flows


def _raw(client, aid, bank, direction, key):
    return call(client, "POST", "/bank-transactions", aid, json={
        "bank_account_id": bank, "transaction_type": direction, "amount": "30",
        "transaction_date": "2026-08-06", "client_request_id_l1": key,
        "description": "合成来源验收",
    })


def _list(client, aid, bank):
    return {row["id"]: row["source_authority"] for row in
            call(client, "GET", "/bank-transactions", aid, params={"bank_account_id": bank})["items"]}


def test_authority_raw_recognized_reversed_and_account_scope(client, db):
    aid = account(client, "T3-SRC", "company")
    bank, _, _, receipt = seed(client, aid)
    receipt_tx = next(x for x in flows(db, aid, bank) if x.source_type == "receipt")
    linked = _list(client, aid, bank)[receipt_tx.id]
    assert linked["status"] == "linked_document"
    assert {"entity_type": "receipt", "entity_id": receipt} in linked["source_refs"]
    assert not linked["actions"]["reverse"]["allowed"]
    assert reverse(client, aid, f"/bank-transactions/{receipt_tx.id}").status_code == 409

    raw = _raw(client, aid, bank, "inflow", "t3-source-1")
    tid = raw["id"]
    assert raw["source_authority"]["status"] == "unclaimed"
    assert raw["source_authority"]["actions"]["recognize_interest"]["allowed"]
    assert not raw["source_authority"]["actions"]["recognize_fee"]["allowed"]
    first = post(client, aid, f"/bank-transactions/{tid}/recognize", entry_type="interest_income")
    assert first.status_code == 200, first.text
    recognized = _list(client, aid, bank)[tid]
    assert recognized["status"] == "bank_entry"
    assert recognized["voucher_id"] == first.json()["data"]["move_id"]
    assert recognized["actions"]["reverse"]["allowed"]
    assert not recognized["actions"]["recognize_interest"]["allowed"]
    assert reverse(client, aid, f"/bank-transactions/{tid}").status_code == 200
    after = _list(client, aid, bank)
    assert after[tid]["status"] == "reversed"
    mirror = after[tid]["reversal_transaction_id"]
    assert after[mirror]["status"] == "reversal"
    assert after[mirror]["original_transaction_id"] == tid
    assert all(not action["allowed"] for action in after[mirror]["actions"].values())
    assert reverse(client, aid, f"/bank-transactions/{mirror}").status_code == 409
    assert reverse(client, aid, f"/bank-transactions/{tid}").status_code == 200
    assert _list(client, aid, bank) == after
    other = account(client, "T3-OTHER", "company")
    assert _list(client, other, bank) == {}


def test_concurrent_claims_are_mutually_exclusive(client, db):
    aid = account(client, "T3-RACE", "company")
    bank, _, _, _ = seed(client, aid)
    tid = _raw(client, aid, bank, "outflow", "t3-race-1")["id"]
    start = Barrier(2)

    def claim(kind):
        start.wait(timeout=5)
        if kind == "fee":
            return post(client, aid, f"/bank-transactions/{tid}/recognize", entry_type="bank_fee")
        return post(client, aid, "/personal-advances/repayments/unallocated",
                    bank_transaction_id=tid, description="合成竞争认领")

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(claim, ("fee", "repayment")))
    assert sorted(x.status_code for x in outcomes) == [200, 409], [x.text for x in outcomes]
    final = _list(client, aid, bank)[tid]
    assert final["status"] == ("bank_entry" if outcomes[0].status_code == 200 else "unallocated_repayment")
    assert not final["actions"]["recognize_fee"]["allowed"]
    assert not final["actions"]["create_unallocated_repayment"]["allowed"]
    import models
    from models_finance import AccountMove
    from services.accounting_periods import get_ledger
    db.expire_all()
    ledger = get_ledger(db, aid)
    repayment_count = db.query(models.PersonalAdvanceRepayment).filter_by(
        account_id=aid, bank_transaction_id=tid, is_reversed=False).count()
    fee_count = db.query(AccountMove).filter_by(
        ledger_id=ledger.id, source_type="bank_entry", source_id=tid, is_reversal=False).count()
    assert repayment_count + fee_count == 1


def test_real_stdio_authority_matches_http(client, db, tmp_path):
    import asyncio
    from helpers import get_account_id
    from tests.integration.test_mcp_bank_recurring_qualification import _bank_id, _fund_bank
    from tests.integration.test_mcp_bank_recognition_context import bank_session

    bank = _bank_id(client)
    _fund_bank(client, "100", bank)
    aid = get_account_id()
    tid = _raw(client, aid, bank, "outflow", "t3-stdio-1")["id"]
    other = account(client, "T3-STDIO-OTHER", "company")
    assert _list(client, other, bank) == {}

    async def scenario():
        async with bank_session(db, tmp_path) as invoke:
            reply = await invoke("list_bank_transactions", bank_account_id=bank)
            before = next(row["source_authority"] for row in reply["bank_transactions"] if row["id"] == tid)
            assert before == _list(client, aid, bank)[tid]
            assert before["actions"]["recognize_fee"]["allowed"]
            response = post(client, aid, f"/bank-transactions/{tid}/recognize", entry_type="bank_fee")
            assert response.status_code == 200, response.text
            reply = await invoke("list_bank_transactions", bank_account_id=bank)
            after = next(row["source_authority"] for row in reply["bank_transactions"] if row["id"] == tid)
            assert after == _list(client, aid, bank)[tid] and after["status"] == "bank_entry"
            from tests.integration.test_mcp_bank_recognition_context import snapshot
            steady = snapshot(db)
            context = await invoke("get_connection_context")
            books = {book["id"]: book for book in context["accounts"]}
            instance = context["identity"]["instance_id"]
            selected = await invoke("set_current_account", account_id=other,
                                    instance_id=instance, ledger_uid=books[other]["ledger_uid"])
            assert selected["current_account"]["id"] == other, selected
            foreign = await invoke("list_bank_transactions", bank_account_id=bank)
            assert foreign["bank_transactions"] == []
            assert snapshot(db) == steady
            selected = await invoke("set_current_account", account_id=aid,
                                    instance_id=instance, ledger_uid=books[aid]["ledger_uid"])
            assert selected["current_account"]["id"] == aid
            restored = await invoke("list_bank_transactions", bank_account_id=bank)
            assert next(row["source_authority"] for row in restored["bank_transactions"]
                        if row["id"] == tid) == after
            assert snapshot(db) == steady

    asyncio.run(scenario())


def test_legacy_unknown_or_conflict_is_never_a_free_claim(client, db):
    """Only the historic fixture setup bypasses dispatch; no trigger is disabled."""
    from datetime import datetime
    from decimal import Decimal
    from engine_bank import BankEngine
    from enums import FlowBusinessKind
    from finance_integration import post_bank_fee_journal
    from tests.integration.test_bank_source_period_boundaries import snapshot
    import models

    aid = account(client, "T3-OLD", "company")
    bank, _, _, receipt_id = seed(client, aid)
    linked = next(x for x in flows(db, aid, bank) if x.source_type == "receipt")
    lid = linked.id
    # Historic receipt plus second financial claim recorded against the same bank fact.
    post_bank_fee_journal(db, aid, Decimal("200"), "in", "2026-08-03", "bank_entry", lid)
    # Historic source reference that never resolves to a real same-account document.
    dangling = BankEngine(db, aid).record_transaction(
        bank_account_id=bank, transaction_type="outflow", amount=Decimal("30"),
        transaction_date=datetime(2026, 8, 6), source_type="receipt", source_id=999999,
        business_kind=FlowBusinessKind.PAYMENT_RECEIPT, description="合成失联历史来源")
    uid = dangling.id
    db.commit()
    original = _list(client, aid, bank)
    assert original[lid]["status"] == "conflict"
    assert {"entity_type": "receipt", "entity_id": receipt_id} in original[lid]["source_refs"]
    assert original[uid]["status"] == "unknown"
    for tid in (lid, uid):
        assert not any(action["allowed"] for action in original[tid]["actions"].values())
    before = snapshot(client, db, aid, bank)
    for tid, entry in ((lid, "interest_income"), (uid, "bank_fee")):
        response = post(client, aid, f"/bank-transactions/{tid}/recognize", entry_type=entry)
        assert response.status_code == 409, response.text
        assert reverse(client, aid, f"/bank-transactions/{tid}").status_code == 409
        assert snapshot(client, db, aid, bank) == before
    repayment = post(client, aid, "/personal-advances/repayments/unallocated",
                     bank_transaction_id=uid, description="合成失联来源")
    assert repayment.status_code == 409, repayment.text
    assert db.query(models.PersonalAdvanceRepayment).filter_by(account_id=aid, bank_transaction_id=uid).count() == 0
    assert snapshot(client, db, aid, bank) == before
    assert _list(client, aid, bank) == original
