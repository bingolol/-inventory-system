"""Product master data: create/update/delete only; never post inventory or journals."""
from utils.dataclass_compat import dataclass
from decimal import Decimal
from typing import Any, Optional

import models
from sqlalchemy import func
from models_finance import AccountMoveLine

from .base import NO_BUSINESS_DATE, Command, CommandHandler, register
from .contract import AuditRecord, CommandContract, ValidationCheck
from .impact_master_data import MASTER_DATA_IMPACT
from errors import BusinessError, ErrorCode
from utils import normalize_business_key
from enums import OrderStatus
from lineage import writes, reads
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
# 1. CreateProduct — 创建商品（仅主档）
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
                data={"reason_code":"product_history_references", "purchase_count": purchase_count, "sale_count": sale_count,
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
                data={"reason_code":"product_inventory_unverified", "purchase_count": purchase_count, "sale_count": sale_count,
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
