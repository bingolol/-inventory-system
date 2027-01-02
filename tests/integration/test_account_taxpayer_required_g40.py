"""建账实际入口必须收到纳税身份，不替调用者猜测。"""
from uuid import uuid4

import pytest

import models
from crud.base import create_account
from enums import ACCOUNT_SETUP_TAXPAYER_TYPES, TaxpayerType, UrbanTaxRateTier
from errors import BusinessError, ErrorCode
from helpers import get_account_id, make_headers


def _snapshot(db):
    """历史身份与账本的实际持久行，不只比总数。"""
    return {
        model.__tablename__: db.execute(model.__table__.select().order_by(model.id)).all()
        for model in (models.Account, models.TaxpayerTypeHistory)
    }


@pytest.mark.integration
def test_lower_account_creation_cannot_infer_missing_taxpayer_identity(db, fresh_tables):
    before = _snapshot(db)
    with pytest.raises(TypeError, match="taxpayer_type"):
        actual = create_account(db, "合成建账缺少身份", type="company", code="g40-missing-identity",
                                urban_tax_rate_tier=UrbanTaxRateTier.CITY)
        histories = db.query(models.TaxpayerTypeHistory).filter_by(account_id=actual.id).all()
        pytest.fail(f"遗漏身份却立账：{actual.taxpayer_type_l3!r}，"
                    f"已落历史 {[(row.taxpayer_type_l3, row.confirmation_status) for row in histories]!r}")
    assert _snapshot(db) == before


@pytest.mark.integration
def test_explicit_taxpayer_values_and_http_creation_use_the_same_authority(client, db, fresh_tables):
    before = _snapshot(db)
    for invalid in (None, "", "not-an-identity"):
        with pytest.raises(BusinessError) as rejected:
            create_account(db, "合成非法身份", type="company", code="g40-invalid-identity",
                           urban_tax_rate_tier=UrbanTaxRateTier.CITY, taxpayer_type=invalid)
        assert rejected.value.code is ErrorCode.VALIDATION_ERROR
        assert _snapshot(db) == before

    h = make_headers("user", account_id=get_account_id())
    body = {
        "name": "合成HTTP账户", "type": "company", "code": f"g40-http-{uuid4().hex[:8]}",
        "urban_tax_rate_tier": UrbanTaxRateTier.CITY,
    }
    # Missing and invalid are not defaulted by the public entry either.
    for invalid_payload in (body, {**body, "taxpayer_type": "not-an-identity"}):
        rejected = client.post("/api/accounts", headers=h, json=invalid_payload)
        assert rejected.status_code == 422, rejected.text
        db.expire_all()
        assert _snapshot(db) == before

    assert TaxpayerType.GENERAL in ACCOUNT_SETUP_TAXPAYER_TYPES
    assert TaxpayerType.SMALL_SCALE in ACCOUNT_SETUP_TAXPAYER_TYPES
    direct = create_account(db, "合成明确小规模", type="company", code="g40-explicit-small",
                            taxpayer_type=TaxpayerType.SMALL_SCALE,
                            urban_tax_rate_tier=UrbanTaxRateTier.CITY)
    history = db.query(models.TaxpayerTypeHistory).filter_by(account_id=direct.id).one()
    assert direct.taxpayer_type_l3 == history.taxpayer_type_l3 == TaxpayerType.SMALL_SCALE
    assert history.is_initial and history.confirmation_status == "confirmed"
    # Direct fixtures roll back before the real transaction to avoid the test SQLite lock.
    db.rollback()
    created = client.post("/api/accounts", headers=h, json={**body, "taxpayer_type": TaxpayerType.GENERAL})
    assert created.status_code == 200, created.text
    db.expire_all()
    account = db.get(models.Account, created.json()["id"])
    history = db.query(models.TaxpayerTypeHistory).filter_by(account_id=account.id).one()
    assert account.taxpayer_type_l3 == history.taxpayer_type_l3 == TaxpayerType.GENERAL
    assert history.is_initial and history.confirmation_status == "confirmed"


@pytest.mark.integration
def test_account_kind_cannot_be_inferred_or_unknown_in_actual_creation(client, db, fresh_tables):
    facts = {
        "name": "合成明确账套类型", "code": f"g40-kind-{uuid4().hex[:8]}",
        "taxpayer_type": TaxpayerType.SMALL_SCALE, "urban_tax_rate_tier": UrbanTaxRateTier.CITY,
    }
    before = _snapshot(db)
    with pytest.raises(TypeError, match="type"):
        create_account(db, **facts)
    assert _snapshot(db) == before
    for invalid in (None, "", "not-an-account-kind"):
        with pytest.raises(BusinessError) as failure:
            create_account(db, **facts, type=invalid)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert failure.value.data["field"] == "type"
        assert _snapshot(db) == before

    h = make_headers("user", account_id=get_account_id())
    db.rollback()
    for invalid_payload in (facts, {**facts, "type": "not-an-account-kind"}):
        rejected = client.post("/api/accounts", headers=h, json=invalid_payload)
        assert rejected.status_code == 422, rejected.text
        db.expire_all()
        assert _snapshot(db) == before

    from test_support.auth import TEST_ADMIN_USERNAME
    created = client.post("/api/accounts", headers=h, json={**facts, "type": "company"})
    assert created.status_code == 200, created.text
    db.expire_all()
    account_id = created.json()["id"]
    account = db.get(models.Account, account_id)
    assert account.type == "company"
    history = db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).one()
    assert history.taxpayer_type_l3 == TaxpayerType.SMALL_SCALE
    assert history.is_initial and history.confirmation_status == "confirmed"
    log = db.query(models.OperationLog).filter_by(
        account_id=account_id, entity_type="account", entity_id=account_id, operation="create",
    ).one()
    assert log.operator == TEST_ADMIN_USERNAME
