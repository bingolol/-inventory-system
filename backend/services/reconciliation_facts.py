"""Same-ledger, same-cutoff read facts and actual voucher index for independent checks. No per-domain results or write methods."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from typing import Optional
from sqlalchemy import or_
from sqlalchemy.orm import Session
import models
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, OTHER_PAYABLES
from domain.ledger_sign import signed_by_side
from enums import PaymentMethod
from errors import BusinessError, ErrorCode
from models_finance import AccountMove, AccountMoveLine, AccountPartialReconcile, LedgerAccount, PurchaseReturn, SaleReturn, SaleReturnItem
from operation_result import EntityType
from services.voucher_derivation import detect_cascade_order_keys, effective_originals
from utils import end_of_day, to_decimal
from services.reconciliation_format import _ZERO, _iso_date, _ledger_view, _voucher_view



class ReconciliationFacts:
    def __init__(self, db: Session, account_id: int, *, as_of: Optional[date],
                 inventory_snapshot: Optional[dict], bank_balance_snapshot: Optional[dict]):
        self.db = db
        self.as_of = as_of
        self.inventory_snapshot = inventory_snapshot
        self.bank_balance_snapshot = bank_balance_snapshot
        self.account = db.query(models.Account).filter(models.Account.id == account_id).first()
        if self.account is None:
            raise BusinessError(code=ErrorCode.ACCOUNT_NOT_FOUND)
        self.account_id = account_id
        self._customer_cache: dict = {}
        from services.general_ledger_identity import get_existing_ledger
        self.ledger = get_existing_ledger(db, account_id)
        self.ledger_id = self.ledger.id if self.ledger else None
        self.ledger_view = _ledger_view(self.account)

        cutoff_dt = end_of_day(datetime.combine(as_of, time.min)) if as_of else None

        self.products = {
            row.id: row for row in db.query(models.Product).filter(
                models.Product.account_id == account_id).all()
        }
        self.sale_orders = self._query_dated(
            db.query(models.SaleOrder).filter(models.SaleOrder.account_id == account_id),
            models.SaleOrder.sale_date_l1, cutoff_dt).all()
        self.purchase_orders = self._query_dated(
            db.query(models.PurchaseOrder).filter(models.PurchaseOrder.account_id == account_id),
            models.PurchaseOrder.purchase_date_l1, cutoff_dt).all()
        self.sale_items = self._group(
            db.query(models.SaleItem).filter(
                models.SaleItem.order_id.in_([o.id for o in self.sale_orders] or [-1])
            ).all(), "order_id")
        self.purchase_items = self._group(
            db.query(models.PurchaseItem).filter(
                models.PurchaseItem.order_id.in_([o.id for o in self.purchase_orders] or [-1])
            ).all(), "order_id")

        if self.ledger_id is not None:
            self.sale_returns = self._query_dated(
                db.query(SaleReturn).filter(SaleReturn.ledger_id == self.ledger_id),
                SaleReturn.return_date_l1, cutoff_dt).all()
            self.purchase_returns = self._query_dated(
                db.query(PurchaseReturn).filter(PurchaseReturn.ledger_id == self.ledger_id),
                PurchaseReturn.return_date_l1, cutoff_dt).all()
        else:
            self.sale_returns = []
            self.purchase_returns = []
        self.sale_return_items = self._group(
            db.query(SaleReturnItem).filter(
                SaleReturnItem.return_id.in_([r.id for r in self.sale_returns] or [-1])
            ).all(), "return_id")
        alloc_query = db.query(models.ReturnAllocation).filter(
            models.ReturnAllocation.account_id == account_id)
        if as_of is not None:
            alloc_query = alloc_query.filter(models.ReturnAllocation.return_date <= as_of)
        self.allocations = alloc_query.all()
        self.allocations_by_return = defaultdict(list)
        for allocation in self.allocations:
            if allocation.return_type:
                self.allocations_by_return[(allocation.return_type, allocation.return_id)].append(allocation)

        move_query = db.query(models.StockMove).filter(models.StockMove.account_id == account_id)
        if cutoff_dt is not None:
            move_query = move_query.filter(or_(
                models.StockMove.move_date_l1.is_(None),
                models.StockMove.move_date_l1 <= cutoff_dt,
            ))
        self.stock_moves = move_query.order_by(models.StockMove.id.asc()).all()

        self.receipts = self._query_dated(
            db.query(models.Receipt).filter(models.Receipt.account_id == account_id),
            models.Receipt.receipt_date_l1, cutoff_dt).all()
        self.payments = self._query_dated(
            db.query(models.Payment).filter(models.Payment.account_id == account_id),
            models.Payment.payment_date_l1, cutoff_dt).all()
        self.bank_accounts = db.query(models.BankAccount).filter(
            models.BankAccount.account_id == account_id).order_by(models.BankAccount.id.asc()).all()
        self.bank_transactions = self._query_dated(
            db.query(models.BankTransaction).filter(models.BankTransaction.account_id == account_id),
            models.BankTransaction.transaction_date_l1, cutoff_dt).all()
        self.bank_tx_by_id = {row.id: row for row in self.bank_transactions}
        self.cash_flows = self._query_dated(
            db.query(models.CashFlowTransaction).filter(
                models.CashFlowTransaction.account_id == account_id),
            models.CashFlowTransaction.transaction_date_l1, cutoff_dt).all()
        self.receipts_by_id = {row.id: row for row in self.receipts}
        self.payments_by_id = {row.id: row for row in self.payments}

        opening_query = db.query(models.OpeningBalance).filter(
            models.OpeningBalance.account_id == account_id,
            models.OpeningBalance.is_reversed == False,  # noqa: E712
        )
        if as_of is not None:
            opening_query = opening_query.filter(models.OpeningBalance.date_l1 <= as_of)
        self.opening_balances = opening_query.order_by(
            models.OpeningBalance.date_l1.asc(), models.OpeningBalance.id.asc()).all()

        self.ledger_moves = []
        self.lines_by_move = defaultdict(list)
        self.accounts_by_id = {}
        self.account_codes = {}
        self.gl_balances = defaultdict(lambda: _ZERO)
        self.originals_by_source = defaultdict(list)
        self.reversed_ids = set()
        self.reversals_by_original = defaultdict(list)
        self.moves_by_id = {}
        if self.ledger_id is not None:
            self.accounts_by_id = {
                row.id: row for row in db.query(LedgerAccount).filter(
                    LedgerAccount.ledger_id == self.ledger_id).all()
            }
            self.account_codes = {aid: row.code for aid, row in self.accounts_by_id.items()}
            move_q = db.query(AccountMove).filter(
                AccountMove.ledger_id == self.ledger_id,
                AccountMove.state == "posted",
            )
            if as_of is not None:
                move_q = move_q.filter(AccountMove.date_l1 <= as_of)
            self.ledger_moves = move_q.order_by(AccountMove.id.asc()).all()
            self.moves_by_id = {m.id: m for m in self.ledger_moves}
            move_ids = [m.id for m in self.ledger_moves]
            lines = []
            if move_ids:
                lines = db.query(AccountMoveLine).filter(
                    AccountMoveLine.move_id.in_(move_ids)).order_by(AccountMoveLine.id.asc()).all()
            for line in lines:
                self.lines_by_move[line.move_id].append(line)
                code = self.account_codes.get(line.ledger_account_id)
                if code:
                    self.gl_balances[code] += signed_by_side(
                        to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
            for move in self.ledger_moves:
                if move.is_reversal:
                    if move.reversed_entry_id:
                        self.reversed_ids.add(move.reversed_entry_id)
                        self.reversals_by_original[move.reversed_entry_id].append(move)
                else:
                    self.originals_by_source[(move.source_type, move.source_id)].append(move)

        self.cash_matches = self._cash_matches()
        self.cascade_order_keys = self._detect_cascade_orders()

    def _confirmed_receipt_splits(self, multi: set) -> dict:
        """只认正式补核销留下的逐行确认，同一方案必须包含指定原单和顺延行。"""
        if not multi:
            return {}
        logs = self.db.query(models.OperationLog).filter_by(
            account_id=self.account_id, operation="reconcile", entity_type=EntityType.RECEIPT.value,
        ).filter(models.OperationLog.entity_id.in_(multi))
        evidence = {}
        for log in logs:
            source = log.business_source
            if not isinstance(source, dict) or source.get("source") != "receivable_reconciliation":
                continue
            try:
                data = json.loads(log.detail)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("receipt_id") != log.entity_id:
                continue
            plan = data.get("plan_hash")
            confirmation = data.get("confirmation")
            if not isinstance(plan, str) or not plan or plan != source.get("plan_hash"):
                continue
            if not isinstance(confirmation, dict):
                continue
            if not all(confirmation.get(k) for k in ("confirmed_by", "confirmed_at", "evidence")):
                continue
            record_id = data.get("reconcile_record_id")
            if isinstance(record_id, int):
                evidence[record_id] = data
        return evidence

    def _cash_matches(self) -> dict:
        """核销两端都须属于本账本、在截止日内且未被冲红。一次索引，避免逐笔查库。"""
        matches = defaultdict(list)
        if self.ledger_id is None or not (self.receipts or self.payments):
            return matches
        by_line = {
            line.id: move
            for move in self.ledger_moves
            if not move.is_reversal and move.id not in self.reversed_ids
            for line in self.lines_by_move[move.id]
        }
        links = self.db.query(
            AccountPartialReconcile.id, AccountPartialReconcile.debit_move_id,
            AccountPartialReconcile.credit_move_id, AccountPartialReconcile.amount_l2,
        ).filter(AccountPartialReconcile.ledger_id == self.ledger_id)
        receipt_links = defaultdict(list)
        for ident, debit, credit, amount in links:
            left, right = by_line.get(debit), by_line.get(credit)
            if left is None or right is None:
                continue
            if left.source_type == EntityType.PAYMENT.value:
                matches[debit].append((right, to_decimal(amount), None))
            if right.source_type == EntityType.RECEIPT.value:
                receipt_links[right.source_id].append((ident, debit, credit, left, to_decimal(amount)))

        evidence = self._confirmed_receipt_splits({rid for rid, rows in receipt_links.items() if len(rows) > 1})
        for rid, rows in receipt_links.items():
            for ident, debit, credit, move, amount in rows:
                log = evidence.get(ident)
                confirmed = None
                if (log and move.source_type == EntityType.SALE_ORDER.value
                        and log.get("receipt_id") == rid and log.get("receipt_line_id") == credit
                        and log.get("candidate_line_id") == debit and log.get("candidate_move_id") == move.id
                        and log.get("sale_order_id") == move.source_id and log.get("amount") == str(amount)):
                    confirmed = (log["plan_hash"], log.get("basis"))
                matches[credit].append((move, amount, confirmed))
        return matches


    def customer(self, customer_id):
        if customer_id not in self._customer_cache:
            self._customer_cache[customer_id] = self.db.query(models.Customer).filter(
                models.Customer.id == customer_id,
                models.Customer.account_id == self.account_id,
            ).first()
        return self._customer_cache[customer_id]


    @staticmethod
    def _query_dated(query, column, cutoff_dt):
        if cutoff_dt is not None:
            return query.filter(column <= cutoff_dt)
        return query

    @staticmethod
    def _group(rows, attr):
        grouped = defaultdict(list)
        for row in rows:
            grouped[getattr(row, attr)].append(row)
        return grouped

    def _detect_cascade_orders(self) -> set:
        return detect_cascade_order_keys(
            self.db, self.account_id, self.stock_moves)

    def effective_originals(self, source_type: str, source_id: int) -> list:
        rows = self.originals_by_source.get((source_type, source_id), [])
        return effective_originals(rows, self.reversed_ids)

    def effective_settlement(self, source_type: str, source_id: int, code: str, side: str):
        """按来源生效凭证的结算侧金额：无凭证返回 None（未找到），有凭证但全被冲红返回 0。"""
        effective = self.effective_originals(source_type, source_id)
        if effective:
            return self.settlement_sum(effective, code, side)
        if self.originals_by_source.get((source_type, source_id)):
            return _ZERO
        return None

    def effective_settlement_lines(self, source_type: str, source_id: int, code: str, side: str) -> list:
        """按来源生效凭证在结算侧科目上的非零金额分录行。"""
        rows = []
        for move in self.effective_originals(source_type, source_id):
            for line in self.lines_by_move.get(move.id, []):
                if self.account_codes.get(line.ledger_account_id) != code:
                    continue
                amount = to_decimal(line.credit_l2 if side == "credit" else line.debit_l2)
                if amount != _ZERO:
                    rows.append(line)
        return rows

    def effective_debit_total(self, source_type: str, source_id: int):
        effective = self.effective_originals(source_type, source_id)
        if effective:
            return self.debit_total(effective)
        if self.originals_by_source.get((source_type, source_id)):
            return _ZERO
        return None

    def settlement_sum(self, moves: list, code: str, side: str) -> Decimal:
        total = _ZERO
        for move in moves:
            for line in self.lines_by_move.get(move.id, []):
                if self.account_codes.get(line.ledger_account_id) != code:
                    continue
                total += to_decimal(line.credit_l2 if side == "credit" else line.debit_l2)
        return total

    def debit_total(self, moves: list) -> Decimal:
        total = _ZERO
        for move in moves:
            for line in self.lines_by_move.get(move.id, []):
                total += to_decimal(line.debit_l2)
        return total

    def voucher_views(self, moves: list) -> list:
        return [
            _voucher_view(m, self.lines_by_move.get(m.id, []), self.account_codes)
            for m in moves
        ]

    def gl_balance_prefix(self, codes: tuple) -> Decimal:
        total = _ZERO
        for code, balance in self.gl_balances.items():
            if any(code == prefix or code.startswith(prefix) for prefix in codes):
                total += balance
        return total

    def ar_gl_lines(self) -> list:
        rows = []
        for move in self.ledger_moves:
            for line in self.lines_by_move.get(move.id, []):
                if self.account_codes.get(line.ledger_account_id) == ACCOUNTS_RECEIVABLE:
                    rows.append((move, line))
        return rows

    def ap_gl_lines(self) -> list:
        rows = []
        for move in self.ledger_moves:
            for line in self.lines_by_move.get(move.id, []):
                if self.account_codes.get(line.ledger_account_id) == ACCOUNTS_PAYABLE:
                    rows.append((move, line))
        return rows


def expected_purchase_return_scope(account_id: int, ret, order_map: dict):
    """Independent expected liability scope from the linked external order, not its GL amount."""
    order=order_map.get(ret.original_order_id)
    order_day=_iso_date(order.purchase_date_l1) if order is not None else None
    ret_day=_iso_date(ret.return_date_l1)
    if (order is None or order.account_id!=account_id or order_day is None
            or ret_day is None or order_day>ret_day):
        return None,None
    if order.payment_method==PaymentMethod.COMPANY:
        return ACCOUNTS_PAYABLE,order
    if order.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        return OTHER_PAYABLES,order
    return None,order
