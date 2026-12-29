"""商品 + 库存 Command + Handler — 4个命令覆盖商品/库存全部写操作

从 crud/products.py 提取，Command 模式封装。
每个 Handler 包含：数据校验 → ORM 操作 → 日志记录。
"""

from utils.dataclass_compat import dataclass
from datetime import datetime
from decimal import Decimal
import time
from typing import Any, Optional

import models
from sqlalchemy import func
from models_finance import AccountMove, AccountMoveLine, LedgerAccount

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from crud.base import log_op, get_or_create_inventory
from errors import BusinessError, ErrorCode, legal_values_text
from utils import Q2, normalize_business_key
from utils.price import ROUND_HALF_UP, line_amount_from
from engine_inventory import InventoryEngine
from enums import OrderStatus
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

@dataclass(kw_only=True)
class CreateProduct(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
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
        # 期初库存不再由商品建档建立：这条路径过去只写 StockMove/Inventory、
        # 不写凭证，结果是库存明细有值而总账 1405 为 0（有货无账）。期初存货统一走
        # CreateOpeningBalance 的 items —— 总账与明细同一事务、同一 source_id。
        # 字段保留只为兼容旧调用方（前端表单仍会带 initial_stock: 0）。
        if cmd.initial_stock > 0:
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

        # 2. 日志
        log_op(db, cmd.account_id, "create", EntityType.PRODUCT.value, product.id,
             f"创建商品: {product.name} (SKU:{product.sku})", operator=cmd.operator)
        db.flush()
        return product


# ═══════════════════════════════════════════════════════════
# 2. UpdateProduct — 更新商品信息
# ═══════════════════════════════════════════════════════════

@dataclass
class UpdateProduct(Command):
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
        log_op(db, cmd.account_id, "update", EntityType.PRODUCT.value, product.id,
             f"更新商品: {product.name}", operator=cmd.operator)
        db.flush()
        return product


# ═══════════════════════════════════════════════════════════
# 3. DeleteProduct — 删除商品（含业务约束校验）
# ═══════════════════════════════════════════════════════════

@dataclass
class DeleteProduct(Command):
    business_date_field = NO_BUSINESS_DATE  # 主数据/配置维护与证据草稿流转，无业务日期
    product_id: int = 0


@register(DeleteProduct)
class DeleteProductHandler(CommandHandler):
    def handle(self, cmd: DeleteProduct, db: Any) -> bool:
        # 1. 查询商品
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

        # 3. 删除关联库存
        db.query(models.Inventory).filter(
            models.Inventory.account_id == cmd.account_id,
            models.Inventory.product_id == cmd.product_id,
        ).delete()

        # 4. 删除商品
        log_op(db, cmd.account_id, "delete", EntityType.PRODUCT.value, product.id,
             f"删除商品: {product.name}", operator=cmd.operator)
        db.delete(product)
        db.flush()
        return True


# ═══════════════════════════════════════════════════════════
# 4. AdjustInventory — 库存盘点调整
# ═══════════════════════════════════════════════════════════

@dataclass(kw_only=True)
class AdjustInventory(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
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


@register(AdjustInventory)
class AdjustInventoryHandler(CommandHandler):
    @reads(Product.track_inventory_l3)
    def handle(self, cmd: AdjustInventory, db: Any) -> Any:
        # 1. 校验：库存数量不能为负
        if cmd.quantity < 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"库存数量不能为负: {cmd.quantity}"},
                ai_instruction="STOP_RETRYING. 库存数量不能为负，请检查输入。"
            )

        # 2. 获取或创建库存记录
        inv = get_or_create_inventory(db, cmd.account_id, cmd.product_id)
        product = db.query(models.Product).filter(
            models.Product.id == cmd.product_id,
            models.Product.account_id == cmd.account_id,
        ).first()
        old_qty = inv.quantity_l4
        new_qty = Decimal(str(cmd.quantity))
        delta = new_qty - old_qty

        # 2a. 库存调整（无论增加或减少）必须填写原因
        if delta != 0 and not cmd.reason:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "库存调整必须填写原因，例如：盘盈、盘亏、损坏、过期、丢失、纠错等"},
                ai_instruction="STOP_RETRYING. 库存调整时 reason 字段必填，请补充调整原因。"
            )

        # 3. 通过 InventoryEngine 创建 StockMove（BR-7 合规）
        if delta != 0 and product and product.track_inventory_l3:
            adj_id = int(time.time() * 1000)
            # 供调用方拿到调整单号，随后调审批转销端点（#72）
            inv.adjustment_id = adj_id
            engine = InventoryEngine(db)
            # 盘盈/盘亏的成本取值必须遵循移动加权平均法：
            # - 盘盈入库（delta>0）：需估值成本，优先显式 unit_cost > average_cost > purchase_price（兜底估值）
            # - 盘亏出库（delta<0）：必须按账面 average_cost 结转，禁止用 purchase_price 兜底
            #   原因：StockMove.total_cost_l2 由 _record_outbound 按 average_cost 计算（engine_inventory.py），
            #   若此处 journal 用 purchase_price，会造成明细账与总账背离、inventory.total_value_l4 穿负。
            if delta > 0:
                if cmd.unit_cost is not None and cmd.unit_cost > 0:
                    unit_cost = Decimal(str(cmd.unit_cost))
                elif inv.average_cost_l4 and inv.average_cost_l4 > 0:
                    unit_cost = inv.average_cost_l4
                else:
                    # B 类（§2.9）：purchase_price_l3 的 NULL 是「不知道」，缺值当 0 会静默改写盘盈成本
                    if product.purchase_price_l3 is None:
                        raise BusinessError(
                            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                            data={"field": "purchase_price_l3", "field_label": "商品采购价"},
                        )
                    unit_cost = Decimal(str(product.purchase_price_l3))

                # 实物商品盘盈入库（delta>0）零成本拦截
                # 服务类商品（track_inventory=False）不走此分支，不受影响
                if unit_cost <= Decimal("0"):
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        
                        ai_instruction=(
                            "STOP_RETRYING. 实物商品盘盈入库需要非零成本。"
                            "（1）先创建采购单建立商品成本；或"
                            "（2）在 adjust-inventory 接口显式提供 unit_cost 参数。"
                            "服务类商品请将 track_inventory 设为 False 后再调整。"
                        ),
                        data={**{"product_id": cmd.product_id, "product_name": product.name, "delta": float(delta)}, "details": f"实物商品盘盈入库需要指定成本：商品 {product.name} 的 average_cost 和 purchase_price 均为 0。"
                            f"请先通过采购单建立商品成本，或在 adjust-inventory 接口提供 unit_cost 参数。"}
                    )
            else:
                # 盘亏出库：只能用账面平均成本（移动加权平均法下的结转成本）
                # B 类（§2.9）：average_cost_l4 的 NULL 是「不知道」，缺值当 0 会静默改写结转成本
                if inv.average_cost_l4 is None:
                    raise BusinessError(
                        code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                        data={"field": "average_cost_l4", "field_label": "商品账面平均成本"},
                    )
                unit_cost = inv.average_cost_l4
                if unit_cost <= Decimal("0"):
                    # average_cost=0 表示库存无有效账面价值（通常因未通过采购建立成本）。
                    # 此处拦截而非兜底 purchase_price，避免明细账/总账背离与 total_value 穿负。
                    raise BusinessError(
                        code=ErrorCode.VALIDATION_ERROR,
                        
                        ai_instruction=(
                            "STOP_RETRYING. 盘亏出库需要非零的账面平均成本（移动加权平均法）。"
                            "average_cost 为 0 表示库存无成本基础，请先采购入库建立成本后再调整。"
                        ),
                        data={**{
                            "product_id": cmd.product_id,
                            "product_name": product.name,
                            "delta": float(delta),
                            "average_cost": float(unit_cost),
                        }, "details": f"盘亏出库需要有效账面成本：商品 {product.name} 的 average_cost 为 0，"
                            f"库存无有效账面价值。请先通过采购单建立商品成本，或核对库存数据后再调整。"},
                    )
            if not cmd.adjust_date:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                    data={"details": "库存调整日期(adjust_date)必填，格式 YYYY-MM-DD"})
            move_date = datetime.strptime(cmd.adjust_date, "%Y-%m-%d")
            if delta > 0:
                engine.inbound(
                    account_id=cmd.account_id, product_id=cmd.product_id,
                    quantity=int(delta), unit_price=unit_cost,
                    source_type=EntityType.INVENTORY_ADJUSTMENT.value, source_id=adj_id,
                    operator=cmd.operator,
                    move_date=move_date,
                )
                value = line_amount_from(abs(delta), unit_cost)
            else:
                engine.outbound(
                    account_id=cmd.account_id, product_id=cmd.product_id,
                    quantity=int(-delta), source_type=EntityType.INVENTORY_ADJUSTMENT.value,
                    source_id=adj_id, operator=cmd.operator,
                    move_date=move_date,
                )
                # 盘亏凭证金额取盘亏出库流水锁定的结转成本（清空库存时为剩余可结转成本）
                loss_move = db.query(models.StockMove).filter(
                    models.StockMove.account_id == cmd.account_id,
                    models.StockMove.product_id == cmd.product_id,
                    models.StockMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
                    models.StockMove.source_id == adj_id,
                ).order_by(models.StockMove.id.desc()).first()
                if loss_move is None or loss_move.total_cost_l2 is None:
                    raise BusinessError(
                        code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                        data={"field": "StockMove.total_cost_l2", "field_label": "盘亏出库结转成本"},
                    )
                value = Decimal(str(loss_move.total_cost_l2)).quantize(Q2, rounding=ROUND_HALF_UP)

            # 3a. 过账：未审批先挂 1901 待处理财产损溢（#72）
            if value > 0:
                from finance_integration import post_journal
                journal_date = cmd.adjust_date
                move_type = EntityType.INVENTORY_LOSS.value if delta < 0 else EntityType.INVENTORY_GAIN.value
                post_journal(db, cmd.account_id, move_type, {
                    "date": journal_date,
                    "amount": value,
                    # BR-REV: 补 source_model/source_id，使 ReverseInventoryAdjustment 能定位原凭证冲红
                    "source_model": EntityType.INVENTORY_ADJUSTMENT.value,
                    "source_id": adj_id,
                })
                if cmd.approved:
                    default_disposition = "management" if delta < 0 else "gain"
                    _post_approval_voucher(
                        db, cmd.account_id,
                        adj_id=adj_id,
                        direction="loss" if delta < 0 else "gain",
                        amount=value,
                        disposition=cmd.disposition or default_disposition,
                        approve_date=cmd.adjust_date,
                        gain_account_code=cmd.gain_account_code,
                    )
        else:
            inv.quantity_l4 = new_qty

        # 4. 日志（记录调整原因）
        log_detail = f"库存盘点: {old_qty}->{cmd.quantity}（原因: {cmd.reason}）"
        if delta != 0 and product and product.track_inventory_l3:
            business_source = {
                'model': EntityType.INVENTORY_ADJUSTMENT.value, 'status': 'posted',
                'id': adj_id, 'date': move_date.date().isoformat(),
            }
        elif '测试' in (cmd.reason or ''):
            # 新的无流水操作与历史上缺来源的日志不同，不应冒充未核实库存来源。
            business_source = {'model': EntityType.INVENTORY_ADJUSTMENT.value, 'status': 'no_ledger_movement'}
        else:
            business_source = None
        log_op(db, cmd.account_id, "adjust", "inventory", cmd.product_id,
             log_detail, operator=cmd.operator, business_source=business_source)
        db.flush()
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
GAIN_DISPOSITION = "gain"

APPROVAL_SOURCE_MODEL = EntityType.INVENTORY_ADJUSTMENT_APPROVAL.value


def _ledger_id_for(db: Any, account_id: int) -> int:
    from finance_integration import get_or_create_ledger_id
    return get_or_create_ledger_id(db, account_id)


def _adjustment_move(db: Any, account_id: int, adj_id: int) -> Optional[AccountMove]:
    """查找盘点调整的过渡凭证（source_model=inventory_adjustment）。"""
    ledger_id = _ledger_id_for(db, account_id)
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
        AccountMove.source_id == adj_id,
        AccountMove.is_reversal == False,
    ).order_by(AccountMove.id.desc()).first()


def _adjustment_direction_amount(db: Any, move: AccountMove) -> tuple:
    """从过渡凭证的 1901 行读取方向与金额。"""
    rows = db.query(
        LedgerAccount.code, AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
    ).join(
        LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id,
    ).filter(AccountMoveLine.move_id == move.id).all()
    for code, debit, credit in rows:
        if code != PENDING_PROPERTY_GAINS_LOSSES:
            continue
        if (debit or Decimal("0")) > 0:
            return "loss", Decimal(str(debit))
        if (credit or Decimal("0")) > 0:
            return "gain", Decimal(str(credit))
    raise BusinessError(
        code=ErrorCode.VALIDATION_ERROR,
        data={"details": f"调整凭证 {move.name} 没有 1901 待处理财产损溢分录，无法审批"},
    )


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
        move_type = EntityType.INVENTORY_LOSS_APPROVED.value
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
        move_type = EntityType.INVENTORY_GAIN_APPROVED.value
    else:
        raise BusinessError(
            code=ErrorCode.VALIDATION_ERROR,
            data={"details": f"未知盘点方向: {direction}"},
        )

    return post_journal(db, account_id, move_type, source)


@dataclass(kw_only=True)
class ApproveInventoryAdjustment(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    product_id: int = 0
    adj_id: int = 0
    disposition: str = ""       # loss: management/compensation/abnormal；gain: gain
    approve_date: str = ""      # 必填，YYYY-MM-DD
    gain_account_code: str  # 仅盘盈生效：6601 或 6301


@register(ApproveInventoryAdjustment)
class ApproveInventoryAdjustmentHandler(CommandHandler):
    def handle(self, cmd: ApproveInventoryAdjustment, db: Any) -> Any:
        if cmd.adj_id <= 0:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "审批必须提供有效的调整单号 adj_id"},
            )
        if cmd.disposition not in (*LOSS_DISPOSITION_ACCOUNTS, GAIN_DISPOSITION):
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "disposition 必须是 management/compensation/abnormal/gain"},
            )

        product = db.query(models.Product).filter(
            models.Product.id == cmd.product_id,
            models.Product.account_id == cmd.account_id,
        ).first()
        if not product:
            raise BusinessError(
                code=ErrorCode.PRODUCT_NOT_FOUND,
                data={"product_id": cmd.product_id},
            )

        move = _adjustment_move(db, cmd.account_id, cmd.adj_id)
        if not move:
            raise BusinessError(
                code=ErrorCode.INVENTORY_ADJUSTMENT_NOT_FOUND,
                data={"adj_id": cmd.adj_id},
            )
        # 调整必须属于该商品，避免跨商品审批
        stock_move = db.query(models.StockMove).filter(
            models.StockMove.account_id == cmd.account_id,
            models.StockMove.product_id == cmd.product_id,
            models.StockMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
            models.StockMove.source_id == cmd.adj_id,
        ).first()
        if not stock_move:
            raise BusinessError(
                code=ErrorCode.INVENTORY_ADJUSTMENT_NOT_FOUND,
                data={"adj_id": cmd.adj_id},
            )
        reversed_move = db.query(AccountMove).filter(
            AccountMove.ledger_id == move.ledger_id,
            AccountMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
            AccountMove.source_id == cmd.adj_id,
            AccountMove.is_reversal == True,
        ).first()
        if reversed_move:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "该库存调整已冲红，不能审批"},
            )

        direction, amount = _adjustment_direction_amount(db, move)
        approval = _post_approval_voucher(
            db, cmd.account_id,
            adj_id=cmd.adj_id, direction=direction, amount=amount,
            disposition=cmd.disposition, approve_date=cmd.approve_date,
            gain_account_code=cmd.gain_account_code,
        )

        log_op(db, cmd.account_id, "approve", EntityType.INVENTORY_ADJUSTMENT.value, cmd.adj_id,
               f"库存调整审批: 商品#{cmd.product_id} adj_id={cmd.adj_id} "
               f"{direction} {amount}（{cmd.disposition}）",
               operator=cmd.operator)
        db.flush()
        return {
            "message": "库存调整审批转销成功",
            "product_id": cmd.product_id,
            "adj_id": cmd.adj_id,
            "move_id": approval.id,
            "move_type": approval.move_type,
            "direction": direction,
            "amount": float(amount),
        }


# ═══════════════════════════════════════════════════════════
# 6. ReverseInventoryAdjustment — 冲红库存盘点调整
# ═══════════════════════════════════════════════════════════

@dataclass
class ReverseInventoryAdjustment(Command):
    business_date_field = NO_BUSINESS_DATE  # 有业务日期但闸门覆盖待专项评估，本票只收编既有防线不扩拦截面
    """冲红库存盘点调整（盘盈/盘亏）

    安全约束：
    - 必须提供原调整的 adj_id（AdjustInventory 返回的 StockMove.source_id）
    - 通过 InventoryEngine.reverse 反向 StockMove
    - 通过 reverse_journal 冲红 1901/1405 凭证
    """
    product_id: int = 0
    adj_id: int = 0              # 原调整的 source_id（AdjustInventoryHandler 内 adj_id = int(time.time() * 1000)）


@register(ReverseInventoryAdjustment)
class ReverseInventoryAdjustmentHandler(CommandHandler):
    def handle(self, cmd: ReverseInventoryAdjustment, db: Any) -> Any:
        account_id = cmd.account_id

        # 1. 校验原 StockMove 存在
        orig_move = db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
            models.StockMove.source_id == cmd.adj_id,
        ).first()
        if not orig_move:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                
                data={**{"product_id": cmd.product_id, "adj_id": cmd.adj_id}, "details": f"未找到库存调整记录 adj_id={cmd.adj_id}"},
            )

        # 已冲红过就不再重复冲库存和凭证，避免同一调整被二次冲红。
        ledger_id = _ledger_id_for(db, account_id)
        existing_reversal = db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.source_type == EntityType.INVENTORY_ADJUSTMENT.value,
            AccountMove.source_id == cmd.adj_id,
            AccountMove.is_reversal == True,
        ).first()
        if existing_reversal:
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                data={"details": "该盘点调整已冲红，不能重复冲红"},
            )

        # 2. 冲红 StockMove（InventoryEngine.reverse 自动按原流水方向反转）
        engine = InventoryEngine(db)
        reverse_qty = abs(int(orig_move.quantity_l1))
        # B 类（§2.9）：原流水单位成本的 NULL 是「不知道」，缺值当 0 会静默改写冲红成本
        if orig_move.unit_cost_l2 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "unit_cost_l2", "field_label": "库存调整流水单位成本"},
            )
        unit_cost = orig_move.unit_cost_l2
        engine.reverse(
            account_id=account_id, product_id=cmd.product_id,
            quantity=reverse_qty, unit_cost=unit_cost,
            source_type=EntityType.INVENTORY_ADJUSTMENT.value, source_id=cmd.adj_id,
            operator=cmd.operator, force=True,
        )

        # 3. 若已审批，先冲红审批转销凭证，再冲红 1901/1405 过渡凭证
        from finance_integration import reverse_journal
        approval_move = reverse_journal(
            db, account_id, APPROVAL_SOURCE_MODEL, cmd.adj_id, force=True)
        move = reverse_journal(db, account_id, EntityType.INVENTORY_ADJUSTMENT.value, cmd.adj_id, force=True)

        log_op(db, account_id, "reverse", EntityType.INVENTORY_ADJUSTMENT.value, cmd.adj_id,
               f"冲红库存调整: 商品#{cmd.product_id} adj_id={cmd.adj_id}",
               operator=cmd.operator)

        return {
            "message": "库存调整冲红成功",
            "product_id": cmd.product_id,
            "adj_id": cmd.adj_id,
            "journal_reversed": move is not None,
            "approval_reversed": approval_move is not None,
        }
