"""往来对账：供应商/客户对账单计算（只读）

由 routers/reconciliations.py 下沉。summary（calc_partner_reconciliation）
与 detail（get_reconciliation_detail）共享同一组查询助手，避免双轨口径。
全部查询强制 account_id 过滤。
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from models import PurchaseOrder, SaleOrder, Invoice, Supplier, Customer
from enums import OrderStatus, InvoiceDirection
from services.payable_status import paid_amount as payable_paid_amount
from services.receivable_status import received_amount
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from crud.invoice_linkage import has_invoice as linkage_has_invoice
from operation_result import EntityType

_PARTY_CONFIG = {
    "supplier": {
        "model": Supplier, "partner_key": "supplier_id",
        "order_model": PurchaseOrder, "order_date_attr": "purchase_date_l1",
        "order_label": "采购单", "error_code": ErrorCode.ORDER_NOT_FOUND,
        "inv_dir": InvoiceDirection.IN,
    },
    "customer": {
        "model": Customer, "partner_key": "customer_id",
        "order_model": SaleOrder, "order_date_attr": "sale_date_l1",
        "order_label": "销售单", "error_code": ErrorCode.CUSTOMER_NOT_FOUND,
        "inv_dir": InvoiceDirection.OUT,
    },
}


def parse_period(start_date: str, end_date: str):
    """'YYYY-MM-DD' → (start_dt, end_dt 含当日 23:59:59)；非法抛 INVOICE_INVALID_DATE"""
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_dt = datetime.strptime(end_date + " 23:59:59", "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": f"{start_date} ~ {end_date}"})
    return start_dt, end_dt


def get_partner(db: Session, account_id: int, party_type: str, partner_id: int):
    cfg = _PARTY_CONFIG[party_type]
    return db.query(cfg["model"]).filter(
        cfg["model"].id == partner_id, cfg["model"].account_id == account_id
    ).first()


def _is_supplier(cfg: dict) -> bool:
    return cfg["order_model"] is PurchaseOrder


def _order_paid(db: Session, account_id: int, cfg: dict, order) -> Decimal:
    """已收/已付都按累计净额算（#179）：供应商累计净付款，客户累计净收款。

    状态字段（paid/partial/unpaid）只用于展示，不参与金额计算——
    部分收款的单按状态算会在「已收」里记 0、期末余额按整单虚计。
    超额收付不外溢：本单最多算到价税合计，多收部分留在预收/预付口径。
    """
    total = _d(order.total_price_l1)
    if _is_supplier(cfg):
        return min(payable_paid_amount(db, account_id, EntityType.PURCHASE_ORDER.value, order.id), total)
    return min(received_amount(db, account_id, order.id), total)


def _order_remaining(db: Session, account_id: int, cfg: dict, order) -> Decimal:
    """未收尾款 = 价税合计 − 累计净额；收满即 0，不为负（与 receivable_status.snapshot 同口径）。"""
    total = _d(order.total_price_l1)
    return max(total - _order_paid(db, account_id, cfg, order), Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)


def _opening_unpaid(db: Session, account_id: int, cfg: dict, partner_id: int, start_dt) -> Decimal:
    """期初余额：start_dt 前已完成且未付清的订单剩余合计（累计法，供应商/客户同口径）"""
    order_model = cfg["order_model"]
    partner_fk = getattr(order_model, cfg["partner_key"])
    order_date = getattr(order_model, cfg["order_date_attr"])
    orders = db.query(order_model).filter(
        order_model.account_id == account_id,
        partner_fk == partner_id,
        order_date < start_dt,
        order_model.status == OrderStatus.COMPLETED,
    ).all()
    return sum((_order_remaining(db, account_id, cfg, order) for order in orders),
               Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)


def _period_orders(db: Session, account_id: int, cfg: dict, partner_id: int, start_dt, end_dt):
    """期间内已完成订单（按单据日期升序）"""
    order_model = cfg["order_model"]
    partner_fk = getattr(order_model, cfg["partner_key"])
    order_date = getattr(order_model, cfg["order_date_attr"])
    return db.query(order_model).filter(
        order_model.account_id == account_id,
        partner_fk == partner_id,
        order_date >= start_dt,
        order_date <= end_dt,
        order_model.status == OrderStatus.COMPLETED
    ).order_by(order_date).all()


def _period_invoices(db: Session, account_id: int, cfg: dict, partner_name: str, start_dt, end_dt):
    """期间内该往来户的发票（按名称匹配，与订单口径独立）"""
    return db.query(Invoice).filter(
        Invoice.account_id == account_id,
        Invoice.direction == cfg["inv_dir"],
        Invoice.counterparty_name == partner_name,
        Invoice.issue_date_l1 >= start_dt,
        Invoice.issue_date_l1 <= end_dt
    ).all()


def calc_partner_reconciliation(db: Session, account_id: int, party_type: str, partner_id: int,
                                start_dt, end_dt):
    """计算单个合作伙伴的对账汇总数据；partner 不存在返回 None"""
    cfg = _PARTY_CONFIG[party_type]
    partner = get_partner(db, account_id, party_type, partner_id)
    if not partner:
        return None

    opening = _opening_unpaid(db, account_id, cfg, partner_id, start_dt)
    orders = _period_orders(db, account_id, cfg, partner_id, start_dt, end_dt)
    invs = _period_invoices(db, account_id, cfg, partner.name, start_dt, end_dt)

    current = sum((_d(o.total_price_l1) for o in orders), Decimal('0'))
    # 累计法：已收/已付按单据累计净额求和，未清家数按「还有剩余」判定，两侧同口径（#179）
    paid = sum((_order_paid(db, account_id, cfg, o) for o in orders), Decimal('0'))
    unpaid_orders = len([o for o in orders if _order_remaining(db, account_id, cfg, o) > 0])
    inv_amount = sum((_d(i.amount_with_tax_l1) for i in invs), Decimal('0'))

    closing = opening + current - paid
    return {
        "partner_id": partner_id,
        "partner_name": partner.name,
        "opening_balance": opening.quantize(Q2, rounding=ROUND_HALF_UP),
        "current_amount": current.quantize(Q2, rounding=ROUND_HALF_UP),
        "paid_amount": paid.quantize(Q2, rounding=ROUND_HALF_UP),
        "closing_balance": closing.quantize(Q2, rounding=ROUND_HALF_UP),
        "invoice_amount": inv_amount.quantize(Q2, rounding=ROUND_HALF_UP),
        "order_count": len(orders),
        "unpaid_orders": unpaid_orders
    }


def list_partner_reconciliations(db: Session, account_id: int, party_type: str,
                                 start_date: str, end_date: str):
    """全部合作伙伴对账汇总（按期末余额降序 + 合计行）"""
    start_dt, end_dt = parse_period(start_date, end_date)
    cfg = _PARTY_CONFIG[party_type]

    partners = db.query(cfg["model"]).filter(
        cfg["model"].account_id == account_id
    ).all()

    results = []
    total_opening = total_current = total_paid = total_closing = total_invoice = Decimal('0')

    for p in partners:
        rec = calc_partner_reconciliation(db, account_id, party_type, p.id, start_dt, end_dt)
        if rec and (rec["current_amount"] > 0 or rec["opening_balance"] > 0 or rec["closing_balance"] > 0):
            results.append(rec)
            total_opening += rec["opening_balance"]
            total_current += rec["current_amount"]
            total_paid += rec["paid_amount"]
            total_closing += rec["closing_balance"]
            total_invoice += rec["invoice_amount"]

    results.sort(key=lambda x: x["closing_balance"], reverse=True)

    return {
        "party_type": party_type,
        "period_start": start_date,
        "period_end": end_date,
        "summary": {
            "partner_count": len(results),
            "total_opening": total_opening.quantize(Q2, rounding=ROUND_HALF_UP),
            "total_current": total_current.quantize(Q2, rounding=ROUND_HALF_UP),
            "total_paid": total_paid.quantize(Q2, rounding=ROUND_HALF_UP),
            "total_closing": total_closing.quantize(Q2, rounding=ROUND_HALF_UP),
            "total_invoice": total_invoice.quantize(Q2, rounding=ROUND_HALF_UP)
        },
        "items": results
    }


def get_reconciliation_detail(db: Session, account_id: int, party_type: str, partner_id: int,
                              start_date: str, end_date: str):
    """单个合作伙伴对账明细（订单 + 发票流水混排）"""
    start_dt, end_dt = parse_period(start_date, end_date)
    cfg = _PARTY_CONFIG[party_type]

    partner = get_partner(db, account_id, party_type, partner_id)
    if not partner:
        raise BusinessError(code=cfg["error_code"], data={"order_type": cfg["order_label"], "order_id": partner_id})

    opening = _opening_unpaid(db, account_id, cfg, partner_id, start_dt)
    orders = _period_orders(db, account_id, cfg, partner_id, start_dt, end_dt)
    invs = _period_invoices(db, account_id, cfg, partner.name, start_dt, end_dt)

    items = []
    for o in orders:
        date_val = getattr(o, cfg["order_date_attr"])
        items.append({
            "date": date_val.strftime("%Y-%m-%d") if date_val else "",
            "description": f"{cfg['order_label']} {o.order_no}",
            "amount": o.total_price_l1,
            "payment_status": o.payment_status,
            "has_invoice": linkage_has_invoice(db, account_id, f"{cfg['partner_key'].replace('_id', '')}_order", o.id),
            "notes": o.notes or ""
        })

    for i in invs:
        items.append({
            "date": i.issue_date_l1.strftime("%Y-%m-%d") if i.issue_date_l1 else "",
            "description": f"发票 {i.invoice_no}",
            "amount": i.amount_with_tax_l1,
            "payment_status": EntityType.INVOICE.value,
            "has_invoice": True,
            "notes": i.notes or ""
        })

    items.sort(key=lambda x: x["date"])
    current = sum((_d(o.total_price_l1) for o in orders), Decimal('0'))
    paid = sum((_order_paid(db, account_id, cfg, o) for o in orders), Decimal('0'))
    closing = opening + current - paid
    inv_amount = sum((_d(i.amount_with_tax_l1) for i in invs), Decimal('0'))

    return {
        "partner_name": partner.name,
        "party_type": party_type,
        "period_start": start_date,
        "period_end": end_date,
        "opening_balance": opening.quantize(Q2, rounding=ROUND_HALF_UP),
        "current_amount": current.quantize(Q2, rounding=ROUND_HALF_UP),
        "paid_amount": paid.quantize(Q2, rounding=ROUND_HALF_UP),
        "closing_balance": closing.quantize(Q2, rounding=ROUND_HALF_UP),
        "invoice_amount": inv_amount.quantize(Q2, rounding=ROUND_HALF_UP),
        "items": items
    }
