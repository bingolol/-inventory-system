"""往来对账：供应商/客户对账单计算（只读）

由 routers/reconciliations.py 下沉。summary（calc_partner_reconciliation）
与 detail（get_reconciliation_detail）共享同一组查询助手，避免双轨口径。
全部查询强制 account_id 过滤。
"""

from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session

import models
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE
from finance_integration import get_existing_ledger_id
from models_finance import AccountMove, AccountMoveLine, LedgerAccount
from services.unpaid_return_balance import has_order_settlement, linked_unpaid_return_amounts

from models import PurchaseOrder, SaleOrder, Invoice, Supplier, Customer
from enums import OrderStatus, InvoiceDirection, InvoiceChangeType, PaymentStatus
from services.payable_status import paid_amount as payable_paid_amount
from services.receivable_status import received_amount
from utils import _d, Q2
from utils.price import ROUND_HALF_UP
from errors import BusinessError, ErrorCode
from crud.invoice_linkage import has_invoice as linkage_has_invoice
from operation_result import EntityType

# 往来对账汇总的输出字段名。与 EntityType 成员值同名，但属「报表列名」这一
# 另一命名空间：改 EntityType 不该连带改这里的接口契约，反之亦然。
_OPENING = "opening_balance"
_CURRENT = "current_amount"
_PAID = "paid_amount"
_CLOSING = "closing_balance"
_INVOICE = "invoice_amount"
_NONCASH = "noncash_return_reduction"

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
    """日期区间转换成 [期首零点, 期末次日零点)，保留期末整天。"""
    try:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_exclusive = datetime.strptime(end_date, "%Y-%m-%d") + timedelta(days=1)
    except (ValueError, OverflowError):
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": f"{start_date} ~ {end_date}"})
    if end_exclusive <= start_dt:
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE, data={"date": f"{start_date} ~ {end_date}"})
    return start_dt, end_exclusive


def get_partner(db: Session, account_id: int, party_type: str, partner_id: int):
    cfg = _PARTY_CONFIG[party_type]
    return db.query(cfg["model"]).filter(
        cfg["model"].id == partner_id, cfg["model"].account_id == account_id
    ).first()


def _is_supplier(cfg: dict) -> bool:
    return cfg["order_model"] is PurchaseOrder


def _order_paid(db: Session, account_id: int, cfg: dict, order, through=None) -> Decimal:
    """已收/已付都按累计净额算（#179）：供应商累计净付款，客户累计净收款。

    状态字段（paid/partial/unpaid）只用于展示，不参与金额计算——
    部分收款的单按状态算会在「已收」里记 0、期末余额按整单虚计。
    超额收付不外溢：本单最多算到价税合计，多收部分留在预收/预付口径。

    `through` 给出时只算业务日期早于该时点的收付：期初余额问的是
    「截止期初日已经收了多少」，拿今天的累计净额会把期初后的收款
    倒算进期初（用今天的结清状态回答上月余额）。
    """
    total = _d(order.total_price_l1)
    if _is_supplier(cfg):
        return min(payable_paid_amount(db, account_id, EntityType.PURCHASE_ORDER.value, order.id,
                                       through=through), total)
    return min(received_amount(db, account_id, order.id, through=through), total)


def _order_remaining(db: Session, account_id: int, cfg: dict, order, through=None) -> Decimal:
    """未收尾款 = 价税合计 − 累计净额；收满即 0，不为负（与 receivable_status.snapshot 同口径）。"""
    total = _d(order.total_price_l1)
    return max(total - _order_paid(db, account_id, cfg, order, through=through),
               Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)


def _opening_unpaid(db: Session, account_id: int, cfg: dict, partner_id: int, start_dt) -> Decimal:
    """期初余额：start_dt 前已完成且未付清的订单剩余合计（累计法，供应商/客户同口径）。

    收款/付款必须按 start_dt 截断：期初问的是「截止期初日还欠多少」，
    拿今天的累计净额会把期初之后的收付倒算进期初，等于用今天的结清状态
    回答上月余额（项目红线明确禁止）。
    """
    orders = _orders_before(db, account_id, cfg, partner_id, start_dt)
    return sum((_order_remaining(db, account_id, cfg, order, through=start_dt) for order in orders),
               Decimal("0")).quantize(Q2, rounding=ROUND_HALF_UP)


def _period_orders(db: Session, account_id: int, cfg: dict, partner_id: int, start_dt, end_exclusive):
    """期间内已完成订单（按单据日期升序）"""
    order_model = cfg["order_model"]
    partner_fk = getattr(order_model, cfg["partner_key"])
    order_date = getattr(order_model, cfg["order_date_attr"])
    return db.query(order_model).filter(
        order_model.account_id == account_id,
        partner_fk == partner_id,
        order_date >= start_dt,
        order_date < end_exclusive,
        order_model.status == OrderStatus.COMPLETED
    ).order_by(order_date).all()


def _period_invoices(db: Session, account_id: int, cfg: dict, partner_name: str, start_dt, end_exclusive):
    """期间内该往来户的发票（按名称匹配，与订单口径独立）"""
    return db.query(Invoice).filter(
        Invoice.account_id == account_id,
        Invoice.direction == cfg["inv_dir"],
        Invoice.counterparty_name == partner_name,
        Invoice.issue_date_l1 >= start_dt,
        Invoice.issue_date_l1 < end_exclusive
    ).all()


def _verified_physical_return_period(db: Session, account_id: int, cfg: dict, partner_id: int,
                                     start_dt, end_exclusive):
    """仅已证实纯非现金的实物退货子口径；原有无退货的累计口径不改。"""
    purchase = _is_supplier(cfg)
    original = cfg["order_model"]
    role = EntityType.SUPPLIER.value if purchase else EntityType.CUSTOMER.value
    date_column = getattr(original, cfg["order_date_attr"])
    order_kind = EntityType.PURCHASE_ORDER.value if purchase else EntityType.SALE_ORDER.value
    alloc = models.ReturnAllocation
    from sqlalchemy import or_, select

    through = end_exclusive.date() - timedelta(days=1)
    refs = [original.id.in_(select(alloc.order_id).filter_by(
        account_id=account_id, order_type=order_kind,
    ).filter(alloc.return_date <= through))]
    lid = get_existing_ledger_id(db, account_id)
    if lid is not None:
        doc = models.PurchaseReturn if purchase else models.SaleReturn
        refs.append(original.id.in_(select(doc.original_order_id).filter(
            doc.ledger_id == lid,
            doc.return_date_l1 < end_exclusive,
        )))
    # Booked price allowances have no physical return allocation or stock move.
    # Follow their actual original blue invoice (or explicit order link) so the
    # same source validator used below also sees noncash reductions.
    invoice = models.Invoice
    red_originals = select(invoice.related_original_invoice_id).where(
        invoice.account_id == account_id, invoice.direction == cfg["inv_dir"],
        invoice.is_red_invoice.is_(True), invoice.change_type_l1 == InvoiceChangeType.ALLOWANCE,
        invoice.booked_date_l1.isnot(None), invoice.booked_date_l1 <= through,
    )
    refs.append(original.id.in_(select(invoice.related_order_id).where(
        invoice.account_id == account_id, invoice.direction == cfg["inv_dir"],
        invoice.is_red_invoice.is_(False), invoice.related_order_type == order_kind,
        invoice.id.in_(red_originals),
    )))
    refs.append(original.id.in_(select(invoice.related_order_id).where(
        invoice.account_id == account_id, invoice.direction == cfg["inv_dir"],
        invoice.is_red_invoice.is_(True), invoice.change_type_l1 == InvoiceChangeType.ALLOWANCE,
        invoice.booked_date_l1.isnot(None), invoice.booked_date_l1 <= through,
        invoice.related_order_type == order_kind,
    )))
    order_query = db.query(original).filter(
        original.account_id == account_id, getattr(original, cfg["partner_key"]) == partner_id,
        original.status == OrderStatus.COMPLETED, date_column < end_exclusive,
    )
    with_returns = order_query.filter(or_(*refs)).all()
    if not with_returns:
        return None

    def pending():
        return {"balance_status": "needs_review", "noncash_return_reduction": None,
                "opening_balance": None, "current_amount": None, "paid_amount": None,
                "closing_balance": None, "unpaid_orders": None, "return_items": [],
                "order_statuses": {}}

    scoped = order_query.all()
    # 当期及以前的混合资金凭证仍待核；期末以后发生的结算不能改写旧期间。
    company_control = ACCOUNTS_PAYABLE if purchase else ACCOUNTS_RECEIVABLE
    cash_postings = db.query(AccountMove.id).join(
        AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
    ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
        AccountMove.ledger_id == lid, LedgerAccount.ledger_id == lid, LedgerAccount.code == company_control,
        AccountMoveLine.partner_id == partner_id, AccountMoveLine.partner_type == role,
        AccountMove.state == "posted",
        AccountMove.source_type.in_((EntityType.RECEIPT.value, EntityType.PAYMENT.value,
                                     EntityType.PERSONAL_ADVANCE.value)),
        or_(AccountMove.date_l1.is_(None), AccountMove.date_l1 <= through),
    ).first()
    if cash_postings or any(o.total_price_l1 is None or has_order_settlement(
            db, account_id, o, purchase=purchase, through=through) for o in scoped):
        return pending()

    reductions = {}
    return_items = []
    opening_adjustment = Decimal("0")
    current_adjustment = Decimal("0")
    for order in with_returns:
        amounts = linked_unpaid_return_amounts(db, account_id, order, purchase=purchase, through=through)
        if not amounts:
            return pending()
        reductions[order.id] = sum((amount for _, amount in amounts), Decimal("0"))
        for day, amount in amounts:
            if day < start_dt.date():
                opening_adjustment += amount
            else:
                current_adjustment += amount
                return_items.append({
                    "date": day.isoformat(), "description": f"非现金冲减（原单 {order.order_no}）",
                    "amount": -amount, "payment_status": "noncash_return", "has_invoice": False,
                    "notes": "退货或折让冲减原单，不是收付或退款",
                })
    earlier = [o for o in scoped if getattr(o, cfg["order_date_attr"]) < start_dt]
    within = [o for o in scoped if getattr(o, cfg["order_date_attr"]) >= start_dt]
    opening = sum((o.total_price_l1 for o in earlier), Decimal("0")) - opening_adjustment
    current = sum((o.total_price_l1 for o in within), Decimal("0")) - current_adjustment
    # 实物退货冲的是原单余额，不是付款；明细的退货标签只属于独立冲减行。
    status_by_order = {o.id: PaymentStatus.UNPAID for o in scoped}
    outstanding = sum(o.total_price_l1 > reductions.get(o.id, Decimal("0")) for o in scoped)
    return {"balance_status": "verified_unpaid_returns",
            "noncash_return_reduction": current_adjustment.quantize(Q2, rounding=ROUND_HALF_UP),
            "opening_balance": opening.quantize(Q2, rounding=ROUND_HALF_UP),
            "current_amount": current.quantize(Q2, rounding=ROUND_HALF_UP),
            "paid_amount": Decimal("0.00"),
            "closing_balance": (opening + current).quantize(Q2, rounding=ROUND_HALF_UP),
            "unpaid_orders": outstanding, "return_items": return_items, "order_statuses": status_by_order}


def _period_balance(db, account_id, cfg, partner_id, start_dt, end_exclusive, orders):
    selected = _verified_physical_return_period(db, account_id, cfg, partner_id, start_dt, end_exclusive)
    if selected is not None:
        return selected
    opening = _opening_unpaid(db, account_id, cfg, partner_id, start_dt)
    current = sum((_d(o.total_price_l1) for o in orders), Decimal("0"))
    scoped = _orders_before(db, account_id, cfg, partner_id, end_exclusive)
    closing_paid = {o.id: _order_paid(db, account_id, cfg, o, through=end_exclusive) for o in scoped}
    paid = _paid_between(db, account_id, cfg, scoped, start_dt, closing_paid)
    order_statuses = {}
    for order in scoped:
        settled = closing_paid[order.id]
        order_statuses[order.id] = (
            PaymentStatus.PAID if settled >= _d(order.total_price_l1)
            else PaymentStatus.PARTIAL if settled > 0 else PaymentStatus.UNPAID
        )
    return {"opening_balance": opening.quantize(Q2, rounding=ROUND_HALF_UP),
            "current_amount": current.quantize(Q2, rounding=ROUND_HALF_UP),
            "paid_amount": paid.quantize(Q2, rounding=ROUND_HALF_UP),
            "closing_balance": (opening + current - paid).quantize(Q2, rounding=ROUND_HALF_UP),
            "unpaid_orders": sum(status != PaymentStatus.PAID for status in order_statuses.values()),
            "return_items": [], "order_statuses": order_statuses}


def _orders_before(db: Session, account_id: int, cfg: dict, partner_id: int, cutoff):
    order_model = cfg["order_model"]
    return db.query(order_model).filter(
        order_model.account_id == account_id,
        getattr(order_model, cfg["partner_key"]) == partner_id,
        getattr(order_model, cfg["order_date_attr"]) < cutoff,
        order_model.status == OrderStatus.COMPLETED,
    ).all()


def _paid_between(db: Session, account_id: int, cfg: dict, scoped, start_dt, closing_paid) -> Decimal:
    """同一批期末有效订单的期末累计减期初累计；包括历史单在期间内发生的收付。"""
    opening_paid = sum((_order_paid(db, account_id, cfg, order, through=start_dt)
                        for order in scoped), Decimal("0"))
    return (sum(closing_paid.values(), Decimal("0")) - opening_paid).quantize(Q2, rounding=ROUND_HALF_UP)


def calc_partner_reconciliation(db: Session, account_id: int, party_type: str, partner_id: int,
                                start_dt, end_exclusive):
    """计算单个合作伙伴的对账汇总数据；partner 不存在返回 None"""
    cfg = _PARTY_CONFIG[party_type]
    partner = get_partner(db, account_id, party_type, partner_id)
    if not partner:
        return None

    orders = _period_orders(db, account_id, cfg, partner_id, start_dt, end_exclusive)
    invs = _period_invoices(db, account_id, cfg, partner.name, start_dt, end_exclusive)
    balance = _period_balance(db, account_id, cfg, partner_id, start_dt, end_exclusive, orders)
    balance.pop("return_items")
    balance.pop("order_statuses")
    return {"partner_id": partner_id, "partner_name": partner.name, **balance,
            "invoice_amount": sum((_d(i.amount_with_tax_l1) for i in invs), Decimal("0")).quantize(
                Q2, rounding=ROUND_HALF_UP),
            "order_count": len(orders)}


def list_partner_reconciliations(db: Session, account_id: int, party_type: str,
                                 start_date: str, end_date: str):
    """全部合作伙伴对账汇总（按期末余额降序 + 合计行）"""
    start_dt, end_exclusive = parse_period(start_date, end_date)
    cfg = _PARTY_CONFIG[party_type]

    partners = db.query(cfg["model"]).filter(
        cfg["model"].account_id == account_id
    ).all()

    results = []
    keys = (_OPENING, _CURRENT, _PAID, _CLOSING, _INVOICE, _NONCASH)
    totals = dict.fromkeys(keys, Decimal("0"))
    statuses = set()
    for p in partners:
        rec = calc_partner_reconciliation(db, account_id, party_type, p.id, start_dt, end_exclusive)
        if rec and (rec.get("balance_status") == "needs_review" or any(
                rec.get(field) for field in (_CURRENT, _OPENING, _CLOSING, _NONCASH))):
            results.append(rec)
            if rec.get("balance_status"):
                statuses.add(rec["balance_status"])
            for key in keys:
                value = rec.get(key, Decimal("0"))
                totals[key] = None if value is None or totals[key] is None else totals[key] + value
    results.sort(key=lambda x: (x[_CLOSING] is None, x[_CLOSING] or 0), reverse=True)

    def total(field):
        amount = totals[field]
        return amount.quantize(Q2, rounding=ROUND_HALF_UP) if amount is not None else None

    summary = {
        "partner_count": len(results),
        "total_opening": total(_OPENING), "total_current": total(_CURRENT),
        "total_paid": total(_PAID), "total_closing": total(_CLOSING),
        "total_invoice": total(_INVOICE),
    }
    if statuses:
        summary["balance_status"] = "needs_review" if "needs_review" in statuses else "verified_unpaid_returns"
        summary["total_noncash_return_reduction"] = total("noncash_return_reduction")
    return {
        "party_type": party_type,
        "period_start": start_date,
        "period_end": end_date,
        "summary": summary,
        "items": results,
    }


def get_reconciliation_detail(db: Session, account_id: int, party_type: str, partner_id: int,
                              start_date: str, end_date: str):
    """单个合作伙伴对账明细（订单 + 发票流水混排）"""
    start_dt, end_exclusive = parse_period(start_date, end_date)
    cfg = _PARTY_CONFIG[party_type]

    partner = get_partner(db, account_id, party_type, partner_id)
    if not partner:
        raise BusinessError(code=cfg["error_code"], data={"order_type": cfg["order_label"], "order_id": partner_id})

    orders = _period_orders(db, account_id, cfg, partner_id, start_dt, end_exclusive)
    invs = _period_invoices(db, account_id, cfg, partner.name, start_dt, end_exclusive)

    balance = _period_balance(db, account_id, cfg, partner_id, start_dt, end_exclusive, orders)
    order_statuses = balance.pop("order_statuses")
    items = []
    for o in orders:
        date_val = getattr(o, cfg["order_date_attr"])
        items.append({
            "date": date_val.strftime("%Y-%m-%d") if date_val else "",
            "description": f"{cfg['order_label']} {o.order_no}",
            "amount": o.total_price_l1,
            "payment_status": order_statuses.get(o.id, PaymentStatus.PENDING),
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

    items.extend(balance.pop("return_items"))
    balance.pop("unpaid_orders")
    items.sort(key=lambda x: x["date"])
    inv_amount = sum((_d(i.amount_with_tax_l1) for i in invs), Decimal('0'))

    return {
        "partner_name": partner.name, "party_type": party_type,
        "period_start": start_date, "period_end": end_date, **balance,
        "invoice_amount": inv_amount.quantize(Q2, rounding=ROUND_HALF_UP),
        "items": items,
    }
