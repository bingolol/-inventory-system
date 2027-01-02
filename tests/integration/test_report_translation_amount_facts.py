"""External warning label is not an authority to rewrite copied numeric evidence."""
from decimal import Decimal

import models
from models_finance import AccountMove, AccountMoveLine, VATDeclaration
from models_reporting import ReportWarning
from tests.integration.test_report_fill import _report, _translate, _import, _warnings
from tests.integration.test_report_voucher_ledger_provenance_0e034723 import _snapshot


def test_report_translate_preserves_conflicting_source_numbers_and_imports_actual_difference(client,db):
    _report(client)
    db.rollback()
    engine=db.get_bind()
    before=_snapshot(engine)
    result=_translate(client,"营业收入\t100.00\t99.00\t相等")
    row,=result["items"]
    assert row["row_code"]=="IS-1" and row["page_values"]["result"]=="相等"
    assert row["source_text"]=="营业收入\t100.00\t99.00\t相等"
    assert row["category"]=="pending_confirm" and row["suggested_category"]=="verify"
    assert _snapshot(engine)==before
    assert Decimal(row["current_value"])==100 and Decimal(row["expected_value"])==99,row
    imported=_import(client,[row])
    assert len(imported["created"])==1 and not imported["duplicates"] and not imported["invalid"]
    stored, = [warning for warning in _warnings(client) if warning["source_text"]==row["source_text"]]
    assert Decimal(stored["current_value"])==100 and Decimal(stored["expected_value"])==99
    assert stored["category"]=="pending_confirm" and stored["decision"] is None
    db.rollback()
    physical=db.query(ReportWarning).filter_by(id=stored["id"]).one()
    assert physical.current_value==Decimal(100) and physical.expected_value==Decimal(99)
    after=_snapshot(engine)
    # Explicit warning evidence can change only warning-side rows/audit, never
    # stock, vouchers, tax or ordinary accounting business records.
    for model in (AccountMove, AccountMoveLine, models.StockMove, models.Inventory,
                  models.Invoice, models.SaleOrder, models.PurchaseOrder, VATDeclaration):
        assert after[model.__tablename__]==before[model.__tablename__]


def test_report_translate_equal_numbers_and_missing_expected(client,db):
    _report(client)
    db.rollback()
    before=_snapshot(db.get_bind())
    equal,=_translate(client,"营业收入\t100.00\t100.00\t一致")["items"]
    assert Decimal(equal["current_value"])==100 and Decimal(equal["expected_value"])==100
    missing,=_translate(client,"营业收入\t100.00\t通过")["items"]
    assert Decimal(missing["current_value"])==100 and missing["expected_value"] is None,missing
    assert _snapshot(db.get_bind())==before


def test_report_translate_preserves_cumulative_header_math_despite_text(client,db):
    _report(client)
    db.rollback()
    before=_snapshot(db.get_bind())
    header,=_translate(client,"项目\t本年累计\t本期\t上期累计\t结果\n营业收入\t100.00\t40.00\t50.00\t一致")["items"]
    assert header["column_code"]=="cumulative_amount"
    assert Decimal(header["current_value"])==100 and Decimal(header["expected_value"])==90,header
    assert Decimal(header["page_values"]["period"])==40
    assert Decimal(header["page_values"]["prior_cumulative"])==50
    assert _snapshot(db.get_bind())==before
