"""Joint blue invoice and asset purchase, exact actual invoice/PDF/asset/journal sources."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from enums import AccountMoveState
import models
from account_codes import FIXED_ASSETS
from commands.impact_journal import journal_day as _day, observe_journal_posting
from commands.impact_contract import (
    ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, ObservedWrite, Operation,
    ResultProof, RowRef, WritePermit, WriteRole,
)
from commands.impact_expense import journal_plan
from errors import BusinessError, ErrorCode
from models_finance import AccountMove
from operation_result import EntityType

ASSET=models.FixedAsset.__tablename__
SOURCE=EntityType.FIXED_ASSET_PURCHASE.value


def _resolve(cmd,db,scope):
    from services.asset_invoice_facts import prepare_asset_invoice,asset_invoice_journal_source
    from commands.orders._invoice_impact import invoice_insert_permits, _valid_cert_date
    from services.journal_layout import JournalLayoutBuilder
    prepared=prepare_asset_invoice(cmd,db)
    issue=prepared["issue_date"]; day=_day(prepared["business_date"])
    # Use the exact certification facts the handler will persist, including
    # those derived from confirmed intake data rather than raw command fields.
    certification_day = _valid_cert_date(SimpleNamespace(
        direction=cmd.direction, invoice_type=cmd.invoice_type, issue_date_l1=issue,
        **prepared["certification"],
    ))
    dates = {issue, day}
    if certification_day is not None:
        dates.add(certification_day)
    # The command declares the full resolved plan dates to the common
    # dispatcher gate, including this independently derived certification day.
    invoice=list(invoice_insert_permits(cmd,db,scope,day=issue))
    for index,permit in enumerate(invoice):
        if permit.name=="invoice_link":
            invoice[index]=replace(permit,relation_slots=("asset",),min_count=1)
    attrs=(("asset_code",cmd.asset_code),("name",cmd.asset_name),("category",cmd.category),
           ("original_value_l1",prepared["asset_original_value"]),("salvage_rate_l3",Decimal(str(cmd.salvage_rate))),
           ("useful_life_l3",cmd.useful_life),("depreciation_method_l3",cmd.depreciation_method),
           ("accumulated_depreciation_l4",Decimal("0")),("status",cmd.asset_status),
           ("start_date_l1",prepared["start_date"]))
    permits=invoice+[
        WritePermit("asset_insert",ASSET,Operation.INSERT,WriteRole.FACT,result_slot="asset",
            relation_slots=(EntityType.INVOICE.value,),expected_attrs=attrs,min_count=1,max_count=1),
        WritePermit("asset_audit","operation_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("asset",),
            expected_attrs=(("entity_type",EntityType.FIXED_ASSET.value),("operation","create")),min_count=1,max_count=1),
        WritePermit("asset_snapshot","audit_logs",Operation.INSERT,WriteRole.AUDIT,relation_slots=("asset",),
            expected_attrs=(("entity_type",ASSET),("action","create")),min_count=1,max_count=1)]
    payload=asset_invoice_journal_source(cmd,prepared)
    layout=JournalLayoutBuilder(db).asset_purchase_layout(payload,FIXED_ASSETS)
    permits.extend(journal_plan(db,scope,day,EntityType.FIXED_ASSET_PURCHASE,payload,source_type=SOURCE,
        source_slot="asset",partner_slots={EntityType.FIXED_ASSET.value:"asset"},built_layout=layout))
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.POSTING,frozenset(dates),tuple(permits),
                      frozenset({"asset",EntityType.INVOICE.value,"voucher"}))


def _actual(db,scope,asset_id,invoice_id=None):
    from commands.impact_runtime import verify_gl_ownership
    verify_gl_ownership(db,scope,scope.gl_ledger_id)
    asset=db.query(models.FixedAsset).filter_by(account_id=scope.account_id,id=asset_id).first()
    query=db.query(models.Invoice).filter_by(account_id=scope.account_id,related_order_type="fixed_asset",
        related_order_id=asset_id,is_red_invoice=False)
    invoices=query.all()
    moves=db.query(AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=SOURCE,source_id=asset_id,
        state=AccountMoveState.POSTED,is_reversal=False).all()
    if asset is None or len(invoices)!=1 or len(moves)!=1 or (invoice_id is not None and invoices[0].id!=invoice_id):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"联合资产发票、实际卡片及原购置凭证来源不唯一或归属不一致"})
    return asset,invoices[0],moves[0]


def _result(cmd,db,result,scope):
    asset,invoice,move=_actual(db,scope,result["asset"].id,result["invoice"].id)
    return (ResultProof("asset",RowRef(ASSET,asset.id),scope,True),
            ResultProof(EntityType.INVOICE.value,RowRef("invoices",invoice.id),scope,True),
            ResultProof("voucher",RowRef("account_moves",move.id),scope,True))


def _observe(db,records,scope):
    from commands.orders._invoice_impact import observe_invoice_effects
    def invoice_owned(record):
        if record.get("table") in ("invoices","invoice_items","business_pdf_originals","purchase_invoice_discrepancies"):
            return True
        if record.get("table") in ("operation_logs","audit_logs"):
            return record.get("after",{}).get("entity_type") in (EntityType.INVOICE.value,"invoices","purchase_invoice_discrepancy")
        return False
    invoices=tuple(r for r in records if invoice_owned(r))
    asset_records=tuple(r for r in records if r.get("table")==ASSET or r.get("table") in ("operation_logs","audit_logs")
                        and r.get("after",{}).get("entity_type") in (EntityType.FIXED_ASSET.value,ASSET))
    common=tuple(r for r in records if r not in invoices and r not in asset_records)
    iw,ie=observe_invoice_effects(db,invoices,scope)
    writes,failures=observe_journal_posting(db,common,scope,source_models={SOURCE:(models.FixedAsset,ASSET)},
        audit_targets={"fixed_asset":ASSET},partner_models={"fixed_asset":(models.FixedAsset,ASSET),
                                                            "supplier":(models.Supplier,"suppliers")})
    writes,failures=list(writes)+list(iw),list(failures)+list(ie)
    for r in asset_records:
        table,identity,op=r.get("table"),r.get("row_id"),r.get("operation")
        if type(identity) is not int or identity<=0 or op!="insert":
            failures.append(ImpactViolation("UNOBSERVED_WRITE",table or ""));continue
        ref=RowRef(table,identity);facts=r.get("after",{})
        if facts.get("account_id")!=scope.account_id:
            failures.append(ImpactViolation("WRONG_LEDGER_OR_IDENTITY",table,ref));continue
        asset_id=identity if table==ASSET else facts.get("entity_id")
        asset,invoice,move=_actual(db,scope,asset_id)
        if table==ASSET:
            attrs=tuple((k,facts.get(k)) for k in ("asset_code","name","category","useful_life_l3","depreciation_method_l3","status","start_date_l1"))
            attrs+=tuple((k,Decimal(str(facts[k]))) for k in ("original_value_l1","salvage_rate_l3","accumulated_depreciation_l4"))
            related=frozenset({RowRef("invoices",invoice.id)});role=WriteRole.FACT;dates=frozenset({move.date_l1})
        else:
            attrs=tuple((k,facts.get(k)) for k in ("entity_type","operation","action"))
            related=frozenset({RowRef(ASSET,asset.id)});role=WriteRole.AUDIT;dates=frozenset()
        writes.append(ObservedWrite(table,ref,Operation.INSERT,role,scope,dates,r["changed_fields"],related,attributes=attrs))
    return tuple(writes),tuple(failures)


ASSET_INVOICE_CREATE_IMPACT=ImpactDecl(_resolve,_result,_observe)
