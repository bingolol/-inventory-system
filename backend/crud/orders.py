"""采购单 + 销售单 CRUD（含事务包裹和金额精度）

⚠️ 写操作警告：本模块禁止新增写操作函数。
所有写操作必须通过 Command 层执行，
以确保状态机校验和 EventBus 集成不被绕过。
"""

import logging
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.orm import Session
import models

from .base import gen_order_no, log_op, get_or_create_inventory
from operation_result import EntityType
from utils import to_decimal, Q2, get_or_404
from utils.price import MONEY_QUANT
from enums import OrderType

logger = logging.getLogger("inventory")


def _distribute_total_price(items_data: list, target_total):
    """将自定义总额与明细合计的差额分配到各行单价

    策略：
    - 所有行都有单价时按金额比例分配（整体打折/加价）——**这是现役分支**：
      整单总价与明细合计不一致时由它把差额摊回各行单价，与赠品无关。
    - 若存在 unit_price==0 的行，优先按数量加权分配给这些行。

    **显式边界（#255）**：0 单价行已在 schema 层显式拒绝（schemas/order.py 与
    schemas/invoice.py 的 unit_price 都是 gt=0），所以上面那条「0 单价行优先分配」
    分支对新数据不可达。保留它是因为：它是同一函数里「差额怎么摊」的另一半策略，
    删掉会让整单总价落在 0 单价行上的历史单据无法重算；它不是死代码，而是
    **拒绝 0 单价之后不再被新数据触发的历史兼容分支**。删它要连带处理历史单据
    重算，另立票（不在 #255 射程）。
    - 尾差给最后一行，确保合计精确。
    """
    raw_total = sum(to_decimal(it['total_price_l1']) for it in items_data)
    target_total = to_decimal(target_total)
    if raw_total == target_total:
        return  # 无需分配
    diff = target_total - raw_total

    zero_price_indices = [i for i, it in enumerate(items_data) if to_decimal(it['unit_price_l1']) == 0]
    if zero_price_indices:
        # 按数量加权分配给单价为0的行
        zero_qty_sum = sum(Decimal(str(items_data[i]['quantity_l1'])) for i in zero_price_indices)
        if zero_qty_sum > 0:
            for idx in zero_price_indices[:-1]:
                qty = Decimal(str(items_data[idx]['quantity_l1']))
                share = (diff * qty / zero_qty_sum).quantize(Q2, rounding=ROUND_HALF_UP)
                items_data[idx]['unit_price_l1'] = (share / qty).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                items_data[idx]['total_price_l1'] = share
            # 尾差给最后一行
            last_idx = zero_price_indices[-1]
            last_share = (target_total - sum(to_decimal(it['total_price_l1']) for i, it in enumerate(items_data) if i != last_idx)).quantize(Q2, rounding=ROUND_HALF_UP)
            items_data[last_idx]['unit_price_l1'] = (last_share / Decimal(str(items_data[last_idx]['quantity_l1']))).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            items_data[last_idx]['total_price_l1'] = last_share
    else:
        # 按金额比例分配（整体打折/加价）
        if raw_total > 0:
            for idx in range(len(items_data) - 1):
                ratio = to_decimal(items_data[idx]['total_price_l1']) / raw_total
                new_line = (target_total * ratio).quantize(Q2, rounding=ROUND_HALF_UP)
                items_data[idx]['unit_price_l1'] = (new_line / Decimal(str(items_data[idx]['quantity_l1']))).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
                items_data[idx]['total_price_l1'] = new_line
            last_idx = len(items_data) - 1
            last_line = (target_total - sum(to_decimal(it['total_price_l1']) for i, it in enumerate(items_data) if i != last_idx)).quantize(Q2, rounding=ROUND_HALF_UP)
            items_data[last_idx]['unit_price_l1'] = (last_line / Decimal(str(items_data[last_idx]['quantity_l1']))).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
            items_data[last_idx]['total_price_l1'] = last_line


# ── 采购单（只读） ──

def get_first_purchase_stock_move(db: Session, account_id: int, order_id: int, product_id: int):
    """采购退货原行成本取数：原采购入库流水（正数量、最早一条）。"""
    return db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == EntityType.PURCHASE_ORDER.value,
        models.StockMove.source_id == order_id,
        models.StockMove.product_id == product_id,
        models.StockMove.quantity_l1 > 0,
    ).order_by(models.StockMove.id).first()


def _purchase_order_query(db: Session, account_id: int, start_date: str = None, end_date: str = None,
                          status: str = None, keyword: str = None, order_type: str = None):
    """采购单筛选的唯一入口：列表分页与合计聚合同用一套条件（#180，防口径漂移）。"""
    q = db.query(models.PurchaseOrder).filter(models.PurchaseOrder.account_id == account_id)
    if order_type:
        q = q.filter(models.PurchaseOrder.order_type == order_type)
    if start_date:
        q = q.filter(models.PurchaseOrder.purchase_date_l1 >= start_date)
    if end_date:
        q = q.filter(models.PurchaseOrder.purchase_date_l1 <= end_date)
    if status:
        q = q.filter(models.PurchaseOrder.status == status)
    if keyword:
        q = q.filter(
            models.PurchaseOrder.order_no.contains(keyword) |
            models.PurchaseOrder.supplier.has(models.Supplier.name.contains(keyword))
        )
    return q


def list_purchase_orders(db: Session, account_id: int, skip: int = 0, limit: int = 100, start_date: str = None, end_date: str = None, status: str = None, keyword: str = None, order_type: str = None):
    q = _purchase_order_query(db, account_id, start_date=start_date, end_date=end_date,
                              status=status, keyword=keyword, order_type=order_type)
    total = q.count()
    items = q.order_by(models.PurchaseOrder.purchase_date_l1.desc()).offset(skip).limit(limit).all()
    return total, items


def sum_purchase_order_total_price(db: Session, account_id: int, start_date: str = None, end_date: str = None,
                                   status: str = None, keyword: str = None, order_type: str = None) -> Decimal:
    """整个筛选集的订单总额（含税）合计；SQL 聚合，不取分页切片（#180）。"""
    from sqlalchemy import func as sqlfunc
    q = _purchase_order_query(db, account_id, start_date=start_date, end_date=end_date,
                              status=status, keyword=keyword, order_type=order_type)
    return to_decimal(q.with_entities(sqlfunc.coalesce(sqlfunc.sum(models.PurchaseOrder.total_price_l1), 0)).scalar())


def get_purchase_order(db: Session, account_id: int, order_id: int):
    return get_or_404(db, models.PurchaseOrder, order_id, account_id)


# ── 销售单（只读） ──

def _sale_order_query(db: Session, account_id: int, start_date: str = None, end_date: str = None,
                      status: str = None, order_type: str = None, customer_name: str = None,
                      payment_status: str = None):
    """销售单筛选的唯一入口：列表分页与合计聚合同用一套条件（#180，防口径漂移）。"""
    q = db.query(models.SaleOrder).filter(models.SaleOrder.account_id == account_id)
    if order_type:
        q = q.filter(models.SaleOrder.order_type == order_type)
    if start_date:
        q = q.filter(models.SaleOrder.sale_date_l1 >= start_date)
    if end_date:
        q = q.filter(models.SaleOrder.sale_date_l1 <= end_date)
    if status:
        q = q.filter(models.SaleOrder.status == status)
    if customer_name:
        # 收款找单场景：散客单（customer_id 为空）在按名称过滤时自然排除
        q = q.join(models.Customer, models.SaleOrder.customer_id == models.Customer.id).filter(
            models.Customer.name.contains(customer_name)
        )
    if payment_status:
        # 收款状态筛选：单值保持既有精确匹配；逗号分隔的多值（如待收子集
        # enums.PENDING_RECEIPT_PAYMENT_STATUSES = unpaid,partial）按集合匹配（#179 续收）。
        # 取值集合来自 enums.py 真相源经 /api/enums 下发，调用点不抄字面量（G-33）。
        statuses = [item.strip() for item in str(payment_status).split(",") if item.strip()]
        q = q.filter(models.SaleOrder.payment_status.in_(statuses))
    return q


def list_sale_orders(db: Session, account_id: int, skip: int = 0, limit: int = 100, start_date: str = None, end_date: str = None, status: str = None, order_type: str = None, customer_name: str = None, payment_status: str = None):
    q = _sale_order_query(db, account_id, start_date=start_date, end_date=end_date, status=status,
                          order_type=order_type, customer_name=customer_name, payment_status=payment_status)
    total = q.count()
    items = q.order_by(models.SaleOrder.sale_date_l1.desc()).offset(skip).limit(limit).all()
    return total, items


def sum_sale_order_total_price(db: Session, account_id: int, start_date: str = None, end_date: str = None,
                               status: str = None, order_type: str = None, customer_name: str = None,
                               payment_status: str = None) -> Decimal:
    """整个筛选集的订单总额（含税）合计；SQL 聚合，不取分页切片（#180）。"""
    from sqlalchemy import func as sqlfunc
    q = _sale_order_query(db, account_id, start_date=start_date, end_date=end_date, status=status,
                          order_type=order_type, customer_name=customer_name, payment_status=payment_status)
    return to_decimal(q.with_entities(sqlfunc.coalesce(sqlfunc.sum(models.SaleOrder.total_price_l1), 0)).scalar())


def get_sale_order(db: Session, account_id: int, order_id: int):
    return get_or_404(db, models.SaleOrder, order_id, account_id)