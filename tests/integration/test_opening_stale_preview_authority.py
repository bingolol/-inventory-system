"""Real serial resolution of two already-issued previews of the same opening.

The interleaving models two authorized tabs: both obtained their previews
before either committed. No synthetic locks, direct SQL business writes,
or modified HTTP response bodies. The stale assertion is intentionally
expected to fail on the old server if it replaces the newly active opening.
"""
from decimal import Decimal

import pytest

from factories import api_create_bank_account
from models import OpeningBalance, StockMove
from tests.integration.test_ledger_identity import _physical_snapshot
from tests.integration.test_opening_correction_478 import (
    HEADERS,
    _bank_row,
    _ledger_net,
    _opening_payload,
    _post_opening,
    _preview,
)

pytestmark = pytest.mark.integration


def _correction(bank_id, bank):
    # No stock reversal/business in this probe; otherwise genuine downstream
    # inventory guards might independently reject the concurrent correction.
    return {**_opening_payload("2026-01-01", bank=bank, paid=bank),
            "bank_items": [{"bank_account_id": bank_id, "amount": bank}]}


def _confirmed_payload(body, review):
    assert review["account_id"] > 0 and review["ledger_uid"]
    assert review["expected_current_ids"]
    assert review["expected_preview_fingerprint"].startswith("auto:opening-preview:")
    return {**body, "force": True,
            "expected_current_ids": review["expected_current_ids"],
            "expected_preview_fingerprint": review["expected_preview_fingerprint"]}


def _snapshot(db):
    db.rollback()
    return _physical_snapshot(db.get_bind(), omit=("auth_audit_logs", "user_tokens"))


@pytest.mark.parametrize("bind_old_id", [False, True], ids=["legacy-stale-force", "explicit-stale-original"])
def test_prior_preview_cannot_reverse_a_new_active_opening(client, db, fresh_tables, bind_old_id):
    bank, _ = api_create_bank_account(client, HEADERS, name="双标签期初测试银行")
    seeded = _post_opening(client, {**_correction(bank, "100.00"), "force": False})
    assert seeded.status_code == 200, seeded.text
    old_id = seeded.json()["entity_id"]
    assert type(old_id) is int and old_id > 0 and seeded.json()["data"]["id"] == old_id
    newer = _correction(bank, "150.00")
    stale = _correction(bank, "200.00")

    before_previews = _snapshot(db)
    new_preview = _preview(client, newer)
    stale_preview = _preview(client, stale)
    for response, payload in ((new_preview, newer), (stale_preview, stale)):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["can_apply"] is True and body["requires_confirm"] is True
        assert body["action"] == "replace"
        assert body["date"] == payload["date"] == body["after"]["date"]
        assert [(row["id"], row["date"]) for row in body["existing_openings"]] == [(old_id, "2026-01-01")]
        assert Decimal(str(body["before"]["opening_bank_balance"])) == Decimal("100.00")
    assert _snapshot(db) == before_previews

    # Tab A completes a legitimate revision. Check the real wire field rather
    # than a compatibility fallback to data.id. Tab B still has the old preview.
    first_body = _confirmed_payload(newer, new_preview.json()["review"])
    first = _post_opening(client, first_body)
    assert first.status_code == 200, first.text
    new_id = first.json()["entity_id"]
    assert type(new_id) is int and new_id > 0 and new_id != old_id
    assert first.json()["data"]["id"] == new_id
    assert first.json()["data"]["existing_fact_readback"] is False
    readback = client.get(f"/api/opening-balances/{new_id}", headers=HEADERS)
    assert readback.status_code == 200, readback.text
    assert readback.json()["id"] == new_id
    assert Decimal(str(readback.json()["bank_balance"])) == Decimal("150.00")
    db.expire_all()
    assert db.get(OpeningBalance, old_id).is_reversed is True
    assert db.get(OpeningBalance, new_id).is_reversed is False
    assert Decimal(str(_bank_row(db, bank).balance_l4)) == _ledger_net(db, "1002") == Decimal("150.00")
    assert db.query(StockMove).filter_by(account_id=1).count() == 0
    assert _ledger_net(db, "1405") == Decimal("0.00")

    # First operation already succeeded. Its exact retry is a readback of
    # verified current facts, not another reversal or second new voucher.
    after_first = _snapshot(db)
    replay = _post_opening(client, first_body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["entity_id"] == new_id
    assert replay.json()["data"]["existing_fact_readback"] is True
    assert "未重复登记" in replay.json()["summary"]
    assert _snapshot(db) == after_first
    # Different alleged old review, same exact current facts: only an
    # existing-fact readback, never another write or a claimed old approval.
    same_facts = _post_opening(client, {**first_body,
        "expected_current_ids": [new_id], "expected_preview_fingerprint": "auto:opening-preview:" + "0" * 64})
    assert same_facts.status_code == 200, same_facts.text
    assert same_facts.json()["entity_id"] == new_id
    assert same_facts.json()["data"]["existing_fact_readback"] is True
    assert "不代表" in same_facts.json()["ai_hint"]
    assert _snapshot(db) == after_first

    # A freshly requested B preview would be legitimate against A1. This
    # proves that any rejection below is a stale-consent rejection, not an
    # unrelated bank, stock, period or accounting guard blocking all writes.
    fresh = _preview(client, stale)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["can_apply"] is True, fresh.text
    assert [row["id"] for row in fresh.json()["existing_openings"]] == [new_id]
    assert Decimal(str(fresh.json()["before"]["opening_bank_balance"])) == Decimal("150.00")
    assert _snapshot(db) == after_first

    withdrawn = {**stale, "force": True}
    if bind_old_id:
        withdrawn = _confirmed_payload(stale, stale_preview.json()["review"])
    rejected = _post_opening(client, withdrawn)
    active = client.get("/api/opening-balances", headers=HEADERS)
    assert active.status_code == 200, active.text
    # On the old implementation the assertion shows the real post-commit
    # response plus the now-active replacement (rather than just a status).
    assert rejected.status_code == 409, (rejected.text, active.json())
    assert rejected.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE"
    assert [row["id"] for row in active.json()] == [new_id]
    assert _snapshot(db) == after_first
    db.expire_all()
    assert db.get(OpeningBalance, new_id).is_reversed is False
    assert _ledger_net(db, "1002") == Decimal("150.00")
    assert _ledger_net(db, "1405") == Decimal("0.00")

    confirmed_fresh = _post_opening(client, _confirmed_payload(stale, fresh.json()["review"]))
    assert confirmed_fresh.status_code == 200, confirmed_fresh.text
    latest_id = confirmed_fresh.json()["entity_id"]
    assert latest_id not in {old_id, new_id}
    active = client.get("/api/opening-balances", headers=HEADERS).json()
    assert [row["id"] for row in active] == [latest_id]
    assert Decimal(str(_bank_row(db, bank).balance_l4)) == _ledger_net(db, "1002") == Decimal("200.00")


def test_same_id_after_real_bank_allocation_and_different_target_never_accept_old_review(client, db, fresh_tables):
    # Opening was truly pending before any bank existed.
    original = _post_opening(client, _opening_payload("2026-01-01", bank="100", paid="100", force=False))
    assert original.status_code == 200, original.text
    old_id = original.json()["entity_id"]
    assert original.json()["data"]["bank_allocation_status"] == "pending"
    a, _ = api_create_bank_account(client, HEADERS, name="原始期初甲")
    b, _ = api_create_bank_account(client, HEADERS, name="原始期初乙")
    target = {**_opening_payload("2026-02-01", bank="150", paid="150"),
              "bank_items": [{"bank_account_id": a, "amount": "60"}, {"bank_account_id": b, "amount": "90"}]}
    preview = _preview(client, target)
    assert preview.status_code == 200 and preview.json()["can_apply"] is True, preview.text
    proof = preview.json()["review"]
    assert proof["expected_current_ids"] == [old_id]
    before = _snapshot(db)
    # Same old version, but exact new date changed.
    bad = _post_opening(client, _confirmed_payload({**target, "date": "2026-02-02"}, proof))
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE", bad.text
    assert _snapshot(db) == before
    # Same old version and date, but target L1 composition changed with totals balanced.
    bad = _post_opening(client, _confirmed_payload({**target, "paid_in_capital": "140", "retained_earnings": "10"}, proof))
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE", bad.text
    assert _snapshot(db) == before

    bind = client.post(f"/api/opening-balances/{old_id}/bind-banks", headers=HEADERS, json={"bank_items": [
        {"bank_account_id": a, "amount": "40"}, {"bank_account_id": b, "amount": "60"}]})
    assert bind.status_code == 200, bind.text
    assert bind.json()["opening_id"] == old_id
    changed = _snapshot(db)
    updated_preview = _preview(client, target)
    assert updated_preview.status_code == 200 and updated_preview.json()["can_apply"] is True, updated_preview.text
    actual = updated_preview.json()["review"]
    assert actual["expected_current_ids"] == [old_id]
    assert actual["expected_preview_fingerprint"] != proof["expected_preview_fingerprint"]
    bad = _post_opening(client, _confirmed_payload(target, proof))
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE", bad.text
    assert _snapshot(db) == changed
    active = client.get(f"/api/opening-balances/{old_id}", headers=HEADERS).json()
    assert active["id"] == old_id and active["bank_allocation_status"] == "allocated"
    assert [(row["bank_account_id"], Decimal(row["amount"])) for row in active["bank_items"]] == [
        (a, Decimal("40")), (b, Decimal("60"))]
    assert _ledger_net(db, "1002") == Decimal("100")

    valid = _post_opening(client, _confirmed_payload(target, actual))
    assert valid.status_code == 200, valid.text
    assert valid.json()["entity_id"] != old_id
    assert _ledger_net(db, "1002") == Decimal("150")


def test_other_ledger_preview_cannot_authorize_current_ledger_correction(client, db, fresh_tables):
    from tests.integration.test_ledger_identity import _new, _scoped

    first = _post_opening(client, _opening_payload("2026-01-01", bank="100", paid="100", force=False))
    assert first.status_code == 200, first.text
    ident = first.json()["entity_id"]
    other = _new(client, "旧预演异账正反")
    created = _scoped(client, "POST", "/api/opening-balances", other, json={
        **_opening_payload("2026-01-01", bank="100", paid="100"), "force": False})
    assert created.status_code == 200, created.text
    target = _opening_payload("2026-02-01", bank="200", paid="200")
    foreign = _scoped(client, "POST", "/api/opening-balances/preview", other, json=target)
    own = _preview(client, target)
    assert foreign.status_code == own.status_code == 200
    fr, ar = foreign.json()["review"], own.json()["review"]
    assert foreign.json()["can_apply"] is own.json()["can_apply"] is True
    assert fr["ledger_uid"] != ar["ledger_uid"]
    assert fr["expected_preview_fingerprint"] != ar["expected_preview_fingerprint"]
    before = _snapshot(db)
    # Deliberately use the actual current ID but another real ledger's proof.
    wrong = {**_confirmed_payload(target, fr), "expected_current_ids": [ident]}
    refused = _post_opening(client, wrong)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "OPENING_BALANCE_PREVIEW_STALE", refused.text
    assert _snapshot(db) == before
    active = _post_opening(client, _confirmed_payload(target, ar))
    assert active.status_code == 200, active.text
    assert active.json()["entity_id"] != ident
