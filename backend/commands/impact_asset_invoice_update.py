"""Invoice-linked card edit is only an orchestrator to the same exact master child."""
import models
from commands.impact_contract import ImpactDecl, ImpactKind, ImpactPlan, ImpactViolation, RowRef
from errors import BusinessError, ErrorCode
from operation_result import EntityType


def validate_asset_invoice_update(cmd,db):
    asset=db.query(models.FixedAsset).filter_by(account_id=cmd.account_id,id=cmd.asset_id).first()
    if asset is None:
        raise BusinessError(code=ErrorCode.FIXED_ASSET_NOT_FOUND,data={"asset_id":cmd.asset_id})
    invoices=db.query(models.Invoice).filter_by(account_id=cmd.account_id,related_order_id=cmd.asset_id,
        related_order_type=EntityType.FIXED_ASSET.value,is_red_invoice=False).all()
    if len(invoices)>1:
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"资产有多个原蓝票关联，请先核对真实原始发票"})
    invoice=invoices[0] if invoices else None
    if cmd.original_value is not None and invoice and cmd.tax_amount is None:
        raise BusinessError(code=ErrorCode.INVOICE_TAX_REQUIRED,
            data={"field":"tax_amount","asset_id":asset.id,"invoice_id":invoice.id},action_data={"fields":["tax_amount"]})
    if cmd.tax_amount is not None:
        raise BusinessError(code=ErrorCode.READONLY_DATA,data={"details":"固定资产已入账，原值和发票税额不可改写。"},
            ai_instruction="STOP_RETRYING. 请保留原始购入记录。")
    return asset,invoice


def _resolve(cmd,db,scope):
    asset,_=validate_asset_invoice_update(cmd,db)
    ref=RowRef("fixed_assets",asset.id);name="UpdateFixedAsset"
    return ImpactPlan(type(cmd).__name__,scope,ImpactKind.MASTER_DATA,frozenset(),(),children=frozenset({name}),
        required_children=frozenset({name}),required_child_counts=((name,1),),required_child_sources=((name,ref),),
        no_financial_effect_reason="关联发票的卡片编辑只复用正式卡片主档子命令；发票、原值、原始凭证只读")


def _read(cmd,db,result,scope):
    asset,invoice=validate_asset_invoice_update(cmd,db)
    if result["asset"].id!=asset.id or (
        (result[EntityType.INVOICE.value].id if result[EntityType.INVOICE.value] else None)!=(invoice.id if invoice else None)):
        raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"关联资产/原始发票回执不一致"})
    return ()


def _observe(db,records,scope):
    return (),tuple(ImpactViolation("UNDECLARED_OR_AMBIGUOUS_EFFECT",r.get("table") or "",
                                    detail="linked invoice card parent must not mutate directly") for r in records)


ASSET_INVOICE_UPDATE_IMPACT=ImpactDecl(_resolve,_read,_observe)
