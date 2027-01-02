"""Exact original inventory adjustment facts, reused by write, receipt and read interfaces."""
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json

from sqlalchemy import func

import models
from account_codes import (INVENTORY_ACCOUNT_CODES, INVENTORY_GOODS, PENDING_PROPERTY_GAINS_LOSSES,
                           ADMINISTRATIVE_EXPENSES, GAIN_ACCOUNT_CODES, NON_OPERATING_EXPENSES, OTHER_RECEIVABLES)
from domain.idempotency_keys import normalize_key
from errors import BusinessError,ErrorCode,legal_values_text
from models_finance import AccountMove, AccountMoveLine, Ledger, LedgerAccount
from operation_result import EntityType
from enums import AccountMoveState, OrderStatus, INVENTORY_DISPOSITIONS_BY_DIRECTION
from lineage import reads
from policy.business_date import as_business_date
from services.posted_voucher_selection import posted_voucher_selection
from utils.price import line_amount_from

SOURCE=EntityType.INVENTORY_ADJUSTMENT.value
APPROVAL=EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value


# 盘亏查明原因后的转销科目：管理责任/正常损耗、责任人或保险赔偿、非常损失
LOSS_DISPOSITION_ACCOUNTS = {
    "management": ADMINISTRATIVE_EXPENSES,
    "compensation": OTHER_RECEIVABLES,
    "abnormal": NON_OPERATING_EXPENSES,
}
# 盘盈转销默认冲减管理费用，也可按性质计入营业外收入（6301）；可选项集合在 account_codes
GAIN_DISPOSITION = INVENTORY_DISPOSITIONS_BY_DIRECTION["gain"][0]

APPROVAL_SOURCE_MODEL = APPROVAL


def approval_payload(adj_id,direction,amount,disposition,approve_date,gain_account_code) -> tuple[EntityType, dict]:
    source = {
        "amount": amount,
        "date": approve_date,
        "source_model": APPROVAL_SOURCE_MODEL,
        "source_id": adj_id,
    }
    if direction == "loss":
        account_code = LOSS_DISPOSITION_ACCOUNTS.get(disposition)
        if not account_code:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "盘亏审批 disposition 必须是 management/compensation/abnormal"},
            )
        source["loss_account_code"] = account_code
        move_type = EntityType.INVENTORY_LOSS_APPROVED
    elif direction == "gain":
        if disposition != GAIN_DISPOSITION:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "盘盈审批 disposition 必须是 gain"},
            )
        if gain_account_code not in GAIN_ACCOUNT_CODES:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"盘盈转销科目“{gain_account_code}”不合法，"
                                 f"合法值：{legal_values_text(GAIN_ACCOUNT_CODES)}"},
            )
        source["gain_account_code"] = gain_account_code
        move_type = EntityType.INVENTORY_GAIN_APPROVED
    else:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未知盘点方向: {direction}"},
        )

    return move_type,source


def invalid(details):
    return BusinessError(ErrorCode.VALIDATION_ERROR,data={"details":details})


def parse_inventory_date(value, *, label: str) -> date:
    """Parse the same actual stocktake/approval day for planning and receipt verification.

    Retain the existing valid year-month-day inputs (including unpadded month/day);
    reject an invalid or missing day before any journal/stock write.
    """
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        raise invalid(f"{label}必须为 YYYY-MM-DD") from None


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
    rows=db.scalars(posted_voucher_selection(ledger_id).filter_by(
        source_type=source_type,source_id=adj_id,is_reversal=False)).all()
    if len(rows)>1 or (not rows and required):
        raise invalid("原盘点过渡/审批凭证未唯一核实")
    return rows[0] if rows else None


def reversal(db,ledger_id,orig):
    if orig is None:return None
    if orig.ledger_id!=ledger_id:raise invalid("原盘点凭证不属于当前真实总账")
    rows=db.scalars(posted_voucher_selection(ledger_id).filter_by(
        source_type=orig.source_type,source_id=orig.source_id,
        reversed_entry_id=orig.id,is_reversal=True)).all()
    if len(rows)>1:raise invalid("原盘点存在多张有效反向凭证")
    return rows[0] if rows else None


def _classification_missing(details):
    return BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING, data={
        "field": "inventory_account_code",
        "field_label": "盘点商品已核实的存货分类",
        "details": details,
    }, ai_instruction="STOP_RETRYING. 核对实际采购/期初原单及其已过账凭证，不能默认库存商品1405或原材料1403。")


def _voucher_lines(db, move):
    rows = db.query(AccountMoveLine, LedgerAccount).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id, LedgerAccount.ledger_id == move.ledger_id).all()
    if len(rows) != len(move.line_ids):
        raise _classification_missing("实际凭证分录的账套归属冲突")
    return [(account.code, line.debit_l2, line.credit_l2) for line, account in rows]


def _transition_facts(db, ledger_id, stock):
    move = voucher(db, ledger_id, stock.source_id, SOURCE)
    lines = _voucher_lines(db, move)
    amount = stock.total_cost_l2
    gain = stock.quantity_l1 > 0
    direction = "gain" if gain else "loss"
    expected_type = EntityType.INVENTORY_GAIN if gain else EntityType.INVENTORY_LOSS
    inventory_codes = {code for code, _, _ in lines if code in INVENTORY_ACCOUNT_CODES}
    if (amount is None or amount <= 0 or len(inventory_codes) != 1
            or len(lines) != 2 or move.move_type != expected_type
            or move.date_l1 != as_business_date(stock.move_date_l1)
            or move.amount_total_l2 != amount):
        raise invalid("原盘点库存流水与过渡凭证日期、方向、金额、存货科目不一致，待核")
    code = next(iter(inventory_codes))
    expected = ({(code, amount, Decimal(0)), (PENDING_PROPERTY_GAINS_LOSSES, Decimal(0), amount)}
                if gain else {(code, Decimal(0), amount), (PENDING_PROPERTY_GAINS_LOSSES, amount, Decimal(0))})
    if set(lines) != expected:
        raise invalid("原盘点须有唯一实际存货科目与1901、同额反方向分录")
    return move, direction, amount, code


def transition(db, ledger_id, stock):
    move, direction, amount, _ = _transition_facts(db, ledger_id, stock)
    return move, direction, amount


def _effective_opening_code(db, account_id, ledger_id, stock, day):
    """The original opening fact + its actual journal and stock detail, not a default code."""
    opening = db.query(models.OpeningBalance).filter_by(account_id=account_id, id=stock.source_id).one_or_none()
    if opening is None or opening.date_l1 != as_business_date(stock.move_date_l1):
        raise _classification_missing("期初库存流水无法关联同账真实原期初")
    move = voucher(db, ledger_id, opening.id, EntityType.OPENING_BALANCE.value)
    if move.date_l1 != opening.date_l1 or move.move_type != EntityType.OPENING_BALANCE.value:
        raise _classification_missing("期初原凭证日期/类型不一致")
    revs = db.query(AccountMove).filter_by(reversed_entry_id=move.id, state=AccountMoveState.POSTED).filter(
        AccountMove.date_l1 <= day).all()
    mirrors = db.query(models.StockMove).filter_by(account_id=account_id, product_id=stock.product_id,
        source_type=EntityType.PRODUCT_OPENING.value + "_reversal", source_id=opening.id).all()
    if opening.is_reversed:
        if (len(revs) == len(mirrors) == 1 and revs[0].ledger_id == ledger_id and revs[0].is_reversal
                and revs[0].date_l1 == move.date_l1 and mirrors[0].quantity_l1 == -stock.quantity_l1
                and mirrors[0].total_cost_l2 == stock.total_cost_l2):
            return None
        raise _classification_missing("已冲期初原券及库存镜像不一致")
    rows = db.query(models.StockMove).filter_by(account_id=account_id,
        source_type=EntityType.PRODUCT_OPENING.value, source_id=opening.id).all()
    # The product opening allocation is backed by the one actual inventory journal line.
    # Multiple inventory classes in a single legacy opening cannot be assigned to a product.
    lines = [(code, debit, credit) for code, debit, credit in _voucher_lines(db, move)
             if code in INVENTORY_ACCOUNT_CODES]
    owned_products = {row[0] for row in db.query(models.Product.id).filter_by(account_id=account_id).filter(
        models.Product.id.in_({row.product_id for row in rows})).all()}
    if (revs or mirrors or len(lines) != 1 or lines[0][1] != opening.inventory_value_l1
            or lines[0][2] != 0 or not opening.inventory_value_l1 or opening.inventory_value_l1 <= 0
            or len(owned_products) != len(rows)
            or any(row.quantity_l1 <= 0 or row.total_cost_l2 is None or row.total_cost_l2 < 0
                   or as_business_date(row.move_date_l1) != opening.date_l1 for row in rows)
            or sum(row.total_cost_l2 for row in rows) != opening.inventory_value_l1):
        raise _classification_missing("期初真实存货分录、总额、逐商品明细或冲红状态不能一致核实")
    return lines[0][0]


@reads(models.PurchaseOrder.inventory_account_code_l3)
def inventory_account_for_adjustment(db, account_id, ledger_id, product_id, day, *, before_stock_id=None):
    """Resolve one proven stock account as of the stocktake, without choosing a new purpose.

    Completed procurement and allocated opening stocks are anchors. Prior adjustments
    only corroborate those facts: old 1405 defaults cannot prove a new classification.
    """
    from services.general_ledger_identity import get_existing_ledger_id
    from services.purchase_original_source import resolve_original_purchase_accounts

    if get_existing_ledger_id(db, account_id) != ledger_id:
        raise _classification_missing("真实总账归属待核")
    cutoff = as_business_date(day)
    flows = db.query(models.StockMove).filter_by(account_id=account_id, product_id=product_id).all()
    if any(row.move_date_l1 is None for row in flows):
        raise _classification_missing("历史库存流水日期缺失")
    flows = [row for row in flows if as_business_date(row.move_date_l1) <= cutoff
             and (before_stock_id is None or row.id != before_stock_id)]
    orders = db.query(models.PurchaseOrder).join(models.PurchaseItem).filter(
        models.PurchaseOrder.account_id == account_id, models.PurchaseOrder.status == OrderStatus.COMPLETED,
        models.PurchaseItem.product_id == product_id).all()
    orders = {order.id: order for order in orders if as_business_date(order.purchase_date_l1) <= cutoff}
    purchase_kind = EntityType.PURCHASE_ORDER.value
    opening_kind = EntityType.PRODUCT_OPENING.value
    purchase_ids = {row.source_id for row in flows if row.source_type == purchase_kind and row.quantity_l1 > 0}
    if set(orders) - purchase_ids:
        raise _classification_missing("已完成采购缺少该商品的真实入库流水")
    anchors = set()
    for sid in purchase_ids:
        order = orders.get(sid)
        rows = [row for row in flows if row.source_type == purchase_kind and row.source_id == sid]
        if order is None:
            old = db.query(models.PurchaseOrder).filter_by(account_id=account_id, id=sid).one_or_none()
            originals = db.scalars(posted_voucher_selection(ledger_id).filter_by(
                source_type=purchase_kind, source_id=sid, is_reversal=False)).all()
            mirrors = [row for row in flows if row.source_type == purchase_kind + "_reversal"
                       and (row.ref_source_id or row.source_id) == sid]
            # A cancelled source cannot establish the current stock account. Only
            # fully evidenced zero-net historical stock may be ignored.
            if (old is None or old.status != OrderStatus.CANCELLED or not originals
                    or not all(db.query(AccountMove.id).filter_by(ledger_id=ledger_id,
                        state=AccountMoveState.POSTED, is_reversal=True, reversed_entry_id=move.id).filter(
                        AccountMove.date_l1 <= cutoff).count() == 1 for move in originals)
                    or any(row.total_cost_l2 is None for row in rows + mirrors)
                    or sum(row.quantity_l1 for row in rows + mirrors) != 0
                    or sum(row.total_cost_l2 for row in rows) != sum(row.total_cost_l2 for row in mirrors)):
                raise _classification_missing("非有效采购原单、库存流水及真实冲红证据不能核实")
            continue
        if (not order.purchase_date_l1 or any(row.quantity_l1 <= 0 or
                as_business_date(row.move_date_l1) != as_business_date(order.purchase_date_l1) for row in rows)):
            raise _classification_missing("采购原日期或商品入库方向不一致")
        try:
            _, _, _, debits = resolve_original_purchase_accounts(db, account_id, sid, as_of=cutoff)
        except BusinessError as exc:
            raise _classification_missing("采购原单及实际有效原凭证科目不能核实") from exc
        codes = set(debits) & set(INVENTORY_ACCOUNT_CODES)
        if codes != {order.inventory_account_code_l3}:
            raise _classification_missing("采购已确认用途与实际原凭证存货科目冲突")
        anchors.update(codes)
    corroborating = set()
    for stock in flows:
        if stock.source_type == opening_kind:
            code = _effective_opening_code(db, account_id, ledger_id, stock, cutoff)
            if code is not None:
                anchors.add(code)
        elif stock.source_type == SOURCE:
            move, direction, value, code = _transition_facts(db, ledger_id, stock)
            approval = voucher(db, ledger_id, stock.source_id, APPROVAL, required=False)
            reversed_move = reversal(db, ledger_id, move)
            approval_reversed = reversal(db, ledger_id, approval)
            status = _posting_status(db, account_id, stock, move, approval, reversed_move,
                                     approval_reversed, direction, value)
            if status == "reversed":
                if (set(_voucher_lines(db, reversed_move)) !=
                        {(c, credit, debit) for c, debit, credit in _voucher_lines(db, move)}):
                    raise _classification_missing("已冲盘点实际库存科目反向分录不一致")
                continue
            if status != "posted":
                raise _classification_missing("历史盘点实际过渡凭证或冲红状态待核")
            corroborating.add(code)
        elif stock.quantity_l1 > 0 and stock.source_type not in (purchase_kind,):
            # Existing restorative stock flows do not classify new inventory.
            # A manually invented or cross-account origin must not be treated as one.
            if stock.source_type == EntityType.SALE_ORDER.value + "_reversal":
                sid = stock.ref_source_id or stock.source_id
                order = db.query(models.SaleOrder).filter_by(account_id=account_id, id=sid).one_or_none()
                if order is None or not any(row.source_type == EntityType.SALE_ORDER.value
                    and row.source_id == sid and row.quantity_l1 < 0 for row in flows):
                    raise _classification_missing("销售恢复入库缺少同账实际原销售出库")
                corroborating.add(INVENTORY_GOODS)
            elif stock.source_type == SOURCE + "_reversal":
                if not any(row.source_type == SOURCE and row.source_id == stock.source_id
                           and row.quantity_l1 < 0 for row in flows):
                    raise _classification_missing("盘点恢复入库缺少实际原盘亏")
            else:
                raise _classification_missing("存在来源未核实的历史入库流水")
    if len(anchors) != 1 or corroborating - anchors:
        raise _classification_missing("未有唯一可核实存货分类，或历史原凭证科目冲突；先核对真实采购或期初原件")
    return next(iter(anchors))


def verify_posted_adjustment_account(db, move):
    """Runtime JR guard: actual two lines must match the pre-existing source class."""
    accounts = db.query(models.Account).join(Ledger, Ledger.account_uid == models.Account.ledger_uid).filter(
        Ledger.id == move.ledger_id).all()
    if len(accounts) != 1 or move.source_type != SOURCE or move.is_reversal:
        raise _classification_missing("盘点凭证未核实唯一账套与原流水")
    account_id = accounts[0].id
    rows = db.query(models.StockMove).filter_by(account_id=account_id, source_type=SOURCE, source_id=move.source_id).all()
    if len(rows) != 1:
        raise _classification_missing("实际过渡凭证缺唯一原盘点流水")
    stock = original(db, account_id, rows[0].product_id, move.source_id)
    actual_move, _, _, actual = _transition_facts(db, move.ledger_id, stock)
    expected = inventory_account_for_adjustment(db, account_id, move.ledger_id, stock.product_id,
                                                move.date_l1, before_stock_id=stock.id)
    if actual_move.id != move.id or actual != expected:
        raise _classification_missing("实际盘点存货科目与盘点前可核实分类不一致")


def _posting_status(db,account_id,stock,orig,approval,reversed_move,approval_reversed,direction,value):
    """Original inventory + GL evidence must agree before a recorded attempt can be acknowledged."""
    reverse_stock=db.query(models.StockMove).filter_by(account_id=account_id,
        source_type=SOURCE+"_reversal",source_id=stock.source_id).all()
    related=db.scalars(posted_voucher_selection(orig.ledger_id,ids_only=True).filter(
        AccountMove.source_id==stock.source_id,AccountMove.source_type.in_((SOURCE,APPROVAL)))).all()
    verified_ids={move.id for move in (orig,approval,reversed_move,approval_reversed) if move is not None}
    if set(related)!=verified_ids:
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
    from services.general_ledger_identity import get_existing_ledger_id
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
    if not target.is_finite() or target<0 or target!=target.to_integral_value():raise invalid("盘点数量不能为负，必须为整数")
    if not cmd.reason or not cmd.reason.strip():raise invalid("盘点实际原因必填")
    day=parse_inventory_date(cmd.adjust_date,label="盘点实际日期")
    from policy.business_date import require_business_date_reached
    require_business_date_reached(day)
    inv=db.query(models.Inventory).filter_by(account_id=cmd.account_id,product_id=product.id).one_or_none()
    engine=InventoryEngine(db)
    engine.require_current_stocktake_date(cmd.account_id,product.id,day)
    old,_,average=engine.current_cost_basis(cmd.account_id,product.id)
    delta=target-old
    if not delta:raise invalid("实际盘点与当前库存相同，无库存或凭证调整；未入账")
    if delta>0:
        unit = Decimal(str(cmd.unit_cost)) if cmd.unit_cost is not None else average
        if unit is None or not unit.is_finite() or unit <= 0:
            raise invalid("实物商品盘盈须明确有效估值成本，无账面平均成本时请填写实际估值单价")
        amount=line_amount_from(delta,unit)
    else:
        if inv is None or average<=0:
            raise invalid("盘亏须有有效账面成本基础")
        if cmd.unit_cost is not None:raise invalid("盘亏单位成本只能取实际账面移动平均成本，不接受人工覆盖")
        _,unit,_,amount,_,_,_=engine.prepare_outbound_cost(cmd.account_id,product,int(-delta),move_date=day)
    if amount<=0:raise invalid("盘点结转金额为零或未核，不能写库存与总账不一致的调整")
    # Existing real transition/approval sources may predate this new mechanism.
    # Allocate under the common ledger write lock, not a timestamp or a guessed existing business id.
    highest=db.query(func.max(models.StockMove.source_id)).filter(models.StockMove.account_id==cmd.account_id,
        models.StockMove.source_type.in_((SOURCE,SOURCE+"_reversal"))).scalar() or 0
    gl_high=db.query(func.max(AccountMove.source_id)).filter(AccountMove.ledger_id==ledger_id,
        AccountMove.source_type.in_((SOURCE,APPROVAL))).scalar() or 0
    code = inventory_account_for_adjustment(db, cmd.account_id, ledger_id, product.id, day)
    return product,inv,target,delta,day,unit,amount,max(highest,gl_high)+1,(key,fingerprint,target,bool(cmd.approved)),code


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
