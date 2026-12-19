"""Evidence-backed period view of direct bank settlements and confirmed customer splits."""
import json
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, BANK_DEPOSITS
from crud.reconciliations import get_partner
from errors import BusinessError, ErrorCode
from finance_integration import get_existing_ledger_id
from instance_identity import get_runtime_identity
from models import BankAccount, BankTransaction, OperationLog, Payment, PurchaseOrder, Receipt, SaleOrder
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount
from operation_result import EntityType
from policy.business_date import as_business_date
from services.receivable_status import invoice_linked_customer_sale
from utils.price import zero_if_absent


@dataclass(frozen=True)
class _VerifiedMovement:
    day: date
    amount: Decimal
    is_settlement: bool


def _period_totals(movements, start, stop):
    """Aggregate complete, verified facts. An unknown set is not a zero balance."""
    if not movements:
        # 无已证实事实时四项均为 None（未知），不得以 0 冒充结清。
        return {"opening_balance": None, "current_amount": None,
                "actual_settlement": None, "closing_balance": None}
    opening = activity = settlement = Decimal(0)
    for fact in movements:
        if fact.day < start:
            opening += -fact.amount if fact.is_settlement else fact.amount
        elif fact.day < stop:
            if fact.is_settlement:
                settlement += fact.amount
            else:
                activity += fact.amount
    return {"opening_balance": opening, "current_amount": activity,
            "actual_settlement": settlement, "closing_balance": opening + activity - settlement}


def _split_has_dated_confirmations(db, account_id, receipt, allocations, stop):
    """Match each live allocation to exactly one persisted confirmation in the book."""
    expected = {edge.id: (edge, oid, target) for edge, oid, target in allocations}
    logs = (db.query(OperationLog.detail, OperationLog.business_source).filter_by(
        account_id=account_id, entity_type=EntityType.RECEIPT.value, entity_id=receipt.id,
        operation="reconcile").all())
    seen = set()
    for detail, source in logs:
        if not isinstance(source, dict) or source.get("source") != "receivable_reconciliation":
            continue
        try:
            data = json.loads(detail)
            if not isinstance(data, dict):
                continue
            record_id = data.get("reconcile_record_id")
            if type(record_id) is not int or record_id not in expected:
                continue
            edge, oid, target = expected[record_id]
            confirmation = data["confirmation"]
            if (record_id in seen or not isinstance(confirmation, dict)
                    or not confirmation.get("confirmed_by") or not confirmation.get("evidence")
                    or not source.get("plan_hash") or data.get("plan_hash") != source["plan_hash"]
                    or (data.get("receipt_id"), data.get("receipt_line_id"), data.get("sale_order_id"),
                        data.get("candidate_line_id"), data.get("candidate_move_id"))
                       != (receipt.id, edge.credit_move_id, oid, target.id, target.move_id)
                    or Decimal(str(data.get("amount"))) != edge.amount_l2):
                return False
            day = as_business_date(confirmation["confirmed_at"])
            if not receipt.receipt_date_l1.date() <= day < stop:
                return False
        except (BusinessError, KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
            return False
        seen.add(record_id)
    return seen == set(expected)


def _verified_customer_split(db, account_id, ledger_id, receipt, move, line, edges,
                             orders_by_line, outstanding, stop):
    """Only verified, fully allocated company bank receipts in domestic currency.

    分录行的借/贷只有一侧有值：另一侧缺值在会计上就是 0（A 类语义），
    统一经 zero_if_absent 显式折算，不用 `or 0`。
    """
    amount = line.credit_l2
    if (receipt.receipt_method != "company" or receipt.receipt_type != "sale"
            or move.reversed_entry_id is not None or zero_if_absent(line.debit_l2) != 0
            or line.currency_id is not None or line.amount_currency_l2 not in (None, 0)
            or line.amount_residual_l2 != 0 or move.amount_total_l2 != amount
            or len(move.line_ids) != 2):
        return None
    [bank_line] = [candidate for candidate in move.line_ids if candidate.id != line.id]
    bank_subject = db.get(LedgerAccount, bank_line.ledger_account_id)
    if (bank_subject is None or (bank_subject.ledger_id, bank_subject.code) != (ledger_id, BANK_DEPOSITS)
            or bank_line.debit_l2 != amount or zero_if_absent(bank_line.credit_l2) != 0
            or bank_line.currency_id is not None or bank_line.amount_currency_l2 not in (None, 0)):
        return None
    allocations, distributed = [], {}
    for edge in edges:
        oid = orders_by_line.get(edge.debit_move_id)
        if (edge.ledger_id != ledger_id or edge.credit_move_id != line.id or oid is None
                or oid in distributed or edge.amount_l2 is None or not 0 < edge.amount_l2 <= outstanding[oid]
                or edge.amount_currency_l2 not in (None, 0)):
            return None
        target = db.get(AccountMoveLine, edge.debit_move_id)
        if (target is None or zero_if_absent(target.debit_l2) <= 0
                or zero_if_absent(target.credit_l2) != 0
                or target.currency_id is not None or target.amount_currency_l2 not in (None, 0)):
            return None
        allocations.append((edge, oid, target))
        distributed[oid] = edge.amount_l2
    if (receipt.settled_entity_id not in distributed or sum(distributed.values(), Decimal(0)) != amount
            or not _split_has_dated_confirmations(db, account_id, receipt, allocations, stop)):
        return None
    return distributed


def get_direct_bank_period(db, account_id, party_type, partner_id, start_date, end_date):
    try:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (ValueError, TypeError, OverflowError):
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE,
                            data={"date": f"{start_date} ~ {end_date}"}) from None
    if start.isoformat() != start_date or end.isoformat() != end_date or start > end:
        raise BusinessError(code=ErrorCode.INVOICE_INVALID_DATE,
                            data={"date": f"{start_date} ~ {end_date}"})
    stop = end + timedelta(days=1)
    partner = get_partner(db, account_id, party_type, partner_id)
    if partner is None:
        raise BusinessError(code=ErrorCode.ORDER_NOT_FOUND,
                            data={"order_type": "往来对象", "order_id": partner_id})
    ledger_id = get_existing_ledger_id(db, account_id)
    result = {"account_id": account_id, "instance_id": get_runtime_identity()["instance_id"],
              "partner_id": partner_id, "partner_name": partner.name, "basis": "posted_direct_bank_v1",
              "start_date": start_date, "end_date": end_date,
              "scope": "仅核对有直接银行和原单证据的对账，非完整往来对账"}
    def unresolved(reason):
        return {**result, "status": "needs_review", "reason": reason, **_period_totals(None, start, stop)}

    if ledger_id is None:
        return unresolved("missing_ledger")
    customer = party_type == EntityType.CUSTOMER.value
    order_source, cash_source = ((EntityType.SALE_ORDER.value, EntityType.RECEIPT.value) if customer
                                 else (EntityType.PURCHASE_ORDER.value, EntityType.PAYMENT.value))
    model = Receipt if customer else Payment
    order_model = SaleOrder if customer else PurchaseOrder
    direction = "inflow" if customer else "outflow"
    rows = (db.query(AccountMove, AccountMoveLine).join(AccountMoveLine, AccountMoveLine.move_id == AccountMove.id)
            .join(LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id)
            .filter(AccountMove.ledger_id == ledger_id, LedgerAccount.ledger_id == ledger_id,
                    AccountMove.state == "posted", AccountMove.date_l1 < stop,
                    LedgerAccount.code == (ACCOUNTS_RECEIVABLE if customer else ACCOUNTS_PAYABLE),
                    (AccountMoveLine.partner_id == partner_id) | AccountMoveLine.partner_id.is_(None))
            .order_by(AccountMove.date_l1, AccountMove.id, AccountMoveLine.id).all())
    zero = Decimal(0)
    movements, verified_splits = [], []
    registers, order_lines, orders_by_line, seen_flows = {}, {}, {}, set()
    if not rows:
        return unresolved("no_posted_partner_evidence")

    def receipt_invoice_sale(row):
        if (customer and row is not None and row.account_id == account_id
                and row.receipt_type == "sale"
                and row.settled_entity_type == EntityType.INVOICE.value
                and row.settled_entity_id is not None):
            return invoice_linked_customer_sale(db, account_id, row.settled_entity_id)
        return None

    for move, line in rows:
        if line.partner_id is None:
            # Only a verified same-book invoice -> sale -> other customer may exclude
            # a known legacy receipt. Truly unassigned evidence stays pending.
            if customer and move.source_type == cash_source and not move.is_reversal:
                receipt = db.get(Receipt, move.source_id)
                sale = receipt_invoice_sale(receipt)
                if (sale is not None and sale.customer_id != partner_id
                        and receipt.receipt_method == "company" and receipt.amount_l1 > 0
                        and line.credit_l2 == receipt.amount_l1 and (line.debit_l2 or zero) == 0
                        and receipt.receipt_date_l1.date() == move.date_l1):
                    continue
            return unresolved("unattributed_control_account")
        if not line.partner_type:
            return unresolved("unattributed_control_account")
        if line.partner_type != party_type:
            continue
        dr, cr = line.debit_l2 or zero, line.credit_l2 or zero
        signed = (dr-cr) if customer else (cr-dr)
        if move.is_reversal or move.source_type not in (order_source, cash_source):
            return unresolved("unsupported_or_reversed_movement")
        if move.source_type == order_source:
            order = db.get(order_model, move.source_id)
            if (order is None or order.account_id != account_id
                    or (order.customer_id if customer else order.supplier_id) != partner_id
                    or order.total_price_l1 != signed or signed <= 0 or move.source_id in registers):
                return unresolved("ambiguous_order_posting")
            registers[move.source_id] = signed
            order_lines[move.source_id] = line.id
            orders_by_line[line.id] = move.source_id
            movements.append(_VerifiedMovement(move.date_l1, signed, False))
        else:
            row = db.get(model, move.source_id)
            if (row is None or row.account_id != account_id or row.amount_l1 != -signed or signed >= 0
                    or not row.bank_transaction_id or row.bank_transaction_id in seen_flows):
                return unresolved("unverified_direct_settlement")
            if row.settled_entity_type == order_source:
                settled_order_id = row.settled_entity_id
            else:
                sale = receipt_invoice_sale(row)
                if sale is None or sale.customer_id != partner_id:
                    return unresolved("unverified_direct_settlement")
                settled_order_id = sale.id
            booked_date = row.receipt_date_l1 if customer else row.payment_date_l1
            if booked_date is None or booked_date.date() != move.date_l1:
                return unresolved("unverified_settlement_date")
            flow = db.get(BankTransaction, row.bank_transaction_id)
            if (flow is None or flow.account_id != account_id or flow.is_reversed is not False
                    or flow.reversed_at is not None or flow.transaction_type != direction
                    or flow.source_type != cash_source or flow.source_id != row.id
                    or flow.amount_l1 != -signed or flow.transaction_date_l1.date() != move.date_l1
                    or flow.bank_account_id != row.bank_account_id):
                return unresolved("unverified_bank_fact")
            bank = db.get(BankAccount, flow.bank_account_id)
            if bank is None or bank.account_id != account_id:
                return unresolved("unverified_bank_account")
            if db.query(BankTransaction.id).filter_by(account_id=account_id, source_type=EntityType.REVERSAL.value,
                                                       source_id=flow.id).first() is not None:
                return unresolved("reversed_bank_fact")
            # A settled-document reference alone is not proof: require the actual ledger allocations.
            edges = db.query(AccountPartialReconcile).filter(
                (AccountPartialReconcile.debit_move_id == line.id)
                | (AccountPartialReconcile.credit_move_id == line.id)).all()
            if customer and len(edges) > 1 and len({edge.debit_move_id for edge in edges}) > 1:
                allocated = _verified_customer_split(db, account_id, ledger_id, row, move, line,
                                                     edges, orders_by_line, registers, stop)
                if not allocated:
                    return unresolved("unverified_or_cross_order_allocation")
                for oid, value in allocated.items():
                    registers[oid] -= value
                verified_splits.append({
                    "receipt_id": row.id, "bank_transaction_id": flow.id, "receipt_date": move.date_l1.isoformat(),
                    "in_period": move.date_l1 >= start, "one_actual_receipt": f"{-signed:.2f}",
                    "allocations": [{"sale_order_id": oid, "allocated_amount": f"{value:.2f}"}
                                    for oid, value in sorted(allocated.items())],
                })
            else:
                wanted = order_lines.get(settled_order_id)
                if (wanted is None or not edges or any(
                    edge.ledger_id != ledger_id or edge.amount_l2 <= 0 or
                    (edge.debit_move_id, edge.credit_move_id) !=
                    ((wanted, line.id) if customer else (line.id, wanted))
                    for edge in edges) or sum((edge.amount_l2 for edge in edges), zero) != -signed):
                    return unresolved("unverified_or_cross_order_allocation")
                if settled_order_id not in registers or registers[settled_order_id] + signed < zero:
                    return unresolved("unallocated_or_excess_settlement")
                registers[settled_order_id] += signed
            seen_flows.add(row.bank_transaction_id)
            movements.append(_VerifiedMovement(move.date_l1, -signed, True))
    if not registers:
        return unresolved("no_posted_partner_evidence")
    if verified_splits:
        return {**result, "status": "verified_bank_split_only", "basis": "posted_bank_verified_split_v1",
                "scope": "仅核对已确证的银行收付及客户拆分核销；按业务日期查账，非完整往来对账",
                "verified_allocations": verified_splits, **_period_totals(movements, start, stop)}
    return {**result, "status": "verified_direct_bank_only", **_period_totals(movements, start, stop)}
