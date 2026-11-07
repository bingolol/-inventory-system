"""税款缴款登记 集成测试 — 事实层登记（登记≠过账）+ 核实转正入账，票 #287/#288

三段场景：创建（缺证字段级待核）→ 列表过滤 → 核实订正（填值移出待核清单）；
转正段（#288）：verified 登记行 → 正式缴款 + 个人垫付 + 凭证，双层防重
（登记行 status 重放 + 付款幂等键/post_journal source 幂等兜底）。
幂等键同账本唯一：应用层重放返回原登记，DB 层部分唯一索引兜底并发
（先例 payments 的 uq_payments_account_idempotency）。
"""

from datetime import date

import pytest
from decimal import Decimal

from sqlalchemy.exc import IntegrityError

import models
import models_finance
from helpers import make_headers
from models_finance import AccountMove, IncomeTaxDeclaration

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


# ── 核实转正（#288）：verified 登记行 → 正式缴款 + 个人垫付 + 凭证 ──

CONVERT_READY_FIELDS = dict(FULL_FIELDS, **{
    "declared_amount_l1": "87.84",
    "tax_office_query_date_l1": "2026-10-23",
    "personal_payment_date_l1": "2026-10-26",
    "payer_name_l1": "陈洪亮",
    "source_evidence": "电子税务局缴款回执 No.9",
})


def _convert(client, registration_id):
    return client.post(f"/api/tax/payment-registrations/{registration_id}/convert",
                       json={}, headers=HEADERS)


def _seed_income_tax_declaration(db, period="2025", amount="87.84"):
    """client 是 module 级隔离库，同属期快照只种一次（申报表按账本+属期唯一）。"""
    existing = db.query(IncomeTaxDeclaration).filter(
        IncomeTaxDeclaration.account_id == 1,
        IncomeTaxDeclaration.period == period,
    ).first()
    if existing is not None:
        return
    db.add(IncomeTaxDeclaration(
        account_id=1, period=period,
        period_start=date(int(period), 1, 1), period_end=date(int(period), 12, 31),
        income_type="small_micro", tax_supplement_l1=Decimal(amount),
    ))
    db.commit()


def _count_payments(db, payment_id):
    return db.query(models.Payment).filter(models.Payment.id == payment_id).count()


def _count_moves(db, payment_id):
    return db.query(AccountMove).filter(
        AccountMove.source_type == "payment",
        AccountMove.source_id == payment_id,
        AccountMove.is_reversal == False,
    ).count()


def _count_advances(db, payment_id):
    return db.query(models.PersonalAdvance).filter(
        models.PersonalAdvance.settled_entity_type == "payment",
        models.PersonalAdvance.settled_entity_id == payment_id,
        models.PersonalAdvance.is_reversed == False,
    ).count()


class TestPaymentRegistrationConvert:
    """核实转正：只收 verified 等额登记行；双层防重保证同一登记行一张凭证。"""

    def test_convert_verified_registration_creates_payment_advance_and_voucher(
            self, client, db):
        """票 #286 验收 4 等额场景：2025 年度申报 87.84、实缴 87.84，可转正。"""
        _seed_income_tax_declaration(db, "2025", "87.84")
        created = _register(client, tax_type="income_tax", tax_period="2025",
                            amount_l1="87.84", **CONVERT_READY_FIELDS).json()["data"]
        assert created["verification_status"] == "verified"

        resp = _convert(client, created["id"])
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        payment_id = data["payment_id"]
        assert payment_id
        assert data["registration"]["status"] == "converted"
        assert data["registration"]["payment_id"] == payment_id
        # 双日期并存语义不被转正覆盖
        assert data["registration"]["tax_office_query_date_l1"] == "2026-10-23"
        assert data["registration"]["personal_payment_date_l1"] == "2026-10-26"

        payment = db.query(models.Payment).filter(models.Payment.id == payment_id).one()
        assert payment.payment_type == "tax"
        assert payment.payment_method == "private_advance"
        assert payment.tax_type == "income_tax"
        assert payment.tax_period == "2025"
        assert Decimal(str(payment.amount_l1)) == Decimal("87.84")
        # 转正付款日取税务查询缴款日（官方缴款日）；个人付款日只在登记行并存保留，
        # 不覆盖任何一方（#286 双日期语义钉住，防止将来静默换源）
        assert payment.payment_date_l1.strftime("%Y-%m-%d") == "2026-10-23"

        advance = db.query(models.PersonalAdvance).filter(
            models.PersonalAdvance.settled_entity_type == "payment",
            models.PersonalAdvance.settled_entity_id == payment_id,
        ).one()
        assert advance.advancer_name == "陈洪亮"
        assert Decimal(str(advance.amount_l1)) == Decimal("87.84")
        assert data["advance_id"] == advance.id
        assert data["move_id"] is not None
        assert _count_moves(db, payment_id) == 1

        listed = client.get("/api/tax/payment-registrations",
                            params={"status": "converted"}, headers=HEADERS).json()
        assert any(row["id"] == created["id"] for row in listed)

    def test_convert_twice_returns_original_payment_and_single_voucher(self, client, db):
        """防重第一层：已转正登记行重复转正返回原缴款，凭证/垫付/付款各只一份。"""
        # 同属期只能有一笔正式缴款（重复拒缴闸），每个转正测试各用独立属期
        _seed_income_tax_declaration(db, "2024", "87.84")
        created = _register(client, tax_type="income_tax", tax_period="2024",
                            amount_l1="87.84", **CONVERT_READY_FIELDS).json()["data"]
        first = _convert(client, created["id"]).json()["data"]
        payment_id = first["payment_id"]

        second_resp = _convert(client, created["id"])
        assert second_resp.status_code in (200, 201), second_resp.text
        second = second_resp.json()["data"]
        assert second.get("idempotent_replay") is True
        assert second["payment_id"] == payment_id
        assert _count_payments(db, payment_id) == 1
        assert _count_moves(db, payment_id) == 1
        assert _count_advances(db, payment_id) == 1

    def test_convert_backstop_when_status_rolled_back(self, client, db):
        """防重第二层：登记行 status 被意外回拨后重复转正，
        付款幂等键（taxreg:<id>）仍命中原缴款，凭证不重复生成。"""
        _seed_income_tax_declaration(db, "2023", "87.84")
        created = _register(client, tax_type="income_tax", tax_period="2023",
                            amount_l1="87.84", **CONVERT_READY_FIELDS).json()["data"]
        payment_id = _convert(client, created["id"]).json()["data"]["payment_id"]

        row = db.query(models_finance.TaxPaymentRegistration).filter(
            models_finance.TaxPaymentRegistration.id == created["id"]).one()
        row.status = "registered"
        db.commit()

        resp = _convert(client, created["id"])
        assert resp.status_code in (200, 201), resp.text
        data = resp.json()["data"]
        assert data["payment_id"] == payment_id
        assert data["registration"]["status"] == "converted"
        assert _count_payments(db, payment_id) == 1
        assert _count_moves(db, payment_id) == 1
        assert _count_advances(db, payment_id) == 1

    def test_convert_rejects_unverified_registration(self, client, db):
        """待核登记行不得入账：缺证字段清空前转正拒绝，登记行原地保留。"""
        created = _register(client, tax_type="income_tax", tax_period="2025",
                            amount_l1="87.84").json()["data"]
        assert created["verification_status"] == "pending"

        resp = _convert(client, created["id"])
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "TAX_PAYMENT_REGISTRATION_NOT_VERIFIED"

        row = client.get("/api/tax/payment-registrations", headers=HEADERS).json()
        target = next(r for r in row if r["id"] == created["id"])
        assert target["status"] == "registered"
        assert target["payment_id"] is None

    def test_convert_rejects_amount_mismatch_and_keeps_registration(self, client, db):
        """票 #286 验收 1 差异场景：申报 87.84、实缴 87.76 拒绝转正并提示差异流程。"""
        _seed_income_tax_declaration(db, "2022", "87.84")
        created = _register(client, tax_type="income_tax", tax_period="2022",
                            amount_l1="87.76", **CONVERT_READY_FIELDS).json()["data"]

        resp = _convert(client, created["id"])
        assert resp.status_code == 422, resp.text
        error = resp.json()["error"]
        assert error["code"] == "TAX_PAYMENT_REGISTRATION_CONVERT_MISMATCH"
        assert "差异" in error["message"], error

        row = client.get("/api/tax/payment-registrations", headers=HEADERS).json()
        target = next(r for r in row if r["id"] == created["id"])
        assert target["status"] == "registered"
        assert target["payment_id"] is None
        assert db.query(models.Payment).filter(
            models.Payment.payment_type == "tax",
            models.Payment.tax_period == "2022",
        ).count() == 0

    def test_convert_without_declaration_snapshot_rejected(self, client):
        """现有闸语义不放宽：无申报快照的属期转正走 TAX_NOT_DECLARED。"""
        created = _register(client, tax_type="income_tax", tax_period="2021",
                            amount_l1="87.84", **CONVERT_READY_FIELDS).json()["data"]
        resp = _convert(client, created["id"])
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "TAX_NOT_DECLARED"

    def test_convert_not_found(self, client):
        resp = _convert(client, 99999)
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "TAX_PAYMENT_REGISTRATION_NOT_FOUND"


class TestAIOperatorChannel:
    """AI 通道（X-Operator: ai）：三端点在白名单内（canonical=True），走同一命令层。

    登记响应为 AI 网关包装（ok/entity/operation），幂等键重放返回原登记；
    转正护栏（未核实拒/等额校验/防重）由命令层给出，与 user 通道同一套。
    """

    AI_HEADERS = make_headers("ai")

    def test_ai_register_wrapped_and_idempotent_replay(self, client):
        key = "ai-pay-reg-1"
        payload = {
            "tax_type": "income_tax", "tax_period": "2026",
            "amount_l1": "100.00", "idempotency_key": key,
        }
        resp = client.post("/api/tax/payment-registrations",
                           json=payload, headers=self.AI_HEADERS)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True and body["operation"] == "created", body
        data = body["entity"]["data"]
        assert data["tax_type"] == "income_tax"
        assert data["idempotency_key"] == key

        replay = client.post("/api/tax/payment-registrations",
                             json=payload, headers=self.AI_HEADERS)
        assert replay.status_code == 200, replay.text
        assert replay.json()["entity"]["data"]["id"] == data["id"]

    def test_ai_patch_and_convert_guardrails_match_user_channel(self, client):
        created = client.post("/api/tax/payment-registrations", json={
            "tax_type": "income_tax", "tax_period": "2026",
            "amount_l1": "100.00",
        }, headers=self.AI_HEADERS).json()["entity"]["data"]
        registration_id = created["id"]

        patched = client.patch(
            f"/api/tax/payment-registrations/{registration_id}",
            json={"payer_name_l1": "bigboss"}, headers=self.AI_HEADERS)
        assert patched.status_code == 200, patched.text
        assert patched.json()["entity"]["data"]["payer_name_l1"] == "bigboss"

        converted = client.post(
            f"/api/tax/payment-registrations/{registration_id}/convert",
            headers=self.AI_HEADERS)
        assert converted.status_code == 422, converted.text
        error = converted.json()["entity"]["error"]
        assert error["code"] == "TAX_PAYMENT_REGISTRATION_NOT_VERIFIED", error
