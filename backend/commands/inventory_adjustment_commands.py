"""Inventory count lifecycle: actual adjustment, authorized approval and exact correction.

The parent and child commands share the dispatcher and its atomic unit of work.
Source validation and voucher payloads belong to the lower inventory read service.
"""
from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models
from models_finance import AccountMove

from .base import Command, CommandHandler, dispatch, register
from .contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from .confirmation import ConfirmationDecl
from .impact_inventory_adjustment import (ADJUST_IMPACT,APPROVE_IMPACT,POST_APPROVAL_IMPACT,REVERSE_IMPACT,REVERSE_VOUCHER_IMPACT,
    validate_adjust,validate_approve,validate_reverse,validate_approval_child,validate_reversal_child,reverse_day,stocktake_day,approval_day)
from services import inventory_adjustment_source as adjustment_source
from services.inventory_adjustment_source import APPROVAL_SOURCE_MODEL
from crud.base import log_op
from errors import BusinessError, ErrorCode
from engine_inventory import InventoryEngine
from lineage import reads
from operation_result import EntityType
from models import Product


# ═══════════════════════════════════════════════════════════
# 4. AdjustInventory — 库存盘点调整
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class AdjustInventory(Command):
    business_date_field = stocktake_day
    product_id: int = 0
    quantity: float = 0.0
    adjust_date: str = ""  # 必填，YYYY-MM-DD
    reason: str  # 调整原因（delta != 0 的调整必须写明，AS-13）
    # 盘盈时无真实库存平均成本，必须明确提供估值单价。
    # 否则零成本入库会污染 StockMove.total_cost_l2 和后续 COGS
    unit_cost: Optional[float] = None
    # 两阶段流程（#72）：默认只挂 1901 过渡，审批后才转销损益；
    # approved=True 为小企业简化路径，同一事务内完成“过渡 + 转销”。
    approved: bool = False
    disposition: Optional[str] = None  # 省略时盘亏按 management、盘盈按 gain
    gain_account_code: str
    idempotency_key: str = ""
    contract=CommandContract(impact=ADJUST_IMPACT,validation=(ValidationCheck("盘点实际原次及日期",validate_adjust),),
        idempotency=IdempotencyDecl(key="idempotency_key",source="同账原盘点库存流水不可变请求键及实际摘要"),
        audit=lambda cmd,db,result:(),confirmation=ConfirmationDecl(summary="{approval_summary}"))

    def replay_if_already_applied(self,db):
        return adjustment_source.replay(db,self)


@register(AdjustInventory)
class AdjustInventoryHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    def handle(self, cmd: AdjustInventory, db: Any) -> Any:
        from finance_integration import post_journal
        from services.general_ledger_identity import get_existing_ledger_id
        ledger=get_existing_ledger_id(db,cmd.account_id)
        if not ledger:raise adjustment_source.invalid("账套永久总账归属未核")
        product,inv,target,delta,day,unit,amount,adj_id,identity,code=adjustment_source.adjust_facts(db,cmd,ledger)
        engine=InventoryEngine(db); move_date=datetime.combine(day,datetime.min.time())
        if delta>0:
            engine.inbound(account_id=cmd.account_id,product_id=product.id,quantity=int(delta),unit_price=unit,
               source_type=adjustment_source.SOURCE,source_id=adj_id,operator=cmd.operator,move_date=move_date,
               adjustment_identity=identity)
        else:
            engine.outbound(account_id=cmd.account_id,product_id=product.id,quantity=int(-delta),
                source_type=adjustment_source.SOURCE,source_id=adj_id,operator=cmd.operator,move_date=move_date,
                adjustment_identity=identity)
        stock=adjustment_source.original(db,cmd.account_id,product.id,adj_id)
        if stock.total_cost_l2!=amount:
            raise adjustment_source.invalid("真实盘点库存流水金额与原成本引擎准备事实不同")
        post_journal(db,cmd.account_id,EntityType.INVENTORY_GAIN if delta>0 else EntityType.INVENTORY_LOSS,
                {"date":day.isoformat(),"amount":stock.total_cost_l2,"source_model":adjustment_source.SOURCE,"source_id":adj_id,"inventory_account_code":code})
        if cmd.approved:
            dispatch(PostInventoryApproval(account_id=cmd.account_id,operator=cmd.operator,product_id=product.id,
                adj_id=adj_id,disposition=cmd.disposition or ("gain" if delta>0 else "management"),
                approve_date=cmd.adjust_date,gain_account_code=cmd.gain_account_code),db)
        log_op(db,cmd.account_id,"adjust","inventory",product.id,
            f"库存盘点: {target-delta}->{target}（原因: {cmd.reason}）",operator=cmd.operator,
            business_source={"model":adjustment_source.SOURCE,"status":"posted","id":adj_id,"date":day.isoformat()})
        db.flush()
        inv=db.query(models.Inventory).filter_by(account_id=cmd.account_id,product_id=product.id).one()
        inv.adjustment_id=adj_id
        inv.adjustment_receipt=adjustment_source.receipt(db,cmd.account_id,ledger,stock)
        inv.idempotent_replay=False
        return inv


# ═══════════════════════════════════════════════════════════
# 5. ApproveInventoryAdjustment — 库存盘盈盘亏审批转销（#72）
# ═══════════════════════════════════════════════════════════

def _ledger_id_for(db: Any, account_id: int) -> int:
    from services.general_ledger_identity import get_existing_ledger_id
    ledger=get_existing_ledger_id(db,account_id)
    if not ledger:raise adjustment_source.invalid("账套永久总账归属未核")
    return ledger


def _adjustment_move(db: Any, account_id: int, adj_id: int) -> Optional[AccountMove]:
    """查找盘点调整的过渡凭证（source_model=inventory_adjustment）。"""
    ledger_id = _ledger_id_for(db, account_id)
    return adjustment_source.voucher(db,ledger_id,adj_id,adjustment_source.SOURCE,required=False)


def _post_approval_voucher(db: Any, account_id: int, *, adj_id: int,
                           direction: str, amount: Decimal, disposition: str,
                           approve_date: str,
                           gain_account_code: str) -> AccountMove:
    """生成审批转销凭证：1901 → 损益/应收（盘亏），或 1901 → 收入（盘盈）。"""
    from finance_integration import post_journal

    day = adjustment_source.parse_inventory_date(approve_date, label="审批实际日期")

    ledger_id = _ledger_id_for(db, account_id)
    approved = db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == APPROVAL_SOURCE_MODEL,
        AccountMove.source_id == adj_id,
        AccountMove.is_reversal == False,
    ).first()
    if approved:
        raise BusinessError(
            code=ErrorCode.INVENTORY_ADJUSTMENT_ALREADY_APPROVED,
            data={"adj_id": adj_id},
        )

    move_type,source=adjustment_source.approval_payload(adj_id,direction,amount,disposition,day.isoformat(),gain_account_code)
    return post_journal(db,account_id,move_type,source)


@dataclass(kw_only=True)
class ApproveInventoryAdjustment(Command):
    business_date_field = approval_day
    product_id: int = 0
    adj_id: int = 0
    disposition: str = ""       # loss: management/compensation/abnormal；gain: gain
    approve_date: str = ""      # 必填，YYYY-MM-DD
    gain_account_code: str  # 仅盘盈生效：6601 或 6301
    contract=CommandContract(impact=APPROVE_IMPACT,validation=(ValidationCheck("真实盘点原流水及审批日期",validate_approve),),audit=lambda cmd,db,result:(),confirmation=ConfirmationDecl(summary="{approval_summary}"))


@register(ApproveInventoryAdjustment)
class ApproveInventoryAdjustmentHandler(CommandHandler):
    def handle(self, cmd: ApproveInventoryAdjustment, db: Any) -> Any:
        result=dispatch(PostInventoryApproval(account_id=cmd.account_id,operator=cmd.operator,product_id=cmd.product_id,
            adj_id=cmd.adj_id,disposition=cmd.disposition,approve_date=cmd.approve_date,gain_account_code=cmd.gain_account_code),db)
        log_op(db,cmd.account_id,"approve",adjustment_source.SOURCE,cmd.adj_id,
               f"库存调整审批: 商品#{cmd.product_id} 调整#{cmd.adj_id} {result['direction']} {result['amount']}（{cmd.disposition}）",operator=cmd.operator)
        db.flush()
        return result


@dataclass(kw_only=True)
class PostInventoryApproval(Command):
    """Only the actual explicitly approved inventory parent may post this voucher."""
    business_date_field=approval_day
    product_id: int
    adj_id: int
    disposition: str
    approve_date: str
    gain_account_code: str
    contract=CommandContract(impact=POST_APPROVAL_IMPACT,validation=(ValidationCheck("真实批准的父命令及原盘点来源",validate_approval_child),),
        audit=lambda cmd,db,result:(AuditRecord(operation="post_approval",entity_type=adjustment_source.SOURCE,entity_id=cmd.adj_id,
            detail=f"实际库存原调整#{cmd.adj_id}审批凭证#{result['move_id']}",
            business_source={"model":adjustment_source.SOURCE,"id":cmd.adj_id,"voucher_id":result["move_id"]}),))


@register(PostInventoryApproval)
class PostInventoryApprovalHandler(CommandHandler):
    def handle(self,cmd,db):
        ledger=_ledger_id_for(db,cmd.account_id)
        stock=adjustment_source.original(db,cmd.account_id,cmd.product_id,cmd.adj_id)
        _,direction,amount=adjustment_source.transition(db,ledger,stock)
        move=_post_approval_voucher(db,cmd.account_id,adj_id=stock.source_id,direction=direction,
              amount=amount,disposition=cmd.disposition,approve_date=cmd.approve_date,gain_account_code=cmd.gain_account_code)
        return {"message":"库存调整审批转销成功","product_id":stock.product_id,"adj_id":stock.source_id,
                "move_id":move.id,"move_type":move.move_type,"direction":direction,"amount":str(amount)}


# ═══════════════════════════════════════════════════════════
# 6. ReverseInventoryAdjustment — 冲红库存盘点调整
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class ReverseInventoryAdjustment(Command):
    business_date_field = reverse_day
    """冲红库存盘点调整（盘盈/盘亏）

    安全约束：
    - 必须提供原调整的 adj_id（AdjustInventory 返回的 StockMove.source_id）
    - 通过 InventoryEngine.reverse 反向 StockMove
    - 通过 reverse_journal 冲红 1901/1405 凭证
    """
    product_id: int = 0
    adj_id: int = 0
    reason: str
    contract=CommandContract(impact=REVERSE_IMPACT,validation=(ValidationCheck("真实原商品、盘点库存及每张原凭证",validate_reverse),),audit=lambda cmd,db,result:(),confirmation=ConfirmationDecl(summary="{approval_summary}"))


@register(ReverseInventoryAdjustment)
class ReverseInventoryAdjustmentHandler(CommandHandler):
    def handle(self, cmd: ReverseInventoryAdjustment, db: Any) -> Any:
        ledger=_ledger_id_for(db,cmd.account_id)
        stock=adjustment_source.original(db,cmd.account_id,cmd.product_id,cmd.adj_id)
        orig,_,_=adjustment_source.transition(db,ledger,stock)
        approval=adjustment_source.voucher(db,ledger,stock.source_id,adjustment_source.APPROVAL,required=False)
        InventoryEngine(db).reverse(account_id=cmd.account_id,product_id=stock.product_id,
            quantity=abs(int(stock.quantity_l1)),unit_cost=stock.unit_cost_l2,source_type=adjustment_source.SOURCE,
            source_id=stock.source_id,operator=cmd.operator,move_date=stock.move_date_l1,total_cost_override=stock.total_cost_l2)
        for move in ([approval,orig] if approval else [orig]):
            dispatch(ReverseInventoryVoucher(account_id=cmd.account_id,operator=cmd.operator,
                product_id=stock.product_id,adj_id=stock.source_id,original_move_id=move.id),db)
        log_op(db,cmd.account_id,"reverse",adjustment_source.SOURCE,stock.source_id,
               f"冲红库存调整: 商品#{stock.product_id} 原调整#{stock.source_id}；原因 {cmd.reason}",operator=cmd.operator)
        db.flush()
        return {"message":"库存调整冲红成功","product_id":stock.product_id,"adj_id":stock.source_id,
                "journal_reversed":True,"approval_reversed":approval is not None}


@dataclass(kw_only=True)
class ReverseInventoryVoucher(Command):
    """Only reverse the exact original inventory or approval voucher named by the real parent."""
    business_date_field=reverse_day
    product_id: int
    adj_id: int
    original_move_id: int
    contract=CommandContract(impact=REVERSE_VOUCHER_IMPACT,validation=(ValidationCheck("真实父命令指定的唯一原凭证",validate_reversal_child),),
        audit=lambda cmd,db,result:(AuditRecord(operation="reverse_voucher",entity_type=adjustment_source.SOURCE,entity_id=cmd.adj_id,
            detail=f"实际原盘点#{cmd.adj_id}原凭证#{cmd.original_move_id}冲红至#{result['move_id']}",
            business_source={"model":adjustment_source.SOURCE,"id":cmd.adj_id,"voucher_id":result["move_id"],"original_move_id":cmd.original_move_id}),))


@register(ReverseInventoryVoucher)
class ReverseInventoryVoucherHandler(CommandHandler):
    def handle(self,cmd,db):
        from finance_integration import reverse_journal
        move=db.get(AccountMove,cmd.original_move_id)
        result=reverse_journal(db,cmd.account_id,move.source_type,cmd.adj_id)
        if result is None or result.reversed_entry_id!=move.id:
            raise adjustment_source.invalid("未实际冲红指定库存原凭证")
        return {"move_id":result.id,"original_move_id":move.id}
