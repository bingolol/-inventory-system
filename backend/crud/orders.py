"""采购单 + 销售单 CRUD（含事务包裹和金额精度）

⚠️ 写操作警告：本模块禁止新增写操作函数。
所有写操作必须通过 Command 层执行，
以确保状态机校验和 EventBus 集成不被绕过。
"""

import logging
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy.orm import Session
import models

from operation_result import EntityType
from enums import OrderStatus
from models_finance import AccountMove
from services.accounting_periods import get_ledger, is_period_closed
from utils import to_decimal, Q2, get_or_404
from utils.price import MONEY_QUANT, split_amounts, tax_from_rate

logger = logging.getLogger("inventory")


def draft_blockers(db, order):
    """编辑和物理删除使用相同边界。历史待处理单也可能已有入账或关联记录。"""
    if order.status != OrderStatus.PENDING:
        return [f"状态={order.status}"]
    if order.auto_generated_from:
        return ["由发票生成"]
    blockers = []
    account_id = order.account_id
    sale = isinstance(order, models.SaleOrder)
    order_type = EntityType.SALE_ORDER.value if sale else EntityType.PURCHASE_ORDER.value
    invoice_count = db.query(models.Invoice).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == order_type,
        models.Invoice.related_order_id == order.id,
    ).count()
    if invoice_count:
        blockers.append(f"已关联 {invoice_count} 张发票")
    move_count = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == order_type,
        models.StockMove.source_id == order.id,
    ).count()
    if move_count:
        blockers.append(f"已有 {move_count} 条库存流水")
    ledger = get_ledger(db, account_id)
    if ledger is not None:
        journal_count = db.query(AccountMove).filter_by(
            ledger_id=ledger.id, source_type=order_type, source_id=order.id).count()
        if journal_count:
            blockers.append(f"已有 {journal_count} 张记账凭证")
        returns = models.SaleReturn if sale else models.PurchaseReturn
        if db.query(returns.id).filter_by(ledger_id=ledger.id, original_order_id=order.id).first():
            blockers.append("已有退货记录")
    if order_type == EntityType.SALE_ORDER.value:
        receipt_count = db.query(models.Receipt).filter(
            models.Receipt.account_id == account_id,
            models.Receipt.settled_entity_type == order_type,
            models.Receipt.settled_entity_id == order.id,
        ).count()
        if receipt_count:
            blockers.append(f"已有 {receipt_count} 条收款记录")
    else:
        payment_count = db.query(models.Payment).filter(
            models.Payment.account_id == account_id,
            models.Payment.settled_entity_type == order_type,
            models.Payment.settled_entity_id == order.id,
        ).count()
        if payment_count:
            blockers.append(f"已有 {payment_count} 条付款记录")
        if db.query(models.PersonalAdvance.id).filter_by(
                account_id=account_id, settled_entity_type=order_type, settled_entity_id=order.id).first():
            blockers.append("已有垫付记录")
    return blockers


def can_edit_order(db, order):
    if draft_blockers(db, order):
        return False
    day = order.sale_date_l1 if isinstance(order, models.SaleOrder) else order.purchase_date_l1
    return not is_period_closed(db, order.account_id, day)


def _solve_net_for_gross(residual_gross, rate):
    """求 2 位净额 n，使 n + round(n*rate, 2) == residual_gross。

    2 分粒度的税额可能跳号（税额每次涨 1 分、净额也涨 1 分时为 2 分步长），
    找不到精确解时返回最接近的净额，由调用方把 1 分差落到税额上。
    """
    residual = to_decimal(residual_gross)
    net = split_amounts(residual, rate)[0]
    for _ in range(8):
        tax = tax_from_rate(net, rate)
        diff = residual - (net + tax)
        if diff == 0:
            return net, tax, True
        net = (net + diff).quantize(Q2, rounding=ROUND_HALF_UP)
    return net, (residual - net).quantize(Q2, rounding=ROUND_HALF_UP), False


def apply_gross_total(items_data: list, gross_total):
    """锁定含税总额：按原净额比例分摊到各行并改写单价（口径 A）。

    不变量（保存后必须成立，误差 0）：
      1. Σ item.total_price_l1 + Σ 行税额 == gross_total
      2. item.total_price_l1 == round(unit_price_l1 * quantity_l1, 2)

    行税额 = round(item.total_price_l1 * tax_rate_l1, 2)；前 n-1 行按原净额
    比例分配，末行吸收分摊尾差。若末行因 2 分粒度跳号无法同时满足两条等式，
    1 分差落到末行税额上（订单 tax_amount 取 gross_total - Σ净额，仍精确）。
    返回整单税额（Decimal，2 位）。
    """
    gross = to_decimal(gross_total).quantize(Q2, rounding=ROUND_HALF_UP)
    n = len(items_data)
    if n == 0:
        return Decimal('0').quantize(Q2, rounding=ROUND_HALF_UP)

    qtys = [Decimal(str(it['quantity_l1'])) for it in items_data]
    rates = [to_decimal(it['tax_rate_l1']) for it in items_data]
    weights = [to_decimal(it['total_price_l1']) for it in items_data]
    weight_sum = sum(weights)
    if weight_sum <= 0:
        weights = list(qtys)
        weight_sum = sum(weights)
    if weight_sum <= 0:
        weights = [Decimal('1')] * n
        weight_sum = Decimal(n)

    # 1) 解净额池 N：N + Σ round(net_i * rate_i) == gross（税额依赖净额，迭代收敛）
    weighted_rate = sum(w * r for w, r in zip(weights, rates)) / weight_sum
    net_pool = split_amounts(gross, weighted_rate)[0]
    shares = []
    for _ in range(20):
        shares = []
        acc = Decimal('0')
        for i in range(n - 1):
            share = (net_pool * weights[i] / weight_sum).quantize(Q2, rounding=ROUND_HALF_UP)
            shares.append(share)
            acc += share
        shares.append((net_pool - acc).quantize(Q2, rounding=ROUND_HALF_UP))
        tax_sum = sum(tax_from_rate(s, r) for s, r in zip(shares, rates))
        new_pool = (gross - tax_sum).quantize(Q2, rounding=ROUND_HALF_UP)
        if new_pool == net_pool:
            break
        net_pool = new_pool

    # 2) 净额 -> 6 位单价；前 n-1 行按比例，末行吸收剩余含税额
    units = []
    line_nets = []
    for i in range(n - 1):
        unit = (shares[i] / qtys[i]).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        line_net = (unit * qtys[i]).quantize(Q2, rounding=ROUND_HALF_UP)
        units.append(unit)
        line_nets.append(line_net)

    used_gross = sum(
        line_nets[i] + tax_from_rate(line_nets[i], rates[i])
        for i in range(n - 1)
    )
    residual = (gross - used_gross).quantize(Q2, rounding=ROUND_HALF_UP)
    net_last, _tax_last, _exact = _solve_net_for_gross(residual, rates[-1])
    unit_last = (net_last / qtys[-1]).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
    line_net_last = (unit_last * qtys[-1]).quantize(Q2, rounding=ROUND_HALF_UP)
    if line_net_last != net_last:
        # 6 位单价回乘差 1 分：微调末行单价对齐净额
        for step in range(1, 101):
            hit = None
            for sign in (Decimal('1'), Decimal('-1')):
                cand = unit_last + sign * step * Decimal('0.000001')
                if (cand * qtys[-1]).quantize(Q2, rounding=ROUND_HALF_UP) == net_last:
                    hit = cand
                    break
            if hit is not None:
                unit_last = hit
                line_net_last = net_last
                break
    units.append(unit_last)
    line_nets.append(line_net_last)

    for it, unit, net in zip(items_data, units, line_nets):
        it['unit_price_l1'] = unit
        it['total_price_l1'] = net

    # 税额取差额，保证两条不变量都精确成立
    return (gross - sum(line_nets)).quantize(Q2, rounding=ROUND_HALF_UP)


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
    items = q.order_by(models.PurchaseOrder.purchase_date_l1.desc(), models.PurchaseOrder.id.desc()).offset(skip).limit(limit).all()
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
                      payment_status: str = None, customer_id: int = None):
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
    if customer_id is not None:
        q = q.filter(models.SaleOrder.customer_id == customer_id)
    if customer_name:
        # 保留原列表的模糊搜索；不用于在收款时确认客户身份。
        q = q.join(models.Customer, models.SaleOrder.customer_id == models.Customer.id).filter(
            models.Customer.account_id == account_id,
            models.Customer.name.contains(customer_name),
        )
    if payment_status:
        # 收款状态筛选：单值保持既有精确匹配；逗号分隔的多值（如待收子集
        # enums.PENDING_RECEIPT_PAYMENT_STATUSES = unpaid,partial）按集合匹配（#179 续收）。
        # 取值集合来自 enums.py 真相源经 /api/enums 下发，调用点不抄字面量（G-33）。
        statuses = [item.strip() for item in str(payment_status).split(",") if item.strip()]
        q = q.filter(models.SaleOrder.payment_status.in_(statuses))
    return q


def list_sale_orders(db: Session, account_id: int, skip: int = 0, limit: int = 100, start_date: str = None, end_date: str = None, status: str = None, order_type: str = None, customer_name: str = None, payment_status: str = None, customer_id: int = None):
    q = _sale_order_query(db, account_id, start_date=start_date, end_date=end_date, status=status,
                          order_type=order_type, customer_name=customer_name,
                          payment_status=payment_status, customer_id=customer_id)
    total = q.count()
    items = q.order_by(models.SaleOrder.sale_date_l1.desc(), models.SaleOrder.id.desc()).offset(skip).limit(limit).all()
    return total, items


def sum_sale_order_total_price(db: Session, account_id: int, start_date: str = None, end_date: str = None,
                               status: str = None, order_type: str = None, customer_name: str = None,
                               payment_status: str = None, customer_id: int = None) -> Decimal:
    """整个筛选集的订单总额（含税）合计；SQL 聚合，不取分页切片（#180）。"""
    from sqlalchemy import func as sqlfunc
    q = _sale_order_query(db, account_id, start_date=start_date, end_date=end_date, status=status,
                          order_type=order_type, customer_name=customer_name,
                          payment_status=payment_status, customer_id=customer_id)
    return to_decimal(q.with_entities(sqlfunc.coalesce(sqlfunc.sum(models.SaleOrder.total_price_l1), 0)).scalar())


def get_sale_order(db: Session, account_id: int, order_id: int):
    return get_or_404(db, models.SaleOrder, order_id, account_id)