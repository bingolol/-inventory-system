"""待办按季度属期解析附加税申报，不能把 YYYY-Qn 当 YYYY-MM 读取。"""
from datetime import date, datetime
from decimal import Decimal

from commands.base import dispatch
from commands.tax_declaration_commands import DeclareSurcharge, DeclareVAT
from crud.finance.tax_declarations import derive_tax_status
from models_finance import AccountMove, SurchargeDeclaration, VATDeclaration
from services.business_todos import _declared_unpaid
from services.general_ledger_identity import get_existing_ledger_id
from test_support.command_session import signed_in
from tests.factories import ensure_default_account


def test_quarter_surcharge_declaration_builds_todo_with_quarter_bounds(command_session):
    # Explicit synthetic filing evidence: small-scale company, county 5% city
    # construction tax + 3% education + 2% local education. Test the actual
    # confirmed filing receipts, not a dangling VAT id or arbitrary total.
    ensure_default_account(command_session, account_id=1, taxpayer_type="small_scale",
                           urban_tax_rate_tier="county")
    with signed_in(command_session, 1) as db:
        declared_at = datetime(2026, 10, 10, 9, 0)
        vat = dispatch(DeclareVAT(account_id=1, operator="user", period="2026-Q3",
            taxpayer_type="small_scale", declared_vat_l1=Decimal("100.00"),
            declared_at=declared_at, source_evidence="合成Q3增值税正式申报回执"), db)
        surcharge = dispatch(DeclareSurcharge(account_id=1, operator="user", period="2026-Q3",
            vat_declaration_id=vat["id"], urban_construction_tax_l1=Decimal("5.00"),
            education_surcharge_l1=Decimal("3.00"), local_education_surcharge_l1=Decimal("2.00"),
            declared_at=declared_at, source_evidence="合成Q3附加税正式申报回执"), db)
        original = db.get(VATDeclaration, vat["id"])
        actual = db.get(SurchargeDeclaration, surcharge["id"])
        assert original.is_current and original.verification_status == "verified"
        assert original.declared_vat_l1 == Decimal("100.00")
        assert actual.is_current and actual.verification_status == "verified"
        assert actual.vat_declaration_id == original.id and actual.vat_payable_l1 == Decimal("100.00")
        assert actual.total_l1 == Decimal("10.00")
        move = db.query(AccountMove).filter_by(ledger_id=get_existing_ledger_id(db, 1),
            source_type="tax_surcharge", tax_declaration_id=actual.id,
            state="posted", is_reversal=False).one()
        assert move.date_l1 == date(2026, 9, 30) and move.amount_total_l2 == Decimal("10.00")

        tasks = _declared_unpaid(db, 1, date(2026, 10, 29))
        task = next(item for item in tasks if item['key'] == 'declaration:surcharge:2026-q3')
        assert task['kind'] == 'declared_unpaid'
        assert task['period_start'] == '2026-07-01'
        assert task['period_end'] == '2026-09-30'
        assert task['source']['remaining_amount'] == '10.00'
        assert task['source']['snapshot_id'] == actual.id
        assert task['source']['declared_amount'] == '10.00' and task['source']['paid_amount'] == '0.00'


def test_historical_quarter_surcharge_without_actual_vat_version_is_not_unpaid_todo(db):
    # Legacy rows may contain a tax amount but lack authoritative VAT source.
    # Preserve the old fixture precisely as the negative case, never invent its
    # missing original or misclassify an unknown payment basis as unpaid.
    ensure_default_account(db, account_id=1)
    historical = SurchargeDeclaration(account_id=1, period='2026-Q3', vat_declaration_id=1,
        vat_payable_l1=Decimal('100.00'), total_l1=Decimal('10.00'),
        declared_at=datetime(2026, 10, 10, 9, 0), verification_status='pending')
    db.add(historical)
    db.flush()
    assert db.query(VATDeclaration).count() == 0
    status = derive_tax_status(db, 1, 'surcharge', '2026-Q3')
    assert status['snapshot_id'] == historical.id and status['declared_amount'] == Decimal('10.00')
    assert status['status'] == '申报版本待核'
    assert status['basis_review_required'] is True
    assert status['basis_review_reason'] == 'vat_declaration_version_changed'
    assert status['remaining_amount'] is None
    tasks = _declared_unpaid(db, 1, date(2026, 10, 29))
    assert not any(item['key'] == 'declaration:surcharge:2026-q3' for item in tasks)
    assert historical.total_l1 == Decimal('10.00') and historical.vat_declaration_id == 1
