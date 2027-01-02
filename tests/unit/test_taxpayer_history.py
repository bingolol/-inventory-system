"""纳税人身份历史：日级解析、变更、更正与区间切分。"""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import inspect, text

import models
from commands.account_commands import CreateAccount
from crud.base import create_account, validate_empty_account_retirement
from services.accounts import update_account_profile
from crud.finance.tax_declarations import resolve_declaration_periods
from database import Base
from errors import BusinessError, ErrorCode
from enums import TaxpayerType
from migrations import auto_migrate
from policy import business_date
from policy.entity_profile import load_profile
from routers.auth import auto_login, register
from schemas.user import AutoLoginSetupRequest, InitialSetupRequest, BootstrapInitRequest
from routers.bootstrap import bootstrap_init
from services.business_todos import taxpayer_identity
from services.taxpayer_history import (
    _period_of,
    confirm_identity_record, correct_identity_record,
    historical_taxpayer_type_record, identity_segments, list_identity_records,
    record_initial_history, record_type_change,
    resolve_historical_taxpayer_type, resolve_identity_record,
    resolve_identity_for_period,
)

CONFIRMED_AT = datetime(2026, 1, 1, 9, 0, 0)
# 测试时钟基准：通过 policy/business_date._today 注入，不读系统当前日期。
BASE_TODAY = date(2026, 6, 16)


def _account(db, code="legacy", taxpayer_type="small_scale", created_at=None):
    account = models.Account(
        name=f"账本-{code}", code=code, type="company",
        taxpayer_type_l3=taxpayer_type,
        created_at=created_at or datetime(2025, 1, 15),
    urban_tax_rate_tier_l3='city',
    )
    db.add(account)
    db.flush()
    return account


def _row(db, account_id, taxpayer_type, effective_date, *, is_initial=False,
         confirmed=True, basis="测试依据", effective_period=None):
    row = models.TaxpayerTypeHistory(
        account_id=account_id,
        taxpayer_type_l3=taxpayer_type,
        effective_period=effective_period or effective_date.strftime("%Y-%m"),
        effective_date=effective_date,
        basis=basis,
        confirmation_status="confirmed" if confirmed else "unconfirmed",
        confirmed_at=CONFIRMED_AT if confirmed else None,
        is_initial=is_initial,
    )
    db.add(row)
    db.flush()
    return row


def _switch_account(db, code="switch"):
    """小规模基线 2025-12-01，一般纳税人 2026-06-17。"""
    account = _account(db, code=code, taxpayer_type="general")
    baseline = _row(db, account.id, "small_scale", date(2025, 12, 1),
                    is_initial=True, basis="公司成立或税务登记日")
    change = _row(db, account.id, "general", date(2026, 6, 17),
                  basis="一般纳税人登记生效日")
    return account, baseline, change


def _history(db, account_id):
    return db.query(models.TaxpayerTypeHistory).filter_by(account_id=account_id).order_by(
        models.TaxpayerTypeHistory.effective_date, models.TaxpayerTypeHistory.id).all()


def _identity_error(db, account, ref_date):
    with pytest.raises(BusinessError) as failure:
        resolve_identity_record(db, account, ref_date)
    assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
    return failure.value


class TestInitialHistory:
    """建账初始身份与首次变更回填。"""

    def test_create_account_writes_confirmed_initial_history(self, db):
        """不传 initial_effective_date 时，初始历史的生效日默认取建账当天。"""
        account = create_account(db, "新账本", type="company", code="new-account", taxpayer_type="small_scale",
                                 urban_tax_rate_tier="city")
        rows = _history(db, account.id)
        assert len(rows) == 1
        row = rows[0]
        assert row.taxpayer_type_l3 == "small_scale"
        assert row.effective_date == account.created_at.date()
        assert row.effective_period == account.created_at.strftime("%Y-%m")
        assert row.basis == "账本创建"
        assert row.confirmation_status == "confirmed"
        assert row.confirmed_at is not None
        assert row.is_initial is True

    def test_first_change_records_unconfirmed_inferred_baseline(self, db):
        account = _account(db)
        record_type_change(db, account, "general",
                           effective_date=date(2026, 2, 10), basis="变更登记通知书")
        rows = _history(db, account.id)
        assert [(row.taxpayer_type_l3, row.effective_period, row.is_initial) for row in rows] == [
            ("small_scale", "2025-01", True),
            ("general", "2026-02", False),
        ]
        assert [row.effective_date for row in rows] == [date(2025, 1, 15), date(2026, 2, 10)]
        inferred, change = rows
        assert inferred.confirmation_status == "unconfirmed"
        assert inferred.confirmed_at is None
        assert inferred.basis == "变更前身份（推断，待确认）"
        assert change.confirmation_status == "confirmed"
        with pytest.raises(BusinessError) as failure:
            resolve_identity_record(db, account, date(2026, 2, 9))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "unconfirmed"
        assert resolve_identity_record(db, account, date(2026, 2, 10))["taxpayer_type_l3"] == "general"

    def test_create_account_honors_initial_effective_date(self, db):
        account = create_account(db, "重建账本", type="company", code="rebuild-baseline", taxpayer_type=TaxpayerType.SMALL_SCALE,
                                 initial_effective_date=date(2025, 12, 1),
                                 urban_tax_rate_tier="city")
        row = _history(db, account.id)[0]
        assert row.effective_date == date(2025, 12, 1)
        assert row.effective_period == "2025-12"
        assert row.basis == "账本创建"
        assert row.confirmation_status == "confirmed"
        assert resolve_identity_record(db, account, date(2025, 12, 12))["taxpayer_type_l3"] == "small_scale"
        failure = _identity_error(db, account, date(2025, 11, 30))
        assert failure.data["reason"] == "before_baseline"

    def test_update_account_requires_date_and_basis_for_type_change(self, db):
        account = _account(db)
        cases = [
            ({"basis": "变更登记"}, "生效日期"),
            ({"effective_date": date(2026, 2, 10)}, "依据"),
            ({}, "生效日期"),
        ]
        for kwargs, missing in cases:
            with pytest.raises(BusinessError) as failure:
                update_account_profile(db, account.id, account.name, "general", operator="fixture-tax-profile", **kwargs)
            assert failure.value.code is ErrorCode.VALIDATION_ERROR
            assert "修改纳税人类型必须提供生效日期和依据" in failure.value.message
            assert missing in failure.value.message
        assert _history(db, account.id) == []
        assert account.taxpayer_type_l3 == "small_scale"

    def test_update_account_ignores_date_when_type_unchanged(self, db):
        account = _account(db)
        update_account_profile(db, account.id, "改名账本", "small_scale",
                       effective_date=date(2026, 2, 10), basis="未变更", operator="fixture-tax-profile")
        assert account.name == "改名账本"
        assert _history(db, account.id) == []

    def test_update_account_records_change_with_dates(self, db):
        account = _account(db)
        update_account_profile(db, account.id, account.name, "general",
                       effective_date=date(2026, 2, 10), basis="变更登记通知书",
                       operator="fixture-tax-profile")
        rows = _history(db, account.id)
        assert [row.taxpayer_type_l3 for row in rows] == ["small_scale", "general"]
        assert [row.is_initial for row in rows] == [True, False]
        assert rows[0].effective_period == "2025-01"
        assert rows[1].effective_date == date(2026, 2, 10)
        assert rows[1].effective_period == "2026-02"

    def test_empty_account_retirement_validation_preserves_initial_history(self, db):
        account = create_account(db, "待删账本", type="company", code="delete-history",
                                 taxpayer_type=TaxpayerType.SMALL_SCALE, urban_tax_rate_tier="city")
        original = _history(db, account.id)
        assert len(original) == 1 and original[0].is_initial
        validate_empty_account_retirement(db, account)
        assert _history(db, account.id) == original

    def test_change_in_creation_month_keeps_initial_and_change(self, db):
        account = _account(db)
        record_initial_history(db, account, "small_scale",
                               effective_date=date(2025, 1, 15), basis="账本创建")
        record_type_change(db, account, "general",
                           effective_date=date(2025, 1, 20), basis="当月变更")
        rows = _history(db, account.id)
        assert len(rows) == 2
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [
            ("small_scale", True), ("general", False)]

        same_month = load_profile(db, account.id, ref_date=date(2025, 1, 20))
        assert same_month.vat_type == "general"
        with pytest.raises(BusinessError) as failure:
            load_profile(db, account.id, ref_date=date(2025, 1, 14))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "before_baseline"

    def test_record_type_change_requires_effective_date_and_basis(self, db):
        account = _account(db)
        for kwargs in ({"basis": "变更登记"}, {"effective_date": date(2026, 2, 10)}):
            with pytest.raises(BusinessError) as failure:
                record_type_change(db, account, "general", **kwargs)
            assert failure.value.code is ErrorCode.VALIDATION_ERROR
        with pytest.raises(BusinessError) as failure:
            record_type_change(db, account, "general",
                               effective_date=date(2026, 2, 10), basis="  ")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_record_type_change_rejects_same_day_duplicate(self, db):
        account = _account(db)
        record_type_change(db, account, "general",
                           effective_date=date(2026, 6, 17), basis="首次登记")
        with pytest.raises(BusinessError) as failure:
            record_type_change(db, account, "small_scale",
                               effective_date=date(2026, 6, 17), basis="同日再次变更")
        assert failure.value.code is ErrorCode.DUPLICATE_ENTRY
        assert len(_history(db, account.id)) == 2

    def test_record_type_change_same_month_different_days_does_not_merge(self, db):
        account = _account(db)
        first = record_type_change(db, account, "general",
                                   effective_date=date(2026, 6, 10), basis="六月上旬变更")
        second = record_type_change(db, account, "small_scale",
                                    effective_date=date(2026, 6, 20), basis="六月下旬变更")
        rows = _history(db, account.id)
        assert len(rows) == 3
        assert first.id != second.id
        first_row = next(row for row in rows if row.id == first.id)
        assert (first_row.taxpayer_type_l3, first_row.effective_date) == (
            "general", date(2026, 6, 10))
        assert resolve_identity_record(db, account, date(2026, 6, 19))["taxpayer_type_l3"] == "general"
        assert resolve_identity_record(db, account, date(2026, 6, 20))["taxpayer_type_l3"] == "small_scale"

    def test_backdated_change_on_legacy_account_uses_prior_day_baseline(self, db):
        account = _account(db, created_at=datetime(2026, 7, 14))
        change = record_type_change(
            db, account, "general",
            effective_date=date(2026, 6, 17), basis="回溯登记为一般纳税人")
        rows = _history(db, account.id)
        baseline = next(row for row in rows if row.is_initial)
        assert baseline.effective_date == date(2026, 6, 16)
        assert baseline.confirmation_status == "unconfirmed"
        assert change.effective_date == date(2026, 6, 17)
        with pytest.raises(BusinessError) as failure:
            resolve_identity_record(db, account, date(2026, 6, 16))
        assert failure.value.data["reason"] == "unconfirmed"
        assert resolve_identity_record(
            db, account, date(2026, 6, 17))["taxpayer_type_l3"] == "general"

    def test_future_change_is_rejected(self, db, monkeypatch):
        account, _, _ = _switch_account(db)
        monkeypatch.setattr(business_date, "_today", lambda: BASE_TODAY)
        with pytest.raises(BusinessError) as failure:
            record_type_change(
                db, account, "small_scale",
                effective_date=BASE_TODAY + timedelta(days=1), basis="未来转回小规模")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_backdated_change_does_not_drift_current_type(self, db):
        account, _, _ = _switch_account(db)
        record_type_change(
            db, account, "small_scale",
            effective_date=date(2026, 6, 10), basis="补录六月上旬")
        assert account.taxpayer_type_l3 == "general"
        assert resolve_identity_record(
            db, account, date(2026, 10, 30))["taxpayer_type_l3"] == "general"

    def test_backdated_change_does_not_guess_when_current_identity_unconfirmed(self, db):
        """当前身份解析失败时不得直接用新类型覆盖账本类型（S3 去兜底）。"""
        account, _, change = _switch_account(db)
        change.confirmation_status = "unconfirmed"
        change.confirmed_at = None
        db.flush()

        with pytest.raises(BusinessError) as failure:
            record_type_change(
                db, account, "small_scale",
                effective_date=date(2026, 6, 10), basis="补录六月上旬")

        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "unconfirmed"
        assert account.taxpayer_type_l3 == "general"

    def test_initial_history_requires_explicit_type(self, db):
        account = _account(db, taxpayer_type="")
        with pytest.raises(BusinessError) as failure:
            record_initial_history(db, account)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_initial_history_rejects_future_effective_date(self, db, monkeypatch):
        # 基线写未来会把整本账落进 before_baseline；服务层与 schema 共用同一判定。
        account = _account(db)
        monkeypatch.setattr(business_date, "_today", lambda: BASE_TODAY)
        with pytest.raises(BusinessError) as failure:
            record_initial_history(
                db, account, "small_scale",
                effective_date=BASE_TODAY + timedelta(days=1))
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "初始身份生效日期不能晚于今天" in failure.value.data["details"]
        assert _history(db, account.id) == []


class TestPeriodParsing:
    """期间解析：非法输入显式报错，不用“今天”静默顶替。"""

    def test_period_of_non_date_value_raises_explicit_error(self):
        with pytest.raises(BusinessError) as failure:
            _period_of(123)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "期间必须为 YYYY-MM" in failure.value.data["details"]

    def test_period_of_accepts_date_and_period_string(self):
        assert _period_of(date(2026, 6, 15)) == "2026-06"
        assert _period_of("2026-06") == "2026-06"


class TestHistoricalResolution:
    """按生效日解析身份，未知边界拒绝猜测。"""

    def test_resolves_switch_day_boundaries(self, db):
        account, baseline, change = _switch_account(db)

        before = resolve_identity_record(db, account, date(2026, 6, 16))
        assert before == {
            "record_id": baseline.id,
            "taxpayer_type_l3": "small_scale",
            "effective_date": date(2025, 12, 1),
            "effective_period": "2025-12",
            "basis": "公司成立或税务登记日",
            "confirmation_status": "confirmed",
            "is_initial": True,
            "source": "initial",
        }
        after = resolve_identity_record(db, account, date(2026, 6, 17))
        assert after["record_id"] == change.id
        assert after["taxpayer_type_l3"] == "general"
        assert after["effective_date"] == date(2026, 6, 17)
        assert after["confirmation_status"] == "confirmed"
        assert after["is_initial"] is False
        assert after["source"] == "history"

    def test_before_baseline_is_unknown(self, db):
        """早于基线：拒猜，reason 用英文码、消息用中文、data 里带中文标签。"""
        account, _, _ = _switch_account(db)
        failure = _identity_error(db, account, date(2025, 11, 30))
        assert failure.data["reason"] == "before_baseline"
        # 中文标签是唯一锚点：全仓只此一处断 reason_label
        assert failure.data["reason_label"] == "早于基线"
        assert failure.data["account_id"] == account.id
        assert failure.data["ref_date"] == "2025-11-30"
        # 消息全等断言：英文码不得外露，中文原因必须在
        assert failure.message == (
            f"账本 {account.id} 在 2025-11-30 的纳税人身份无法确定（早于基线）；"
            "请通过记账助手补录身份记录，或在身份记录维护接口确认后再试")
        assert "before_baseline" not in failure.message

    def test_historical_record_without_account_raises_no_record(self, db):
        with pytest.raises(BusinessError) as failure:
            historical_taxpayer_type_record(db, None, date(2026, 6, 16))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "no_record"
        assert "无身份记录" in failure.value.message

    def test_no_history_is_unknown(self, db):
        account = _account(db)
        failure = _identity_error(db, account, date(2026, 6, 16))
        assert failure.data["reason"] == "no_record"

    def test_missing_effective_date_blocks_resolution(self, db):
        account = _account(db, taxpayer_type="general")
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="general",
            effective_period="2026-06", confirmation_status="confirmed", is_initial=False))
        db.flush()

        failure = _identity_error(db, account, date(2026, 6, 16))
        assert failure.data["reason"] == "missing_effective_date"

    def test_unconfirmed_record_blocks_only_from_its_date(self, db):
        account = _account(db)
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        _row(db, account.id, "general", date(2026, 6, 17), confirmed=False)

        assert resolve_identity_record(db, account, date(2026, 6, 16))["taxpayer_type_l3"] == "small_scale"
        failure = _identity_error(db, account, date(2026, 6, 17))
        assert failure.data["reason"] == "unconfirmed"

    def test_inferred_baseline_is_not_usable_for_resolution(self, db):
        """首次变更回填的推断基线只留痕，不参与身份判定。

        覆盖推断区间内的多个日期、画像取数和身份段切分三个接缝：
        任何一处把未确认的推断基线当成小规模身份用，本用例就红。
        """
        account = _account(db)
        record_type_change(db, account, "general",
                           effective_date=date(2026, 2, 10), basis="变更登记通知书")
        rows = _history(db, account.id)
        assert len(rows) == 2, f"推断基线 + 变更应共两条记录: {rows}"
        inferred, change = rows
        assert (inferred.effective_date, inferred.confirmation_status) == \
            (date(2025, 1, 15), "unconfirmed")

        blocked = []
        for ref_date in (date(2025, 1, 15), date(2025, 7, 1), date(2026, 1, 20), date(2026, 2, 9)):
            blocked.append(_identity_error(db, account, ref_date).data["reason"])
        assert blocked == ["unconfirmed"] * 4, blocked

        with pytest.raises(BusinessError) as profile_failure:
            load_profile(db, account.id, ref_date=date(2025, 7, 1))
        assert profile_failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert profile_failure.value.data["reason"] == "unconfirmed"

        with pytest.raises(BusinessError) as segment_failure:
            identity_segments(db, account, date(2025, 1, 1), date(2026, 3, 1))
        assert segment_failure.value.data["reason"] == "unconfirmed"

        # 确认后同一条记录才可参与判定：段切分变成推断段 + 已确认变更段两段
        with pytest.raises(BusinessError) as missing_basis:
            confirm_identity_record(db, inferred.id, account_id=account.id)
        assert missing_basis.value.code is ErrorCode.VALIDATION_ERROR
        assert inferred.confirmation_status == "unconfirmed"
        confirm_identity_record(db, inferred.id, account_id=account.id, basis="合成主管机关核实通知")
        segments = identity_segments(db, account, date(2025, 1, 1), date(2026, 3, 1))
        assert len(segments) == 2, segments
        assert [(seg.taxpayer_type, seg.start) for seg in segments] == [
            ("small_scale", date(2025, 1, 15)), ("general", date(2026, 2, 10))]
        assert change.confirmation_status == "confirmed"

    def test_superseded_record_is_ignored(self, db):
        account = _account(db)
        baseline = _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        change = _row(db, account.id, "general", date(2026, 6, 17))

        correction = correct_identity_record(
            db, change.id, effective_date=date(2026, 6, 17),
            taxpayer_type="small_scale", basis="登记表更正")

        assert change.superseded_by_id == correction.id
        assert change.taxpayer_type_l3 == "general"
        resolved = resolve_identity_record(db, account, date(2026, 6, 17))
        assert resolved["record_id"] == correction.id
        assert resolved["taxpayer_type_l3"] == "small_scale"
        assert resolve_identity_record(db, account, date(2026, 6, 16))["record_id"] == baseline.id

    def test_historical_record_keeps_legacy_keys_and_adds_new(self, db):
        account, baseline, _ = _switch_account(db)
        record = historical_taxpayer_type_record(db, account, "2026-06-16")
        assert record["taxpayer_type_l3"] == "small_scale"
        assert record["effective_period"] == "2025-12"
        assert record["is_initial"] is True
        assert record["source"] == "initial"
        assert record["record_id"] == baseline.id
        assert record["effective_date"] == date(2025, 12, 1)
        assert record["basis"] == "公司成立或税务登记日"
        assert record["confirmation_status"] == "confirmed"

    def test_resolve_historical_taxpayer_type_uses_daily_resolver(self, db):
        account, _, _ = _switch_account(db)
        assert resolve_historical_taxpayer_type(db, account, date(2026, 6, 16)) == "small_scale"
        assert resolve_historical_taxpayer_type(db, account, date(2026, 6, 17)) == "general"

    def test_missing_baseline_rejects_guessing(self, db):
        account = _account(db, taxpayer_type="general")
        db.add(models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="general",
            effective_period="2026-01",
        confirmation_status='unconfirmed',
        is_initial=False,
        ))
        db.flush()

        with pytest.raises(BusinessError) as failure:
            load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "missing_effective_date"

        with pytest.raises(BusinessError) as failure:
            resolve_declaration_periods(db, account.id, "2025-06")
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "missing_effective_date"

    def test_no_history_rejects_guessing(self, db):
        account = _account(db, taxpayer_type="small_scale")
        with pytest.raises(BusinessError) as failure:
            load_profile(db, account.id, ref_date=date(2025, 6, 1))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "no_record"

    def test_initial_history_only_covers_from_effective_date(self, db):
        account = _account(db)
        record_initial_history(db, account, "small_scale",
                               effective_date=date(2025, 12, 1), basis="税务登记日")
        assert load_profile(db, account.id, ref_date=date(2025, 12, 1)).vat_type == "small_scale"
        with pytest.raises(BusinessError) as failure:
            load_profile(db, account.id, ref_date=date(2025, 11, 30))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "before_baseline"

    def test_latest_change_wins_after_multiple_days(self, db):
        account = _account(db, taxpayer_type="small_scale")
        _row(db, account.id, "small_scale", date(2025, 1, 1), is_initial=True)
        _row(db, account.id, "general", date(2026, 1, 15))
        _row(db, account.id, "small_scale", date(2026, 6, 10))

        assert load_profile(db, account.id, ref_date=date(2025, 6, 1)).vat_type == "small_scale"
        assert load_profile(db, account.id, ref_date=date(2026, 3, 1)).vat_type == "general"
        assert load_profile(db, account.id, ref_date=date(2026, 7, 1)).vat_type == "small_scale"


class TestCorrection:
    """更正记录：新增一条，旧记录标记被取代。"""

    def test_correction_requires_date_and_basis(self, db):
        account, _, change = _switch_account(db)
        for kwargs in ({"basis": "更正"}, {"effective_date": date(2026, 6, 17)}):
            with pytest.raises(BusinessError) as failure:
                correct_identity_record(db, change.id, taxpayer_type="general", **kwargs)
            assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_correction_of_unknown_record_is_rejected(self, db):
        with pytest.raises(BusinessError) as failure:
            correct_identity_record(
                db, 999999, effective_date=date(2026, 6, 17),
                taxpayer_type="general", basis="更正")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_already_superseded_record_cannot_be_corrected_again(self, db):
        account = _account(db)
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        change = _row(db, account.id, "general", date(2026, 6, 17))
        correct_identity_record(db, change.id, effective_date=date(2026, 6, 17),
                                taxpayer_type="small_scale", basis="第一次更正")
        with pytest.raises(BusinessError) as failure:
            correct_identity_record(db, change.id, effective_date=date(2026, 6, 18),
                                    taxpayer_type="general", basis="第二次更正")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_correction_can_move_effective_date(self, db):
        account = _account(db)
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        change = _row(db, account.id, "general", date(2026, 6, 17))
        correction = correct_identity_record(db, change.id, effective_date=date(2026, 6, 20),
                                             taxpayer_type="general", basis="登记表更正到 6/20")
        assert correction.effective_period == "2026-06"
        assert resolve_identity_record(db, account, date(2026, 6, 19))["taxpayer_type_l3"] == "small_scale"
        assert resolve_identity_record(db, account, date(2026, 6, 20))["taxpayer_type_l3"] == "general"

    def test_correction_syncs_current_account_type(self, db):
        account = _account(db, taxpayer_type="general")
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        change = _row(db, account.id, "general", date(2026, 6, 17))
        correct_identity_record(
            db, change.id, effective_date=date(2026, 6, 17),
            taxpayer_type="small_scale", basis="更正为小规模")
        assert account.taxpayer_type_l3 == "small_scale"

    def test_correction_rejects_record_from_other_account(self, db):
        _, _, change = _switch_account(db, code="switch-a")
        other = _account(db, code="other", taxpayer_type="general")
        with pytest.raises(BusinessError) as failure:
            correct_identity_record(
                db, change.id, account_id=other.id,
                effective_date=date(2026, 6, 17),
                taxpayer_type="general", basis="跨账本更正")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR

    def test_future_correction_is_rejected(self, db, monkeypatch):
        _, _, change = _switch_account(db, code="switch-b")
        monkeypatch.setattr(business_date, "_today", lambda: BASE_TODAY)
        with pytest.raises(BusinessError) as failure:
            correct_identity_record(
                db, change.id, effective_date=BASE_TODAY + timedelta(days=1),
                taxpayer_type="small_scale", basis="未来更正")
        assert failure.value.code is ErrorCode.VALIDATION_ERROR


class TestIdentitySelfService:
    """身份记录列表与确认：维护接口的服务层行为。"""

    def test_list_returns_all_records_with_audit_fields(self, db):
        account = _account(db, taxpayer_type="general")
        baseline = _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        pending = _row(db, account.id, "general", date(2026, 6, 17), confirmed=False)
        correction = _row(db, account.id, "small_scale", date(2026, 6, 18))
        pending.superseded_by_id = correction.id
        db.flush()

        rows = list_identity_records(db, account.id)
        assert [row["id"] for row in rows] == [baseline.id, pending.id, correction.id]
        assert [row["taxpayer_type"] for row in rows] == [
            "small_scale", "general", "small_scale"]
        assert [row["confirmation_status"] for row in rows] == [
            "confirmed", "unconfirmed", "confirmed"]
        assert rows[0] == {
            "id": baseline.id,
            "taxpayer_type": "small_scale",
            "effective_date": date(2025, 12, 1),
            "effective_period": "2025-12",
            "basis": "测试依据",
            "confirmation_status": "confirmed",
            "confirmed_at": CONFIRMED_AT,
            "is_initial": True,
            "superseded_by_id": None,
        }
        assert rows[1]["superseded_by_id"] == correction.id
        assert rows[1]["confirmed_at"] is None

    def test_list_is_account_scoped(self, db):
        first, _, _ = _switch_account(db, code="list-a")
        other = _account(db, code="list-b", taxpayer_type="general")
        other_row = _row(db, other.id, "general", date(2026, 1, 1))
        rows = list_identity_records(db, first.id)
        assert [row["id"] for row in rows] == [row.id for row in _history(db, first.id)]
        assert other_row.id not in [row["id"] for row in rows]

    def test_list_unknown_account_is_rejected(self, db):
        with pytest.raises(BusinessError) as failure:
            list_identity_records(db, 999999)
        assert failure.value.code is ErrorCode.ACCOUNT_NOT_FOUND

    def test_confirm_unconfirmed_record_enables_resolver_and_syncs_current_type(self, db):
        account = _account(db, taxpayer_type="general")
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        pending = _row(db, account.id, "small_scale", date(2026, 6, 17), confirmed=False)
        with pytest.raises(BusinessError) as failure:
            resolve_identity_record(db, account, date(2026, 10, 30))
        assert failure.value.data["reason"] == "unconfirmed"

        with pytest.raises(BusinessError) as missing_basis:
            confirm_identity_record(db, pending.id, account_id=account.id)
        assert missing_basis.value.code is ErrorCode.VALIDATION_ERROR
        assert pending.confirmation_status == "unconfirmed"
        confirmed = confirm_identity_record(db, pending.id, account_id=account.id,
                                            basis="合成税务机关实际核实通知")
        assert confirmed.id != pending.id
        assert pending.confirmation_status == "unconfirmed"
        assert pending.confirmed_at is None
        assert pending.superseded_by_id == confirmed.id
        assert confirmed.basis == "合成税务机关实际核实通知"
        assert confirmed.confirmation_status == "confirmed"
        assert confirmed.confirmed_at is not None
        assert account.taxpayer_type_l3 == "small_scale"
        resolved = resolve_identity_record(db, account, date(2026, 10, 30))
        assert resolved["record_id"] == confirmed.id
        assert resolved["taxpayer_type_l3"] == "small_scale"

    def test_confirm_already_confirmed_record_is_rejected(self, db):
        account, baseline, _ = _switch_account(db)
        with pytest.raises(BusinessError) as failure:
            confirm_identity_record(db, baseline.id, account_id=account.id)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "已确认" in failure.value.message

    def test_confirm_superseded_record_is_rejected(self, db):
        account, _, change = _switch_account(db)
        correction = correct_identity_record(
            db, change.id, effective_date=date(2026, 6, 17),
            taxpayer_type="general", basis="登记表更正")
        change.confirmation_status = "unconfirmed"
        db.flush()
        with pytest.raises(BusinessError) as failure:
            confirm_identity_record(db, change.id, account_id=account.id)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "已被更正" in failure.value.message
        assert correction.superseded_by_id is None

    def test_confirm_rejects_record_from_other_account(self, db):
        _, _, change = _switch_account(db, code="confirm-a")
        other = _account(db, code="confirm-b", taxpayer_type="general")
        with pytest.raises(BusinessError) as failure:
            confirm_identity_record(db, change.id, account_id=other.id)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "不存在" in failure.value.message

    def test_confirm_record_without_effective_date_is_rejected(self, db):
        account = _account(db)
        row = models.TaxpayerTypeHistory(
            account_id=account.id, taxpayer_type_l3="small_scale",
            effective_period="2026-06", basis="旧库记录",
            confirmation_status="unconfirmed", is_initial=True)
        db.add(row)
        db.flush()
        with pytest.raises(BusinessError) as failure:
            confirm_identity_record(db, row.id, account_id=account.id)
        assert failure.value.code is ErrorCode.VALIDATION_ERROR
        assert "生效日期" in failure.value.message
        assert row.confirmation_status == "unconfirmed"


class TestIdentitySegments:
    """按身份边界把区间切成左闭右开段。"""

    def test_split_range_at_switch_date(self, db):
        account, baseline, change = _switch_account(db)
        segments = identity_segments(db, account, date(2026, 4, 1), date(2026, 7, 1))
        assert [(start, end, record["taxpayer_type_l3"]) for start, end, _, record in segments] == [
            (date(2026, 4, 1), date(2026, 6, 17), "small_scale"),
            (date(2026, 6, 17), date(2026, 7, 1), "general"),
        ]
        assert [record["record_id"] for _, _, _, record in segments] == [baseline.id, change.id]

    def test_single_identity_returns_one_segment(self, db):
        account, baseline, _ = _switch_account(db)
        segments = identity_segments(db, account, date(2025, 12, 1), date(2026, 6, 17))
        assert len(segments) == 1
        start, end, taxpayer_type, record = segments[0]
        assert (start, end, taxpayer_type) == (date(2025, 12, 1), date(2026, 6, 17), "small_scale")
        assert record["record_id"] == baseline.id

    def test_unconfirmed_boundary_raises(self, db):
        account = _account(db)
        _row(db, account.id, "small_scale", date(2025, 12, 1), is_initial=True)
        _row(db, account.id, "general", date(2026, 6, 17), confirmed=False)
        with pytest.raises(BusinessError) as failure:
            identity_segments(db, account, date(2026, 4, 1), date(2026, 7, 1))
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "unconfirmed"

    def test_start_before_baseline_clamps_to_baseline(self, db):
        account, _, _ = _switch_account(db)
        segments = identity_segments(db, account, date(2025, 11, 1), date(2026, 1, 1))
        assert len(segments) == 1
        assert segments[0][0] == date(2025, 12, 1)
        assert segments[0][2] == "small_scale"

    def test_window_entirely_before_baseline_returns_empty(self, db):
        account, _, _ = _switch_account(db)
        assert identity_segments(db, account, date(2025, 9, 1), date(2025, 11, 1)) == []

    def test_inverted_range_returns_empty(self, db):
        account, _, _ = _switch_account(db)
        assert identity_segments(db, account, date(2026, 7, 1), date(2026, 4, 1)) == []


class TestCreationPaths:
    """真实建账入口与待办身份读取。"""

    def test_create_account_command_writes_initial_history(self, command_session):
        db = command_session
        from tests.factories import ensure_default_account
        from commands.base import dispatch
        from instance_identity import get_runtime_identity
        from ledger_authority import bind_workspace_authority, workspace_authority_scope
        from test_support.auth import ensure_test_admin, issue_test_token
        existing = ensure_default_account(db, account_id=1, code="workspace-admin")
        user = ensure_test_admin(db, account_id=existing.id)
        token = issue_test_token(db, user)
        cmd = CreateAccount(account_id=0, name="命令账本", code="cmd-account",
                            taxpayer_type="general", urban_tax_rate_tier="city", type='company', operator='user')
        with pytest.raises(BusinessError) as missing_auth:
            dispatch(cmd, db)
        assert missing_auth.value.code is ErrorCode.AUTH_REQUIRED
        proof = bind_workspace_authority(get_runtime_identity()["instance_id"], token)
        with workspace_authority_scope(proof):
            account = dispatch(cmd, db)
        rows = _history(db, account.id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("general", True)]
        assert rows[0].confirmation_status == "confirmed"
        assert rows[0].effective_date == account.created_at.date()

    def test_bootstrap_writes_initial_history(self, db):
        result = bootstrap_init(BootstrapInitRequest(taxpayer_type="small_scale", urban_tax_rate_tier="city"), None, db)
        rows = _history(db, result["account_id"])
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]
        assert rows[0].confirmation_status == "confirmed"
        assert rows[0].basis == "账本创建"

    def test_register_writes_initial_history(self, db):
        result = register(InitialSetupRequest(username="new-user", password="test-password-123", taxpayer_type="small_scale", urban_tax_rate_tier="city"), None, db)
        rows = _history(db, result.account_id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]
        assert rows[0].confirmation_status == "confirmed"

    def test_auto_login_writes_initial_history(self, db, monkeypatch):
        # 首次初始化的口令只来自 AUTO_LOGIN_PASSWORD（#243），没有默认值可蹭
        monkeypatch.setenv("AUTO_LOGIN_PASSWORD", "测试口令")
        result = auto_login(AutoLoginSetupRequest(taxpayer_type="small_scale", urban_tax_rate_tier="city"), None, db)
        rows = _history(db, result.account_id)
        assert [(row.taxpayer_type_l3, row.is_initial) for row in rows] == [("small_scale", True)]
        assert rows[0].confirmation_status == "confirmed"

    def test_taxpayer_identity_uses_initial_record(self, db):
        account = _account(db, taxpayer_type="general")
        _row(db, account.id, "small_scale", date(2025, 1, 1), is_initial=True)
        _row(db, account.id, "general", date(2026, 1, 15))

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


class TestIdentityMigration:
    """旧表自动加列：日期字段可空，依据空串，确认状态默认未确认。"""

    def test_auto_migrate_adds_identity_columns_to_legacy_table(self, db):
        engine = db.get_bind()
        with engine.connect() as conn:
            conn.execute(text("DROP TABLE taxpayer_type_history"))
            conn.execute(text(
                "CREATE TABLE taxpayer_type_history ("
                "id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, "
                "taxpayer_type_l3 VARCHAR(20) NOT NULL, "
                "effective_period VARCHAR(7) NOT NULL, "
                "is_initial BOOLEAN NOT NULL, changed_at DATETIME)"
            ))
            conn.execute(text(
                "INSERT INTO taxpayer_type_history "
                "(id, account_id, taxpayer_type_l3, effective_period, is_initial, changed_at) "
                "VALUES (1, 1, 'general', '2026-06', 0, '2026-07-01 00:00:00')"
            ))
            conn.commit()

        auto_migrate.run(engine, Base)

        columns = {column["name"] for column in inspect(engine).get_columns("taxpayer_type_history")}
        assert {"effective_date", "basis", "confirmation_status",
                "confirmed_at", "superseded_by_id"} <= columns
        with engine.connect() as conn:
            row = conn.execute(text(
                "SELECT effective_date, basis, confirmation_status, confirmed_at, superseded_by_id "
                "FROM taxpayer_type_history WHERE id = 1"
            )).one()
        assert row[0] is None
        assert row[1] == ""
        assert row[2] == "unconfirmed"
        assert row[3] is None
        assert row[4] is None


class TestPeriodIdentity:
    """期间起点早于基线时按首条身份解析，整段早于基线仍阻断。"""

    def test_period_starting_before_baseline_uses_first_identity(self, db):
        account = _account(db, created_at=datetime(2026, 10, 30),
                           taxpayer_type="small_scale")
        _row(db, account.id, "small_scale", date(2026, 10, 30), is_initial=True)
        identity = resolve_identity_for_period(
            db, account, date(2026, 10, 1), date(2026, 10, 31))
        assert identity["taxpayer_type_l3"] == "small_scale"
        with pytest.raises(BusinessError) as failure:
            resolve_identity_for_period(
                db, account, date(2026, 1, 1), date(2026, 3, 31))
        assert failure.value.data["reason"] == "before_baseline"
