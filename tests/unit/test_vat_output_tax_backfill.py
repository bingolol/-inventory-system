"""历史增值税申报只读核对；不改写旧口径或伪造新申报版本。"""
from datetime import date, datetime
from decimal import Decimal

import pytest
import models
from errors import BusinessError, ErrorCode
from sqlalchemy import text
from migrations.vat_output_tax_backfill import (
    INVOICE_TAX_SEMANTICS, apply_backfill, plan_backfill,
)
from models import Invoice
from models_finance import VATDeclaration


def _declaration(db, *, period='2026-Q1', start=date(2026, 1, 1),
                 end=date(2026, 3, 31), old='213.86', semantics=None,
                 taxpayer='small_scale', account_id=1, **version):
    declaration = VATDeclaration(
        account_id=account_id, period=period, taxpayer_type=taxpayer,
        total_revenue_l1=Decimal('0'), output_tax_l1=None if old is None else Decimal(old),
        output_tax_semantics=semantics,
        input_tax_l1=Decimal('0'), vat_payable_l1=Decimal('0'),
        carry_forward_l1=Decimal('0'), period_start=start, period_end=end,
        snapshot_at=datetime(2026, 7, 14),
    verification_status='pending', **version,
    )
    db.add(declaration)
    db.flush()
    return declaration


def _invoice(db, tax, issue_date, invoice_no, *, account_id=1):
    db.add(Invoice(
        account_id=account_id, invoice_no=invoice_no, direction='out', invoice_type='special',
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
    assert item['version_state'] == 'current'
    assert item['period_start'] == '2026-01-01' and item['period_end'] == '2026-03-31'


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


def _assert_refused_without_mutation(db, declaration, plan):
    before = {column.name: getattr(declaration, column.name) for column in declaration.__table__.columns}
    audit_count = db.query(models.OperationLog).count()
    for _ in range(2):
        with pytest.raises(BusinessError) as failure:
            apply_backfill(db, plan)
        assert failure.value.code == ErrorCode.VALIDATION_ERROR
        assert failure.value.data["reason_code"] == "immutable_declaration_requires_formal_revision"
        assert failure.value.data["correction_path"] == "/api/tax/declare?force=true"
        assert failure.value.data["row_ids"] == [declaration.id]
        db.expire_all()
        assert {column.name: getattr(declaration, column.name) for column in declaration.__table__.columns} == before
        assert db.query(models.OperationLog).count() == audit_count
        assert db.query(VATDeclaration).count() == 1
        assert plan_backfill(db) == plan


def test_apply_diff_refuses_repeated_update_and_preserves_audit(db):
    declaration = _declaration(db)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')
    plan = plan_backfill(db)
    assert plan[0]["status"] == "diff"
    assert plan[0]["old"] == Decimal("213.86") and plan[0]["proposed"] == Decimal("71.28")
    _assert_refused_without_mutation(db, declaration, plan)


def test_missing_invoices_with_zero_output_does_not_certify_semantics(db):
    declaration = _declaration(db, period='2026-Q2', start=date(2026, 4, 1),
                               end=date(2026, 6, 30), old='0')
    plan = plan_backfill(db)
    assert plan[0]['status'] == 'unchanged'
    assert plan[0]['proposed'] == Decimal('0')
    _assert_refused_without_mutation(db, declaration, plan)


def test_backfill_respects_truncated_declaration_period(db):
    _declaration(db, period='2026-06', start=date(2026, 6, 1),
                 end=date(2026, 6, 15), old='50.00', taxpayer='general')
    _invoice(db, '100.00', datetime(2026, 6, 20), 'INV-JUN')

    item = plan_backfill(db)[0]
    assert item['status'] == 'no_invoices'
    assert item['invoice_count'] == 0


def test_equal_amount_is_not_evidence_of_old_semantics(db):
    declaration = _declaration(db, old='71.28')
    _invoice(db, '71.28', datetime(2026, 3, 15), 'INV-Q1')
    plan = plan_backfill(db)
    assert plan[0]['status'] == 'unchanged'
    _assert_refused_without_mutation(db, declaration, plan)


def test_no_legacy_rows_is_a_zero_write_noop(db):
    declaration = _declaration(db, old='71.28', semantics=INVOICE_TAX_SEMANTICS)
    audit_count = db.query(models.OperationLog).count()
    assert plan_backfill(db) == []
    assert apply_backfill(db, plan_backfill(db)) == {"changed": 0, "confirmed": 0, "no_invoices": 0, "stale": 0}
    assert declaration.output_tax_semantics == INVOICE_TAX_SEMANTICS
    assert db.query(VATDeclaration).count() == 1 and db.query(models.OperationLog).count() == audit_count


def test_red_invoice_offsets_output_tax(db):
    _declaration(db, old='100.00')
    _invoice(db, '120.00', datetime(2026, 3, 15), 'INV-Q1-A')
    _invoice(db, '-20.00', datetime(2026, 3, 16), 'INV-Q1-B')

    assert plan_backfill(db)[0]['proposed'] == Decimal('100.00')


def test_audit_historical_version_and_account_scope(db):
    original = _declaration(db)
    original.is_current = False
    db.flush()
    # 已更正版本的合成历史事实，不由此审计工具推断或生成。
    from services.tax_declaration_versions import request_digest
    successor = _declaration(db, old='71.28', semantics=INVOICE_TAX_SEMANTICS,
                             supersedes_id=original.id, revision_reason='合成原更正',
                             source_evidence='合成已核更正回执',
                             revision_request_digest=request_digest({'original': original.id}))
    other = _declaration(db, old='90.00', account_id=2)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'SCOPE-A')
    _invoice(db, '90.00', datetime(2026, 3, 15), 'SCOPE-B', account_id=2)
    first, = plan_backfill(db, 1)
    assert first['id'] == original.id and first['version_state'] == 'historical'
    assert first['proposed'] == Decimal('71.28') and first['invoice_count'] == 1
    second, = plan_backfill(db, 2)
    assert second['id'] == other.id and second['version_state'] == 'current'
    assert second['proposed'] == Decimal('90.00') and second['invoice_count'] == 1
    with pytest.raises(BusinessError) as failure:
        apply_backfill(db, [first])
    assert failure.value.data['row_ids'] == [original.id]
    db.expire_all()
    assert original.is_current is False and original.output_tax_l1 == Decimal('213.86')
    assert successor.is_current is True and successor.supersedes_id == original.id
    assert successor.output_tax_l1 == Decimal('71.28')
    assert other.output_tax_semantics is None and db.query(VATDeclaration).count() == 3


def test_missing_original_amount_is_not_fabricated_zero(db):
    declaration = _declaration(db, old=None)
    _invoice(db, '71.28', datetime(2026, 3, 15), 'MISSING-ORIGIN')
    plan = plan_backfill(db)
    assert plan[0]['old'] is None and plan[0]['status'] == 'missing_original'
    assert plan[0]['proposed'] == Decimal('71.28')
    _assert_refused_without_mutation(db, declaration, plan)
