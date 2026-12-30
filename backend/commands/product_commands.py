"""商品 + 库存 Command + Handler — 4个命令覆盖商品/库存全部写操作

从 crud/products.py 提取，Command 模式封装。
每个 Handler 包含：数据校验 → ORM 操作 → 日志记录。
"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

import models
from sqlalchemy import func
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

from .base import NO_BUSINESS_DATE, Command, CommandHandler, dispatch, register
from .contract import AuditRecord, CommandContract, IdempotencyDecl, ValidationCheck
from .confirmation import ConfirmationDecl
from .impact_master_data import MASTER_DATA_IMPACT
from .impact_inventory_adjustment import (ADJUST_IMPACT,APPROVE_IMPACT,POST_APPROVAL_IMPACT,REVERSE_IMPACT,REVERSE_VOUCHER_IMPACT,
    validate_adjust,validate_approve,validate_reverse,validate_approval_child,validate_reversal_child,reverse_day)
from services import inventory_adjustment_source as adjustment_source
from crud.base import log_op
from errors import BusinessError, ErrorCode, legal_values_text
from utils import normalize_business_key
from engine_inventory import InventoryEngine
from enums import OrderStatus,INVENTORY_DISPOSITIONS_BY_DIRECTION
from lineage import writes, reads
from account_codes import (ADMINISTRATIVE_EXPENSES, GAIN_ACCOUNT_CODES, NON_OPERATING_EXPENSES,
                           OTHER_RECEIVABLES, PENDING_PROPERTY_GAINS_LOSSES)
from operation_result import EntityType
from models import Product


def _normalize_required_sku(raw: str) -> str:
    """SKU 同账本必填：归一化后为空即拒绝，不以空串落库。"""
    sku = normalize_business_key(raw)
    if not sku:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"field": "sku", "details": "商品编码(sku)不能为空"},
            ai_instruction="STOP_RETRYING. 商品编码在账本内必填且唯一，纯空格不是有效编码。",
        )
    return sku


def _find_product_by_sku(db: Any, account_id: int, sku: str,
                         exclude_id: Optional[int] = None) -> Optional[Product]:
    query = db.query(models.Product).filter(
        models.Product.account_id == account_id,
        models.Product.sku == sku,
    )
    if exclude_id is not None:
        query = query.filter(models.Product.id != exclude_id)
    return query.first()


def _raise_sku_duplicate(account_id: int, sku: str, existing: Product) -> None:
    raise BusinessError(
        code=ErrorCode.PRODUCT_SKU_DUPLICATE,
        data={
            "field": "sku",
            "sku": sku,
            "product_id": existing.id,
            "name": existing.name,
            "account_id": account_id,
        },
    )


def _name_duplicate_warning(db: Any, account_id: int, name: str,
                            exclude_id: Optional[int] = None) -> Optional[dict]:
    """商品名不做唯一：重名只返回提示，不拦截创建。"""
    normalized_name = (name or "").strip()
    if not normalized_name:
        return None
    query = db.query(models.Product).filter(
        models.Product.account_id == account_id,
        func.trim(models.Product.name) == normalized_name,
    )
    if exclude_id is not None:
        query = query.filter(models.Product.id != exclude_id)
    existing = query.first()
    if not existing:
        return None
    return {
        "code": "PRODUCT_NAME_DUPLICATE_WARNING",
        "field": "name",
        "message": f"商品名称「{normalized_name}」已存在（ID={existing.id}），名称不唯一，已按新商品创建",
        "product_id": existing.id,
    }



# ═══════════════════════════════════════════════════════════
# 1. CreateProduct — 创建商品（含初始库存）
# ═══════════════════════════════════════════════════════════

def _validate_create_product(cmd, db):
    from schemas.common import reject_blank_name
    from uow import begin_immediate

    begin_immediate(db)
    if not isinstance(cmd.name, str):
        raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "商品名称必须是文本"})
    reject_blank_name(cmd.name)
    # 期初库存不再由商品建档建立：这条路径过去只写 StockMove/Inventory、
    # 不写凭证，结果是库存明细有值而总账 1405 为 0（有货无账）。期初存货统一走
    # CreateOpeningBalance 的 items —— 总账与明细同一事务、同一 source_id。
    # 字段保留只为兼容旧调用方（前端表单仍会带 initial_stock: 0）。
    if Decimal(str(cmd.initial_stock or 0)) != 0:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": (
                "创建商品不接受期初库存（initial_stock）：期初入库只记库存流水、"
                "不记总账，会让账实不符。期初存货请在期初余额（create_opening_balance）"
                "的 items 里与存货总额一起建；已开账的存货请走采购单入库。"
            )},
            ai_instruction=(
                "STOP_RETRYING. 期初库存要用期初余额的 items 建，不要用商品建档带库存；"
                "已有业务的补货走采购入库。"
            ),
        )

    # 1. 创建商品（SKU 先归一化并预检账本内唯一；名称重名只提示不拦截）
    sku = _normalize_required_sku(cmd.sku)
    existing = _find_product_by_sku(db, cmd.account_id, sku)
    if existing:
        _raise_sku_duplicate(cmd.account_id, sku, existing)
    cmd._validated_sku = sku


def _audit_create_product(cmd, db, product):
    return (AuditRecord("create", EntityType.PRODUCT.value, product.id,
                        f"创建商品: {product.name} (SKU:{product.sku})"),)


@dataclass(kw_only=True)
class CreateProduct(Command):
    business_date_field = NO_BUSINESS_DATE  # 仅商品主数据，不允许库存或凭证写入
    contract = CommandContract(
        validation=(ValidationCheck("当前真实商品名、零库存建档、SKU账本内唯一", _validate_create_product),),
        audit=_audit_create_product, impact=MASTER_DATA_IMPACT,
    )
    name: str = ""
    sku: str = ""
    category: str = ""
    unit: str = ""
    purchase_price: Optional[float] = None
    sale_price: Optional[float] = None
    min_stock: int = 0
    track_inventory: bool
    description: str = ""
    # 两个字段只为兼容旧调用方保留（前端表单仍会带 initial_stock: 0）：
    # 期初存货改走 CreateOpeningBalance 的 items，这里 >0 直接拒。
    initial_stock: float = 0.0
    initial_stock_date: str = ""


@register(CreateProduct)
class CreateProductHandler(CommandHandler):
    @writes(Product.purchase_price_l3)
    @writes(Product.sale_price_l3)
    @writes(Product.min_stock_l3)
    @writes(Product.track_inventory_l3)
    def handle(self, cmd: CreateProduct, db: Any) -> Any:
        sku = cmd._validated_sku
        product = models.Product(
            account_id=cmd.account_id,
            name=cmd.name,
            sku=sku,
            category=cmd.category,
            unit=cmd.unit,
            purchase_price_l3=cmd.purchase_price,
            sale_price_l3=cmd.sale_price,
            min_stock_l3=cmd.min_stock,
            track_inventory_l3=cmd.track_inventory,
            description=cmd.description,
        )
        db.add(product)
        db.flush()
        warning = _name_duplicate_warning(db, cmd.account_id, cmd.name, exclude_id=product.id)
        if warning:
            product.duplicate_name_warning = warning

        return product


# ═══════════════════════════════════════════════════════════
# 2. UpdateProduct — 更新商品信息
# ═══════════════════════════════════════════════════════════

def _validate_product_master_identity(cmd, db):
    if getattr(cmd, "name", None) is not None and not cmd.name.strip():
        raise BusinessError(code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "name", "field_label": "实际商品名称"})


def _audit_product_master_update(cmd, db, product):
    return (AuditRecord("update", EntityType.PRODUCT.value, product.id, f"更新商品: {product.name}"),) if product else ()


def _audit_product_master_delete(cmd, db, result):
    return (AuditRecord("delete", EntityType.PRODUCT.value, cmd.product_id, "删除无历史业务的空商品"),) if result else ()


@dataclass
class UpdateProduct(Command):
    contract = CommandContract(validation=(ValidationCheck("真实商品名称", _validate_product_master_identity),),
                               audit=_audit_product_master_update, impact=MASTER_DATA_IMPACT)
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    product_id: int = 0
    name: Optional[str] = None
    sku: Optional[str] = None
    category: Optional[str] = None
    unit: Optional[str] = None
    purchase_price: Optional[float] = None
    sale_price: Optional[float] = None
    min_stock: Optional[int] = None
    track_inventory: Optional[bool] = None
    description: Optional[str] = None


@register(UpdateProduct)
class UpdateProductHandler(CommandHandler):
    @writes(Product.purchase_price_l3)
    @writes(Product.sale_price_l3)
    @writes(Product.min_stock_l3)
    @writes(Product.track_inventory_l3)
    def handle(self, cmd: UpdateProduct, db: Any) -> Any:
        # 1. 查询商品
        product = db.query(models.Product).filter(
            models.Product.account_id == cmd.account_id,
            models.Product.id == cmd.product_id,
        ).first()
        if not product:
            return None

        if cmd.track_inventory is not None and cmd.track_inventory != product.track_inventory_l3:
            recorded = db.query(models.StockMove.id).filter_by(
                account_id=cmd.account_id, product_id=product.id).first()
            # 服务商品没有库存流水，但切换后原单将无法按原口径冲销。
            used = recorded or any(
                db.query(item.id).join(order, item.order_id == order.id).filter(
                    order.account_id == cmd.account_id, order.status != OrderStatus.PENDING,
                    item.product_id == product.id,
                ).first()
                for order, item in ((models.SaleOrder, models.SaleItem),
                                    (models.PurchaseOrder, models.PurchaseItem))
            )
            if used:
                raise BusinessError(
                    code=ErrorCode.ORDER_INVALID_STATE,
                    data={"status": "商品已有库存流水或非草稿订单", "action": "更改库存跟踪方式"},
                    ai_instruction="STOP_RETRYING. 保留原商品及出入库记录，新业务请另建商品。",
                )

        # 2. 部分更新（SKU 归一化 + 账本内唯一预检；名称重名只提示）
        if cmd.sku is not None:
            sku = _normalize_required_sku(cmd.sku)
            existing = _find_product_by_sku(db, cmd.account_id, sku, exclude_id=product.id)
            if existing:
                _raise_sku_duplicate(cmd.account_id, sku, existing)
            product.sku = sku
        updates = {
            'name': cmd.name,
            'category': cmd.category,
            'unit': cmd.unit,
            'purchase_price_l3': cmd.purchase_price,
            'sale_price_l3': cmd.sale_price,
            'min_stock_l3': cmd.min_stock,
            'track_inventory_l3': cmd.track_inventory,
            'description': cmd.description,
        }
        for k, v in updates.items():
            if v is not None:
                setattr(product, k, v)
        db.flush()
        warning = _name_duplicate_warning(db, cmd.account_id, product.name, exclude_id=product.id)
        if warning:
            product.duplicate_name_warning = warning

        # 3. 日志
        db.flush()
        return product


# ═══════════════════════════════════════════════════════════
# 3. DeleteProduct — 删除商品（含业务约束校验）
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteProduct(Command):
    contract = CommandContract(validation=(ValidationCheck("真实商品主键归属及历史保护", _validate_product_master_identity),),
                               audit=_audit_product_master_delete, impact=MASTER_DATA_IMPACT)
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    product_id: int = 0


@register(DeleteProduct)
class DeleteProductHandler(CommandHandler):
    @reads(models.Inventory.quantity_l4)  # 附加否定守卫，不用缓存推算历史
    @reads(models.Inventory.total_value_l4)
    def handle(self, cmd: DeleteProduct, db: Any) -> bool:
        from models_finance import PurchaseEstimateItem, SaleReturnItem
        from uow import begin_immediate

        # 与入库/出库同一写事务内核实，避免检查后再出现真实引用。
        begin_immediate(db)
        product = db.query(models.Product).filter(
            models.Product.account_id == cmd.account_id,
            models.Product.id == cmd.product_id,
        ).first()
        if not product:
            return False

        # 2. 业务约束校验：存在采购或销售记录则拒绝删除
        purchase_count = db.query(models.PurchaseItem).join(models.PurchaseOrder).filter(
            models.PurchaseOrder.account_id == cmd.account_id,
            models.PurchaseItem.product_id == cmd.product_id,
        ).count()
        sale_count = db.query(models.SaleItem).join(models.SaleOrder).filter(
            models.SaleOrder.account_id == cmd.account_id,
            models.SaleItem.product_id == cmd.product_id,
        ).count()
        if purchase_count > 0 or sale_count > 0:
            raise BusinessError(code=ErrorCode.PRODUCT_HAS_TRANSACTIONS, data={"purchase_count": purchase_count, "sale_count": sale_count})

        # 期初、盘点调整和项目领用可生成流水而没有购销单；库存结清
        # 或冲红后也须保留原商品标识。按全库商品主键查实际来源，历史
        # 错属亦不可通过删商品丢失证据，且不披露他账单据。
        source_models = (
            models.PurchaseItem, models.SaleItem, models.StockMove, models.InvoiceItem,
            models.ReturnAllocation, SaleReturnItem, PurchaseEstimateItem, AccountMoveLine,
        )
        if any(db.query(model.id).filter(model.product_id == product.id).first() is not None
               for model in source_models):
            raise BusinessError(
                code=ErrorCode.PRODUCT_HAS_TRANSACTIONS,
                message="该商品存在库存流水、发票、退货、暂估或凭证等历史业务引用，无法删除",
                data={"purchase_count": purchase_count, "sale_count": sale_count,
                      "details": "必须保留原商品和历史业务来源；当前库存为零也不代表从未使用。"},
            )

        # 真正未使用的空商品可删。非零或归属/数量/金额未知的库存不能
        # 当空档删掉；此为附加守卫，不以派生缓存代替历史引用核对。
        inventories = db.query(models.Inventory).filter(
            models.Inventory.product_id == product.id,
        ).all()
        if any(inv.account_id != cmd.account_id
               or inv.quantity_l4 is None or inv.total_value_l4 is None
               or inv.quantity_l4 != 0 or inv.total_value_l4 != 0
               for inv in inventories):
            raise BusinessError(
                code=ErrorCode.PRODUCT_HAS_TRANSACTIONS,
                message="该商品仍有库存、库存价值或未核实的库存归属，无法删除",
                data={"purchase_count": purchase_count, "sale_count": sale_count,
                      "details": "先核对库存流水及总账，不能通过删除商品消除库存价值。"},
            )

        # 未使用的零库存缓存由 ORM/UoW 观察真实删除行，不用 bulk DML。
        for inv in inventories:
            db.delete(inv)
        if inventories:
            db.flush()

        # 4. 删除商品
        db.delete(product)
        db.flush()
        return True


# ═══════════════════════════════════════════════════════════
# 4. AdjustInventory — 库存盘点调整
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class AdjustInventory(Command):
    business_date_field = "adjust_date"
    product_id: int = 0
    quantity: float = 0.0
    adjust_date: str = ""  # 必填，YYYY-MM-DD
    reason: str  # 调整原因（delta != 0 的调整必须写明，AS-13）
    # 盘盈入库时若商品无 average_cost 且无 purchase_price，必须显式提供 unit_cost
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
        from finance_integration import post_journal,get_existing_ledger_id
        ledger=get_existing_ledger_id(db,cmd.account_id)
        if not ledger:raise adjustment_source.invalid("账套永久总账归属未核")
        product,inv,target,delta,day,unit,amount,adj_id,identity=adjustment_source.adjust_facts(db,cmd,ledger)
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
                {"date":cmd.adjust_date,"amount":stock.total_cost_l2,"source_model":adjustment_source.SOURCE,"source_id":adj_id})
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

# 盘亏查明原因后的转销科目：管理责任/正常损耗、责任人或保险赔偿、非常损失
LOSS_DISPOSITION_ACCOUNTS = {
    "management": ADMINISTRATIVE_EXPENSES,
    "compensation": OTHER_RECEIVABLES,
    "abnormal": NON_OPERATING_EXPENSES,
}
# 盘盈转销默认冲减管理费用，也可按性质计入营业外收入（6301）；可选项集合在 account_codes
GAIN_DISPOSITION = INVENTORY_DISPOSITIONS_BY_DIRECTION["gain"][0]

APPROVAL_SOURCE_MODEL = EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value


def _ledger_id_for(db: Any, account_id: int) -> int:
    from finance_integration import get_existing_ledger_id
    ledger=get_existing_ledger_id(db,account_id)
    if not ledger:raise adjustment_source.invalid("账套永久总账归属未核")
    return ledger


def _adjustment_move(db: Any, account_id: int, adj_id: int) -> Optional[AccountMove]:
    """查找盘点调整的过渡凭证（source_model=inventory_adjustment）。"""
    ledger_id = _ledger_id_for(db, account_id)
    return adjustment_source.voucher(db,ledger_id,adj_id,adjustment_source.SOURCE,required=False)


def _adjustment_direction_amount(db: Any, move: AccountMove) -> tuple:
    """从过渡凭证的 1901 行读取方向与金额。"""
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    rows=[(debit,credit) for code,debit,credit in rows if code==PENDING_PROPERTY_GAINS_LOSSES]
    if len(rows)==1:
        debit,credit=rows[0]
        if (debit or Decimal(0))>0 and not credit:return "loss",Decimal(str(debit))
        if (credit or Decimal(0))>0 and not debit:return "gain",Decimal(str(credit))
    raise adjustment_source.invalid(f"调整凭证 {move.name} 的唯一1901行方向/金额未核")


def _post_approval_voucher(db: Any, account_id: int, *, adj_id: int,
                           direction: str, amount: Decimal, disposition: str,
                           approve_date: str,
                           gain_account_code: str = ADMINISTRATIVE_EXPENSES) -> AccountMove:
    """生成审批转销凭证：1901 → 损益/应收（盘亏），或 1901 → 收入（盘盈）。"""
    from finance_integration import post_journal

    if not approve_date:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": "审批日期(approve_date)必填，格式 YYYY-MM-DD"},
        )
    try:
        datetime.strptime(approve_date, "%Y-%m-%d")
    except ValueError:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"审批日期格式无效: {approve_date}，应为 YYYY-MM-DD"},
        )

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

    move_type,source=_approval_payload(adj_id,direction,amount,disposition,approve_date,gain_account_code)
    return post_journal(db,account_id,move_type,source)


def _approval_payload(adj_id,direction,amount,disposition,approve_date,gain_account_code) -> tuple[EntityType, dict]:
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


@dataclass(kw_only=True)
class ApproveInventoryAdjustment(Command):
    business_date_field = "approve_date"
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
    business_date_field="approve_date"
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

@dataclass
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
    reason: str = ""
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
