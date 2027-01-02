"""增值税业务信息表 — 采集、枚举校验、无默认值（#391）

核心纪律：**未采集就是未采集，不给默认值。**
默认「非汇总纳税」「内销业务」会让缺口看起来像已确认的事实
（单一真相源原则 §2.9、G-40）。

运行：pytest tests/integration/test_vat_business_info_391.py -v
"""

import pytest

import enums
import models_finance
from helpers import make_headers

HEADERS = make_headers("user")


class TestBusinessInfoCollection:
    def test_未采集时返回空而不是默认值(self, client, db):
        """没录过就是 None + 未采集清单，不能返回「非汇总纳税」。"""
        resp = client.get("/api/tax/business-info", params={"period": "2027-Q1"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["data"] is None, "未采集必须返回 None"
        assert "consolidation" in body["missing_fields"]
        assert "business_types" in body["missing_fields"]
        assert "未采集不等于" in body["note"]

    def test_录入后能读回(self, client, db):
        payload = {
            "filing_item": enums.VAT_INFO_FILING_ITEM_VAT,
            "filing_frequency": enums.VAT_INFO_FILING_FREQUENCY_PERIODIC,
            "declaration_type": enums.VAT_INFO_DECLARATION_TYPE_NORMAL,
            "consolidation": enums.VAT_INFO_CONSOLIDATION_NONE,
            "business_types": [enums.VAT_INFO_BUSINESS_DOMESTIC],
            "policy_types": [enums.VAT_INFO_POLICY_EXEMPT],
        }
        resp = client.put("/api/tax/business-info", params={"period": "2027-Q1"},
                          json=payload, headers=HEADERS)
        assert resp.status_code == 200, resp.text

        read = client.get("/api/tax/business-info", params={"period": "2027-Q1"},
                          headers=HEADERS)
        data = read.json()["data"]
        assert data["filing_item"] == enums.VAT_INFO_FILING_ITEM_VAT
        assert data["consolidation"] == enums.VAT_INFO_CONSOLIDATION_NONE
        assert data["business_types"] == [enums.VAT_INFO_BUSINESS_DOMESTIC]
        assert data["taxpayer_qualification"] is None, "未传的字段必须保持未采集"

    def test_部分录入不覆盖未传字段(self, client, db):
        """只传 consolidation 时，之前录的 policy_types 不能被清空。"""
        client.put("/api/tax/business-info", params={"period": "2027-Q2"},
                   json={"policy_types": [enums.VAT_INFO_POLICY_DEDUCTION]},
                   headers=HEADERS)
        client.put("/api/tax/business-info", params={"period": "2027-Q2"},
                   json={"consolidation": enums.VAT_INFO_CONSOLIDATION_NONE},
                   headers=HEADERS)

        data = client.get("/api/tax/business-info", params={"period": "2027-Q2"},
                          headers=HEADERS).json()["data"]
        assert data["consolidation"] == enums.VAT_INFO_CONSOLIDATION_NONE
        assert data["policy_types"] == [enums.VAT_INFO_POLICY_DEDUCTION], (
            "未传的字段必须保持原值，不能被覆盖成默认"
        )

    def test_人工录入资格标来源manual(self, client, db):
        resp = client.put("/api/tax/business-info", params={"period": "2027-Q3"},
                          json={"taxpayer_qualification": "small_scale"},
                          headers=HEADERS)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["taxpayer_qualification_source"] == "manual"


class TestEnumValidation:
    @pytest.mark.parametrize("field,illegal", [
        ("filing_item", "not_a_real_value"),
        ("consolidation", "随便写的"),
        ("declaration_type", "unknown_type"),
    ])
    def test_标量字段非法值被拒(self, client, db, field, illegal):
        resp = client.put("/api/tax/business-info", params={"period": "2027-Q4"},
                          json={field: illegal}, headers=HEADERS)
        # VALIDATION_ERROR 在本仓映射 422（见 errors.ERROR_STATUS_MAP）
        assert resp.status_code == 422, resp.text
        assert "非法" in resp.text

    def test_数组字段含非法值被拒(self, client, db):
        resp = client.put("/api/tax/business-info", params={"period": "2027-Q4"},
                          json={"business_types": ["domestic", "fake_type"]},
                          headers=HEADERS)
        assert resp.status_code == 422, resp.text

    def test_数组字段必须是数组(self, client, db):
        resp = client.put("/api/tax/business-info", params={"period": "2027-Q4"},
                          json={"business_types": "domestic"}, headers=HEADERS)
        assert resp.status_code == 422, resp.text
        assert "数组" in resp.text

    def test_合法值来自enums(self):
        """取值清单必须来自 enums.py，前端只接 /api/enums。"""
        assert len(enums.VAT_INFO_BUSINESS_TYPE_VALUES) == 12
        assert len(enums.VAT_INFO_SPECIAL_TAXPAYER_VALUES) == 12
        assert len(enums.VAT_INFO_DECLARATION_TYPE_VALUES) == 8
        assert len(enums.VAT_INFO_POLICY_TYPE_VALUES) == 6
        # ALL_ENUMS 下发：7 组都在
        for key in ("vat_info_filing_item", "vat_info_filing_frequency",
                    "vat_info_declaration_type", "vat_info_consolidation",
                    "vat_info_business_type", "vat_info_special_taxpayer",
                    "vat_info_policy_type"):
            assert key in enums.ALL_ENUMS
            assert key in enums.ENUM_LABELS
            assert len(enums.ENUM_LABELS[key]) == len(enums.ALL_ENUMS[key])


class TestQualificationDerivation:
    def test_身份历史可推导时标来源(self, client, db):
        """从 TaxpayerTypeHistory 推导，来源标 derived:taxpayer_type_history。"""
        resp = client.get("/api/tax/business-info/derive-qualification",
                          params={"period": "2027-Q1"}, headers=HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if body["data"] is not None:
            assert body["data"]["source"] == "derived:taxpayer_type_history"
            assert body["data"]["value"] in ("small_scale", "general")
        else:
            # 查不到就必须明确说不猜，不能返回当前快照
            assert "不猜测" in body["note"]


class TestNoDefaultsInModel:
    def test_模型列没有默认值(self):
        """业务信息表所有标签列必须可空且无默认——默认值等于替用户猜事实。"""
        cols = models_finance.VatBusinessInfo.__table__.columns
        tag_columns = [
            "filing_item", "filing_frequency", "declaration_type", "consolidation",
            "taxpayer_qualification", "business_types", "special_taxpayer_types",
            "policy_types",
        ]
        for name in tag_columns:
            col = cols[name]
            assert col.nullable is True, f"{name} 必须可空（未采集是合法状态）"
            assert col.default is None, f"{name} 不得有默认值"


def test_business_info_preserves_exact_fields_and_audits_actual_actor(client, db):
    from models import OperationLog
    from test_support.auth import TEST_ADMIN_USERNAME
    from tests.integration.test_red_invoice_lines import _business_rows

    params = {"period": "2027-Q1"}
    first = client.put("/api/tax/business-info", params=params, headers=HEADERS, json={
        "policy_types": [enums.VAT_INFO_POLICY_EXEMPT],
        "taxpayer_qualification": "small_scale",
        "taxpayer_qualification_effective_from": "2027-01-01",
        "notes": "合成原始记录",
    })
    assert first.status_code == 200, first.text
    db.expire_all()
    info = db.query(models_finance.VatBusinessInfo).filter_by(
        account_id=1, period="2027-Q1").one()
    identity = info.id
    first_log = db.query(OperationLog).filter_by(
        account_id=1, entity_type="vat_business_info", entity_id=identity, operation="upsert").one()
    assert first_log.operator == TEST_ADMIN_USERNAME
    assert first_log.business_source["period"] == "2027-Q1"
    assert "taxpayer_qualification_source" in first_log.business_source["fields"]

    changed = client.put("/api/tax/business-info", params=params, headers=HEADERS, json={
        "policy_types": None, "consolidation": enums.VAT_INFO_CONSOLIDATION_NONE,
        # caller claims cannot change real account/period or supply fabricated source.
        "account_id": 99999, "period": "2027-Q2", "taxpayer_qualification_source": "derived:fake",
    })
    assert changed.status_code == 200, changed.text
    payload = changed.json()["data"]
    assert payload["account_id"] == 1 and payload["period"] == "2027-Q1"
    assert payload["policy_types"] is None and "policy_types" in payload["missing_fields"]
    assert payload["taxpayer_qualification"] == "small_scale"
    assert payload["taxpayer_qualification_source"] == "manual"
    assert payload["taxpayer_qualification_effective_from"] == "2027-01-01"
    assert payload["notes"] == "合成原始记录"
    assert db.query(models_finance.VatBusinessInfo).filter_by(id=identity).count() == 1
    assert db.query(models_finance.VatBusinessInfo).filter_by(period="2027-Q2").count() == 0

    # Repeating the same patch never changes any financial or metadata rows.
    before = _business_rows(db)
    repeat = client.put("/api/tax/business-info", params=params, headers=HEADERS,
                        json={"policy_types": None, "consolidation": enums.VAT_INFO_CONSOLIDATION_NONE})
    assert repeat.status_code == 200, repeat.text
    assert repeat.json()["data"] == payload
    assert _business_rows(db) == before
    logs = db.query(OperationLog).filter_by(
        account_id=1, entity_type="vat_business_info", entity_id=identity, operation="upsert").order_by(OperationLog.id).all()
    assert len(logs) == 3 and all(log.operator == TEST_ADMIN_USERNAME for log in logs)
    assert logs[1].business_source == {"period": "2027-Q1", "fields": ["consolidation", "policy_types"]}


def test_business_info_foreign_ledger_identity_cannot_write(client, db):
    from tests.integration.test_red_invoice_lines import _business_rows

    other = client.post("/api/accounts", json={
        "name": "合成VAT信息隔离账", "code": "vat-info-other-scope", "type": "company",
        "taxpayer_type": "small_scale", "urban_tax_rate_tier": "county",
    })
    assert other.status_code == 200, other.text
    other = other.json()
    original = client.put("/api/tax/business-info", params={"period": "2027-Q1"},
                          headers=HEADERS, json={"notes": "合成原账信息"})
    assert original.status_code == 200, original.text
    before = _business_rows(db)
    refused = client.request("PUT", "/api/tax/business-info", bind_ledger=False,
                             params={"period": "2027-Q1"}, json={"notes": "不得写入"},
                             headers={**HEADERS, "X-Ledger-UID": other["ledger_uid"]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "LEDGER_IDENTITY_MISMATCH"
    assert _business_rows(db) == before

    other_headers = {**make_headers(account_id=other["id"]), "X-Ledger-UID": other["ledger_uid"]}
    own = client.put("/api/tax/business-info", params={"period": "2027-Q1"},
                     headers=other_headers, json={"notes": "另一账的合法原件"})
    assert own.status_code == 200, own.text
    assert own.json()["data"]["account_id"] == other["id"]
    assert client.get("/api/tax/business-info", params={"period": "2027-Q1"},
                      headers=HEADERS).json()["data"]["notes"] == "合成原账信息"


@pytest.mark.parametrize("body", [
    {"policy_types": ["非法值"]},
    {"taxpayer_qualification_effective_from": "日期错误"},
])
def test_business_info_invalid_patch_is_atomic(client, db, body):
    from tests.integration.test_red_invoice_lines import _business_rows
    from models import OperationLog

    params = {"period": "2027-Q3"}
    original = client.put("/api/tax/business-info", params=params, headers=HEADERS,
                          json={"notes": "原始信息"})
    assert original.status_code == 200, original.text
    before = _business_rows(db)
    audit_count = db.query(OperationLog).filter_by(entity_type="vat_business_info", operation="upsert").count()
    rejected = client.put("/api/tax/business-info", params=params, headers=HEADERS,
                          json={**body, "notes": "本次不应保存"})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["code"] == "VALIDATION_ERROR"
    assert _business_rows(db) == before
    assert db.query(OperationLog).filter_by(entity_type="vat_business_info", operation="upsert").count() == audit_count


def test_business_info_impact_rejects_extra_field_even_inside_handler(client, db, monkeypatch):
    from crud import vat_business_info
    from tests.integration.test_red_invoice_lines import _business_rows

    params = {"period": "2027-Q2"}
    original = client.put("/api/tax/business-info", params=params, headers=HEADERS,
                          json={"notes": "原始说明", "business_types": [enums.VAT_INFO_BUSINESS_DOMESTIC]})
    assert original.status_code == 200, original.text
    before = _business_rows(db)
    actual = vat_business_info.upsert_business_info

    def unintended_extra_field(session, account_id, period, payload):
        row = actual(session, account_id, period, payload)
        row.notes = "未经请求的字段"
        session.flush()
        return row

    monkeypatch.setattr(vat_business_info, "upsert_business_info", unintended_extra_field)
    rejected = client.put("/api/tax/business-info", params=params, headers=HEADERS,
                          json={"consolidation": enums.VAT_INFO_CONSOLIDATION_NONE})
    assert rejected.status_code == 422, rejected.text
    error = rejected.json()["error"]
    assert error["code"] == "RULE_VIOLATION"
    assert error["data"]["stage"] == "pre_commit"
    assert any(item["field"] == "vat_business_info" for item in error["data"]["violations"])
    assert _business_rows(db) == before
