"""Candidate integration: a designated but nonexistent bank must fail without any accounting write."""
import asyncio

import models
from helpers import get_account_id, make_headers
from tests.integration.test_personal_advance_bank_only_wave3 import _same, _seed_banks, _ADVANCE, _BASE
from tests.integration.audit_transport_context import fresh


def test_missing_positive_bank_is_not_a_cash_or_default_bank_repayment(client, db, fresh_tables, tmp_path):
    account_id = get_account_id()
    _seed_banks(db, account_id)
    headers = make_headers(account_id=account_id)
    nonexistent = max(row.id for row in db.query(models.BankAccount).all()) + 10000
    assert db.get(models.BankAccount, nonexistent) is None

    async def verify():
        async with fresh(db, tmp_path) as call:
            advance = (await call("create_personal_advance", _ADVANCE))["result"]["data"]["id"]
            before = _same(db)
            facts = {**_BASE, "request_id": "fictional-missing-bank-ref",
                     "bank_account_id": nonexistent}
            for dry in (True, False):
                response = await call("repay_personal_advance", dict(facts, advance_id=advance, dry_run=dry))
                error = response["error"]
                assert not response["ok"] and error["code"] == "BANK_ACCOUNT_NOT_FOUND"
                assert error["data"]["bank_account_id"] == nonexistent and "本次未记账" in error["message"]
                assert _same(db) == before
            rejected = client.post(f"/api/personal-advances/{advance}/repay", headers=headers, json=facts)
            assert rejected.status_code == 404 and "本次未记账" in rejected.text
            assert _same(db) == before
            print("B11 joint: selected positive bank id does not exist; true stdio preview/action and HTTP reject at 0 writes.")
    asyncio.run(verify())
