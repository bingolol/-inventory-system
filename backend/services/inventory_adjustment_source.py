"""Exact original inventory adjustment facts, reused by write, receipt and read interfaces."""
from datetime import datetime
from decimal import Decimal
import hashlib
import json

from sqlalchemy import func

import models
from commands.idempotency import normalize_key
from errors import BusinessError,ErrorCode
from models_finance import AccountMove
from operation_result import EntityType
from policy.business_date import as_business_date
from utils.price import line_amount_from

SOURCE=EntityType.INVENTORY_ADJUSTMENT.value
APPROVAL=EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value


def invalid(details):
    return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":details})


def identity(cmd):
    key=normalize_key(cmd.idempotency_key)
    if not key:raise invalid("库存盘点必须沿用真实首次原次的 idempotency_key；网页先建立业务原次，断响应先查询，不要换键重做。")
    facts={"product_id":cmd.product_id,"quantity":str(Decimal(str(cmd.quantity)).normalize()),
           "adjust_date":cmd.adjust_date,"reason":cmd.reason,"unit_cost":str(Decimal(str(cmd.unit_cost)).normalize()) if cmd.unit_cost is not None else None,
           "approved":bool(cmd.approved),"disposition":cmd.disposition,"gain_account_code":cmd.gain_account_code}
    fingerprint=hashlib.sha256(json.dumps(facts,sort_keys=True,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
    return key,fingerprint


def original(db,account_id,product_id,adj_id):
    rows=db.query(models.StockMove).filter_by(account_id=account_id,source_type=SOURCE,source_id=adj_id).all()
    if len(rows)!=1 or rows[0].product_id!=product_id or not rows[0].quantity_l1 or rows[0].move_date_l1 is None:
        raise invalid("该盘点原流水/原商品未唯一核实，禁止按裸调整编号、其他商品或金额推断")
    if db.query(models.Product.id).filter_by(account_id=account_id,id=product_id).first() is None:
        raise invalid("盘点原商品已不属于当前账套")
    return rows[0]


def voucher(db,ledger_id,adj_id,source_type,*,required=True):
    rows=db.query(AccountMove).filter_by(ledger_id=ledger_id,source_type=source_type,source_id=adj_id,
                                        is_reversal=False,state="posted").all()
    if len(rows)>1 or (not rows and required):
        raise invalid("原盘点过渡/审批凭证未唯一核实")
    return rows[0] if rows else None


def reversal(db,ledger_id,orig):
    if orig is None:return None
    rows=db.query(AccountMove).filter_by(ledger_id=ledger_id,source_type=orig.source_type,source_id=orig.source_id,
                                       reversed_entry_id=orig.id,is_reversal=True,state="posted").all()
    if len(rows)>1:raise invalid("原盘点存在多张有效反向凭证")
    return rows[0] if rows else None


def transition(db,ledger_id,stock):
    from commands.product_commands import _adjustment_direction_amount
    move=voucher(db,ledger_id,stock.source_id,SOURCE)
    direction,value=_adjustment_direction_amount(db,move)
    expected="gain" if stock.quantity_l1>0 else "loss"
    if (stock.total_cost_l2 is None or stock.total_cost_l2<=0 or value!=stock.total_cost_l2
            or direction!=expected or move.date_l1!=as_business_date(stock.move_date_l1)):
        raise invalid("原盘点库存流水与1901过渡凭证日期、方向、金额不一致，待核")
    return move,direction,value


def _posting_status(db,account_id,stock,orig,approval,reversed_move,approval_reversed,direction,value):
    """Original inventory + GL evidence must agree before a recorded attempt can be acknowledged."""
    reverse_stock=db.query(models.StockMove).filter_by(account_id=account_id,
        source_type=SOURCE+"_reversal",source_id=stock.source_id).all()
    related=db.query(AccountMove.id).filter(AccountMove.ledger_id==orig.ledger_id,
        AccountMove.source_id==stock.source_id,AccountMove.source_type.in_((SOURCE,APPROVAL)),
        AccountMove.state=="posted").all()
    verified_ids={move.id for move in (orig,approval,reversed_move,approval_reversed) if move is not None}
    if {item[0] for item in related}!=verified_ids:
        return "needs_review"  # A posted orphan or ambiguous reversal is not a successful control receipt.
    if approval is not None:
        expected=EntityType.INVENTORY_GAIN_APPROVED if direction=="gain" else EntityType.INVENTORY_LOSS_APPROVED
        if (approval.move_type!=expected or approval.date_l1<orig.date_l1
                or approval.amount_total_l2!=value):
            return "needs_review"
    if reversed_move is None:
        return "posted" if not reverse_stock and approval_reversed is None else "needs_review"
    if len(reverse_stock)!=1 or (approval is not None)!=(approval_reversed is not None):
        return "needs_review"
    mirror=reverse_stock[0]
    if (mirror.product_id!=stock.product_id or mirror.quantity_l1!=-stock.quantity_l1
            or mirror.total_cost_l2!=stock.total_cost_l2
            or as_business_date(mirror.move_date_l1)!=as_business_date(stock.move_date_l1)
            or reversed_move.amount_total_l2!=orig.amount_total_l2 or reversed_move.date_l1!=orig.date_l1
            or (approval_reversed is not None and (approval_reversed.amount_total_l2!=approval.amount_total_l2
                                                  or approval_reversed.date_l1!=approval.date_l1))):
        return "needs_review"
    return "reversed"


def receipt(db,account_id,ledger_id,stock):
    from engine_inventory import InventoryEngine
    orig,direction,value=transition(db,ledger_id,stock);approval=voucher(db,ledger_id,stock.source_id,APPROVAL,required=False)
    inv=db.query(models.Inventory).filter_by(account_id=account_id,product_id=stock.product_id).one_or_none()
    if inv is None:raise invalid("盘点原商品当前缓存缺失，不能伪造成功回执")
    quantity,total_value,average_cost=InventoryEngine(db).current_cost_basis(account_id,stock.product_id)
    reversed_move=reversal(db,ledger_id,orig)
    approval_reversed=reversal(db,ledger_id,approval)
    if stock.adjustment_approved_requested is True and (approval is None or approval.date_l1!=orig.date_l1):
        raise invalid("首次同事务审批原凭证未核实")
    return {"original_receipt":{"adjustment_id":stock.source_id,"stock_move_id":stock.id,"product_id":stock.product_id,
              "adjust_date":orig.date_l1.isoformat(),"delta":str(stock.quantity_l1),"direction":direction,"amount":str(value),
              "target_quantity":str(stock.adjustment_target_quantity) if stock.adjustment_target_quantity is not None else None,
              "transition_voucher_id":orig.id,
              "approval_voucher_id":approval.id if approval is not None and stock.adjustment_approved_requested is True else None,
              "approval_date":approval.date_l1.isoformat() if approval is not None and stock.adjustment_approved_requested is True else None,
              "original_facts_available":bool(stock.adjustment_request_key and stock.adjustment_request_fingerprint and
                                              stock.adjustment_target_quantity is not None and stock.adjustment_approved_requested is not None)},
            "current":{"quantity":str(quantity),"total_value":str(total_value),
                       "average_cost":str(average_cost),"reversed":reversed_move is not None,
                       "posting_status":_posting_status(db,account_id,stock,orig,approval,reversed_move,approval_reversed,direction,value),
                       "approval_voucher_id":approval.id if approval and not approval_reversed else None,
                       "approval_date":approval.date_l1.isoformat() if approval and not approval_reversed else None}}


def replay(db,cmd):
    from finance_integration import get_existing_ledger_id
    key,fingerprint=identity(cmd)
    old=db.query(models.StockMove).filter_by(account_id=cmd.account_id,adjustment_request_key=key).one_or_none()
    if old is None:return None
    if old.product_id!=cmd.product_id or old.source_type!=SOURCE or old.adjustment_request_fingerprint!=fingerprint:
        raise BusinessError(ErrorCode.DUPLICATE_ENTRY,data={"details":"相同盘点原次键与首次商品/数量/日期/原因不同，不重录"})
    verified=original(db,cmd.account_id,cmd.product_id,old.source_id)
    ledger=get_existing_ledger_id(db,cmd.account_id)
    if not ledger:raise invalid("账套永久总账归属未核")
    original_receipt=receipt(db,cmd.account_id,ledger,verified)
    inv=db.query(models.Inventory).filter_by(account_id=cmd.account_id,product_id=cmd.product_id).one()
    inv.adjustment_id=old.source_id
    inv.adjustment_receipt=original_receipt
    inv.idempotent_replay=True
    return inv


def adjust_facts(db,cmd,ledger_id):
    from engine_inventory import InventoryEngine
    key,fingerprint=identity(cmd)
    product=db.query(models.Product).filter_by(account_id=cmd.account_id,id=cmd.product_id).one_or_none()
    if product is None or product.track_inventory_l3 is not True:
        raise invalid("库存盘点只允许当前账本实际追踪库存的商品，服务项目无库存盘点")
    if cmd.quantity is None:raise invalid("目标数量必须明确")
    target=Decimal(str(cmd.quantity))
    if not target.is_finite() or target<0 or target!=target.to_integral_value():raise invalid("盘点数量必须为非负整数")
    if not cmd.reason or not cmd.reason.strip():raise invalid("盘点实际原因必填")
    try:day=datetime.strptime(cmd.adjust_date,"%Y-%m-%d").date()
    except (ValueError,TypeError):raise invalid("盘点实际日期必须为 YYYY-MM-DD") from None
    from policy.business_date import require_business_date_reached
    require_business_date_reached(day)
    inv=db.query(models.Inventory).filter_by(account_id=cmd.account_id,product_id=product.id).one_or_none()
    old,_,average=InventoryEngine(db).current_cost_basis(cmd.account_id,product.id)
    delta=target-old
    if not delta:raise invalid("实际盘点与当前库存相同，无库存或凭证调整；未入账")
    if delta>0:
        unit=Decimal(str(cmd.unit_cost)) if cmd.unit_cost is not None and cmd.unit_cost>0 else (
             average if average>0 else product.purchase_price_l3)
        if unit is None or unit<=0:raise invalid("实物商品盘盈须明确有效估值成本")
        amount=line_amount_from(delta,unit)
    else:
        if inv is None or average<=0:
            raise invalid("盘亏须有有效账面成本基础")
        if cmd.unit_cost is not None:raise invalid("盘亏单位成本只能取实际账面移动平均成本，不接受人工覆盖")
        _,unit,_,amount,_,_,_=InventoryEngine(db).prepare_outbound_cost(cmd.account_id,product,int(-delta))
    if amount<=0:raise invalid("盘点结转金额为零或未核，不能写库存与总账不一致的调整")
    # Existing real transition/approval sources may predate this new mechanism.
    # Allocate under the common ledger write lock, not a timestamp or a guessed existing business id.
    highest=db.query(func.max(models.StockMove.source_id)).filter(models.StockMove.account_id==cmd.account_id,
        models.StockMove.source_type.in_((SOURCE,SOURCE+"_reversal"))).scalar() or 0
    gl_high=db.query(func.max(AccountMove.source_id)).filter(AccountMove.ledger_id==ledger_id,
        AccountMove.source_type.in_((SOURCE,APPROVAL))).scalar() or 0
    return product,inv,target,delta,day,unit,amount,max(highest,gl_high)+1,(key,fingerprint,target,bool(cmd.approved))


def read_by_reference(db,account_id,ledger_id,product_id,*,adj_id=None,idempotency_key=None):
    if (adj_id is None)==(not idempotency_key):
        raise invalid("精确提供原调整编号或原首次请求键其一，不按金额/日期猜原次")
    if adj_id is not None:
        stock=original(db,account_id,product_id,adj_id)
    else:
        key=normalize_key(idempotency_key)
        found=db.query(models.StockMove).filter_by(account_id=account_id,adjustment_request_key=key).one_or_none()
        if found is None: return {"found":False,"original_receipt":None,"current":None}
        stock=original(db,account_id,product_id,found.source_id)
    return {"found":True,**receipt(db,account_id,ledger_id,stock)}
