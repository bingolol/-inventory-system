"""增值税业务信息表 — 采集、枚举校验、无默认值（#391）

核心纪律：**未采集就是未采集，不给默认值。**
默认「非汇总纳税」「内销业务」会让缺口看起来像已确认的事实
（单一真相源原则 §2.9、G-40）。

运行：pytest tests/integration/test_vat_business_info_391.py -v
"""
from datetime import date
from decimal import Decimal

import pytest

import enums
import models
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
