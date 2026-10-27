"""Issue #40 — 季度末月结/申报联动回归（独立测试数据库）。

覆盖：
- 未达到起征点：普票免征、专票 1%/3% 按交易计税、其他普票仍免；
- 专票把季度总额推过 30 万：全部销售额计税、不结转免税；
- 2025 年正好 30 万元：含本数，仍免征；
- 月结与申报共用同一套判断；申报快照销项税额取票面税额合计；
- 凭证借贷平衡；小规模放弃减免不产生 36 个月锁定记录。
"""
from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func

import models
import models_finance
from commands.base import dispatch
from commands.tax_declaration_commands import DeclareVAT
from engine_tax import TaxAccrualEngine
from errors import BusinessError
from finance_integration import post_journal
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from tests.factories import ensure_default_account
from utils import _d, Q2


@pytest.fixture
def ledger(db):
    ensure_default_account(db, account_id=1)
    account = db.query(models.Account).filter(models.Account.code == "test").one()
    account.taxpayer_type_l3 = "small_scale"
    account.surcharge_halved_l3 = True
    db.flush()
    return db.query(Ledger).filter(Ledger.code == account.code).one()


def _account_id(db):
    return db.query(models.Account).filter(models.Account.code == "test").one().id


def _invoice(db, invoice_type, rate, revenue, tax, issue_date, invoice_no):
    inv = models.Invoice(
        account_id=1, invoice_no=invoice_no, direction="out", invoice_type=invoice_type,
        tax_rate_l1=rate, amount_without_tax_l1=revenue, tax_amount_l1=tax,
        amount_with_tax_l1=revenue + tax,
        issue_date_l1=datetime.combine(issue_date, datetime.min.time()),
        counterparty_name="客户", seller_name="本公司", buyer_name="客户",
    )
    db.add(inv)
    db.flush()
    return inv


def _sale_journal(db, revenue, tax, move_date, source_id):
    post_journal(db, 1, "sale_order", {
        "partner_id": 1,
        "total_with_tax": revenue + tax,
        "total_without_tax": revenue,
        "tax_amount": tax,
        "items": [{"product_id": 1, "quantity": 1, "unit_cost": 0}],
        "account_config": {"taxpayer_type": "small_scale"},
        "date": move_date,
        "source_model": "sale_order",
        "source_id": source_id,
    })
    db.flush()


def _net_credit(db, ledger_id, code):
    la = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == code,
    ).one()
    credit, debit = db.query(
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
    ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMoveLine.ledger_account_id == la.id,
    ).one()
    return (_d(credit) - _d(debit)).quantize(Q2)


def _exemption_amount(db, ledger_id):
    move = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_model == "vat_exemption",
        AccountMove.is_reversal == False,
    ).first()
    if not move:
        return Decimal("0.00")
    la = db.query(LedgerAccount).filter(
        LedgerAccount.ledger_id == ledger_id, LedgerAccount.code == "222103",
    ).one()
    line = db.query(AccountMoveLine).filter(
        AccountMoveLine.move_id == move.id,
        AccountMoveLine.ledger_account_id == la.id,
    ).one()
    return _d(line.debit_l2).quantize(Q2)


def _assert_moves_balanced(db, ledger_id):
    rows = db.query(
        AccountMove.id,
        func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
        func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
    ).join(AccountMoveLine, AccountMoveLine.move_id == AccountMove.id).filter(
        AccountMove.ledger_id == ledger_id,
    ).group_by(AccountMove.id).all()
    for move_id, debit, credit in rows:
        assert _d(debit) == _d(credit), f"凭证 {move_id} 借贷不平: {debit} != {credit}"


def _declare(db, account_id, period):
    result = dispatch(DeclareVAT(account_id=account_id, operator="test", period=period), db)
    db.flush()
    declaration = db.query(models_finance.VATDeclaration).filter(
        models_finance.VATDeclaration.account_id == account_id,
        models_finance.VATDeclaration.period == period,
    ).one()
    return result, declaration


class TestQuarterEndMonthClose:
    def test_under_threshold_partial_waiver_other_ordinary_exempt(self, db, ledger):
        """季度 12 万：普票免、专票 1%/3% 按交易缴、其他普票仍免。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("100000"), Decimal("1000"), date(2026, 2, 10), "OUT-ORD-40-1")
        _invoice(db, "special", Decimal("0.01"), Decimal("10000"), Decimal("100"), date(2026, 2, 15), "OUT-SPC-40-1")
        _invoice(db, "special", Decimal("0.03"), Decimal("10000"), Decimal("300"), date(2026, 3, 10), "OUT-SPC-40-3")
        _sale_journal(db, Decimal("120000"), Decimal("1400"), date(2026, 3, 20), 4001)

        result = TaxAccrualEngine(db).execute(account_id=1, period="2026-03")
        db.flush()

        assert result["status"] == "ok"
        assert result["curr_vat"] == 400.0
        assert _exemption_amount(db, ledger.id) == Decimal("1000.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("400.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2026-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("400.00")  # 附加税基数
        assert _d(declaration.output_tax_l1) == Decimal("1400.00")  # 票面税额合计
        assert db.query(models.TaxpayerTypeHistory).count() == 0

    def test_special_invoice_pushes_quarter_over_threshold(self, db, ledger):
        """普票 25 万 + 3% 专票 5 万 = 正好 30 万 → 全部销售额计税。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("250000"), Decimal("2500"), date(2026, 1, 20), "OUT-ORD-40-2")
        _invoice(db, "special", Decimal("0.03"), Decimal("50000"), Decimal("1500"), date(2026, 2, 20), "OUT-SPC-40-2")
        _sale_journal(db, Decimal("300000"), Decimal("4000"), date(2026, 3, 20), 4002)

        result = TaxAccrualEngine(db).execute(account_id=1, period="2026-03")
        db.flush()

        assert result["status"] == "ok"
        assert result["curr_vat"] == 4000.0
        assert _exemption_amount(db, ledger.id) == Decimal("0.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("4000.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2026-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("4000.00")
        assert _d(declaration.output_tax_l1) == Decimal("4000.00")

    def test_tax_report_uses_unified_boundary_2026(self, db, ledger):
        """报表路径同样走统一判断：2027 年正好 30 万元应全额计税。"""
        from routers.tax import _calculate_tax_data
        account_id = _account_id(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2027, 2, 10), "OUT-REPORT-2027")
        data = _calculate_tax_data(db, account_id, datetime(2027, 1, 1), datetime(2027, 4, 1))
        assert data["tax_payable"] == Decimal("3000.00")
        assert data["output_tax_l1"] == Decimal("3000.00")

    def test_tax_report_uses_unified_boundary_2025(self, db, ledger):
        """报表路径同样走统一判断：2024 年正好 30 万元仍免征。"""
        from routers.tax import _calculate_tax_data
        account_id = _account_id(db)
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2024, 2, 10), "OUT-REPORT-2024")
        data = _calculate_tax_data(db, account_id, datetime(2024, 1, 1), datetime(2024, 4, 1))
        assert data["tax_payable"] == Decimal("0.00")
        assert data["output_tax_l1"] == Decimal("3000.00")

    def test_unsupported_special_rate_fails_explicitly(self, db, ledger):
        """1%/3% 以外的小规模专票税率必须显式报错，不能静默按 1% 计税。"""
        _invoice(db, "special", Decimal("0.05"), Decimal("10000"), Decimal("500"), date(2026, 2, 1), "OUT-SPC-5PCT")
        with pytest.raises(BusinessError) as failure:
            TaxAccrualEngine(db).execute(account_id=1, period="2026-03")
        assert "仅 1%/3%" in str(failure.value)

    def test_2025_exactly_300k_still_exempt(self, db, ledger):
        """2023—2025 含本数：正好 30 万元仍免征，减免额全额结转。"""
        _invoice(db, "ordinary", Decimal("0.01"), Decimal("300000"), Decimal("3000"), date(2025, 2, 10), "OUT-ORD-2025")
        _sale_journal(db, Decimal("300000"), Decimal("3000"), date(2025, 3, 20), 4003)

        result = TaxAccrualEngine(db).execute(account_id=1, period="2025-03")
        db.flush()

        assert result["status"] == "ok"
        assert result["curr_vat"] == 0.0
        assert _exemption_amount(db, ledger.id) == Decimal("3000.00")
        assert _net_credit(db, ledger.id, "222103") == Decimal("0.00")
        _assert_moves_balanced(db, ledger.id)

        _, declaration = _declare(db, _account_id(db), "2025-Q1")
        assert _d(declaration.vat_payable_l1) == Decimal("0.00")
