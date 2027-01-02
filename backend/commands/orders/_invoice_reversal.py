"""Formal invoice reversal: original red/blue evidence, actual children and one atomic write contract."""

from datetime import datetime
from typing import Any, Optional

import models
from utils.dataclass_compat import dataclass
from enums import AccountMoveState
from errors import BusinessError, ErrorCode
from commands.base import Command, CommandHandler, dispatch, register
from commands.contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from commands.confirmation import ConfirmationDecl
from domain.invoice_order_entry import normalize_invoice_fact_date as _as_date
from lineage import reads, writes
from models import Invoice, Product, TaxpayerTypeHistory
from operation_result import EntityType
from rules import enforce_rules
from services.red_invoice import red_covers_original
from ._reverse_invoice_impact import (
    REVERSE_INVOICE_IMPACT, POST_RED_ADJUSTMENT_IMPACT, validate_reverse_invoice,
    validate_red_adjustment, replay_reverse_invoice, _facts as reverse_invoice_facts,
    _line_facts as red_line_facts, _request as red_request_fingerprint,
)


def _reverse_invoice_gate_date(cmd, db):
    """红冲入账的闸门日期：取红字发票自身的开票日期。

    闸门日期必须与入账日期同源（都是红票 issue_date_l1）：红冲凭证与库存流水
    一律落 booked_date_l1，只拦原票日期会让凭证落进已月结月份而不被拦。
    实体缺失返回 None，由命令自己的 NOT_FOUND 校验报。"""
    red_invoice = db.query(models.Invoice).filter(
        models.Invoice.id == cmd.red_invoice_id,
        models.Invoice.account_id == cmd.account_id,
    ).first()
    if not red_invoice:
        return None
    return _as_date(red_invoice.issue_date_l1)


@dataclass
class ReverseInvoice(Command):
    original_invoice_id: int = 0
    red_invoice_id: int = 0
    reason: str = ""
    cash_handling: Optional[str] = None
    contract=CommandContract(impact=REVERSE_INVOICE_IMPACT,validation=(ValidationCheck("同账原蓝红票、实际红票日及明确业务原次",validate_reverse_invoice),),
        idempotency=IdempotencyDecl(key="red_invoice_id",source="同账实际红票首次冲红原蓝票ID及不可变原次摘要"),
        confirmation=ConfirmationDecl(summary="{approval_summary}",
            approved_existing_source_children=frozenset({"CancelOrder", "ReverseExpense"})),
        audit=lambda cmd,db,result:(AuditRecord(operation="reverse",entity_type=EntityType.INVOICE.value,entity_id=result["original_invoice"].id,
            detail=f"正式红票#{result['red_invoice'].id}冲减原蓝票#{result['original_invoice'].id} 实际记账日{result['red_invoice'].booked_date_l1}；原因{cmd.reason}",
            business_source={"model":EntityType.INVOICE.value,"id":result["original_invoice"].id,"red_invoice_id":result["red_invoice"].id,
                             "fingerprint":red_request_fingerprint(cmd)}),))

    def replay_if_already_applied(self,db):
        return replay_reverse_invoice(self,db)

    # 红冲凭证是真实写入，业务日期按上取；期间已月结由派发闸门统一拦
    business_date_field = _reverse_invoice_gate_date


@register(ReverseInvoice)
class ReverseInvoiceHandler(CommandHandler):
    @reads(TaxpayerTypeHistory.taxpayer_type_l3)
    @reads(Product.track_inventory_l3)
    # 入账日期取红票自身开票日期；原业务日与实际退货/折让日仍留在各自字段
    @reads(Invoice.issue_date_l1)
    @reads(Invoice.change_date_l1)
    @writes(Invoice.booked_date_l1)
    def handle(self, cmd: ReverseInvoice, db: Any) -> Any:
        invoice,red_invoice,order,day,_,sources=reverse_invoice_facts(db,cmd.account_id,cmd)
        red_invoice.booked_date_l1=day
        db.flush()
        enforce_rules(db,["AS-06"],{"invoice_id":red_invoice.id})
        child_names={n for n,_ in sources};cascade_result=[]
        if "PostRedInvoiceAdjustment" in child_names:
            result=dispatch(PostRedInvoiceAdjustment(account_id=cmd.account_id,operator=cmd.operator,
                original_invoice_id=invoice.id,red_invoice_id=red_invoice.id),db)
            cascade_result.extend(result["details"])
        elif "CancelOrder" in child_names:
            from ._order import CancelOrder
            dispatch(CancelOrder(account_id=cmd.account_id,operator=cmd.operator,order_type="sale" if invoice.related_order_type=="sale_order" else "purchase",
                order_id=order.id,cash_handling=None,reversal_date=datetime.combine(day,datetime.min.time()),red_invoice_id=red_invoice.id),db)
            cascade_result.append(f"真实原订单#{order.id}按红票实际日期冲红")
        elif "ReverseExpense" in child_names:
            from commands.expense_commands import ReverseExpense
            dispatch(ReverseExpense(account_id=cmd.account_id,operator=cmd.operator,expense_id=order.id,
                 cash_handling=None,reversal_date=day),db)
            cascade_result.append(f"真实原费用#{order.id}按红票实际日期冲红")
        elif "ReverseFixedAssetPurchase" in child_names:
            from commands.fixed_asset_commands import ReverseFixedAssetPurchase
            dispatch(ReverseFixedAssetPurchase(account_id=cmd.account_id,operator=cmd.operator,asset_id=order.id,
                 reversal_date=day),db)
            cascade_result.append(f"实际原购入资产#{order.id}按红票实际日期冲红")
        else:
            cascade_result.append("已核实际原业务无新增反向；只登记真实红票税务事实")
        if red_covers_original(db,invoice):
            invoice.is_reversed=True;invoice.reversed_at=datetime.now()
        else:
            invoice.is_reversed=False;invoice.reversed_at=None
        db.flush()
        return {"original_invoice":invoice,"red_invoice":red_invoice,"cascade":cascade_result}


@dataclass
class PostRedInvoiceAdjustment(Command):
    """Actual red lines only; the existing inventory/return engine writes once."""
    business_date_field=_reverse_invoice_gate_date
    original_invoice_id:int=0
    red_invoice_id:int=0
    contract=CommandContract(impact=POST_RED_ADJUSTMENT_IMPACT,validation=(ValidationCheck("实际原蓝票原红票与原行来源",validate_red_adjustment),),
        audit=lambda cmd,db,result:(AuditRecord(operation="post_red_adjustment",entity_type=EntityType.INVOICE.value,entity_id=result["red_invoice_id"],
            detail=f"红票#{result['red_invoice_id']}实际原蓝票#{result['original_invoice_id']}按行记账，凭证#{result['move_id']}",
            business_source={"model":EntityType.INVOICE.value,"id":result["red_invoice_id"],"original_invoice_id":result["original_invoice_id"],"voucher_id":result["move_id"]}),))


@register(PostRedInvoiceAdjustment)
class PostRedInvoiceAdjustmentHandler(CommandHandler):
    def handle(self,cmd,db):
        from commands.impact_runtime import actual_auth_scope
        from ._red_cascade import cascade_red_lines
        scope=actual_auth_scope(db,cmd.account_id,write=False)
        old,red,order,*_=red_line_facts(db,scope,cmd)
        details=cascade_red_lines(db,cmd.account_id,cmd.operator,old,red,order)
        move=db.query(models.AccountMove).filter_by(ledger_id=scope.gl_ledger_id,source_type=EntityType.INVOICE.value,
            source_id=red.id,is_reversal=False,state=AccountMoveState.POSTED,move_type=EntityType.SALE_RETURN.value if old.related_order_type=="sale_order" else EntityType.PURCHASE_RETURN.value).one_or_none()
        if move is None:raise BusinessError(ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"没有实际按行红票财务凭证"})
        return {"red_invoice_id":red.id,"original_invoice_id":old.id,"move_id":move.id,"details":details}
