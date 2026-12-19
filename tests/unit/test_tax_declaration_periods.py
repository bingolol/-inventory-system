"""申报属期按身份生效边界解析（#78）。"""
from datetime import date, datetime
from decimal import Decimal

import pytest

import models
import models_finance
from crud.finance.tax_declarations import (
    compute_carry_forward, compute_vat_transfer_out_ytd, load_declared_values,
    resolve_declaration_periods,
)
from services.vat_periods import is_legacy_period, resolve_vat_period
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from account_codes import VAT_INPUT, VAT_UNPAID
from policy.entity_profile import build_profile
from services.taxpayer_history import record_type_change
from tests.factories import ensure_default_account


def _switch_to_general(db, account, effective_date=date(2026, 6, 17)):
    record_type_change(db, account, "general",
                       effective_date=effective_date, basis="税务事项通知书")
    db.flush()


def _declaration(db, account_id, period, taxpayer_type, start, end,
                 revenue=Decimal("100.00")):
    row = models_finance.VATDeclaration(
        account_id=account_id, period=period, taxpayer_type=taxpayer_type,
        total_revenue_l1=revenue, output_tax_l1=Decimal("1.00"),
        input_tax_l1=Decimal("0.00"), vat_payable_l1=Decimal("1.00"),
        carry_forward_l1=Decimal("0.00"), period_start=start, period_end=end,
        verification_status="pending",
        snapshot_at=datetime(2026, 7, 1, 9, 0),
    )
    db.add(row)
    db.flush()
    return row


def _move_line(db, ledger_id, code, amount, day, state="posted", side="debit",
               source_type=None):
    account = db.query(models_finance.LedgerAccount).filter_by(
        ledger_id=ledger_id, code=code).one()
    move = models_finance.AccountMove(
        ledger_id=ledger_id, name=f"TEST-{day.isoformat()}-{code}",
        move_type="test", date_l1=day, state=state, source_type=source_type,
    )
    db.add(move)
    db.flush()
    debit = amount if side == "debit" else Decimal("0")
    credit = amount if side == "credit" else Decimal("0")
    db.add(models_finance.AccountMoveLine(
        move_id=move.id, ledger_account_id=account.id,
        debit_l2=debit, credit_l2=credit, amount_residual_l2=amount,
    ))
    db.flush()


class TestResolveVatPeriod:
    """属期类型与区间由身份历史决定，格式只决定日历范围。"""

    def test_small_scale_quarter_stops_before_switch(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account)

        resolved = resolve_vat_period(db, account.id, "2026-Q2")

        assert resolved["taxpayer_type"] == "small_scale"
        assert resolved["period_start"] == date(2026, 4, 1)
        assert resolved["period_end"] == date(2026, 6, 16)
        assert resolved["end_at"] == datetime(2026, 6, 17)

    def test_general_month_starts_at_switch(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account)

        resolved = resolve_vat_period(db, account.id, "2026-06")

        assert resolved["taxpayer_type"] == "general"
        assert resolved["period_start"] == date(2026, 6, 17)
        assert resolved["period_end"] == date(2026, 6, 30)
        assert resolved["start_at"] == datetime(2026, 6, 17)

    def test_explicit_type_conflicting_with_identity_is_rejected(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account)

        with pytest.raises(BusinessError) as failure:
            resolve_vat_period(db, account.id, "2026-Q2", "general")
        assert failure.value.code is ErrorCode.VAT_PERIOD_TYPE_MISMATCH

    def test_month_period_with_small_scale_identity_is_rejected(self, db):
        account = ensure_default_account(db)

        with pytest.raises(BusinessError) as failure:
            resolve_vat_period(db, account.id, "2026-03")
        assert failure.value.code is ErrorCode.VAT_PERIOD_TYPE_MISMATCH

    def test_quarter_period_with_general_identity_is_rejected(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account, effective_date=date(2026, 1, 1))

        with pytest.raises(BusinessError) as failure:
            resolve_vat_period(db, account.id, "2026-Q1")
        assert failure.value.code is ErrorCode.VAT_PERIOD_TYPE_MISMATCH

    def test_identity_without_record_is_rejected(self, db):
        """无身份历史记录 → 拒猜，报 TAXPAYER_IDENTITY_UNCONFIRMED(no_record)。

        原名字叫 is_readable，与实际断言（拒绝）语义相反，已改正。
        """
        account = models.Account(name="无身份账本", code="no-identity",
                                 type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()

        with pytest.raises(BusinessError) as failure:
            resolve_vat_period(db, account.id, "2026-Q2")
        assert failure.value.code is ErrorCode.TAXPAYER_IDENTITY_UNCONFIRMED
        assert failure.value.data["reason"] == "no_record"


class TestLegacyDeclaration:
    """已保存快照不改写，只按当前确认边界标记旧口径。"""

    @pytest.mark.parametrize(
        "period,decl_type,start,end,expected_legacy",
        [
            ("2026-Q2", "small_scale", date(2026, 4, 1), date(2026, 5, 31), True),
            ("2026-Q2", "small_scale", date(2026, 4, 1), date(2026, 6, 16), False),
            ("2026-06", "small_scale", date(2026, 6, 17), date(2026, 6, 30), True),
        ],
        ids=["旧口径区间", "贴合当前边界", "类型与边界冲突"],
    )
    def test_saved_snapshot_legacy_judgement(self, db, period, decl_type, start, end,
                                             expected_legacy):
        account = ensure_default_account(db)
        _switch_to_general(db, account)
        row = _declaration(db, account.id, period, decl_type, start, end)

        assert is_legacy_period(db, account.id, row) is expected_legacy

    def test_unknown_identity_cannot_be_judged(self, db):
        account = models.Account(name="无身份账本", code="no-identity",
                                 type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city')
        db.add(account)
        db.flush()
        row = _declaration(db, account.id, "2026-Q2", "small_scale",
                           date(2026, 4, 1), date(2026, 5, 31))

        assert is_legacy_period(db, account.id, row) is None


class TestDeclarationSnapshotAnchor:
    """核对月按覆盖该期的身份选快照，切换月不读季度快照。"""

    def test_switch_month_loads_its_own_snapshot(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account)
        _declaration(db, account.id, "2026-Q2", "small_scale",
                     date(2026, 4, 1), date(2026, 6, 16), revenue=Decimal("100.00"))
        _declaration(db, account.id, "2026-06", "general",
                     date(2026, 6, 17), date(2026, 6, 30), revenue=Decimal("300.00"))

        vat_period, income_period = resolve_declaration_periods(db, account.id, "2026-06")
        assert (vat_period, income_period) == ("2026-06", "2026-Q2")
        assert load_declared_values(db, account.id, "2026-06")["sales"] == Decimal("300.00")

    def test_month_in_small_segment_loads_quarter_snapshot(self, db):
        account = ensure_default_account(db)
        _switch_to_general(db, account)
        _declaration(db, account.id, "2026-Q2", "small_scale",
                     date(2026, 4, 1), date(2026, 6, 16), revenue=Decimal("100.00"))

        vat_period, _ = resolve_declaration_periods(db, account.id, "2026-05")
        assert vat_period == "2026-Q2"
        assert load_declared_values(db, account.id, "2026-05")["sales"] == Decimal("100.00")


class TestCarryForwardCutoff:
    """留抵只看到切换前一日 23:59:59，切换当日归新一般纳税人属期。"""

    def test_cutoff_stops_at_day_before_switch(self, db):
        account = ensure_default_account(db)
        ledger = db.query(models_finance.Ledger).filter_by(code=account.code).one()
        _move_line(db, ledger.id, "222102", Decimal("100.00"), date(2026, 6, 16))
        _move_line(db, ledger.id, "222102", Decimal("50.00"), date(2026, 6, 17))
        profile = build_profile(account, vat_type_override="general")

        carry = compute_carry_forward(
            db, account, datetime(2026, 6, 17, 0, 0, 0), profile)

        assert carry == Decimal("100.00")


class TestCarryForwardPostedOnly:
    """留抵只认已过账凭证：draft 不进计算，posted 金额照常计入。"""

    def test_draft_input_move_is_excluded(self, db):
        account = ensure_default_account(db)
        ledger = db.query(models_finance.Ledger).filter_by(code=account.code).one()
        _move_line(db, ledger.id, "222102", Decimal("70.00"),
                   date(2026, 6, 16), state="draft")
        _move_line(db, ledger.id, "222102", Decimal("100.00"), date(2026, 6, 16))
        profile = build_profile(account, vat_type_override="general")

        carry = compute_carry_forward(
            db, account, datetime(2026, 6, 17, 0, 0, 0), profile)

        assert carry == Decimal("100.00")

    def test_draft_input_credit_move_is_excluded(self, db):
        """draft 的进项贷方（如未过账的冲减）不抵减留抵。"""
        account = ensure_default_account(db)
        ledger = db.query(models_finance.Ledger).filter_by(code=account.code).one()
        _move_line(db, ledger.id, "222102", Decimal("100.00"), date(2026, 6, 16))
        _move_line(db, ledger.id, "222102", Decimal("30.00"),
                   date(2026, 6, 16), state="draft", side="credit")
        profile = build_profile(account, vat_type_override="general")

        carry = compute_carry_forward(
            db, account, datetime(2026, 6, 17, 0, 0, 0), profile)

        assert carry == Decimal("100.00")


class TestVatTransferOutYtd:
    """本年累计转出只认已过账的 vat_transfer_out 凭证：draft 不计入，posted 计入。"""

    def test_draft_transfer_move_is_excluded(self, db):
        account = ensure_default_account(db)
        ledger = db.query(models_finance.Ledger).filter_by(code=account.code).one()
        _move_line(db, ledger.id, VAT_UNPAID, Decimal("25.00"),
                   date(2026, 5, 15), state="draft", side="credit",
                   source_type=EntityType.VAT_TRANSFER_OUT.value)
        _move_line(db, ledger.id, VAT_UNPAID, Decimal("40.00"),
                   date(2026, 5, 15), state="posted", side="credit",
                   source_type=EntityType.VAT_TRANSFER_OUT.value)

        transferred = compute_vat_transfer_out_ytd(db, account.id, 2026, 3)

        assert transferred == Decimal("40.00")

    def test_transfer_out_only_counts_unpaid_vat_through_quarter_end(self, db):
        account = ensure_default_account(db)
        ledger = db.query(models_finance.Ledger).filter_by(code=account.code).one()
        for day, code, amount in (
            (date(2025, 12, 31), VAT_UNPAID, "10"),
            (date(2026, 1, 1), VAT_UNPAID, "40"),
            (date(2026, 6, 30), VAT_UNPAID, "60"),
            (date(2026, 6, 15), VAT_INPUT, "9"),
            (date(2026, 7, 1), VAT_UNPAID, "80"),
        ):
            _move_line(db, ledger.id, code, Decimal(amount), day, side="credit",
                       source_type=EntityType.VAT_TRANSFER_OUT.value)
        assert compute_vat_transfer_out_ytd(db, account.id, 2026, 2) == Decimal("100.00")

    def test_transfer_out_does_not_pay_a_later_small_scale_period(self, db):
        from commands.tax_declaration_commands import compute_vat_declaration_facts
        from crud.finance.tax_declarations import tax_paid_amount
        from finance_integration import post_journal

        account = ensure_default_account(db, taxpayer_type="general", identity="confirmed")
        assert compute_vat_transfer_out_ytd(db, account.id, 2026, 1) is None
        source = EntityType.VAT_TRANSFER_OUT.value
        post_journal(db, account.id, source, {
            "amount": Decimal("180.00"), "date": date(2026, 6, 30),
            "source_model": source, "source_id": 1,
        })
        record_type_change(db, account, "small_scale", effective_date=date(2026, 7, 1),
                           basis="测试身份变更")
        db.flush()
        period = "2026-Q3"
        resolved = resolve_vat_period(db, account.id, period)
        facts = compute_vat_declaration_facts(db, account.id, period, resolved)
        assert compute_vat_transfer_out_ytd(db, account.id, 2026, 3) == Decimal("180.00")
        assert facts["taxpayer_type"] == "small_scale"
        assert facts["vat_result"].tax_payable == Decimal("0.00")
        assert tax_paid_amount(db, account.id, "vat", period) == Decimal("0.00")
