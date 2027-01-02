"""已过账的无资金实物退货：核对原单冲减，不改变核销或账务。"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import and_, or_, select

from enums import InvoiceDirection

import models
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE
from services.general_ledger_identity import get_existing_ledger_id
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
from operation_result import EntityType
from services.red_invoice import posted_order_allowances


def has_order_settlement(db, account_id: int, order, *, purchase: bool,
                         through: date | None = None) -> bool:
    """已发生的资金记录即使净额为零也不是纯实物；历史只看截至当天。"""
    def exists(query, business_date):
        if through is not None:
            end = datetime.combine(through, time.max)
            # 未知业务日不能证明该资金记录晚于截止日，保留待核。
            query = query.filter(or_(business_date.is_(None), business_date <= end))
        return query.first() is not None

    if purchase:
        payments = db.query(models.Payment.id).filter_by(
            account_id=account_id, settled_entity_type=EntityType.PURCHASE_ORDER.value,
            settled_entity_id=order.id,
        )
        advances = db.query(models.PersonalAdvance.id).filter_by(
            account_id=account_id, settled_entity_type=EntityType.PURCHASE_ORDER.value,
            settled_entity_id=order.id,
        )
        return (exists(payments, models.Payment.payment_date_l1)
                or exists(advances, models.PersonalAdvance.advance_date_l1))
    invoices = select(models.Invoice.id).filter_by(
        account_id=account_id, related_order_type=EntityType.SALE_ORDER.value, related_order_id=order.id,
        direction=InvoiceDirection.OUT,
    )
    receipts = db.query(models.Receipt.id).filter(
        models.Receipt.account_id == account_id,
        or_(and_(models.Receipt.settled_entity_type == EntityType.SALE_ORDER.value,
                 models.Receipt.settled_entity_id == order.id),
            and_(models.Receipt.settled_entity_type == EntityType.INVOICE.value,
                 models.Receipt.settled_entity_id.in_(invoices))),
    )
    return exists(receipts, models.Receipt.receipt_date_l1)


def linked_unpaid_return_amounts(db, account_id: int, order, *, purchase: bool,
                                 has_settlement: bool = False, through: date | None = None
                                 ) -> list[tuple[date, Decimal]] | None:
    """[] 没有截至期末的退货；None 证据不足；其余为确证且已冲减本单的业务日、金额。
    截止日按凭证及来源业务日核，不使用当前原单余额倒推历史。
    """
    return_kind = EntityType.PURCHASE_RETURN.value if purchase else EntityType.SALE_RETURN.value
    order_kind = EntityType.PURCHASE_ORDER.value if purchase else EntityType.SALE_ORDER.value
    code = ACCOUNTS_PAYABLE if purchase else ACCOUNTS_RECEIVABLE
    party_type = EntityType.SUPPLIER.value if purchase else EntityType.CUSTOMER.value
    party_id = order.supplier_id if purchase else order.customer_id
    if order.account_id != account_id:
        return None
    allocation = models.ReturnAllocation
    alloc = db.query(allocation.return_type, allocation.return_id, allocation.return_date).filter_by(
        account_id=account_id, order_type=order_kind, order_id=order.id,
    )
    if through is not None:
        alloc = alloc.filter(allocation.return_date <= through)
    dates = {}
    for kind, ret_id, day in alloc.distinct().all():
        if kind not in (return_kind, EntityType.INVOICE.value):
            return None
        dates.setdefault((kind, ret_id), set()).add(day)
    lid = get_existing_ledger_id(db, account_id)
    if lid is not None:
        doc = models.PurchaseReturn if purchase else models.SaleReturn
        docs = db.query(doc.id, doc.return_date_l1).filter_by(
            ledger_id=lid, original_order_id=order.id,
        )
        if through is not None:
            docs = docs.filter(doc.return_date_l1 < datetime.combine(through + timedelta(days=1), time.min))
        for ret_id, when in docs.all():
            dates.setdefault((return_kind, ret_id), set()).add(when.date())
    for source in posted_order_allowances(db, account_id, order, purchase=purchase, as_of=through):
        key = (EntityType.INVOICE.value, source.invoice_id)
        if source.amount is None or key in dates:
            return None
        dates[key] = {source.booked_date}
    if not dates:
        return []
    ids = set(dates)
    if (not party_id or lid is None or order.total_price_l1 is None or has_settlement
            or has_order_settlement(db, account_id, order, purchase=purchase, through=through)):
        return None

    def control_lines(source, source_ids):
        return db.query(AccountMove.source_id, AccountMoveLine, AccountMove.date_l1).join(
            AccountMoveLine, AccountMoveLine.move_id == AccountMove.id,
        ).join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id).filter(
            AccountMove.source_type == source, AccountMove.source_id.in_(source_ids),
            AccountMove.ledger_id == lid, LedgerAccount.ledger_id == lid, LedgerAccount.code == code,
            AccountMove.state == "posted", AccountMove.is_reversal.is_(False),
            AccountMoveLine.partner_id == party_id, AccountMoveLine.partner_type == party_type,
        ).all()

    originals = control_lines(order_kind, [order.id])
    returns = []
    for kind in {key[0] for key in ids}:
        source_ids = {sid for k, sid in ids if k == kind}
        if kind == EntityType.INVOICE.value:
            red_ids = db.query(models.Invoice.id).filter_by(
                account_id=account_id, is_red_invoice=True,
                direction=InvoiceDirection.IN if purchase else InvoiceDirection.OUT,
            ).filter(models.Invoice.id.in_(source_ids)).all()
            if {sid for (sid,) in red_ids} != source_ids:
                return None
        returns.extend(((kind, sid), line, day)
                       for sid, line, day in control_lines(kind, source_ids))
    if len(originals) != 1 or len(returns) != len(ids) or {key for key, _, _ in returns} != ids:
        return None
    base = originals[0][1]
    if (base.credit_l2, base.debit_l2) != (
        (order.total_price_l1, Decimal(0)) if purchase else (Decimal(0), order.total_price_l1)
    ):
        return None

    amounts = []
    for sid, line, posted_on in returns:
        if dates[sid] != {posted_on}:
            return None
        adjusted = line.debit_l2 if purchase else line.credit_l2
        reverse_direction = line.credit_l2 if purchase else line.debit_l2
        if adjusted is None or adjusted <= 0 or reverse_direction != 0 or line.amount_residual_l2 != 0:
            return None
        debit, credit = (line.id, base.id) if purchase else (base.id, line.id)
        offsets = db.query(AccountPartialReconcile.amount_l2).filter_by(
            ledger_id=lid, debit_move_id=debit, credit_move_id=credit,
        ).all()
        if sum((a for (a,) in offsets), Decimal("0.00")) != adjusted:
            return None
        amounts.append((posted_on, adjusted))

    remaining = order.total_price_l1 - sum((amount for _, amount in amounts), Decimal("0.00"))
    if remaining < 0:
        return None
    if through is None and (base.amount_residual_l2 is None or abs(base.amount_residual_l2) != remaining):
        return None
    return sorted(amounts)


def unpaid_return_balance(db, account_id: int, order, *, purchase: bool,
                          has_settlement: bool = False) -> dict | None:
    amounts = linked_unpaid_return_amounts(db, account_id, order, purchase=purchase,
                                         has_settlement=has_settlement)
    if amounts == []:
        return None
    if amounts is None:
        return {"status": "needs_review", "noncash_return_reduction": None, "remaining_due": None}
    total = sum((amount for _, amount in amounts), Decimal("0.00"))
    return {"status": "verified_unpaid_return", "noncash_return_reduction": float(total),
            "remaining_due": float(order.total_price_l1 - total)}
