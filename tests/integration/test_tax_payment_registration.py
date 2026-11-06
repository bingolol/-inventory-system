"""税款缴款登记 集成测试 — 事实层登记（登记≠过账），票 #287

三段场景：创建（缺证字段级待核）→ 列表过滤 → 核实订正（填值移出待核清单）。
幂等键同账本唯一：应用层重放返回原登记，DB 层部分唯一索引兜底并发
（先例 payments 的 uq_payments_account_idempotency）。
"""

import pytest
from decimal import Decimal

from sqlalchemy.exc import IntegrityError

import models_finance
from helpers import make_headers

HEADERS = make_headers("user")

FULL_FIELDS = {
    "declared_amount_l1": "88.00",
    "tax_office_query_date_l1": "2026-07-10",
    "personal_payment_date_l1": "2026-07-09",
    "payer_name_l1": "张三",
    "source_evidence": "电子税务局缴款回执 No.1",
    "declared_source_evidence": "申报查询页截图",
    "declared_date": "2026-07-15",
}

UNVERIFIABLE_FIELD_NAMES = {
    "declared_amount_l1", "tax_office_query_date_l1", "personal_payment_date_l1",
    "payer_name_l1", "source_evidence", "declared_source_evidence", "declared_date",
}


def _register(client, **overrides):
    payload = {
        "tax_type": "income_tax",
        "tax_period": "2026",
        "amount_l1": "100.00",
    }
    payload.update(overrides)
    return client.post("/api/tax/payment-registrations", json=payload, headers=HEADERS)


def _patch(client, registration_id, body):
    return client.patch(f"/api/tax/payment-registrations/{registration_id}",
                        json=body, headers=HEADERS)


class TestPaymentRegistrationCreate:
    """创建登记：缺证字段留空并记入 unverified_fields，字段填齐即 verified。"""

    def test_minimal_registration_is_pending_with_all_fields_unverified(self, client):
        resp = _register(client)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["tax_type"] == "income_tax"
        assert data["tax_period"] == "2026"
        assert Decimal(str(data["amount_l1"])) == Decimal("100.00")
        assert data["declared_amount_l1"] is None
        assert data["status"] == "registered"
        assert data["payment_id"] is None
        assert data["verification_status"] == "pending"
        assert set(data["unverified_fields"]) == UNVERIFIABLE_FIELD_NAMES

    def test_full_registration_is_verified(self, client):
        resp = _register(client, tax_period="2026-06", **FULL_FIELDS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["verification_status"] == "verified"
        assert data["unverified_fields"] == []
        assert Decimal(str(data["declared_amount_l1"])) == Decimal("88.00")
        assert data["tax_office_query_date_l1"] == "2026-07-10"
        assert data["personal_payment_date_l1"] == "2026-07-09"
        # 查询日与个人付款日并存，互不覆盖
        assert data["tax_office_query_date_l1"] != data["personal_payment_date_l1"]

    def test_declared_amount_zero_is_a_value_not_a_gap(self, client):
        """0 是金额值不是空值：申报口径 0 不进待核清单，其余缺证字段仍待核。"""
        resp = _register(client, declared_amount_l1="0")
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert "declared_amount_l1" not in data["unverified_fields"]
        assert "payer_name_l1" in data["unverified_fields"]
        assert data["verification_status"] == "pending"

    @pytest.mark.parametrize("period", ["2026", "2026-Q1", "2026-06"])
    def test_period_domain_accepts_month_quarter_year(self, client, period):
        resp = _register(client, tax_period=period)
        assert resp.status_code in (200, 201), resp.text
        assert resp.json()["data"]["tax_period"] == period

    @pytest.mark.parametrize("period", ["2026-13", "2026-Q5", "26", "abc", "2026-00"])
    def test_period_domain_rejects_garbage(self, client, period):
        resp = _register(client, tax_period=period)
        assert resp.status_code == 422, resp.text

    def test_idempotent_replay_returns_original(self, client):
        key = "payreg-idem-replay"
        first = _register(client, idempotency_key=key)
        assert first.status_code in (200, 201), first.text
        second = _register(client, idempotency_key=key)
        assert second.status_code in (200, 201), second.text
        data = second.json()["data"]
        assert data["id"] == first.json()["data"]["id"]
        assert data.get("idempotent_replay") is True
        listed = client.get("/api/tax/payment-registrations", headers=HEADERS).json()
        assert len([row for row in listed if row["idempotency_key"] == key]) == 1

    def test_idempotency_key_conflict_rejected(self, client):
        key = "payreg-idem-conflict"
        first = _register(client, idempotency_key=key, amount_l1="50.00")
        assert first.status_code in (200, 201), first.text
        conflict = _register(client, idempotency_key=key, amount_l1="60.00")
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["code"] == "DUPLICATE_ENTRY"

    def test_idempotency_unique_index_backstop_at_db_level(self, client, db):
        """同账本同幂等键绕过应用层查重直插第二行，唯一索引必须拒绝（防并发兜底）。"""
        first = models_finance.TaxPaymentRegistration(
            account_id=1, tax_type="vat", tax_period="2026-06",
            amount_l1=Decimal("10.00"), idempotency_key="payreg-db-backstop",
            verification_status="pending", unverified_fields=[], status="registered")
        db.add(first)
        db.commit()
        second = models_finance.TaxPaymentRegistration(
            account_id=1, tax_type="vat", tax_period="2026-06",
            amount_l1=Decimal("10.00"), idempotency_key="payreg-db-backstop",
            verification_status="pending", unverified_fields=[], status="registered")
        db.add(second)
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    def test_registration_and_payment_are_separate_facts(self, client):
        """登记≠过账：登记行不产生 Payment（payment_id 为空，status 停在 registered）。"""
        resp = _register(client)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["payment_id"] is None
        assert data["status"] == "registered"


class TestPaymentRegistrationList:
    """列表：tax_type/period/status 过滤。"""

    def test_filters_by_type_period_and_status(self, client):
        _register(client, tax_type="vat", tax_period="2026-06", amount_l1="10.00")
        _register(client, tax_type="vat", tax_period="2026-06", amount_l1="11.00", **FULL_FIELDS)
        _register(client, tax_type="income_tax", tax_period="2026", amount_l1="12.00")

        rows = client.get("/api/tax/payment-registrations",
                          params={"tax_type": "vat"}, headers=HEADERS).json()
        assert rows and {row["tax_type"] for row in rows} == {"vat"}

        rows = client.get("/api/tax/payment-registrations",
                          params={"tax_period": "2026"}, headers=HEADERS).json()
        assert rows and {row["tax_period"] for row in rows} == {"2026"}

        rows = client.get("/api/tax/payment-registrations",
                          params={"status": "registered"}, headers=HEADERS).json()
        assert len(rows) >= 3 and all(row["status"] == "registered" for row in rows)

        rows = client.get("/api/tax/payment-registrations",
                          params={"tax_type": "vat", "tax_period": "2026-06"},
                          headers=HEADERS).json()
        assert len(rows) == 2


class TestPaymentRegistrationPatch:
    """核实订正：填值 + 移出 unverified_fields；不提供删除（事实层只增改）。"""

    def test_patch_fills_value_and_removes_from_unverified(self, client):
        created = _register(client).json()["data"]
        resp = _patch(client, created["id"], {
            "declared_amount_l1": "88.00", "payer_name_l1": "李四",
        })
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert Decimal(str(data["declared_amount_l1"])) == Decimal("88.00")
        assert data["payer_name_l1"] == "李四"
        assert "declared_amount_l1" not in data["unverified_fields"]
        assert "payer_name_l1" not in data["unverified_fields"]
        # 其余缺证字段仍在待核，整行不提前变 verified
        assert data["verification_status"] == "pending"
        assert set(data["unverified_fields"]) == UNVERIFIABLE_FIELD_NAMES - {
            "declared_amount_l1", "payer_name_l1"}

    def test_patch_all_fields_turns_verified(self, client):
        created = _register(client).json()["data"]
        resp = _patch(client, created["id"], FULL_FIELDS)
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["unverified_fields"] == []
        assert data["verification_status"] == "verified"

    def test_patch_not_found_returns_dedicated_code(self, client):
        resp = _patch(client, 99999, {"payer_name_l1": "不存在"})
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "TAX_PAYMENT_REGISTRATION_NOT_FOUND"

    def test_patch_rejects_explicit_null(self, client):
        """订正不支持清空：缺证字段只能留在待核清单，不能改回空。"""
        created = _register(client, payer_name_l1="张三").json()["data"]
        resp = _patch(client, created["id"], {"payer_name_l1": None})
        assert resp.status_code == 422, resp.text

    def test_patch_rejects_fields_outside_verifiable_scope(self, client):
        """amount_l1/status/payment_id 不在待核范围，extra=forbid 直接拒。"""
        created = _register(client).json()["data"]
        for body in ({"amount_l1": "5.00"}, {"status": "converted"},
                     {"payment_id": 1}, {"nonsense": 1}):
            resp = _patch(client, created["id"], body)
            assert resp.status_code == 422, f"{body}: {resp.text}"

    def test_patch_empty_changes_rejected(self, client):
        created = _register(client).json()["data"]
        resp = _patch(client, created["id"], {})
        assert resp.status_code == 422, resp.text

    def test_no_delete_route(self, client):
        """事实层只增改：不提供删除，登记订正后仍在。"""
        created = _register(client).json()["data"]
        resp = client.delete(f"/api/tax/payment-registrations/{created['id']}",
                             headers=HEADERS)
        assert resp.status_code == 405, resp.text
        listed = client.get("/api/tax/payment-registrations", headers=HEADERS).json()
        assert any(row["id"] == created["id"] for row in listed)
