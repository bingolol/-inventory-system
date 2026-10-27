"""纳税人身份历史：建账基线、变更回填与历史期间解析。"""
import re
from datetime import date, datetime

import pytest

import models
from commands.account_commands import CreateAccount, CreateAccountHandler
from crud.base import (
    create_account, delete_account, update_account,
)
from crud.finance.tax_declarations import resolve_declaration_periods
from errors import BusinessError, ErrorCode
from policy.entity_profile import load_profile
from routers.auth import auto_login, register
from routers.bootstrap import bootstrap_init
from schemas.user import LoginRequest
from services.business_todos import taxpayer_identity
from services.taxpayer_history import (
    audit_initial_history, backfill_initial_history,
    record_initial_history, record_type_change,
)


def _account(db, code="legacy", taxpayer_type="small_scale", created_at=None):
    account = models.Account(
        name=f"账本-{code}", code=code, type="company",
        taxpayer_type_l3=taxpayer_type,
        created_at=created_at or datetime(2025, 1, 15),
    )
    db.add(account)
    db.flush()
    return account


def _history(db, account_id):
    return db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).order_by(
        models.TaxpayerTypeHistory.effective_period, models.TaxpayerTypeHistory.id).all()


class TestInitialHistory:
    """建账初始身份与首次变更回填。"""

    def test_create_account_writes_initial_history(self, db):
        account = create_account(db, "新账本", code="new-account", taxpayer_type="small_scale")
        rows = _history(db, account.id)
        assert len(rows) == 1
        assert rows[0].taxpayer_type_l3 == "small_scale"
        assert rows[0].effective_period == account.created_at.strftime("%Y-%m")
        assert rows[0].is_initial is True

    def test_first_change_records_initial_then_change(self, db):
        account = _account(db)
        record_type_change(db, account, "general", change_period="2026-02")
        rows = _history(db, account.id)
        assert [(row.taxpayer_type_l3, row.effective_period, row.is_initial) for row in rows] == [
            ("small_scale", "2025-01", True),
            ("general", "2026-02", False),
        ]

    def test_update_account_records_change(self, db):
        account = _account(db)
        update_account(db, account.id, account.name, "general")
        rows = _history(db, account.id)
        assert [row.taxpayer_type_l3 for row in rows] == ["small_scale", "general"]
        assert [row.is_initial for row in rows] == [True, False]
        assert rows[0].effective_period == "2025-01"
        assert re.fullmatch(r"\d{4}-\d{2}", rows[1].effective_period)

    def test_delete_account_removes_history(self, db):
        account = create_account(db, "待删账本", code="delete-history")
        assert delete_account(db, account.id) is True
        assert db.query(models.TaxpayerTypeHistory).filter_by(
            account_id=account.id).count() == 0

    def test_change_in_creation_month_keeps_initial_and_change(self, db):
        account = _account(db)
        record_initial_history(db, account, "small_scale")
        record_type_change(db, account, "general", change_period="2025-01")
        rows = _history(db, account.id)
        assert len(rows) == 2
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [
            ("small_scale", True), ("general", False)]

        same_month = load_profile(db, account.id, ref_date=date(2025, 1, 20))
        assert same_month.vat_type == "general"
        earlier = load_profile(db, account.id, ref_date=date(2024, 12, 1))
        assert earlier.vat_type == "small_scale"


class TestHistoricalResolution:
    """历史期间解析、缺基线与补录。"""

    def test_missing_baseline_rejects_guessing(self, db):
        account = _account(db, taxpayer_type="general")
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="general",
            effective_period="2026-01",
        ))
        db.flush()

        with pytest.raises(BusinessError) as failure:
            load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert failure.value.code is ErrorCode.TAXPAYER_HISTORY_INCOMPLETE

        with pytest.raises(BusinessError) as failure:
            resolve_declaration_periods(db, account.id, "2025-06")
        assert failure.value.code is ErrorCode.TAXPAYER_HISTORY_INCOMPLETE

    def test_no_history_uses_current_type(self, db):
        account = _account(db, taxpayer_type="small_scale")
        profile = load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert profile.vat_type == "small_scale"

    def test_initial_history_covers_earlier_periods(self, db):
        account = create_account(db, "回填历史", code="initial-covers", taxpayer_type="small_scale")
        profile = load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert profile.vat_type == "small_scale"

    def test_latest_change_wins_after_multiple_periods(self, db):
        account = _account(db, taxpayer_type="small_scale")
        db.add_all([
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="small_scale",
                effective_period="2025-01", is_initial=True),
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="general",
                effective_period="2026-01"),
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="small_scale",
                effective_period="2026-06"),
        ])
        db.flush()

        assert load_profile(db, account.id, ref_date=date(2025, 6, 1)).vat_type == "small_scale"
        assert load_profile(db, account.id, ref_date=date(2026, 3, 1)).vat_type == "general"
        assert load_profile(db, account.id, ref_date=date(2026, 7, 1)).vat_type == "small_scale"

    def test_backfill_enables_historical_resolution(self, db):
        account = _account(db, taxpayer_type="general")
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="general",
            effective_period="2026-01",
        ))
        db.flush()

        result = backfill_initial_history(
            db, account.id, initial_type="small_scale",
            initial_period="2025-01", apply=True,
        )
        assert result["status"] == "backfilled"
        assert result["taxpayer_type_l3"] == "small_scale"

        profile = load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert profile.vat_type == "small_scale"
        vat_period, income_period = resolve_declaration_periods(db, account.id, "2025-06")
        assert vat_period == "2025-Q2"
        assert income_period == "2025-Q2"

    def test_backfill_requires_type_and_period_for_legacy_history(self, db):
        account = _account(db, taxpayer_type="general")
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="general",
            effective_period="2026-01",
        ))
        db.flush()

        result = backfill_initial_history(db, account.id, apply=True)
        assert result["status"] == "needs_review"
        assert len(_history(db, account.id)) == 1

    def test_backfill_honors_explicit_type_and_period_without_history(self, db):
        account = _account(db, taxpayer_type="small_scale")
        result = backfill_initial_history(
            db, account.id, initial_type="general",
            initial_period="2024-06", apply=True,
        )
        assert result["status"] == "backfilled"
        rows = _history(db, account.id)
        assert [(row.taxpayer_type_l3, row.effective_period, row.is_initial) for row in rows] == [
            ("general", "2024-06", True)]
        assert load_profile(db, account.id, ref_date=date(2024, 7, 1)).vat_type == "general"

    def test_backfill_rejects_invalid_period(self, db):
        account = _account(db)
        for invalid in ("2025-1", "2025-06x", "2025-13"):
            with pytest.raises(BusinessError) as failure:
                backfill_initial_history(
                    db, account.id, initial_type="small_scale",
                    initial_period=invalid, apply=True,
                )
            assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_audit_requires_earliest_record_to_be_initial(self, db):
        account = _account(db, taxpayer_type="general")
        db.add_all([
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="general",
                effective_period="2025-01"),
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="small_scale",
                effective_period="2026-01", is_initial=True),
        ])
        db.flush()

        row = next(item for item in audit_initial_history(db) if item["account_id"] == account.id)
        assert row["status"] == "needs_review"
        result = backfill_initial_history(
            db, account.id, initial_type="small_scale",
            initial_period="2024-01", apply=True,
        )
        assert result["status"] == "backfilled"
        assert load_profile(db, account.id, ref_date=date(2024, 6, 1)).vat_type == "small_scale"

    def test_audit_reports_statuses(self, db):
        no_history = _account(db, code="no-history")
        legacy = _account(db, code="legacy-history", taxpayer_type="general")
        db.add(models.TaxpayerTypeHistory(
            account_id=legacy.id, taxpayer_type_l3="general",
            effective_period="2026-01",
        ))
        db.flush()

        rows = {row["account_id"]: row for row in audit_initial_history(db)}
        assert rows[no_history.id]["status"] == "auto_backfill"
        assert rows[legacy.id]["status"] == "needs_review"


class TestCreationPaths:
    """真实建账入口与待办身份读取。"""

    def test_create_account_command_writes_initial_history(self, db):
        account = CreateAccountHandler().handle(
            CreateAccount(account_id=0, name="命令账本", code="cmd-account",
                          taxpayer_type="general"), db)
        rows = _history(db, account.id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("general", True)]

    def test_bootstrap_writes_initial_history(self, db):
        result = bootstrap_init(db)
        rows = _history(db, result["account_id"])
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]

    def test_register_writes_initial_history(self, db):
        result = register(LoginRequest(username="new-user", password="test-password-123"), db)
        rows = _history(db, result.account_id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]

    def test_auto_login_writes_initial_history(self, db):
        result = auto_login(db)
        rows = _history(db, result.account_id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]

    def test_taxpayer_identity_uses_initial_record(self, db):
        account = _account(db, taxpayer_type="general")
        db.add_all([
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="small_scale",
                effective_period="2025-01", is_initial=True),
            models.TaxpayerTypeHistory(
                account_id=account.id, taxpayer_type_l3="general",
                effective_period="2026-01"),
        ])
        db.flush()

        earlier = taxpayer_identity(db, account.id, "2025-06-30")
        later = taxpayer_identity(db, account.id, "2026-06-30")
        assert earlier == {"type": "small_scale", "source": "初始身份 2025-01"}
        assert later == {"type": "general", "source": "身份历史 2026-01"}

    def test_taxpayer_identity_without_history_is_unverified(self, db):
        account = _account(db)
        result = taxpayer_identity(db, account.id, "2025-06-30")
        assert result["type"] == "unverified"

    def test_taxpayer_identity_missing_account_is_unverified(self, db):
        result = taxpayer_identity(db, 999999, "2025-06-30")
        assert result == {"type": "unverified", "source": "账本不存在，历史身份待核实"}
