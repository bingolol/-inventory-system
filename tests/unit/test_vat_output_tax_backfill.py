"""历史增值税申报 output_tax_l1 回填：只改旧口径行，可重复执行。"""
from datetime import date, datetime
from decimal import Decimal

import models
from sqlalchemy import text
from migrations.vat_output_tax_backfill import (
    INVOICE_TAX_SEMANTICS, apply_backfill, plan_backfill,
)
from models import Invoice
from models_finance import VATDeclaration


def _declaration(db, *, period='2026-Q1', start=date(2026, 1, 1),
                 end=date(2026, 3, 31), old='213.86', semantics=None,
                 taxpayer='small_scale'):
    declaration = VATDeclaration(
        account_id=1, period=period, taxpayer_type=taxpayer,
        total_revenue_l1=Decimal('0'), output_tax_l1=Decimal(old),
        output_tax_semantics=semantics,
        input_tax_l1=Decimal('0'), vat_payable_l1=Decimal('0'),
        carry_forward_l1=Decimal('0'), period_start=start, period_end=end,
        snapshot_at=datetime(2026, 7, 14),
    verification_status='pending',
    )
    db.add(declaration)
    db.flush()
    return declaration


def _invoice(db, tax, issue_date, invoice_no):
    db.add(Invoice(
        account_id=1, invoice_no=invoice_no, direction='out', invoice_type='special',
        tax_rate_l1=Decimal('0.01'), amount_without_tax_l1=Decimal('100'),
        tax_amount_l1=Decimal(tax), amount_with_tax_l1=Decimal('101'),
        counterparty_name='测试往来方', issue_date_l1=issue_date,
    certification_status_l3='n_a',
    change_type_l1='normal',
    is_red_invoice=False,
    review_status_l1='not_required',
    ))
    db.flush()


def test_plan_detects_legacy_diff(db):
    declaration = _declaration(db)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')

    item = plan_backfill(db)[0]
    assert item['id'] == declaration.id
    assert item['status'] == 'diff'
    assert item['old'] == Decimal('213.86')
    assert item['proposed'] == Decimal('71.28')
    assert item['invoice_count'] == 1


def test_plan_skips_rows_already_marked(db):
    _declaration(db, semantics=INVOICE_TAX_SEMANTICS)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')

    assert plan_backfill(db) == []


def test_plan_reads_old_schema_without_semantics_column(db):
    _declaration(db)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')
    db.execute(text('ALTER TABLE vat_declarations DROP COLUMN output_tax_semantics'))
    db.flush()

    assert plan_backfill(db)[0]['status'] == 'diff'


def test_plan_reports_unchanged_and_missing_invoices(db):
    _declaration(db, old='71.28')
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')
    _declaration(db, period='2026-Q2', start=date(2026, 4, 1),
                 end=date(2026, 6, 30), old='10.00')

    statuses = {item['status'] for item in plan_backfill(db)}
    assert statuses == {'unchanged', 'no_invoices'}


def test_apply_updates_and_is_idempotent(db):
    declaration = _declaration(db)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')

    assert apply_backfill(db, plan_backfill(db))['changed'] == 1
    assert declaration.output_tax_l1 == Decimal('71.28')
    assert declaration.output_tax_semantics == INVOICE_TAX_SEMANTICS

    log = db.query(models.OperationLog).filter_by(
        entity_type='vat_declaration', entity_id=declaration.id).one()
    assert '213.86' in log.detail and '71.28' in log.detail

    assert plan_backfill(db) == []
    assert apply_backfill(db, plan_backfill(db))['changed'] == 0


def test_missing_invoices_with_zero_output_is_marked_unchanged(db):
    declaration = _declaration(db, period='2026-Q2', start=date(2026, 4, 1),
                               end=date(2026, 6, 30), old='0')

    item = plan_backfill(db)[0]
    assert item['status'] == 'unchanged'
    assert item['proposed'] == Decimal('0')
    assert apply_backfill(db, plan_backfill(db))['confirmed'] == 1
    assert declaration.output_tax_semantics == INVOICE_TAX_SEMANTICS
    assert plan_backfill(db) == []


def test_backfill_respects_truncated_declaration_period(db):
    _declaration(db, period='2026-06', start=date(2026, 6, 1),
                 end=date(2026, 6, 15), old='50.00', taxpayer='general')
    _invoice(db, '100.00', datetime(2026, 6, 20), 'INV-JUN')

    item = plan_backfill(db)[0]
    assert item['status'] == 'no_invoices'
    assert item['invoice_count'] == 0


def test_apply_confirms_unchanged_legacy_row(db):
    declaration = _declaration(db, old='71.28')
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')

    result = apply_backfill(db, plan_backfill(db))
    assert result['confirmed'] == 1
    assert declaration.output_tax_l1 == Decimal('71.28')
    assert declaration.output_tax_semantics == INVOICE_TAX_SEMANTICS
    assert plan_backfill(db) == []


def test_red_invoice_offsets_output_tax(db):
    _declaration(db, old='100.00')
    _invoice(db, '120.00', datetime(2026, 3, 15), 'INV-Q1-A')
    _invoice(db, '-20.00', datetime(2026, 3, 16), 'INV-Q1-B')

    assert plan_backfill(db)[0]['proposed'] == Decimal('100.00')
