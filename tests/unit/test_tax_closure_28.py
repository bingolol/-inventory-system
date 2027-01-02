"""Issue #28 报税与财务闭环 — 失败测试先行

覆盖：
1. 所得税申报快照：生成、重复拒绝、force 覆盖、第32行口径校验
2. 缴款归属：强制关联申报快照、按税种派生借方、附加税三行、金额必须相等
3. 核对闭环：自动装载申报值，no_data / mismatch / ok
4. 追加范围：移除 222104、费用映射 6403/6801
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from test_support import command_session as command_fixtures

import models
import models_finance
from commands.base import dispatch
from commands.cash_commands import CreateExpense, CreatePayment
from commands.tax_declaration_commands import DeclareIncomeTax, DeclareSurcharge, DeclareVAT
from crud.finance import generate_income_tax_prepayment
from services.report_statements import read_balance_sheet
from crud.finance.tax_declarations import derive_tax_status
from engine_tax_check import TaxCheckEngine
from errors import BusinessError, ErrorCode
from finance_integration import CHART_OF_ACCOUNTS, EXPENSE_ACCOUNT_CODE_MAP, post_journal
from models_finance import (
    AccountMove, AccountMoveLine, Ledger, LedgerAccount, LedgerAccountBalance,
    SurchargeDeclaration, VATDeclaration,
)
from schemas.expense import ExpenseCreate
from schemas.payment import PaymentCreate
from tests.factories import ensure_default_account
from utils import _d, Q2
from utils.period import parse_period_bounds, period_hash
from services.accounting_periods import ensure_open_period


db = command_fixtures.signed_db


def _account_id(db, ledger):
    return db.query(models.Account).filter_by(code=ledger.code).one().id


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    # 缴款测试需要期初现金，否则 1001/1002 余额不足无法过账
    cash_account = _la(db, "1001")
    cash_balance = db.query(LedgerAccountBalance).filter(
        LedgerAccountBalance.ledger_account_id == cash_account.id,
    ).one()
    cash_balance.balance_l4 = Decimal("100000")
    cash_balance.debit_total_l4 = Decimal("100000")
    # 公司缴款必须落到本账本已核实的银行账户，不能按首户或同额推断。
    db.add(models.BankAccount(id=1, account_id=1, bank_name="测试银行",
                              account_number="TAX-28-001", balance_l4=Decimal("100000")))
    db.flush()
    return ledger


def _la(db, code):
    return db.query(LedgerAccount).join(Ledger, LedgerAccount.ledger_id == Ledger.id).filter(
        Ledger.code == "test", LedgerAccount.code == code,
    ).one()


def _manual_move(db, lines, move_date=date(2026, 9, 30), name="测试凭证"):
    ledger = db.query(Ledger).filter(Ledger.code == "test").one()
    move = AccountMove(ledger_id=ledger.id, name=name, move_type="manual",
                       date_l1=move_date, state="posted")
    db.add(move)
    db.flush()
    for code, debit, credit in lines:
        db.add(AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, code).id,
                               debit_l2=debit, credit_l2=credit))
    db.flush()
    return move


def _vat_declaration(db, period="2026-Q3", payable=Decimal("100"), taxpayer="small_scale"):
    period_start, period_end = parse_period_bounds(period)
    decl = VATDeclaration(
        account_id=1, period=period, taxpayer_type=taxpayer,
        total_revenue_l1=Decimal("0"), output_tax_l1=payable,
        # #329 小规模快照带专票拆分数（该场景无票面明细，与总数一致）；
        # 缺此列的存量快照在核对里按显式缺口 no_data，不回落总数
        output_tax_special_l1=payable,
        input_tax_l1=Decimal("0"), vat_payable_l1=payable,
        carry_forward_l1=Decimal("0"),
        period_start=period_start, period_end=period_end,
        verification_status='pending',
    )
    db.add(decl)
    db.flush()
    return decl


def _surcharge_declaration(db, period="2026-Q3", urban=Decimal("7"), education=Decimal("3"),
                           local=Decimal("2")):
    vat = db.query(VATDeclaration).filter_by(account_id=1, period=period,
                                             is_current=True).one_or_none()
    if vat is None:
        vat = _vat_declaration(db, period=period, payable=Decimal("100"))
    decl = SurchargeDeclaration(
        account_id=1, period=period, vat_declaration_id=vat.id,
        vat_payable_l1=Decimal("100"), urban_construction_tax_l1=urban,
        education_surcharge_l1=education, local_education_surcharge_l1=local,
        total_l1=urban + education + local, status="posted",
    verification_status='pending',
    )
    db.add(decl)
    db.flush()
    return decl


def _post_period_vat_transfer(db, ledger):
    # The accounting transfer belongs to the actual September period, not an
    # inferred declaration ID. This also permits the historical identity-switch
    # test to prove that payment uses its original declaration's tax identity.
    source_period = ensure_open_period(db, ledger.id, "2026-09")
    move = post_journal(db, 1, "vat_transfer_out", {
        "amount": Decimal("100"), "date": source_period.date_end,
        "source_model": "vat_transfer_out",
        "source_id": period_hash(source_period.name, "vat_xfer"),
        "account_period_id": source_period.id,
    })
    assert move.ledger_id == ledger.id
    assert move.account_period_id == source_period.id and move.tax_declaration_id is None
    assert move.date_l1 == source_period.date_end == date(2026, 9, 30)
    assert len(move.line_ids) == 2
    assert {(line.ledger_account_id, line.debit_l2, line.credit_l2) for line in move.line_ids} == {
        (_la(db, "222106").id, Decimal("100"), Decimal("0")),
        (_la(db, "222107").id, Decimal("0"), Decimal("100")),
    }
    return move


def _tax_payment(db, amount, tax_type, tax_period, payment_date=None):
    data = PaymentCreate(
        payment_type="tax", related_entity_type="tax_payable", related_entity_id=0,
        amount=amount, payment_date=payment_date or datetime(2026, 10, 10),
        tax_type=tax_type, tax_period=tax_period, withholding_tax_amount=Decimal("0"),
        payment_method="company", bank_account_id=1,
    )
    return dispatch(CreatePayment(account_id=1, operator="user", data=data), db)


def _payment_lines(db, payment_id):
    move = db.query(AccountMove).filter(
        AccountMove.source_type == "payment", AccountMove.source_id == payment_id,
    ).one()
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    return [(la.code, _d(line.debit_l2), _d(line.credit_l2)) for line, la in rows]


def _payment(db, payment_id):
    return db.query(models.Payment).filter(models.Payment.id == payment_id).one()


def _income_declaration(db, period, *, declared_prepaid, tax_supplement,
                        actual_tax_payable):
    row = models_finance.IncomeTaxDeclaration(
        account_id=1, period=period,
        period_start=date(2026, 1, 1), period_end=date(2026, 3, 31),
        income_type="small_micro",
        operating_revenue_l1=Decimal("0"), operating_cost_l1=Decimal("0"),
        tax_and_surcharge_l1=Decimal("0"), operating_expenses_l1=Decimal("0"),
        actual_profit_l1=Decimal("0"), tax_rate_l1=Decimal("0.0500"),
        tax_payable_l1=actual_tax_payable,
        reduction_amount_l1=Decimal("0"),
        actual_tax_payable_l1=actual_tax_payable,
        declared_prepaid_cumulative_l1=declared_prepaid,
        special_business_prepaid_l1=Decimal("0"),
        tax_supplement_l1=tax_supplement,
        form_version="A200000", source_evidence="测试",
        notes="", declared_at=datetime(2026, 4, 10),
        snapshot_at=datetime(2026, 4, 10),
    )
    db.add(row)
    db.flush()
    return row


class TestIncomeTaxDeclaration:
    def test_declaration_matches_income_statement(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        _manual_move(db, [("6601", Decimal("2000"), Decimal("0")),
                          ("2202", Decimal("0"), Decimal("2000"))], name="费用")

        system = generate_income_tax_prepayment(db, 1, 2026, 3)
        result = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
        special_business_prepaid=Decimal("0")), db)

        decl = result["declaration"]
        assert decl["period"] == "2026-Q3"
        assert decl["operating_revenue_l1"] == system["operating_revenue"].quantize(Q2)
        assert decl["operating_cost_l1"] == system["operating_cost"].quantize(Q2)
        assert decl["actual_profit_l1"] == system["actual_profit"].quantize(Q2)
        # 官方字段未录入：declaration 官方列保持 NULL 缺项待核，
        # 系统测算值只在 system_estimate 单列，不顶替官方列
        assert decl["actual_tax_payable_l1"] is None
        assert decl["tax_supplement_l1"] is None
        assert result["system_estimate"]["actual_tax_payable"] == system["actual_tax_payable"].quantize(Q2)

        row = db.query(models_finance.IncomeTaxDeclaration).filter_by(
            account_id=_account_id(db, ledger), period="2026-Q3",
        ).one()
        assert row.actual_tax_payable_l1 is None
        assert row.tax_supplement_l1 is None

    def test_duplicate_rejected_and_force_replaces(self, db, ledger):
        first = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
        special_business_prepaid=Decimal("0")), db)
        with pytest.raises(BusinessError) as failure:
            dispatch(DeclareIncomeTax(
                account_id=1, operator="user", period="2026-Q3",
                declared_prepaid_cumulative=Decimal("0"),
            special_business_prepaid=Decimal("0")), db)
        assert failure.value.code is ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED

        old_id = first["declaration"]["id"]
        with pytest.raises(BusinessError) as stale:
            dispatch(DeclareIncomeTax(account_id=1, operator="user", period="2026-Q3",
                force=True, expected_current_id=old_id + 1000,
                revision_reason="核对原申报", source_evidence="合成更正回执",
                declared_prepaid_cumulative=Decimal("0"), special_business_prepaid=Decimal("0")), db)
        assert stale.value.code is ErrorCode.VALIDATION_ERROR
        second = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3", force=True,
            expected_current_id=old_id, revision_reason="核对原申报",
            source_evidence="合成更正回执",
            declared_prepaid_cumulative=Decimal("0"),
            special_business_prepaid=Decimal("0")), db)
        rows = db.query(models_finance.IncomeTaxDeclaration).filter_by(
            account_id=_account_id(db, ledger), period="2026-Q3",
        ).order_by(models_finance.IncomeTaxDeclaration.id).all()
        assert len(rows) == 2 and rows[0].id == old_id and not rows[0].is_current
        assert rows[1].id == second["declaration"]["id"] and rows[1].is_current
        assert rows[1].supersedes_id == old_id and rows[1].revision_reason == "核对原申报"

    def test_line_32_must_follow_a200000_formula(self, db, ledger):
        # 公式核验只用官方字段：官方实际应纳 0、累计已预缴 0 → 应补应为 0，
        # 官方应补录入 999999 自相矛盾 → 拒绝
        with pytest.raises(BusinessError) as exc1:
            dispatch(DeclareIncomeTax(
                account_id=1, operator="user", period="2026-Q3",
                declared_prepaid_cumulative=Decimal("0"),
                actual_tax_payable=Decimal("0"),
                tax_supplement=Decimal("999999"),
            special_business_prepaid=Decimal("0")), db)
        assert exc1.value.code is ErrorCode.VALIDATION_ERROR, exc1.value.code

    def test_quarter_period_required(self, db, ledger):
        with pytest.raises(BusinessError) as exc2:
            dispatch(DeclareIncomeTax(
                account_id=1, operator="user", period="2026-09",
                declared_prepaid_cumulative=Decimal("0"),
            special_business_prepaid=Decimal("0")), db)
        assert exc2.value.code is ErrorCode.VALIDATION_ERROR, exc2.value.code


class TestTaxPaymentAttribution:
    def test_duplicate_vat_declaration_uses_override_code(self, db, ledger):
        dispatch(DeclareVAT(
            account_id=1, operator="user", period="2026-Q3",
            taxpayer_type="small_scale",
        ), db)
        with pytest.raises(BusinessError) as failure:
            dispatch(DeclareVAT(
                account_id=1, operator="user", period="2026-Q3",
                taxpayer_type="small_scale",
            ), db)
        assert failure.value.code is ErrorCode.DECLARATION_OVERRIDE_CONFIRM_REQUIRED

    def test_tax_payment_requires_declaration_snapshot(self, db, ledger):
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        assert failure.value.code is ErrorCode.TAX_NOT_DECLARED
        assert "申报" in str(failure.value)

    def test_small_scale_vat_payment_debits_222103(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        result = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        payment = _payment(db, result["entity_id"])

        assert payment.tax_type == "vat"
        assert payment.tax_period == "2026-Q3"
        lines = _payment_lines(db, payment.id)
        assert ("222103", Decimal("100.00"), Decimal("0.00")) in lines
        assert ("1002", Decimal("0.00"), Decimal("100.00")) in lines

    def test_general_vat_payment_debits_222107_after_transfer_out(self, db, ledger):
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "general"
        ledger.taxpayer_type_l3 = "general"
        db.flush()
        _vat_declaration(db, period="2026-09", payable=Decimal("100"), taxpayer="general")
        _post_period_vat_transfer(db, ledger)

        result = _tax_payment(db, Decimal("100"), "vat", "2026-09")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222107", Decimal("100.00"), Decimal("0.00")) in lines

    def test_vat_transfer_without_explicit_source_rejected_without_posting(self, db, ledger):
        # A real matching September declaration is not permission to guess its ID.
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "general"
        ledger.taxpayer_type_l3 = "general"
        db.flush()
        _vat_declaration(db, period="2026-09", payable=Decimal("100"), taxpayer="general")
        period = ensure_open_period(db, ledger.id, "2026-09")
        before = (db.query(AccountMove).count(), db.query(AccountMoveLine).count(),
                  db.query(models.Payment).count(), db.query(models.BankTransaction).count())
        balances = [(row.ledger_account_id, row.balance_l4, row.debit_total_l4, row.credit_total_l4)
                    for row in db.query(LedgerAccountBalance).order_by(LedgerAccountBalance.id)]
        with pytest.raises(BusinessError) as failure:
            post_journal(db, 1, "vat_transfer_out", {
                "amount": Decimal("100"), "date": period.date_end,
                "source_model": "vat_transfer_out", "source_id": period_hash(period.name, "vat_xfer"),
            })
        assert failure.value.code is ErrorCode.DATA_INTEGRITY_ERROR
        assert (db.query(AccountMove).count(), db.query(AccountMoveLine).count(),
                db.query(models.Payment).count(), db.query(models.BankTransaction).count()) == before
        assert [(row.ledger_account_id, row.balance_l4, row.debit_total_l4, row.credit_total_l4)
                for row in db.query(LedgerAccountBalance).order_by(LedgerAccountBalance.id)] == balances
        _post_period_vat_transfer(db, ledger)

    def test_general_vat_payment_rejected_without_transfer_out(self, db, ledger):
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "general"
        ledger.taxpayer_type_l3 = "general"
        db.flush()
        _vat_declaration(db, period="2026-09", payable=Decimal("100"), taxpayer="general")
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("100"), "vat", "2026-09")
        assert failure.value.code is ErrorCode.VAT_TRANSFER_OUT_MISSING

    def test_general_vat_snapshot_keeps_222107_after_account_switch(self, db, ledger):
        _vat_declaration(db, period="2026-09", payable=Decimal("100"), taxpayer="general")
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "small_scale"
        ledger.taxpayer_type_l3 = "small_scale"
        db.flush()
        # dispatch 自带事务：下面这个预期失败的 dispatch 会回滚整个事务，
        # 底数（申报 + 税种切换）必须先提交，否则后续成功派发读不到申报。
        db.commit()

        status = derive_tax_status(db, 1, "vat", "2026-09")
        assert [line["account_code"] for line in status["debit_lines"]] == ["222107"]

        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("100"), "vat", "2026-09")
        assert failure.value.code is ErrorCode.VAT_TRANSFER_OUT_MISSING

        _post_period_vat_transfer(db, ledger)
        result = _tax_payment(db, Decimal("100"), "vat", "2026-09")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222107", Decimal("100.00"), Decimal("0.00")) in lines

    def test_small_scale_vat_snapshot_uses_222103_after_account_switch(self, db, ledger):
        _vat_declaration(db, period="2026-Q3", payable=Decimal("100"), taxpayer="small_scale")
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "general"
        ledger.taxpayer_type_l3 = "general"
        db.flush()

        result = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222103", Decimal("100.00"), Decimal("0.00")) in lines

    def test_surcharge_payment_splits_three_debit_lines(self, db, ledger):
        _surcharge_declaration(db)
        result = _tax_payment(db, Decimal("12"), "surcharge", "2026-Q3")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222110", Decimal("7.00"), Decimal("0.00")) in lines
        assert ("222111", Decimal("3.00"), Decimal("0.00")) in lines
        assert ("222112", Decimal("2.00"), Decimal("0.00")) in lines

    def test_income_tax_payment_debits_222105(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        # 官方申报事实按原表自洽传入：第32行应补 100，缴款基准取申报事实
        declared = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
            actual_tax_payable=Decimal("100.00"),
            tax_supplement=Decimal("100.00"),
        special_business_prepaid=Decimal("0")), db)["declaration"]
        amount = Decimal(str(declared["tax_supplement_l1"]))
        assert amount > 0

        result = _tax_payment(db, amount, "income_tax", "2026-Q3")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222105", amount, Decimal("0.00")) in lines

    def test_payment_amount_must_equal_snapshot(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("99"), "vat", "2026-Q3")
        assert failure.value.code is ErrorCode.TAX_PAYMENT_AMOUNT_MISMATCH

    def test_duplicate_tax_payment_rejected(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        with pytest.raises(BusinessError) as failure:
            _tax_payment(
                db, Decimal("100"), "vat", "2026-Q3",
                payment_date=datetime(2026, 10, 11),
            )
        assert failure.value.code is ErrorCode.DUPLICATE_TAX_PAYMENT

    def test_identical_tax_payment_replay_is_idempotent(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        first = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        replay = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        assert replay["_idempotent"] is True
        assert replay["entity_id"] == first["entity_id"]
        assert db.query(models.Payment).count() == 1

    def test_surcharge_split_mismatch_rejected(self, db, ledger):
        declaration = _surcharge_declaration(db)
        declaration.total_l1 = Decimal("99")
        db.flush()
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("99"), "surcharge", "2026-Q3")
        assert failure.value.code is ErrorCode.TAX_DECLARATION_SPLIT_MISMATCH

    def test_reversed_payment_can_be_paid_again(self, db, ledger):
        from commands.reversal_ops import reverse_single_payment
        _vat_declaration(db, payable=Decimal("100"))
        first = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        reverse_single_payment(db, 1, first["entity_id"])
        second = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        assert second["entity_id"] != first["entity_id"]

    def test_unsupported_iit_payment_rejected(self, db, ledger):
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("1"), "iit", "2026-Q3")
        assert failure.value.code is ErrorCode.TAX_PAYMENT_UNSUPPORTED

    def test_zero_payable_rejected(self, db, ledger):
        _vat_declaration(db, payable=Decimal("0"))
        with pytest.raises(BusinessError) as failure:
            _tax_payment(db, Decimal("0.01"), "vat", "2026-Q3")
        assert failure.value.code is ErrorCode.TAX_PAYMENT_ZERO

    def test_one_cent_tax_can_be_paid(self, db, ledger):
        _vat_declaration(db, payable=Decimal("0.01"))
        status = derive_tax_status(db, 1, "vat", "2026-Q3")
        assert status["status"] == "已申报未缴"
        assert status["remaining_amount"] == Decimal("0.01")

        result = _tax_payment(db, Decimal("0.01"), "vat", "2026-Q3")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222103", Decimal("0.01"), Decimal("0.00")) in lines
        assert derive_tax_status(db, 1, "vat", "2026-Q3")["status"] == "已缴清"

    def test_one_cent_surcharge_component_can_be_paid(self, db, ledger):
        _surcharge_declaration(db, urban=Decimal("0.01"), education=Decimal("0"),
                               local=Decimal("0"))
        result = _tax_payment(db, Decimal("0.01"), "surcharge", "2026-Q3")
        lines = _payment_lines(db, result["entity_id"])
        assert ("222110", Decimal("0.01"), Decimal("0.00")) in lines

    def test_other_account_cannot_use_this_declaration(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        db.add(models.Account(id=2, name="另一个账本", code="other",
                              type="company", taxpayer_type_l3="small_scale", urban_tax_rate_tier_l3='city'))
        db.flush()
        with pytest.raises(BusinessError) as failure:
            data = PaymentCreate(
                payment_type="tax", related_entity_type="tax_payable", related_entity_id=0,
                amount=Decimal("100"), payment_date=datetime(2026, 10, 10),
                tax_type="vat", tax_period="2026-Q3", withholding_tax_amount=Decimal("0"),
                payment_method="company",
            )
            dispatch(CreatePayment(account_id=2, operator="user", data=data), db)
        assert failure.value.code is ErrorCode.ACCOUNT_MISMATCH
        assert db.query(models.Payment).filter_by(account_id=2).count() == 0

    def test_payment_reversal_copies_tax_attribution(self, db, ledger):
        from commands.reversal_ops import reverse_single_payment
        _vat_declaration(db, payable=Decimal("100"))
        result = _tax_payment(db, Decimal("100"), "vat", "2026-Q3")
        reversal = reverse_single_payment(db, 1, result["entity_id"])
        assert reversal.tax_type == "vat"
        assert reversal.tax_period == "2026-Q3"


class TestTaxDeclarationStatusDebitLines:
    def test_small_scale_vat_status_exposes_222103(self, db, ledger):
        _vat_declaration(db, payable=Decimal("100"))
        row = derive_tax_status(db, 1, "vat", "2026-Q3")
        assert row["debit_lines"] == [{
            "account_code": "222103",
            "account_name": "应交增值税-小规模",
            "amount": Decimal("100.00"),
        }]

    def test_general_vat_status_exposes_222107(self, db, ledger):
        account = db.query(models.Account).filter(models.Account.code == ledger.code).one()
        account.taxpayer_type_l3 = "general"
        ledger.taxpayer_type_l3 = "general"
        db.flush()
        _vat_declaration(db, period="2026-09", payable=Decimal("100"), taxpayer="general")
        row = derive_tax_status(db, 1, "vat", "2026-09")
        # 断全字典（与同文件 test_small_scale_... 的写法一致）：
        # 只断科目码时，金额算错不会红
        assert row["debit_lines"] == [{
            "account_code": "222107",
            "account_name": "未交增值税",
            "amount": Decimal("100.00"),
        }], row["debit_lines"]

    def test_surcharge_status_exposes_three_debit_lines(self, db, ledger):
        _surcharge_declaration(db)
        row = derive_tax_status(db, 1, "surcharge", "2026-Q3")
        assert [(line["account_code"], line["amount"]) for line in row["debit_lines"]] == [
            ("222110", Decimal("7.00")),
            ("222111", Decimal("3.00")),
            ("222112", Decimal("2.00")),
        ]

    def test_income_tax_status_exposes_222105(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        declared = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
            actual_tax_payable=Decimal("100.00"),
            tax_supplement=Decimal("100.00"),
        special_business_prepaid=Decimal("0")), db)["declaration"]
        row = derive_tax_status(db, 1, "income_tax", "2026-Q3")
        # 期望值写固定常量，不取同次命令的输出：
        # 取输出等于用被测结果验证被测结果，金额算错也自洽
        assert row["debit_lines"] == [{
            "account_code": "222105",
            "account_name": "应交所得税",
            "amount": Decimal("100.00"),
        }], row["debit_lines"]


class TestSurchargeDeclarationPosting:
    def test_one_cent_component_is_posted(self, db, ledger):
        _vat_declaration(db, payable=Decimal("0.01"))
        dispatch(DeclareSurcharge(
            account_id=1, operator="user", period="2026-Q3",
            urban_construction_tax_l1=Decimal("0.01"),
            education_surcharge_l1=Decimal("0"),
            local_education_surcharge_l1=Decimal("0"),
        ), db)

        move = db.query(AccountMove).filter(
            AccountMove.source_type == "tax_surcharge",
            AccountMove.is_reversal == False,
        ).one()
        rows = db.query(AccountMoveLine, LedgerAccount).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id).all()
        assert any(
            account.code == "640302" and _d(line.debit_l2) == Decimal("0.01")
            for line, account in rows
        )


class TestTaxCheckAutoLoad:
    def _declare_zero(self, db):
        _vat_declaration(db, payable=Decimal("0"))
        _surcharge_declaration(db, urban=Decimal("0"), education=Decimal("0"), local=Decimal("0"))
        # 官方全 0 是有效申报事实：显式传 0，核对引擎才有官方基准可装载
        dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
            actual_tax_payable=Decimal("0"),
            tax_supplement=Decimal("0"),
        special_business_prepaid=Decimal("0")), db)

    def test_undeclared_is_no_data_not_mismatch(self, db, ledger):
        result = TaxCheckEngine(db, 1).execute("2026-09")
        assert result["all_passed"] is False
        assert result["declared_source"] == "snapshot"
        # 空 checks 时 all() 恒真，先钉住核对项真的产出，再钉每项状态
        assert result["checks"], result
        assert [c["key"] for c in result["checks"]], result
        assert all(c["status"] == "no_data" for c in result["checks"]), result["checks"]

    def test_declared_and_consistent_passes(self, db, ledger):
        self._declare_zero(db)
        result = TaxCheckEngine(db, 1).execute("2026-09")
        assert result["all_passed"] is True, result["checks"]
        assert result["checks"], result
        assert all(c["status"] == "ok" for c in result["checks"]), result["checks"]

    def test_declared_mismatch_reports_mismatch(self, db, ledger):
        _vat_declaration(db, payable=Decimal("0"))
        vat = db.query(VATDeclaration).filter_by(account_id=_account_id(db, ledger), period="2026-Q3").one()
        vat.total_revenue_l1 = Decimal("100")
        db.flush()
        result = TaxCheckEngine(db, 1).execute("2026-09")
        sales = next(c for c in result["checks"] if c["key"] == "sales")
        assert sales["status"] == "mismatch"


class TestIncomeTaxThreeAmounts:
    def test_line_30_nonzero_prepaid_is_saved_and_subtracted(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        _manual_move(db, [("6601", Decimal("2000"), Decimal("0")),
                          ("2202", Decimal("0"), Decimal("2000"))], name="费用")
        system = generate_income_tax_prepayment(db, 1, 2026, 3)
        result = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("300.00"),
            actual_tax_payable=system["actual_tax_payable"].quantize(Q2),
            tax_supplement=(system["actual_tax_payable"] - Decimal("300.00")).quantize(Q2),
        special_business_prepaid=Decimal("0")), db)
        declaration = result["declaration"]
        assert declaration["declared_prepaid_cumulative_l1"] == Decimal("300.00")
        assert declaration["tax_supplement_l1"] == (
            system["actual_tax_payable"] - Decimal("300.00")).quantize(Q2)
        assert result["differences"]["declared_prepaid_vs_system"] == Decimal("300.00")

    def test_cross_period_prepaid_uses_prior_declared_fact(self, db, ledger):
        _income_declaration(
            db, "2026-Q1",
            declared_prepaid=Decimal("100.00"),
            tax_supplement=Decimal("200.00"),
            actual_tax_payable=Decimal("300.00"),
        )
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))],
                     move_date=date(2026, 6, 30), name="Q2收入")
        system = generate_income_tax_prepayment(db, 1, 2026, 2)
        assert system["prepaid_tax"] == Decimal("300.00")
        # 官方字段按原表自洽传入（累计已预缴 300 与此前申报推定一致）
        result = dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q2",
            declared_prepaid_cumulative=Decimal("300.00"),
            actual_tax_payable=system["actual_tax_payable"].quantize(Q2),
            tax_supplement=(system["actual_tax_payable"] - Decimal("300.00")).quantize(Q2),
        special_business_prepaid=Decimal("0")), db)
        declaration = result["declaration"]
        assert declaration["declared_prepaid_cumulative_l1"] == Decimal("300.00")
        assert declaration["tax_supplement_l1"] == (
            system["actual_tax_payable"] - Decimal("300.00")).quantize(Q2)

    def test_three_amount_summary_reports_nonzero_differences(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        _manual_move(db, [("6601", Decimal("2000"), Decimal("0")),
                          ("2202", Decimal("0"), Decimal("2000"))], name="费用")
        system = generate_income_tax_prepayment(db, 1, 2026, 3)
        dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
            actual_tax_payable=Decimal("350.00"),
            tax_supplement=Decimal("350.00"),
        special_business_prepaid=Decimal("0")), db)
        summary = TaxCheckEngine(db, 1).execute("2026-09")["income_tax_summary"]
        assert summary["system_estimated_tax_payable"] == Decimal(str(system["actual_tax_payable"]))
        assert summary["declared_tax_payable"] == 350.0
        assert summary["paid_amount"] == 0.0
        assert summary["diff_system_vs_declared"] == Decimal(str(
            system["actual_tax_payable"] - Decimal("350.00")))
        assert summary["diff_declared_vs_paid"] == 350.0
        assert summary["diff_system_vs_declared"] != 0
        assert summary["diff_declared_vs_paid"] != 0
        # 三个键各取各源：值非退化（declared 350 vs paid 0），
        # 才能证明「三金额分离」——零申报时三键同为 0 的形态抓不到这个缺陷

    def test_paid_amount_is_separate_from_declared(self, db, ledger):
        _manual_move(db, [("1122", Decimal("10000"), Decimal("0")),
                          ("6001", Decimal("0"), Decimal("10000"))], name="收入")
        dispatch(DeclareIncomeTax(
            account_id=1, operator="user", period="2026-Q3",
            declared_prepaid_cumulative=Decimal("0"),
            actual_tax_payable=Decimal("350.00"),
            tax_supplement=Decimal("350.00"),
        special_business_prepaid=Decimal("0")), db)
        _tax_payment(db, Decimal("350.00"), "income_tax", "2026-Q3")
        summary = TaxCheckEngine(db, 1).execute("2026-09")["income_tax_summary"]
        assert summary["declared_tax_payable"] == 350.0
        assert summary["paid_amount"] == 350.0
        assert summary["diff_declared_vs_paid"] == 0.0


class TestRemove222104AndExpenseMap:
    def test_222104_not_in_chart(self, ledger):
        assert "222104" not in [code for code, _, _ in CHART_OF_ACCOUNTS]

    def test_balance_sheet_ignores_legacy_222104(self, db, ledger):
        la = LedgerAccount(ledger_id=ledger.id, code="222104", name="旧附加税",
                           account_type="liability", is_leaf=True, is_active=True)
        db.add(la)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=la.id, balance_l4=Decimal("50"),
                                    debit_total_l4=Decimal("0"), credit_total_l4=Decimal("50")))
        move = AccountMove(ledger_id=ledger.id, name="历史附加税", move_type="manual",
                           date_l1=date(2026, 9, 30), state="posted")
        db.add(move)
        db.flush()
        db.add_all([
            AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, "1001").id,
                            debit_l2=Decimal("50"), credit_l2=Decimal("0")),
            AccountMoveLine(move_id=move.id, ledger_account_id=la.id,
                            debit_l2=Decimal("0"), credit_l2=Decimal("50")),
        ])
        db.flush()

        bs = read_balance_sheet(db, 1, "2026-09-30")
        assert bs["surcharge_liability"] == 0.00

    def test_expense_map_has_tax_accounts(self, ledger):
        assert EXPENSE_ACCOUNT_CODE_MAP["税金及附加"] == "6403"
        assert EXPENSE_ACCOUNT_CODE_MAP["所得税"] == "6801"

    @pytest.mark.parametrize("category,expected", [("税金及附加", "6403"), ("所得税", "6801")])
    def test_tax_expense_posts_to_special_account(self, db, ledger, category, expected):
        result = dispatch(CreateExpense(
            account_id=1, operator="user",
            expense=ExpenseCreate(
                category=category, amount=Decimal("10"),
                expense_date=datetime(2026, 9, 10),
                functional_category="管理费用", payment_method="company",
                payment_status="unpaid",
            ),
        ), db)
        move = db.query(AccountMove).filter(
            AccountMove.source_type == "expense", AccountMove.source_id == result["entity_id"],
        ).one()
        debit_codes = [la.code for line, la in db.query(AccountMoveLine, LedgerAccount).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == move.id, AccountMoveLine.debit_l2 > 0).all()]
        assert debit_codes == [expected]

    def test_222104_zero_balance_deactivates_only(self, db, ledger):
        from migrations.tax_222104 import apply_222104_migration
        legacy = LedgerAccount(ledger_id=ledger.id, code="222104", name="旧附加税",
                               account_type="liability", is_leaf=True, is_active=True)
        db.add(legacy)
        db.flush()
        result = apply_222104_migration(db, ledger.id)
        assert result["status"] == "deactivated_zero_balance"
        assert legacy.is_active is False

    def test_222104_nonzero_balance_migrates_with_split(self, db, ledger):
        from migrations.tax_222104 import apply_222104_migration
        legacy = LedgerAccount(ledger_id=ledger.id, code="222104", name="旧附加税",
                               account_type="liability", is_leaf=True, is_active=True)
        db.add(legacy)
        db.flush()
        db.add(LedgerAccountBalance(ledger_account_id=legacy.id, balance_l4=Decimal("0"),
                                    debit_total_l4=Decimal("0"), credit_total_l4=Decimal("0")))
        move = AccountMove(ledger_id=ledger.id, name="历史附加税", move_type="manual",
                           date_l1=date(2026, 9, 30), state="posted")
        db.add(move)
        db.flush()
        db.add_all([
            AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, "1001").id,
                            debit_l2=Decimal("12"), credit_l2=Decimal("0")),
            AccountMoveLine(move_id=move.id, ledger_account_id=legacy.id,
                            debit_l2=Decimal("0"), credit_l2=Decimal("12")),
        ])
        db.flush()

        result = apply_222104_migration(
            db, ledger.id, urban=Decimal("7"), education=Decimal("3"), local=Decimal("2"),
            move_date=date(2026, 10, 31),
        )
        assert result["status"] == "migrated"
        assert legacy.is_active is False
        migration_move = db.query(AccountMove).filter(AccountMove.id == result["move_id"]).one()
        rows = db.query(AccountMoveLine, LedgerAccount).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
        ).filter(AccountMoveLine.move_id == migration_move.id).all()
        assert ("222104", Decimal("12.00"), Decimal("0.00")) in [
            (la.code, _d(line.debit_l2), _d(line.credit_l2)) for line, la in rows]
        assert ("222110", Decimal("0.00"), Decimal("7.00")) in [
            (la.code, _d(line.debit_l2), _d(line.credit_l2)) for line, la in rows]
        assert ("222111", Decimal("0.00"), Decimal("3.00")) in [
            (la.code, _d(line.debit_l2), _d(line.credit_l2)) for line, la in rows]
        assert ("222112", Decimal("0.00"), Decimal("2.00")) in [
            (la.code, _d(line.debit_l2), _d(line.credit_l2)) for line, la in rows]

    def test_222104_nonzero_without_split_needs_review(self, db, ledger):
        from migrations.tax_222104 import apply_222104_migration
        legacy = LedgerAccount(ledger_id=ledger.id, code="222104", name="旧附加税",
                               account_type="liability", is_leaf=True, is_active=True)
        db.add(legacy)
        db.flush()
        move = AccountMove(ledger_id=ledger.id, name="历史附加税", move_type="manual",
                           date_l1=date(2026, 9, 30), state="posted")
        db.add(move)
        db.flush()
        db.add_all([
            AccountMoveLine(move_id=move.id, ledger_account_id=_la(db, "1001").id,
                            debit_l2=Decimal("12"), credit_l2=Decimal("0")),
            AccountMoveLine(move_id=move.id, ledger_account_id=legacy.id,
                            debit_l2=Decimal("0"), credit_l2=Decimal("12")),
        ])
        db.flush()

        result = apply_222104_migration(db, ledger.id)
        assert result["status"] == "needs_review"
        assert legacy.is_active is True
