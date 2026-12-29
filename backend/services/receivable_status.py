"""销售单的累计收款与收款状态（#179；#477 接入有效退货净额）。

收款状态一律由「该单累计净收款 vs 扣除有效退货后的应结总额」派生，禁止按单笔收款直接标记已结清。
与付款侧 services/payable_status.py 同构：状态与剩余金额统一走
services/settlement_status.py 的共享纯函数。

净收款 = receipts 表按 related_entity_type=sale_order + related_entity_id 的 amount_l1 合计；
红冲收款（reversal_ops 生成的负数行）沿用同一 related_entity_id，天然抵消，
所以撤销一笔收款后状态会自动回退，不需要额外的标记位或第二套累加。

其它调用方怎么用：
- 收款/红冲收款后刷新状态：recalculate_sale_order_status(db, account_id, sale_order_id)
- 只读展示「已收 / 待收 / 剩余」：snapshot(db, account_id, sale_order_id)

超额收款的口径（#179 复核后沿用既有实现）：多收部分不拒绝、作为未核销预收留在应收科目，
但不得外溢冲抵其他单据（见 tests/integration/test_ar_ap_settlement_api.py 的核销保护用例）；
本模块只负责派生状态，received 超过 total 时状态即 paid，remaining 归零不出现负数。
"""

from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import func

import models
from enums import InvoiceDirection, OrderStatus
from errors import BusinessError, ErrorCode
from operation_result import EntityType
from services.return_netting import effective_order_total
from services.settlement_status import derive_settlement
from utils import Q2, end_of_day, to_decimal
from utils.price import ROUND_HALF_UP

SALE_ORDER = EntityType.SALE_ORDER.value
INVOICE = EntityType.INVOICE.value


def get_sale_order(db, account_id: int, sale_order_id: int) -> Optional[models.SaleOrder]:
    return db.query(models.SaleOrder).filter(
        models.SaleOrder.id == sale_order_id,
        models.SaleOrder.account_id == account_id,
    ).first()


def invoice_linked_customer_sales(db, account_ids, invoice_ids, *, as_of: Optional[date] = None):
    """Resolve a live sales invoice by explicit relationship, not by customer name.

    `as_of` 给出时只认开票日期不晚于该截止日的有效发票：历史月份不能用
    今天才开出的发票去归属当时已收到的款。
    """
    invoice, sale, customer = models.Invoice, models.SaleOrder, models.Customer
    query = db.query(invoice.account_id, invoice.id, sale).join(
        sale, (sale.id == invoice.related_order_id) & (sale.account_id == invoice.account_id),
    ).join(
        customer, (customer.id == sale.customer_id) & (customer.account_id == sale.account_id),
    ).filter(
        invoice.account_id.in_(account_ids), invoice.id.in_(invoice_ids),
        invoice.direction == InvoiceDirection.OUT, invoice.is_reversed.is_(False),
        invoice.is_red_invoice.is_(False), invoice.related_order_type == SALE_ORDER,
        sale.status == OrderStatus.COMPLETED,
    )
    if as_of is not None:
        cutoff_dt = end_of_day(datetime.combine(as_of, time.min))
        query = query.filter(
            invoice.issue_date_l1 <= cutoff_dt,
            sale.sale_date_l1 <= cutoff_dt,
        )
    return query


def invoice_linked_customer_sale(db, account_id: int, invoice_id: int, *, as_of: Optional[date] = None):
    row = invoice_linked_customer_sales(
        db, (account_id,), (invoice_id,), as_of=as_of).one_or_none()
    return row[2] if row is not None else None


def total_amount(order: models.SaleOrder) -> Decimal:
    """应收金额就是单据价税合计；缺值一律拒绝，不用其他金额字段顶替（G-40）。"""
    if order.total_price_l1 is None:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "SaleOrder.total_price_l1", "field_label": "销售单价税合计",
                  "order_id": order.id, "order_no": order.order_no},
        )
    return to_decimal(order.total_price_l1).quantize(Q2, rounding=ROUND_HALF_UP)


def received_amount(db, account_id: int, sale_order_id: int, through=None) -> Decimal:
    """净收款额：该销售单全部收款记录合计（含红冲负数行）。

    订单已收口径 = 挂订单的收款 + 经发票追溯到该订单的收款（R3 方案 a）：
    总账 1122 贷方不区分挂联对象，收款挂「发票」同样减少资产负债表应收，
    订单已收必须并入同一笔钱才算与总账同口径。发票链取
    related_order_type=sale_order 且 related_order_id 指向本单的销项发票。
    防重复计数靠核销对象列天然互斥：一笔收款只有一个 settled_entity_*，
    挂订单与挂发票是两个不相交集合，不会经两条路各算一次。

    `through` 给出时只算收款日期早于该时点的记录：往来对账的期初余额问的是
    「截止期初日已收多少」，用全量累计会把期初之后的收款倒算进去。
    """
    booked_query = db.query(func.coalesce(func.sum(models.Receipt.amount_l1), 0)).filter(
        models.Receipt.account_id == account_id,
        models.Receipt.settled_entity_type == SALE_ORDER,
        models.Receipt.settled_entity_id == sale_order_id,
    )
    if through is not None:
        booked_query = booked_query.filter(models.Receipt.receipt_date_l1 < through)
    booked = booked_query.scalar()
    invoice_ids = [row[0] for row in db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.related_order_type == SALE_ORDER,
        models.Invoice.related_order_id == sale_order_id,
        models.Invoice.direction == InvoiceDirection.OUT,
    ).all()]
    if invoice_ids:
        via_query = db.query(func.coalesce(func.sum(models.Receipt.amount_l1), 0)).filter(
            models.Receipt.account_id == account_id,
            models.Receipt.settled_entity_type == INVOICE,
            models.Receipt.settled_entity_id.in_(invoice_ids),
        )
        if through is not None:
            via_query = via_query.filter(models.Receipt.receipt_date_l1 < through)
        via_invoice = via_query.scalar()
        booked = to_decimal(booked) + to_decimal(via_invoice)
    return to_decimal(booked).quantize(Q2, rounding=ROUND_HALF_UP)


def snapshot(db, account_id: int, sale_order_id: int) -> Optional[dict]:
    """(应收 / 已收 / 剩余 / 状态) 四件套；单据不存在返回 None。

    应收先按有效退货冲减原单价税合计（#477），再与累计净收款比对；
    退货证据无法核对时状态为待核，不按原单总额继续催收。
    """
    order = get_sale_order(db, account_id, sale_order_id)
    return snapshot_for_order(db, account_id, order) if order is not None else None


def snapshot_for_order(db, account_id: int, order: models.SaleOrder) -> dict:
    # Reuse the exact read-only settlement calculation without reloading the list row.
    original_total = total_amount(order)
    received = received_amount(db, account_id, order.id)
    net = effective_order_total(db, account_id, order, purchase=False,
                                gross_total=original_total)
    derived = derive_settlement(net["effective_total"], received,
                                needs_review=net["needs_review"])
    return {
        "order_id": order.id,
        "order_no": order.order_no,
        "total": derived["total"],
        "original_total": original_total,
        "returned_amount": net["returned_amount"],
        "received": received,
        "remaining": derived["remaining"],
        "status": derived["status"],
        "needs_review": net["needs_review"],
        "review_reason": net["review_reason"],
    }


def recalculate_sale_order_status(db, account_id: int, sale_order_id: int) -> Optional[dict]:
    """按有效退货净额与累计净收款回写 payment_status（unpaid/partial/paid/needs_review）并返回快照。"""
    snap = snapshot(db, account_id, sale_order_id)
    if snap is None:
        return None
    order = get_sale_order(db, account_id, sale_order_id)
    order.payment_status = snap["status"]
    return snap
