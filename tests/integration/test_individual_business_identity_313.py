"""#313 个体工商户账本：身份与核算模式配置。

个体户建账时显式登记增值税身份、经营所得征收方式与申报周期；不缴企业所得税，
与个人流水账共用 personal 所得税口径。缺值不猜（不按进货有无发票推断核定/查账）。
"""
import uuid
from datetime import date

import pytest

import models
from enums import IncomeTaxMethod, TaxpayerType, VatFilingCycle
from errors import BusinessError, ErrorCode
from policy.entity_profile import build_profile
from schemas.account import AccountCreate, AccountUpdate
from tests.helpers import headers

REF_DATE = date(2026, 9, 30)


def _code(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _create_individual(client, **overrides):
    payload = {
        "name": "虚构个体户账本",
        "type": "individual_business",
        "code": _code("IND313"),
        "taxpayer_type": "small_scale",
        "income_tax_method": IncomeTaxMethod.DEEMED,
        "vat_filing_cycle": VatFilingCycle.QUARTERLY,
        "urban_tax_rate_tier": "county",
    }
    payload.update(overrides)
    return payload, client.post("/api/accounts", json=payload, headers=headers())


class TestIndividualBusinessCreation:
    def test_created_account_reads_back_through_accounts_api(self, client):
        payload, created = _create_individual(client)
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["type"] == "individual_business"
        assert body["taxpayer_type"] == "small_scale"
        assert body["income_tax_method"] == "deemed"
        assert body["vat_filing_cycle"] == "quarterly"
        assert body["urban_tax_rate_tier"] == "county"

        listed = client.get("/api/accounts", headers=headers())
        assert listed.status_code == 200, listed.text
        row = next(item for item in listed.json() if item["code"] == payload["code"])
        assert row["type"] == "individual_business"
        assert row["income_tax_method"] == "deemed"
        assert row["vat_filing_cycle"] == "quarterly"

    def test_missing_income_tax_method_stays_explicitly_undecided(self, client, db):
        """不填征收方式落「未定」，不按缺值推断核定或查账。"""
        payload, created = _create_individual(client, income_tax_method=None)
        assert created.status_code == 200, created.text
        assert created.json()["income_tax_method"] == "unset"
        db.expire_all()
        account = db.query(models.Account).filter_by(code=payload["code"]).one()
        assert account.income_tax_method_l3 == IncomeTaxMethod.UNSET
        assert account.vat_filing_cycle_l3 == VatFilingCycle.QUARTERLY

    def test_missing_vat_filing_cycle_is_rejected(self, client, db):
        payload, created = _create_individual(client, vat_filing_cycle=None)
        assert created.status_code == 422, created.text
        error = created.json()["error"]
        assert error["code"] == "VALIDATION_ERROR"
        assert "增值税申报周期" in error["message"]
        db.expire_all()
        assert db.query(models.Account).filter_by(code=payload["code"]).first() is None

    @pytest.mark.parametrize("field, value", [
        ("income_tax_method", "estimated"),
        ("vat_filing_cycle", "weekly"),
        ("type", "sole_proprietor"),
    ])
    def test_illegal_enum_values_are_rejected(self, client, field, value):
        _, created = _create_individual(client, **{field: value})
        assert created.status_code == 422, created.text
        assert created.json()["error"]["code"] == "VALIDATION_ERROR"

    def test_individual_config_is_refused_on_non_individual_accounts(self, client):
        """公司/个人账本不写个体户专属配置：传了就拒，不静默丢弃。"""
        response = client.post("/api/accounts", json={
            "name": "虚构公司账本", "type": "company", "code": _code("COMP313"),
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city",
            "vat_filing_cycle": VatFilingCycle.MONTHLY}, headers=headers())
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"

    def test_update_individual_config_on_individual_account(self, client, db):
        payload, created = _create_individual(client)
        assert created.status_code == 200, created.text
        account_id = created.json()["id"]

        updated = client.put(f"/api/accounts/{account_id}", json={
            "name": payload["name"], "income_tax_method": IncomeTaxMethod.AUDIT,
            "vat_filing_cycle": VatFilingCycle.MONTHLY}, headers=headers())
        assert updated.status_code == 200, updated.text
        assert updated.json()["income_tax_method"] == "audit"
        assert updated.json()["vat_filing_cycle"] == "monthly"

    def test_update_individual_config_on_company_account_is_rejected(self, client):
        created = client.post("/api/accounts", json={
            "name": "虚构公司账本", "type": "company", "code": _code("COMP313B"),
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"},
            headers=headers())
        assert created.status_code == 200, created.text
        response = client.put(f"/api/accounts/{created.json()['id']}", json={
            "name": "虚构公司账本", "income_tax_method": IncomeTaxMethod.DEEMED},
            headers=headers())
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


class TestEntityProfileForIndividualBusiness:
    def _account(self, db, account_type: str) -> models.Account:
        account = models.Account(
            name="虚构主体画像账本", code=_code("PROFILE313"), type=account_type,
            taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3="county",
            surcharge_halved_l3=False,
        )
        db.add(account)
        db.flush()
        return account

    def test_individual_business_does_not_pay_corporate_income_tax(self, db):
        account = self._account(db, "individual_business")
        profile = build_profile(account, REF_DATE)
        assert profile.income_type == "personal"
        assert profile.vat_type == "small_scale"
        assert profile.urban_tax_rate_tier == "county"

    @pytest.mark.parametrize("account_type, expected_income_type", [
        pytest.param("personal", "personal", id="personal-保持自身语义"),
        pytest.param("company", "small_micro", id="company-映射不变"),
    ])
    def test_income_type_mapping_by_account_type(self, db, account_type,
                                                 expected_income_type):
        """账本类型决定 income_type：个人账本仍走个人口径，公司账本仍是小微。"""
        account = self._account(db, account_type)
        assert build_profile(account, REF_DATE).income_type == expected_income_type


class TestNonIndividualAccountsUnchanged:
    @pytest.mark.parametrize("account_type, code_prefix, name", [
        pytest.param("company", "COMP313C", "虚构公司账本", id="公司账本"),
        pytest.param("personal", "PERS313", "虚构个人账本", id="个人账本"),
    ])
    def test_non_individual_account_has_no_individual_config(
            self, client, account_type, code_prefix, name):
        """非个体户账本不写个体户配置：income_tax_method 与 vat_filing_cycle 都为空。

        两类账本走同一建账入口，只换 type；合并后两类都钉住
        「个体户专属字段不被写入」这条，比原来各自只钉一半更完整。
        """
        code = _code(code_prefix)
        created = client.post("/api/accounts", json={
            "name": name, "type": account_type, "code": code,
            "taxpayer_type": "small_scale", "urban_tax_rate_tier": "city"},
            headers=headers())
        assert created.status_code == 200, created.text
        body = created.json()
        assert body["type"] == account_type, body
        assert body["income_tax_method"] is None, body
        assert body["vat_filing_cycle"] is None, body

    def test_schema_allows_audit_and_undecided_methods(self):
        base = dict(name="虚构个体户", type="individual_business",
                    taxpayer_type="general", urban_tax_rate_tier="other",
                    vat_filing_cycle=VatFilingCycle.MONTHLY)
        assert AccountCreate(**base, income_tax_method=IncomeTaxMethod.AUDIT).income_tax_method == "audit"
        assert AccountCreate(**base, income_tax_method=IncomeTaxMethod.UNSET).income_tax_method == "unset"
        # 更新时留空表示「不修改」，不是把值清空
        assert AccountUpdate(name="虚构个体户").income_tax_method is None


def test_service_rejects_unknown_income_tax_method(db):
    """服务层同一入口也校验：直接调服务不能写入清单外的征收方式。"""
    from crud.base import create_account
    from services.accounts import update_account_profile

    account = create_account(db, "虚构个体户", code=_code("SVC313"), type="individual_business",
                             taxpayer_type=TaxpayerType.SMALL_SCALE, urban_tax_rate_tier="county",
                             income_tax_method=IncomeTaxMethod.DEEMED,
                             vat_filing_cycle=VatFilingCycle.QUARTERLY)
    with pytest.raises(BusinessError) as failure:
        update_account_profile(db, account.id, account.name, income_tax_method="estimated",
                               operator="fixture-tax-profile")
    assert failure.value.code is ErrorCode.VALIDATION_ERROR
    assert account.income_tax_method_l3 == IncomeTaxMethod.DEEMED
