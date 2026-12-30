"""Actual fixed-asset disposal uses the verified original depreciation/journal chain."""
from decimal import Decimal

import pytest

from account_codes import ACCUMULATED_DEPRECIATION, FIXED_ASSETS
from helpers import get_account_id, headers, get_entity_id
from models import FixedAsset, FixedAssetDepreciation
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

pytestmark = pytest.mark.integration


def _seed(client):
    aid = get_account_id()
    created = client.post("/api/fixed-assets", headers=headers(aid), json={
        "asset_code":"SYNTH-SOURCE-DISPOSAL","name":"合成处置设备",
        "category":"电子设备","original_value":"1200","salvage_rate":"0",
        "useful_life":12,"depreciation_method":"年限平均法","start_date":"2026-04-01",
        "status":"在用","accumulated_depreciation":0,"tax_rate":"0",
        "payment_method":"company",
    })
    assert created.status_code == 200, created.text
    identity = get_entity_id(created.json())
    dep = client.post(f"/api/fixed-assets/{identity}/depreciate?period=2026-05", headers=headers(aid))
    assert dep.status_code == 200, dep.text
    return aid, identity


def _dispose(client, aid, identity, day):
    return client.post(f"/api/fixed-assets/{identity}/dispose", headers=headers(aid),
        params={"disposal_date":day,"disposal_price":"0"})


def test_disposal_uses_actual_depreciation_record_and_original_journal(client, db):
    aid, identity = _seed(client)
    dep = db.query(FixedAssetDepreciation).filter_by(account_id=aid,asset_id=identity).one()
    assert (dep.amount_l2, dep.accumulated_before_l2, dep.accumulated_after_l2) == (100,0,100)
    original = db.query(AccountMove).filter_by(source_type="fixed_asset_depreciation",source_id=dep.id,state="posted").one()
    before = db.query(AccountMove).count()
    wrong_day = _dispose(client, aid, identity, "2026-04-30")
    assert wrong_day.status_code in (409,422), wrong_day.text
    db.expire_all()
    assert db.get(FixedAsset,identity).status == "在用"
    assert db.query(AccountMove).count() == before
    posted = _dispose(client, aid, identity, "2026-06-15")
    assert posted.status_code == 200, posted.text
    db.expire_all()
    assert db.get(FixedAsset,identity).status == "报废"
    assert db.query(AccountMove).count() == before + 1
    assert db.get(AccountMove,original.id).state == "posted"
    move = db.query(AccountMove).filter_by(source_type="fixed_asset_disposal",source_id=identity,state="posted").one()
    lines = db.query(AccountMoveLine,LedgerAccount).join(LedgerAccount,
        AccountMoveLine.ledger_account_id==LedgerAccount.id).filter(AccountMoveLine.move_id==move.id).all()
    amounts = {account.code:line.debit_l2-line.credit_l2 for line,account in lines}
    assert amounts[ACCUMULATED_DEPRECIATION] == Decimal("100")
    assert amounts[FIXED_ASSETS] == Decimal("-1200")
    assert sum(amounts.values()) == 0
