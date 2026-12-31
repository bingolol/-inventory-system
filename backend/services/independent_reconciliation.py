"""跨单据独立核对（只读）。

从原单、退货与获准撤销记录、期初余额、收付款和资金流水等独立依据出发，
核对出入库流水、按来源生效的分录、库存明细与总账。核对只读，不改业务数据与报表原值。

五条口径：
- 销售、采购、退货：原单明细与有效退货记录推应有净量与金额，逐单逐商品比对，不跨单抵消；
- 库存成本：期初、有效入库金额、成本调整与已结转成本重算剩余价值，比库存明细与总账；
- 资金与往来：逐笔核对收付、冲销、资金流水与凭证，再按账户/往来对象比总账；
- 现金流：按已确认分类逐笔核对流水凭证，未分类流水单列，现金流差额只作线索并逐项解释；
- 期初与报表：核对期初生效凭证、库存与资金，报表解释只计一次，亏损方向正确。
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

import models
from account_codes import (
    ACCUMULATED_AMORTIZATION,
    ACCUMULATED_DEPRECIATION,
    ACCOUNTS_PAYABLE,
    ACCOUNTS_RECEIVABLE,
    BANK_DEPOSITS,
    CAPITAL_RESERVE,
    CASH_ON_HAND,
    FIXED_ASSETS,
    INTANGIBLE_ASSETS,
    INVENTORY_GOODS,
    LONG_TERM_LOANS,
    OTHER_PAYABLES,
    PAID_IN_CAPITAL,
    PROFIT_DISTRIBUTION,
    PROFIT_FOR_YEAR,
    RAW_MATERIALS,
    RETAINED_EARNINGS,
    SURPLUS_RESERVE,
    TAXES_PAYABLE,
)
from domain.ledger_sign import signed_by_side
from domain.settlement_source import (CONFIRMED, JournalSource, assess_reversal_origin,
                                      assess_settlement_source, owned_document, strict_document_ref)
from services.bank_independent_evidence import bank_book_evidence
from crud.finance._snapshot import LedgerSnapshot
from crud.finance.cash_flow_classifier import (
    classify_confirmed_bank_transaction,
    classify_confirmed_cash_flow,
)
from crud.finance.opening_balances import OPENING_CREDITS, OPENING_DEBITS
from enums import (
    ENUM_LABELS,
    OrderStatus,
    PaymentMethod,
    PaymentStatus,
    ReconciliationCheckStatus,
    RelatedDocumentKind,
    ReportSourceMode,
    TransactionType,
)
from errors import BusinessError, ErrorCode
from models_finance import (
    AccountMove,
    AccountMoveLine,
    AccountPartialReconcile,
    LedgerAccount,
    PurchaseReturn,
    SaleReturn,
    SaleReturnItem,
)
from operation_result import EntityType
from services.observation_period import (
    SKIP_KIND_HISTORICAL_CUTOFF,
    SKIP_KIND_KEY_FACT_MISSING,
    SKIP_KIND_READ_FAILURE,
    observation_brief,
)
from services.receivable_reconciliation_plan import BASIS_BUSINESS_DATE_FIFO, BASIS_LINKED_SALE_ORDER
from services.receivable_status import invoice_linked_customer_sales
from services.return_netting import effective_order_total
from services.voucher_derivation import detect_cascade_order_keys, effective_originals
from services.settlement_status import derive_settlement
from reports.cash_flow_credibility import cash_flow_credibility
from reports.definitions.balance_sheet import BALANCE_SHEET
from reports.definitions.cash_flow import CASH_FLOW
from reports.engine import ReportEngine
from source_ref import SourceRef
from utils import end_of_day, to_decimal
from utils.price import MONEY_TOLERANCE, line_amount_from

CHECK_NAME = "independent_reconciliation"
CHECK_LABEL = "跨单据独立核对"

SECTION_ORDERS = "orders"
SECTION_INVENTORY = "inventory_cost"
SECTION_FUNDS = "funds_counterparties"
SECTION_CASH_FLOW = "cash_flow"
SECTION_OPENING = "opening_report"
SECTION_KEYS = (
    SECTION_ORDERS, SECTION_INVENTORY, SECTION_FUNDS, SECTION_CASH_FLOW, SECTION_OPENING,
)
SECTION_LABELS = {
    SECTION_ORDERS: "销售、采购、退货",
    SECTION_INVENTORY: "库存成本",
    SECTION_FUNDS: "资金与往来",
    SECTION_CASH_FLOW: "现金流",
    SECTION_OPENING: "期初与报表",
}

# 状态/方向词表唯一入口在 enums.py（经 /api/enums 下发），这里只做别名引用
STATUS_PASSED = ReconciliationCheckStatus.PASSED
STATUS_NEEDS_REVIEW = ReconciliationCheckStatus.NEEDS_REVIEW
STATUS_DIFFERENCES = ReconciliationCheckStatus.DIFFERENCES

from services.reconciliation_format import (  # noqa: F401 - 统一从本模块对外暴露
    DIRECTION_LABELS,
    DIRECTION_OVERSTATED,
    DIRECTION_UNDERSTATED,
    ITEM_DIFFERENCE,
    ITEM_PENDING,
    ORDER_STATUS_LABELS,
    _ZERO,
    _QTY_QUANT,
    _as_datetime,
    _bank_account_doc,
    _difference_item,
    _direction,
    _fmt_qty,
    _format_money,
    _handling,
    _independent_item,
    _iso_date,
    _ledger_doc,
    _ledger_view,
    _make_item,
    _move_abs_cost,
    _object_key,
    _opening_doc,
    _order_doc,
    _parse_money,
    _payment_doc,
    _product_doc,
    _qty,
    _receipt_doc,
    _return_doc,
    _signed_move_value,
    _voucher_view,
)
# 状态标签唯一入口在 enums.ENUM_LABELS，不在这里另抄一份（含「待核」needs_review）
PAYMENT_STATUS_LABELS = ENUM_LABELS["payment_status"]
PAYMENT_STATUS_RANK = {
    PaymentStatus.UNPAID: 0,
    PaymentStatus.PENDING: 0,
    PaymentStatus.PARTIAL: 1,
    PaymentStatus.PAID: 2,
}

PAYMENT_TYPE_PURCHASE = "purchase"
# 个人垫付凭证分录的往来对象类型，与 engine_journal 写入的 partner_type 同口径（#491）
ADVANCER_PARTNER_TYPE = "advancer"
PARTNER_TYPE_LABELS = {
    ADVANCER_PARTNER_TYPE: "垫付人",
    EntityType.SUPPLIER.value: "供应商",
    EntityType.CUSTOMER.value: "客户",
}

# 存货科目上可由业务单据独立推导的来源；其他来源（如手工凭证）属无单据对应的总账记录
KNOWN_INVENTORY_SOURCES = frozenset({
    EntityType.PURCHASE_ORDER.value,
    EntityType.SALE_ORDER.value,
    EntityType.SALE_RETURN.value,
    EntityType.PURCHASE_RETURN.value,
    EntityType.PRODUCT_OPENING.value,
    EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,
    EntityType.INVENTORY_ADJUSTMENT.value,
    EntityType.INVENTORY_LOSS.value,
    EntityType.INVENTORY_GAIN.value,
    EntityType.INVENTORY_LOSS_APPROVED.value,
    EntityType.INVENTORY_GAIN_APPROVED.value,
    EntityType.PROJECT_ISSUE.value,
    EntityType.OPENING_BALANCE.value,
})

# 内部对象级核对结论：相符 / 差异 / 待核 / 未覆盖 / 冲突 / 读取失败
EVIDENCE_MATCHED = "matched"
EVIDENCE_DIFFERENCE = "difference"
EVIDENCE_PENDING = "pending"
EVIDENCE_UNCOVERED = "uncovered"
EVIDENCE_CONFLICT = "conflict"
EVIDENCE_READ_FAILURE = "read_failure"


def _evidence_value(value):
    """对象级证据里的金额统一按两位小数字符串，缺失保留空值。"""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return _format_money(value)
    return value


def _source_ref_dicts(pairs) -> list:
    """把 (来源类型, 标识) 收成可回查来源引用；类型不在词汇表或标识为空即不生成。"""
    refs = []
    seen = set()
    for source_type, source_id in pairs:
        ref = SourceRef.of(source_type, source_id)
        if ref is None:
            continue
        marker = (ref.source_type, ref.source_id)
        if marker in seen:
            continue
        seen.add(marker)
        refs.append(ref.to_dict())
    return refs


def _gl_source_refs(ctx: "_Context", codes: tuple) -> list:
    """取总账指定科目余额背后的凭证来源（按来源类型与标识，可回查才生成）。"""
    pairs = []
    for move in ctx.ledger_moves:
        for line in ctx.lines_by_move.get(move.id, []):
            if ctx.account_codes.get(line.ledger_account_id) in codes:
                pairs.append((move.source_type, move.source_id))
                break
    return _source_ref_dicts(pairs)


def _partner_label(partner_type: Optional[str], partner_id) -> str:
    if not partner_type:
        return "未挂往来对象"
    label = PARTNER_TYPE_LABELS.get(partner_type, partner_type)
    if partner_id:
        return f"{label} #{partner_id}"
    return label


# ── 核对上下文 ──────────────────────────────────────────────


class _Context:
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
        # 单次核对的内部对象级结果：差异项之外，相等分支也要留下相符证明
        self.object_results: list = []
        self.purchase_return_amount_coverage:dict[int,str]={}
        self._customer_cache: dict = {}
        from finance_integration import get_existing_ledger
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

    def clear_object_results(self, section: str) -> None:
        """分项重算前清掉该分项上一轮的对象级结果，只保留最终采纳的一轮。"""
        self.object_results = [
            row for row in self.object_results if row.get("section") != section
        ]

    def customer(self, customer_id):
        if customer_id not in self._customer_cache:
            self._customer_cache[customer_id] = self.db.query(models.Customer).filter(
                models.Customer.id == customer_id,
                models.Customer.account_id == self.account_id,
            ).first()
        return self._customer_cache[customer_id]

    def record_object_result(
        self,
        *,
        section: str,
        category: str,
        source_document: Optional[dict],
        key_suffix: str = "",
        outcome: str,
        expected=None,
        actual=None,
        evidence_identity: str = "independent",
        source_refs: Optional[list] = None,
        reason: Optional[str] = None,
        scope: Optional[str] = None,
        balance_scope: Optional[str] = None,
    ) -> None:
        """记录一个对象的本次核对结果（身份 + 截止日与范围 + 结论与来源）。"""
        source_document = source_document or {}
        source_kind = source_document.get("kind")
        source_id = source_document.get("id")
        row = {
            "key": _object_key(section, category, source_kind, source_id, key_suffix),
            "account_id": self.account_id,
            "ledger_id": self.ledger_id,
            "section": section,
            "category": category,
            "source_kind": source_kind,
            "source_id": source_id,
            "key_suffix": key_suffix or "",
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "scope": scope,
            "outcome": outcome,
            "expected": _evidence_value(expected),
            "actual": _evidence_value(actual),
            "evidence_identity": evidence_identity,
            "source_refs": list(source_refs or []),
            "reason": reason,
        }
        if balance_scope is not None:
            row["balance_scope"] = balance_scope
        self.object_results.append(row)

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


# ── 销售、采购、退货 ──────────────────────────────────────────────


def _order_lines_view(items, products) -> list:
    lines = []
    for item in items:
        product = products.get(item.product_id)
        lines.append({
            "product_id": item.product_id,
            "product_name": product.name if product else None,
            "quantity": _fmt_qty(item.quantity_l1),
            "unit_price": _format_money(item.unit_price_l1),
            "total_price": _format_money(item.total_price_l1),
        })
    return lines


def _build_orders(ctx: _Context) -> dict:
    items = []
    skipped = []
    scanned = {
        "sale_orders": len(ctx.sale_orders),
        "purchase_orders": len(ctx.purchase_orders),
        "sale_returns": len(ctx.sale_returns),
        "purchase_returns": len(ctx.purchase_returns),
        "stock_moves": len(ctx.stock_moves),
    }
    has_ledger = ctx.ledger_id is not None

    def check_order(order, *, order_kind: str, order_label: str, route: str,
                    items_rows: list, sign: int, date_value):
        key = (order_kind, order.id)
        order_no = order.order_no
        if key in ctx.cascade_order_keys:
            skipped.append({
                "object": f"{order_label} {order_no}",
                "reason": "存在红字发票级联冲红，按红票明细分摊核对不在本次范围",
                "categories": [
                    "sale_quantity", "purchase_quantity", "order_voucher_amount",
                    "inbound_cost", "outbound_cost",
                ],
                "source_ids": [order.id],
            })
            return
        status = order.status or OrderStatus.COMPLETED
        active = status == OrderStatus.COMPLETED
        reverse_type = f"{order_kind}_reversal"
        doc = _order_doc(order, kind=order_kind, kind_label=order_label,
                         date_value=date_value,
                         lines=_order_lines_view(items_rows, ctx.products), route=route)
        entry = _handling(order_label, [
            {"label": f"查看{order_label} {order_no}", "route": route},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])

        expected_qty = defaultdict(lambda: _ZERO)
        for row in items_rows:
            product = ctx.products.get(row.product_id)
            if product is None:
                skipped.append({
                    "object": f"{order_label} {order_no} 商品 #{row.product_id}",
                    "reason": "商品档案缺失，跳过出入库数量核对",
                    "kind": SKIP_KIND_KEY_FACT_MISSING,
                    "categories": ["purchase_quantity" if sign > 0 else "sale_quantity"],
                    "source_ids": [order.id],
                })
                continue
            if not product.track_inventory_l3:
                skipped.append({
                    "object": f"{order_label} {order_no} 商品 {product.name}",
                    "reason": "非库存商品，无出入库流水可核",
                })
                continue
            expected_qty[row.product_id] += (to_decimal(row.quantity_l1) * sign) if active else _ZERO

        actual_qty = defaultdict(lambda: _ZERO)
        actual_moves_by_product = defaultdict(list)
        for move in ctx.stock_moves:
            is_base = (
                (move.source_type == order_kind and move.source_id == order.id)
                or (move.source_type == reverse_type and move.source_id == order.id
                    and move.cause_source_type is None)
            )
            if not is_base:
                continue
            actual_qty[move.product_id] += to_decimal(move.quantity_l1)
            actual_moves_by_product[move.product_id].append(move)

        product_ids = sorted(set(expected_qty) | set(actual_qty))
        for product_id in product_ids:
            product = ctx.products.get(product_id)
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            if expected == actual:
                continue
            higher_is_overstated = sign > 0
            moves = actual_moves_by_product.get(product_id, [])
            related = [
                {
                    "kind": RelatedDocumentKind.STOCK_MOVE,
                    "id": move.id,
                    "date": _iso_date(move.move_date_l1),
                    "quantity": _fmt_qty(move.quantity_l1),
                    "source_type": move.source_type,
                    "source_id": move.source_id,
                    "cause_source_type": move.cause_source_type,
                    "cause_source_id": move.cause_source_id,
                }
                for move in moves
            ]
            item = _difference_item(
                kind="qty",
                expected=expected,
                actual=actual,
                higher_is_overstated=higher_is_overstated,
                section=SECTION_ORDERS,
                category="purchase_quantity" if sign > 0 else "sale_quantity",
                category_label="采购入库数量" if sign > 0 else "销售出库数量",
                root_cause="order_quantity_mismatch",
                root_cause_label=(
                    "按采购原单明细与有效退货记录推导的净入库数量，与出入库流水不一致"
                    if sign > 0 else
                    "按销售原单明细与有效退货记录推导的净出库数量，与出入库流水不一致"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(date_value),
                source_document=doc,
                related_transactions=related,
                related_vouchers=ctx.voucher_views(ctx.effective_originals(order_kind, order.id)),
                basis=(
                    f"依据{order_label} {order_no} 明细逐行汇总应有数量"
                    f"（状态：{ORDER_STATUS_LABELS.get(status, status)}），"
                    "与来源指向该单的出入库流水逐商品比较；不跨单抵消"
                ),
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[
                    f"原单：{order_label} {order_no}（ID {order.id}）",
                    f"商品：{product.name if product else '#' + str(product_id)}",
                ],
            )
            if item is not None:
                items.append(item)

        # 单笔凭证金额：结算侧科目（销售看应收借方，采购看应付贷方）与源单价税合计
        if has_ledger:
            expected_amount = to_decimal(order.total_price_l1) if active else _ZERO
            expected_partner_type = None
            expected_partner_id = None
            if order_kind == EntityType.SALE_ORDER.value:
                side_label = "应收借方"
                code = ACCOUNTS_RECEIVABLE
                actual_value = ctx.effective_settlement(order_kind, order.id, code, "debit")
            else:
                # 付款方式决定结算侧科目与往来对象：个人垫付记 2241 其他应付款（往来对象为
                # 垫付人），公司付款记 2202 应付账款（往来对象为供应商）（#491 / BR-24）。
                if order.payment_method == PaymentMethod.PRIVATE_ADVANCE:
                    side_label = "其他应付款贷方"
                    code = OTHER_PAYABLES
                    expected_partner_type = ADVANCER_PARTNER_TYPE
                else:
                    side_label = "应付贷方"
                    code = ACCOUNTS_PAYABLE
                    expected_partner_type = EntityType.SUPPLIER.value
                    expected_partner_id = order.supplier_id
                actual_value = ctx.effective_settlement(order_kind, order.id, code, "credit")
            voucher_item = _difference_item(
                kind="money",
                expected=expected_amount,
                actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="order_voucher_amount",
                category_label="单据生效凭证金额",
                root_cause="order_voucher_amount_mismatch",
                root_cause_label=(
                    f"按{order_label}价税合计与状态推导的生效凭证金额，"
                    f"与按来源生效的分录（{side_label}）不一致"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(date_value),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(ctx.originals_by_source.get((order_kind, order.id), [])),
                basis=(
                    f"依据{order_label} {order_no} 价税合计 {_format_money(order.total_price_l1)} 元与状态"
                    f"（{ORDER_STATUS_LABELS.get(status, status)}）推导应生效金额，"
                    f"与该单已过账且未被冲红的分录（科目 {code} {side_label}）比较"
                ),
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)
            if expected_partner_type is not None:
                lines = ctx.effective_settlement_lines(order_kind, order.id, code, "credit")
                wrong_partner = [
                    line for line in lines
                    if line.partner_type != expected_partner_type
                    or (expected_partner_id is not None and line.partner_id != expected_partner_id)
                ]
                misplaced = sum((to_decimal(line.credit_l2) for line in wrong_partner), _ZERO)
                if wrong_partner:
                    outcome, reason = EVIDENCE_DIFFERENCE, "采购凭证的结算往来对象与原单不一致"
                elif (actual_value != expected_amount or
                      (active and expected_partner_type == EntityType.SUPPLIER.value
                       and expected_partner_id is None)):
                    outcome, reason = EVIDENCE_UNCOVERED, "有效金额或供应商依据不足以确认往来对象"
                else:
                    outcome, reason = EVIDENCE_MATCHED, "采购结算侧有效金额与往来对象均符合原单及状态"
                ctx.record_object_result(
                    section=SECTION_ORDERS, category="order_voucher_partner", source_document=doc,
                    outcome=outcome, expected=expected_amount,
                    actual=actual_value - misplaced if actual_value is not None else None,
                    source_refs=_source_ref_dicts([key, (expected_partner_type, expected_partner_id)]),
                    reason=reason, scope="逐单核对公司采购的供应商编号或个人垫付的往来类型及生效金额",
                )
                if wrong_partner:
                    expected_partner = _partner_label(expected_partner_type, expected_partner_id)
                    actual_partners = "、".join(sorted({
                        _partner_label(line.partner_type, line.partner_id)
                        for line in wrong_partner
                    }))
                    items.append(_independent_item(
                        section=SECTION_ORDERS,
                        category="order_voucher_partner",
                        category_label="单据生效凭证往来对象",
                        root_cause="order_voucher_partner_mismatch",
                        root_cause_label=(
                            f"按{order_label}原单及付款方式确定的结算往来对象，"
                            "与生效凭证分录挂的往来对象不一致"
                        ),
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(date_value),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=ctx.voucher_views(
                            ctx.effective_originals(order_kind, order.id)),
                        expected_value=expected_partner,
                        actual_value=actual_partners,
                        difference_amount=_format_money(misplaced),
                        direction=None,
                        basis=(
                            f"依据{order_label} {order_no} 付款方式"
                            f"（{ENUM_LABELS['payment_method'].get(order.payment_method, order.payment_method)}）"
                            f"推导结算往来对象为{expected_partner}，"
                            f"与该单已过账且未被冲红的分录（科目 {code} {side_label}）"
                            f"所挂往来对象比较：实际为{actual_partners}"
                        ),
                        handling_entry=entry,
                    ))

    for order in ctx.sale_orders:
        check_order(
            order, order_kind=EntityType.SALE_ORDER.value, order_label="销售单",
            route=f"/sales-customers?order_id={order.id}",
            items_rows=ctx.sale_items.get(order.id, []), sign=-1,
            date_value=order.sale_date_l1,
        )
    for order in ctx.purchase_orders:
        check_order(
            order, order_kind=EntityType.PURCHASE_ORDER.value, order_label="采购单",
            route=f"/supply-chain?order_id={order.id}",
            items_rows=ctx.purchase_items.get(order.id, []), sign=1,
            date_value=order.purchase_date_l1,
        )

    _check_sale_returns(ctx, items, skipped)
    _check_purchase_returns(ctx, items, skipped)

    return {
        "key": SECTION_ORDERS,
        "label": SECTION_LABELS[SECTION_ORDERS],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "coverage": {
            "scanned": scanned,
            "skipped": skipped,
            "checked_categories": (
                [
                    "purchase_quantity", "sale_quantity", "order_voucher_amount",
                    "order_voucher_partner", "sale_return_quantity",
                    "return_allocation_missing", "sale_return_cost",
                    "return_voucher_amount", "return_exceeds_order",
                    "return_exceeds_order_amount", "purchase_return_quantity",
                    "purchase_return_cost", "return_voucher_partner",
                ] if has_ledger else [
                    "purchase_quantity", "sale_quantity", "sale_return_quantity",
                    "return_allocation_missing", "sale_return_cost",
                    "purchase_return_quantity", "purchase_return_cost",
                ]
            ),
            "note": "从原单明细与有效退货记录推导应有净量与金额，再比出入库流水与按来源生效的分录。",
        },
    }


def _check_sale_returns(ctx: _Context, items: list, skipped: list) -> None:
    sale_reverse = f"{EntityType.SALE_ORDER.value}_reversal"
    sale_return_orders = {o.id: o for o in ctx.sale_orders}
    original_qty = defaultdict(lambda: _ZERO)
    original_amount = defaultdict(lambda: _ZERO)
    for order_id, rows in ctx.sale_items.items():
        for row in rows:
            original_qty[(order_id, row.product_id)] += to_decimal(row.quantity_l1)
            original_amount[(order_id, row.product_id)] += to_decimal(row.total_price_l1)

    returned_qty = defaultdict(lambda: _ZERO)
    returned_amount = defaultdict(lambda: _ZERO)
    for ret in ctx.sale_returns:
        if ret.status != "posted":
            skipped.append({"object": f"销售退货单 {ret.return_no}", "reason": "退货单未过账，不计入有效退货"})
            continue
        rows = ctx.sale_return_items.get(ret.id, [])
        allocations = {
            a.product_id: a for a in ctx.allocations_by_return.get((EntityType.SALE_RETURN.value, ret.id), [])
        }
        doc = _return_doc(
            ret, kind=EntityType.SALE_RETURN.value, kind_label="销售退货单",
            date_value=ret.return_date_l1,
            lines=[
                {
                    "product_id": row.product_id,
                    "product_name": ctx.products[row.product_id].name if row.product_id in ctx.products else None,
                    "quantity": _fmt_qty(row.quantity_l1),
                    "total_price": _format_money(row.total_price_l1),
                }
                for row in rows
            ],
            route="/sales-customers",
        )
        entry = _handling("销售退货单", [
            {"label": f"查看销售退货单 {ret.return_no}", "route": "/sales-customers"},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        expected_qty = defaultdict(lambda: _ZERO)
        for row in rows:
            expected_qty[row.product_id] += to_decimal(row.quantity_l1)
            returned_qty[(ret.original_order_id, row.product_id)] += to_decimal(row.quantity_l1)
            returned_amount[(ret.original_order_id, row.product_id)] += to_decimal(row.total_price_l1)

        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in ctx.stock_moves:
            if (move.source_type == sale_reverse
                    and move.cause_source_type == EntityType.SALE_RETURN.value
                    and move.cause_source_id == ret.id):
                actual_qty[move.product_id] += to_decimal(move.quantity_l1)
                actual_cost[move.product_id] += _move_abs_cost(move)

        for product_id in sorted(set(expected_qty) | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            product = ctx.products.get(product_id)
            item = _difference_item(
                kind="qty", expected=expected, actual=actual, higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="sale_return_quantity",
                category_label="销售退货入库数量",
                root_cause="sale_return_quantity_mismatch",
                root_cause_label="按销售退货单明细推导的退货入库数量，与出入库流水不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.SALE_RETURN.value, ret.id)),
                basis=f"依据销售退货单 {ret.return_no} 明细数量，与起因指向该退货单的入库流水比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if item is not None:
                items.append(item)

            allocation = allocations.get(product_id)
            if allocation is None:
                items.append(_independent_item(
                    section=SECTION_ORDERS,
                    category="return_allocation_missing",
                    category_label="退货分摊依据缺失",
                    root_cause="return_allocation_missing",
                    root_cause_label="退货单明细存在但未找到对应分摊记录，成本与累计退货无法独立核对",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    expected_value=None,
                    actual_value=None,
                    actual_display="未找到",
                    missing_actual=True,
                    difference_amount=None,
                    direction=None,
                    basis="退货分摊记录是退货成本与累计数量的独立依据",
                    handling_entry=entry,
                    key_suffix=f"product:{product_id}",
                    status=ITEM_PENDING,
                    notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
                ))
            else:
                expected_cost = to_decimal(allocation.current_cost)
                actual_cost_value = actual_cost[product_id] if product_id in actual_cost else _ZERO
                cost_item = _difference_item(
                    kind="money", expected=expected_cost, actual=actual_cost_value,
                    higher_is_overstated=True,
                    section=SECTION_ORDERS,
                    category="sale_return_cost",
                    category_label="销售退货成本",
                    root_cause="sale_return_cost_mismatch",
                    root_cause_label="按退货分摊记录推导的退货成本，与入库流水成本不一致",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    basis="依据退货分摊记录 current_cost，与起因指向该退货单的入库流水成本比较",
                    handling_entry=entry,
                    key_suffix=f"product:{product_id}",
                    notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
                )
                if cost_item is not None:
                    items.append(cost_item)

        # 退货单凭证金额（应收贷方）
        if ctx.ledger_id is not None:
            expected_amount = to_decimal(ret.total_with_tax_l1)
            actual_value = ctx.effective_settlement(
                EntityType.SALE_RETURN.value, ret.id, ACCOUNTS_RECEIVABLE, "credit")
            voucher_item = _difference_item(
                kind="money", expected=expected_amount,
                actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="return_voucher_amount",
                category_label="退货单生效凭证金额",
                root_cause="sale_return_voucher_mismatch",
                root_cause_label="按销售退货单价税合计推导的生效凭证金额，与应收贷方分录不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(ctx.originals_by_source.get(
                    (EntityType.SALE_RETURN.value, ret.id), [])),
                basis=f"依据销售退货单 {ret.return_no} 价税合计 {_format_money(expected_amount)} 元，与应收贷方分录比较",
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)
            effective=ctx.effective_originals(EntityType.SALE_RETURN.value,ret.id)
            source_order=sale_return_orders.get(ret.original_order_id)
            valid=(source_order is not None and source_order.account_id==ctx.account_id
                   and _iso_date(source_order.sale_date_l1)<=doc['date'] and len(effective)==1
                   and (ret.move_id is None or effective[0].id==ret.move_id))
            outcome=(EVIDENCE_DIFFERENCE if voucher_item is not None else
                     EVIDENCE_MATCHED if valid and actual_value==expected_amount else EVIDENCE_UNCOVERED)
            ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
                outcome=outcome,expected=expected_amount,actual=actual_value,source_refs=_source_ref_dicts([
                    (EntityType.SALE_RETURN.value,ret.id),(EntityType.SALE_ORDER.value,ret.original_order_id)]),
                reason='实际原销售退货单的金额和生效应收贷方逐笔核对；未证明原来源时不销案',
                scope='销售退货同账原单、实际退货单价税合计与其有效应收贷方凭证分别取数')

        # 累计退货不超过原单行：逐行累计，分批不互相抵消
        order = sale_return_orders.get(ret.original_order_id)
        if order is not None:
            for row in rows:
                key = (order.id, row.product_id)
                cum_qty = returned_qty[key]
                orig_qty = original_qty[key] if key in original_qty else _ZERO
                if cum_qty > orig_qty:
                    product = ctx.products.get(row.product_id)
                    items.append(_independent_item(
                        section=SECTION_ORDERS,
                        category="return_exceeds_order",
                        category_label="累计退货数量超过原单",
                        root_cause="return_exceeds_order_quantity",
                        root_cause_label="多批退货累计数量超过原销售单行数量",
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(ret.return_date_l1),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=[],
                        expected_value=_fmt_qty(orig_qty),
                        actual_value=_fmt_qty(cum_qty),
                        difference_amount=_fmt_qty(cum_qty - orig_qty),
                        direction=DIRECTION_OVERSTATED,
                        basis=f"依据销售单 {order.order_no} 原行数量与各批有效退货单累计比较",
                        handling_entry=entry,
                        key_suffix=f"product:{row.product_id}",
                        notes=[f"商品：{product.name if product else '#' + str(row.product_id)}"],
                    ))
                cum_amount = returned_amount[key]
                orig_amount = original_amount[key] if key in original_amount else _ZERO
                if cum_amount > orig_amount + MONEY_TOLERANCE:
                    product = ctx.products.get(row.product_id)
                    items.append(_independent_item(
                        section=SECTION_ORDERS,
                        category="return_exceeds_order_amount",
                        category_label="累计退货金额超过原单",
                        root_cause="return_exceeds_order_amount",
                        root_cause_label="多批退货累计不含税金额超过原销售单行金额",
                        ledger=ctx.ledger_view,
                        earliest_date=_iso_date(ret.return_date_l1),
                        source_document=doc,
                        related_transactions=[],
                        related_vouchers=[],
                        expected_value=_format_money(orig_amount),
                        actual_value=_format_money(cum_amount),
                        difference_amount=_format_money(cum_amount - orig_amount),
                        direction=DIRECTION_OVERSTATED,
                        basis=f"依据销售单 {order.order_no} 原行不含税金额与各批有效退货累计比较",
                        handling_entry=entry,
                        key_suffix=f"product:{row.product_id}",
                        notes=[f"商品：{product.name if product else '#' + str(row.product_id)}"],
                    ))


def _purchase_return_expected_scope(ctx: _Context, ret, order_map: dict):
    """Independent expected liability scope from the linked external order, not its GL amount."""
    order=order_map.get(ret.original_order_id)
    order_day=_iso_date(order.purchase_date_l1) if order is not None else None
    ret_day=_iso_date(ret.return_date_l1)
    if (order is None or order.account_id!=ctx.account_id or order_day is None
            or ret_day is None or order_day>ret_day):
        return None,None
    if order.payment_method==PaymentMethod.COMPANY:
        return ACCOUNTS_PAYABLE,order
    if order.payment_method==PaymentMethod.PRIVATE_ADVANCE:
        return OTHER_PAYABLES,order
    return None,order


def _purchase_return_voucher_check(ctx: _Context, ret, allocations, order_map, doc, entry, items, skipped):
    """Return source identity is shared; independent return facts and actual GL are compared separately."""
    code,order=_purchase_return_expected_scope(ctx,ret,order_map)
    expected=to_decimal(ret.total_with_tax_l1)
    key=(EntityType.PURCHASE_RETURN.value,ret.id)
    sources=[key,(EntityType.PURCHASE_ORDER.value,ret.original_order_id)]
    moves=ctx.effective_originals(*key)
    original_moves=ctx.originals_by_source.get(key,[])
    related=ctx.voucher_views(original_moves)
    basis_scope='按实际退货日的同账原采购确认责任科目与往来；退货单价税合计及本次分摊，与生效分录分别取数，不按不同原单或科目总额相抵'
    authority=None
    reason=None
    if order is not None and code is not None:
        from services.purchase_return_source import resolve_original_purchase_accounts
        try:
            authority=resolve_original_purchase_accounts(ctx.db,ctx.account_id,order.id,
                as_of=date.fromisoformat(_iso_date(ret.return_date_l1)))[:3]
            if authority[0]!=code:
                reason='原采购已过账责任科目与原业务付款方式不一致'
                authority=None
        except BusinessError as exc:
            if exc.code!=ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
                raise
            reason=exc.data.get('details','原采购权威账务来源未核实')
    else:
        reason='缺少明确同账原采购及实际付款方式，不能用2202或2241默认填补'

    # Existing independent document value is compared to the proper liability
    # side, even when the originating voucher cannot be fully verified. Such a
    # numerical equality is never a positive historical clearance result.
    if code is not None:
        actual=ctx.effective_settlement(*key,code,'debit')
    elif original_moves:
        # An unknown payable type cannot be declared matched by adding both
        # possible accounts; if even their actual sum differs, keep that known
        # amount difference visible, otherwise mark only uncovered.
        actual=(ctx.effective_settlement(*key,ACCOUNTS_PAYABLE,'debit') or _ZERO)+(ctx.effective_settlement(*key,OTHER_PAYABLES,'debit') or _ZERO)
    else:
        actual=None
    common=dict(section=SECTION_ORDERS,category='return_voucher_amount',category_label='退货单生效凭证金额',
        root_cause='purchase_return_voucher_mismatch',root_cause_label='采购退货事实与原责任科目的生效分录不一致',
        ledger=ctx.ledger_view,earliest_date=doc['date'],source_document=doc,related_transactions=[],
        related_vouchers=related,handling_entry=entry)
    item=_difference_item(kind='money',expected=expected,actual=actual,higher_is_overstated=True,
        basis=f"退货单 {ret.return_no} 价税合计 {_format_money(expected)} 元，与{'科目'+code if code else '两种候选责任科目的已知借方合计（未确定归属）'}比较",**common)
    if item is not None:items.append(item)
    conflict=item is not None
    other_amount=None
    if code is not None:
        other=OTHER_PAYABLES if code==ACCOUNTS_PAYABLE else ACCOUNTS_PAYABLE
        other_lines=ctx.effective_settlement_lines(*key,other,'debit')
        other_amount=sum((abs(to_decimal(line.debit_l2)) for line in other_lines),_ZERO) if moves else None
        if other_amount:
            conflict=True
            items.append(_independent_item(**common,key_suffix='unexpected_liability',
                expected_value='0.00',actual_value=_format_money(other_amount),difference_amount=_format_money(other_amount),
                direction=None,basis=f"原责任科目为{code}，另有不应出现的{other}退货借方；不同科目不可相抵。"))
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='unexpected_liability',outcome=(EVIDENCE_DIFFERENCE if other_amount else
            EVIDENCE_MATCHED if authority is not None and other_amount==_ZERO else EVIDENCE_UNCOVERED),
        expected=_ZERO if code is not None else None,actual=other_amount,
        source_refs=_source_ref_dicts(sources),reason='只核实际原责任之外的借方，不借另一科目抵消',scope=basis_scope+'；非原责任科目应为零')

    # The immutable allocation rows are independent of the observed stock/GL
    # entries. Their gross total must agree with the return's own L1 amount;
    # this does not certify the allocator's original arithmetic.
    allocation_complete=bool(allocations) and all(a.order_id==ret.original_order_id
        and a.order_type==EntityType.PURCHASE_ORDER.value and _iso_date(a.return_date)==doc['date'] for a in allocations)
    gross=None
    allocated=None
    if allocation_complete:
        gross=sum((to_decimal(a.current_cost)+to_decimal(a.current_tax) for a in allocations),_ZERO)
        allocated=_difference_item(kind='money',expected=expected,actual=gross,higher_is_overstated=True,
            key_suffix='allocation_gross',basis='退货单价税合计对本次有效独立分摊 current_cost + current_tax；不使用执行凭证金额作为应有数。',**common)
        if allocated is not None:
            items.append(allocated);conflict=True
    else:
        reason=reason or '退货单缺少完整同原单、同实际日期的分摊事实'
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='allocation_gross',outcome=(EVIDENCE_DIFFERENCE if allocated is not None else
            EVIDENCE_MATCHED if gross==expected else EVIDENCE_UNCOVERED),expected=expected,actual=gross,
        source_refs=_source_ref_dicts(sources),reason='只比较明确本次分摊与退货单真实合计，不使用执行凭证金额',scope=basis_scope+'；分摊价税合计')
    link_conflict=False
    if len(moves)!=1 or (ret.move_id is not None and moves and moves[0].id!=ret.move_id):
        if ret.move_id is not None and moves and (len(moves)!=1 or moves[0].id!=ret.move_id):
            conflict=True;link_conflict=True
            items.append(_independent_item(**common,key_suffix='voucher_source_link',
                expected_value=f'原退货单凭证 #{ret.move_id}',actual_value='、'.join(f'凭证 #{m.id}' for m in moves),
                difference_amount=None,direction=None,basis='退货单明确凭证ID必须对应同一退货来源，不以相等金额替换原凭证。'))
        reason=reason or '退货单缺少唯一、有效且明确关联的实际凭证依据'
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        key_suffix='voucher_source_link',outcome=(EVIDENCE_DIFFERENCE if link_conflict else
            EVIDENCE_MATCHED if ret.move_id is not None and len(moves)==1 and moves[0].id==ret.move_id else EVIDENCE_UNCOVERED),
        expected=f'凭证 #{ret.move_id}' if ret.move_id is not None else None,
        actual='、'.join(f'凭证 #{move.id}' for move in moves) if moves else None,
        source_refs=_source_ref_dicts(sources),reason='明确原凭证ID与真实生效来源相符才核清',scope=basis_scope+'；明确原凭证引用')

    # Distinguish an amount/role proof from a counterparty-identity proof.
    # Older legitimate advances may only carry a text name/partner type;
    # absence of a stable ID is uncovered, not an invented conflict or a new
    # mandatory approval requirement for a numerically verified return.
    partner_reason=None
    partner_conflict=False
    expected_party=actual_party=None
    supplier_conflict=order is not None and order.supplier_id is not None and ret.supplier_id!=order.supplier_id
    if supplier_conflict:
        partner_conflict=True
        items.append(_independent_item(section=SECTION_ORDERS,category='return_voucher_partner',
            category_label='采购退货原往来对象',root_cause='purchase_return_original_supplier_mismatch',
            root_cause_label='退货单明确供应商与其原采购单不一致',ledger=ctx.ledger_view,earliest_date=doc['date'],
            source_document=doc,related_transactions=[],related_vouchers=related,
            expected_value=_partner_label(EntityType.SUPPLIER.value,order.supplier_id),actual_value=_partner_label(EntityType.SUPPLIER.value,ret.supplier_id),
            difference_amount=None,direction=None,basis='按实际同账原采购的供应商ID核对退货单，不按名称相近或金额相等替换。',handling_entry=entry,
            key_suffix='original_supplier'))
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_partner',source_document=doc,
        key_suffix='original_supplier',outcome=(EVIDENCE_DIFFERENCE if supplier_conflict else
            EVIDENCE_MATCHED if order is not None and order.supplier_id is not None and ret.supplier_id==order.supplier_id else EVIDENCE_UNCOVERED),
        expected=_partner_label(EntityType.SUPPLIER.value,order.supplier_id) if order is not None and order.supplier_id is not None else None,
        actual=_partner_label(EntityType.SUPPLIER.value,ret.supplier_id) if ret.supplier_id is not None else None,
        source_refs=_source_ref_dicts(sources),reason='明确原采购供应商编号与实际退货单记录相符才核清',
        scope=basis_scope+'；原采购单供应商')
    if authority is not None:
        _,partner_id,partner_type=authority
        party=(partner_type,partner_id)
        lines=ctx.effective_settlement_lines(*key,code,'debit')
        wrong=[line for line in lines if line.partner_type!=partner_type or
                   (partner_id not in (None,0) and line.partner_id!=partner_id)]
        misplaced=sum((abs(to_decimal(line.debit_l2)) for line in wrong),_ZERO)
        expected_party=_partner_label(*party)
        actual_party='、'.join(sorted({_partner_label(line.partner_type,line.partner_id) for line in lines})) if lines else None
        if wrong:
            partner_conflict=True
            items.append(_independent_item(section=SECTION_ORDERS,category='return_voucher_partner',
                category_label='采购退货原往来对象',root_cause='purchase_return_voucher_partner_mismatch',
                root_cause_label='实际退货责任往来不是原采购凭证的明确往来',
                ledger=ctx.ledger_view,earliest_date=doc['date'],source_document=doc,related_transactions=[],related_vouchers=related,
                expected_value=expected_party,actual_value=actual_party,
                difference_amount=_format_money(misplaced),direction=None,basis='采用退货实际日同账原凭证的真实责任科目与往来对象，逐行与退货生效分录比较。',
                handling_entry=entry))
        if partner_id not in (None,0):
            sources.append(party)
        else:
            partner_reason='原采购责任往来仅有类型、无真实对象编号；不能凭名称作权威核清'
        if not lines or actual!=expected:
            partner_reason=partner_reason or '实际责任科目金额或分录未全部相符，不代替往来核对'
    else:
        partner_reason='实际退货日的原采购责任往来未核实'
    if reason and not conflict:
        skipped.append({'object':f'采购退货单 {ret.return_no} 生效凭证来源','reason':reason,
            # Raw scope absent is essential. An otherwise proven amount with
            # a legacy provenance gap does not become a new amount mismatch.
            **({'kind':SKIP_KIND_KEY_FACT_MISSING} if code is None else {}),
            'categories':['return_voucher_amount'],'source_ids':[ret.id]})
    if partner_reason and not partner_conflict:
        skipped.append({'object':f'采购退货单 {ret.return_no} 往来身份','reason':partner_reason,
                        'categories':['return_voucher_partner'],'source_ids':[ret.id]})
    outcome=EVIDENCE_DIFFERENCE if conflict else (EVIDENCE_MATCHED if reason is None and actual==expected else EVIDENCE_UNCOVERED)
    ctx.purchase_return_amount_coverage[ret.id]=outcome
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_amount',source_document=doc,
        outcome=outcome,expected=expected,actual=actual,source_refs=_source_ref_dicts(sources),
        reason='同原单责任科目、退货金额及有效凭证依据相符' if outcome==EVIDENCE_MATCHED else (reason or '退货账务金额、科目或原件未全部相符'),
        scope=basis_scope)
    partner_outcome=EVIDENCE_DIFFERENCE if partner_conflict else (EVIDENCE_MATCHED if partner_reason is None and outcome==EVIDENCE_MATCHED else EVIDENCE_UNCOVERED)
    ctx.record_object_result(section=SECTION_ORDERS,category='return_voucher_partner',source_document=doc,
        outcome=partner_outcome,expected=expected_party,actual=actual_party,source_refs=_source_ref_dicts(sources),
        reason='同原单真实往来与实际退货分录一致' if partner_outcome==EVIDENCE_MATCHED else (partner_reason or '原退货往来或金额依据存在差异'),
        scope=basis_scope)


def _check_purchase_returns(ctx: _Context, items: list, skipped: list) -> None:
    purchase_reverse = f"{EntityType.PURCHASE_ORDER.value}_reversal"
    original_qty = defaultdict(lambda: _ZERO)
    for order_id, rows in ctx.purchase_items.items():
        for row in rows:
            original_qty[(order_id, row.product_id)] += to_decimal(row.quantity_l1)
    returned_qty = defaultdict(lambda: _ZERO)
    order_map={order.id:order for order in ctx.purchase_orders}
    for ret in ctx.purchase_returns:
        if ret.status != "posted":
            skipped.append({"object": f"采购退货单 {ret.return_no}", "reason": "退货单未过账，不计入有效退货"})
            continue
        allocations = ctx.allocations_by_return.get((EntityType.PURCHASE_RETURN.value, ret.id), [])
        doc = _return_doc(
            ret, kind=EntityType.PURCHASE_RETURN.value, kind_label="采购退货单",
            date_value=ret.return_date_l1,
            lines=[
                {
                    "product_id": a.product_id,
                    "product_name": ctx.products[a.product_id].name if a.product_id in ctx.products else None,
                    "quantity": _fmt_qty(a.quantity),
                    "total_price": _format_money(a.current_cost),
                }
                for a in allocations
            ],
            route="/supply-chain",
        )
        entry = _handling("采购退货单", [
            {"label": f"查看采购退货单 {ret.return_no}", "route": "/supply-chain"},
            {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        expected_qty = defaultdict(lambda: _ZERO)
        expected_cost = defaultdict(lambda: _ZERO)
        for allocation in allocations:
            expected_qty[allocation.product_id] -= to_decimal(allocation.quantity)
            expected_cost[allocation.product_id] += to_decimal(allocation.current_cost)
            returned_qty[(ret.original_order_id, allocation.product_id)] += to_decimal(allocation.quantity)

        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in ctx.stock_moves:
            if (move.source_type == purchase_reverse
                    and move.cause_source_type == EntityType.PURCHASE_RETURN.value
                    and move.cause_source_id == ret.id):
                actual_qty[move.product_id] += to_decimal(move.quantity_l1)
                actual_cost[move.product_id] += _move_abs_cost(move)

        for product_id in sorted(set(expected_qty) | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            product = ctx.products.get(product_id)
            item = _difference_item(
                kind="qty", expected=expected, actual=actual, higher_is_overstated=False,
                section=SECTION_ORDERS,
                category="purchase_return_quantity",
                category_label="采购退货出库数量",
                root_cause="purchase_return_quantity_mismatch",
                root_cause_label="按采购退货分摊数量推导的退货出库数量，与出入库流水不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.PURCHASE_RETURN.value, ret.id)),
                basis=f"依据采购退货单 {ret.return_no} 分摊数量，与起因指向该退货单的出库流水比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if item is not None:
                items.append(item)

            cost_item = _difference_item(
                kind="money",
                expected=expected_cost[product_id] if product_id in expected_cost else _ZERO,
                actual=actual_cost[product_id] if product_id in actual_cost else _ZERO,
                higher_is_overstated=True,
                section=SECTION_ORDERS,
                category="purchase_return_cost",
                category_label="采购退货成本",
                root_cause="purchase_return_cost_mismatch",
                root_cause_label="按退货分摊记录推导的退货成本，与出库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(ret.return_date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                basis="依据采购退货分摊记录 current_cost，与起因指向该退货单的出库流水成本比较",
                handling_entry=entry,
                key_suffix=f"product:{product_id}",
                notes=[f"商品：{product.name if product else '#' + str(product_id)}"],
            )
            if cost_item is not None:
                items.append(cost_item)

        if ctx.ledger_id is not None:
            _purchase_return_voucher_check(ctx,ret,allocations,order_map,doc,entry,items,skipped)

        for allocation in allocations:
            key = (ret.original_order_id, allocation.product_id)
            cum_qty = returned_qty[key]
            orig_qty = original_qty[key] if key in original_qty else _ZERO
            if cum_qty > orig_qty:
                product = ctx.products.get(allocation.product_id)
                items.append(_independent_item(
                    section=SECTION_ORDERS,
                    category="return_exceeds_order",
                    category_label="累计退货数量超过原单",
                    root_cause="return_exceeds_order_quantity",
                    root_cause_label="多批退货累计数量超过原采购单行数量",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(ret.return_date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=[],
                    expected_value=_fmt_qty(orig_qty),
                    actual_value=_fmt_qty(cum_qty),
                    difference_amount=_fmt_qty(cum_qty - orig_qty),
                    direction=DIRECTION_OVERSTATED,
                    basis=f"依据采购单原行数量与各批有效退货单累计比较",
                    handling_entry=entry,
                    key_suffix=f"product:{allocation.product_id}",
                    notes=[f"商品：{product.name if product else '#' + str(allocation.product_id)}"],
                ))


# ── 库存成本 ──────────────────────────────────────────────


def _expected_inbound_cost(order, item, order_items):
    """按采购单声明的进项抵扣状态给出唯一应计入存货的成本（#489）。

    返回 (expected, pending_reason, basis)：
    - 进项已抵扣：不含税金额；
    - 进项未抵扣：含税金额，缺含税资料时 expected=None 并给出待核原因；
    - 抵扣状态未登记：expected=None，明示待核，不拿实际值反选预期。
    """
    net = to_decimal(item.total_price_l1)
    gross = None
    if item.amount_with_tax_l1 is not None:
        gross = to_decimal(item.amount_with_tax_l1)
    elif len(order_items) == 1:
        gross = to_decimal(order.total_price_l1)
    if order.input_tax_deducted_l1 is True:
        return net, None, "进项已抵扣，按不含税成本"
    if order.input_tax_deducted_l1 is False:
        if gross is None:
            return (
                None,
                "进项未抵扣但缺少含税金额资料，无法确定应有入库成本",
                "进项未抵扣，按含税成本",
            )
        return gross, None, "进项未抵扣，按含税成本"
    return None, "进项抵扣状态未登记，无法确定按不含税还是含税成本", "进项抵扣状态未登记"


def _build_inventory(ctx: _Context, orders_section: dict) -> dict:
    items = []
    skipped = []
    notes = []
    rounding_notes = []
    # reconcile 可能在纳入未分摊期初后重算本分项，只保留最终一轮对象级结果
    ctx.clear_object_results(SECTION_INVENTORY)

    active_ob_ids = {ob.id for ob in ctx.opening_balances}
    opening_by_product = defaultdict(lambda: _ZERO)
    opening_qty_by_product = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        if move.source_type == EntityType.PRODUCT_OPENING.value:
            opening_by_product[move.product_id] += _signed_move_value(move)
            opening_qty_by_product[move.product_id] += to_decimal(move.quantity_l1)

    # 有效入库金额（按采购原单明细独立推导）
    inbound_expected = defaultdict(lambda: _ZERO)
    inbound_actual = defaultdict(lambda: _ZERO)
    purchase_reverse = f"{EntityType.PURCHASE_ORDER.value}_reversal"
    purchase_base_moves = defaultdict(lambda: defaultdict(list))
    for move in ctx.stock_moves:
        is_base = (
            (move.source_type == EntityType.PURCHASE_ORDER.value)
            or (move.source_type == purchase_reverse and move.cause_source_type is None)
        )
        if is_base:
            purchase_base_moves[move.source_id][move.product_id].append(move)

    pending_inbound_products = set()
    for order in ctx.purchase_orders:
        key = (EntityType.PURCHASE_ORDER.value, order.id)
        if key in ctx.cascade_order_keys:
            continue
        if order.status != OrderStatus.COMPLETED:
            continue
        order_items = ctx.purchase_items.get(order.id, [])
        for row in order_items:
            product = ctx.products.get(row.product_id)
            if product is None or not product.track_inventory_l3:
                continue
            actual_cost = sum(
                (_signed_move_value(m) for m in purchase_base_moves[order.id][row.product_id]),
                _ZERO,
            )
            inbound_actual[row.product_id] += actual_cost
            expected_cost, pending_reason, basis_note = _expected_inbound_cost(
                order, row, order_items)
            doc = _order_doc(
                order, kind=EntityType.PURCHASE_ORDER.value, kind_label="采购单",
                date_value=order.purchase_date_l1,
                lines=_order_lines_view(order_items, ctx.products),
                route=f"/supply-chain?order_id={order.id}",
            )
            entry = _handling("采购单", [
                {"label": f"查看采购单 {order.order_no}", "route": f"/supply-chain?order_id={order.id}"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            related_transactions = [
                {
                    "kind": RelatedDocumentKind.STOCK_MOVE, "id": m.id,
                    "date": _iso_date(m.move_date_l1),
                    "quantity": _fmt_qty(m.quantity_l1),
                    "total_cost": _format_money(m.total_cost_l2),
                    "source_type": m.source_type, "source_id": m.source_id,
                }
                for m in purchase_base_moves[order.id][row.product_id]
            ]
            related_vouchers = ctx.voucher_views(
                ctx.effective_originals(EntityType.PURCHASE_ORDER.value, order.id))
            if expected_cost is None:
                # 关键事实不足时明示待核，不用实际成本反选预期（#489）
                pending_inbound_products.add(row.product_id)
                items.append(_independent_item(
                    section=SECTION_INVENTORY,
                    category="inbound_cost",
                    category_label="采购入库成本",
                    root_cause="inbound_cost_pending_review",
                    root_cause_label="采购单缺少确定入库成本口径的关键事实，入库成本待核",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(order.purchase_date_l1),
                    source_document=doc,
                    related_transactions=related_transactions,
                    related_vouchers=related_vouchers,
                    expected_value=None,
                    actual_value=_format_money(actual_cost),
                    difference_amount=None,
                    direction=None,
                    basis=f"{basis_note}：{pending_reason}；依据采购单 {order.order_no} 明细",
                    handling_entry=entry,
                    key_suffix=f"product:{row.product_id}",
                    status=ITEM_PENDING,
                    notes=[f"商品：{product.name}", pending_reason],
                ))
                continue
            inbound_expected[row.product_id] += expected_cost
            cost_item = _difference_item(
                kind="money", expected=expected_cost, actual=actual_cost,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="inbound_cost",
                category_label="采购入库成本",
                root_cause="inbound_cost_mismatch",
                root_cause_label="按采购原单明细推导的入库成本，与入库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(order.purchase_date_l1),
                source_document=doc,
                related_transactions=related_transactions,
                related_vouchers=related_vouchers,
                basis=f"{basis_note}；依据采购单 {order.order_no} 明细，与入库流水成本比较",
                handling_entry=entry,
                key_suffix=f"product:{row.product_id}",
                notes=[f"商品：{product.name}"],
            )
            if cost_item is not None:
                items.append(cost_item)

    # 成本调整（补票价税分离等纯价值流水，带符号）
    adjustments_by_product = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        if move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
            adjustments_by_product[move.product_id] += to_decimal(move.total_cost_l2)

    # 退货成本（按分摊记录）
    sale_return_expected = defaultdict(lambda: _ZERO)
    for ret in ctx.sale_returns:
        if ret.status != "posted":
            continue
        for allocation in ctx.allocations_by_return.get((EntityType.SALE_RETURN.value, ret.id), []):
            sale_return_expected[allocation.product_id] += to_decimal(allocation.current_cost)
    purchase_return_expected = defaultdict(lambda: _ZERO)
    for ret in ctx.purchase_returns:
        if ret.status != "posted":
            continue
        for allocation in ctx.allocations_by_return.get((EntityType.PURCHASE_RETURN.value, ret.id), []):
            purchase_return_expected[allocation.product_id] += to_decimal(allocation.current_cost)

    # 已结转成本（销售出库按锁定成本核对；最后一批按剩余可结转成本，保留舍入依据）
    sale_reverse = f"{EntityType.SALE_ORDER.value}_reversal"
    sale_return_reverse = {
        (m.cause_source_type, m.cause_source_id)
        for m in ctx.stock_moves
        if m.source_type == sale_reverse and m.cause_source_type is not None
    }
    purchase_return_reverse = {
        (m.cause_source_type, m.cause_source_id)
        for m in ctx.stock_moves
        if m.source_type == purchase_reverse and m.cause_source_type is not None
    }
    outbound_cost_actual = defaultdict(lambda: _ZERO)
    other_recorded = defaultdict(lambda: _ZERO)
    for move in ctx.stock_moves:
        product_id = move.product_id
        if move.source_type == EntityType.PRODUCT_OPENING.value:
            continue
        if move.source_type == EntityType.PURCHASE_ORDER.value:
            continue
        if move.source_type == purchase_reverse and move.cause_source_type is None:
            continue
        if move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
            continue
        if (move.source_type == sale_reverse
                and move.cause_source_type == EntityType.SALE_RETURN.value):
            continue
        if (move.source_type == purchase_reverse
                and move.cause_source_type == EntityType.PURCHASE_RETURN.value):
            continue
        if move.source_type == EntityType.SALE_ORDER.value:
            outbound_cost_actual[product_id] += _move_abs_cost(move)
            other_recorded[product_id] += _signed_move_value(move)
            continue
        other_recorded[product_id] += _signed_move_value(move)

    # 按销售单逐行核对已结转成本（锁定成本）
    for order in ctx.sale_orders:
        if order.status != OrderStatus.COMPLETED:
            continue
        key = (EntityType.SALE_ORDER.value, order.id)
        if key in ctx.cascade_order_keys:
            continue
        order_items = ctx.sale_items.get(order.id, [])
        for row in order_items:
            product = ctx.products.get(row.product_id)
            if product is None or not product.track_inventory_l3:
                continue
            expected_cost = line_amount_from(to_decimal(row.quantity_l1), to_decimal(row.unit_cost_l2))
            # 生效出库链净影响：正向出库与明细更新/恢复产生的冲红（起因单据为空）配对抵消；
            # 正常退货与红票级联冲红的起因单据非空、按各自来源核对，不混入本单出库成本（#490）。
            moves = [
                m for m in ctx.stock_moves
                if m.source_id == order.id and m.product_id == row.product_id
                and (
                    m.source_type == EntityType.SALE_ORDER.value
                    or (m.source_type == sale_reverse and m.cause_source_type is None)
                )
            ]
            actual_cost = -sum((_signed_move_value(m) for m in moves), _ZERO)
            if abs(actual_cost - expected_cost) <= MONEY_TOLERANCE:
                continue
            # 最后一批出清：按剩余可结转成本处理，保留舍入依据
            running_qty = opening_qty_by_product[row.product_id]
            running_value = opening_by_product[row.product_id] + inbound_actual[row.product_id] \
                + adjustments_by_product[row.product_id]
            residual_cleared = False
            move_ids = {m.id for m in moves}
            for move in ctx.stock_moves:
                if move.product_id != row.product_id:
                    continue
                if move.source_type == EntityType.PRODUCT_OPENING.value:
                    continue
                if move.source_type == EntityType.PURCHASE_ORDER.value:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                elif move.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value:
                    running_value += to_decimal(move.total_cost_l2)
                elif move.source_type == purchase_reverse and move.cause_source_type is None:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                elif move.id in move_ids:
                    before_value = running_value
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
                    if (to_decimal(move.quantity_l1) < 0 and running_qty == 0
                            and abs(_move_abs_cost(move) - before_value) <= MONEY_TOLERANCE):
                        residual_cleared = True
                        rounding_notes.append({
                            "product_id": row.product_id,
                            "product_name": product.name,
                            "sale_order_id": order.id,
                            "sale_order_no": order.order_no,
                            "locked_cost": _format_money(expected_cost),
                            "cleared_cost": _format_money(actual_cost),
                            "residual": _format_money(actual_cost - expected_cost),
                            "basis": "最后一笔出库按剩余可结转成本结转，差额为移动加权平均舍入尾差",
                        })
                    break
                else:
                    running_qty += to_decimal(move.quantity_l1)
                    running_value += _signed_move_value(move)
            if residual_cleared:
                continue
            doc = _order_doc(
                order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
                date_value=order.sale_date_l1,
                lines=_order_lines_view(order_items, ctx.products),
                route=f"/sales-customers?order_id={order.id}",
            )
            entry = _handling("销售单", [
                {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            cost_item = _difference_item(
                kind="money", expected=expected_cost, actual=actual_cost,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="outbound_cost",
                category_label="销售出库结转成本",
                root_cause="outbound_cost_mismatch",
                root_cause_label="按销售单锁定单位成本推导的结转成本，与出库流水成本不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(order.sale_date_l1),
                source_document=doc,
                related_transactions=[
                    {
                        "kind": RelatedDocumentKind.STOCK_MOVE, "id": m.id,
                        "date": _iso_date(m.move_date_l1),
                        "quantity": _fmt_qty(m.quantity_l1),
                        "total_cost": _format_money(m.total_cost_l2),
                    }
                    for m in moves
                ],
                related_vouchers=ctx.voucher_views(
                    ctx.effective_originals(EntityType.SALE_ORDER.value, order.id)),
                basis=(
                    f"依据销售单 {order.order_no} 明细锁定单位成本 {row.unit_cost_l2} × 数量 "
                    f"{row.quantity_l1} 推导应结转成本，与出库流水成本比较"
                ),
                handling_entry=entry,
                key_suffix=f"product:{row.product_id}",
                notes=[f"商品：{product.name}"],
            )
            if cost_item is not None:
                items.append(cost_item)

    # 逐商品重算剩余价值：期初 + 有效入库 + 成本调整 + 销售退货 - 采购退货 + 其他流水
    product_ids = set()
    for move in ctx.stock_moves:
        product = ctx.products.get(move.product_id)
        if product is not None and product.track_inventory_l3:
            product_ids.add(move.product_id)
    for product in ctx.products.values():
        if product.track_inventory_l3 and ctx.inventory_snapshot is not None \
                and product.id in ctx.inventory_snapshot:
            product_ids.add(product.id)

    expected_remaining = {}
    for product_id in sorted(product_ids):
        product = ctx.products.get(product_id)
        if product_id in pending_inbound_products:
            items.append(_independent_item(
                section=SECTION_INVENTORY,
                category="inventory_cache_value",
                category_label="库存明细剩余价值",
                root_cause="inventory_cache_pending_review",
                root_cause_label="存在入库成本待核的采购单，库存剩余价值无法确定",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_product_doc(product) if product else {
                    "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                    "id": product_id, "no": f"#{product_id}", "found": False,
                    "name": None, "route": "/inventory-goods?tab=inventory",
                    "route_label": f"商品 #{product_id}", "lines": [],
                },
                related_transactions=[],
                related_vouchers=[],
                expected_value=None,
                actual_value=None,
                actual_display="待核",
                difference_amount=None,
                direction=None,
                basis="该商品存在入库成本待核的采购单（抵扣状态未登记或缺含税金额资料），"
                      "不按实际数反推应有剩余价值",
                handling_entry=_handling("库存明细", [
                    {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
                status=ITEM_PENDING,
                notes=["入库成本待核"],
            ))
            continue
        expected_value = (
            opening_by_product[product_id]
            + inbound_expected[product_id]
            + adjustments_by_product[product_id]
            + sale_return_expected[product_id]
            - purchase_return_expected[product_id]
            + other_recorded[product_id]
        )
        expected_remaining[product_id] = expected_value
        product = ctx.products.get(product_id)
        breakdown = (
            f"期初 {_format_money(opening_by_product[product_id])} + 采购入库 "
            f"{_format_money(inbound_expected[product_id])} + 成本调整 "
            f"{_format_money(adjustments_by_product[product_id])} + 销售退货 "
            f"{_format_money(sale_return_expected[product_id])} - 采购退货 "
            f"{_format_money(purchase_return_expected[product_id])} + 其他流水 "
            f"{_format_money(other_recorded[product_id])} = 应有剩余 {_format_money(expected_value)}"
        )
        if ctx.inventory_snapshot is None:
            continue
        cache_row = ctx.inventory_snapshot.get(product_id)
        if cache_row is None:
            if expected_value == 0:
                continue
            cache_item = _difference_item(
                kind="money", expected=expected_value, actual=None,
                higher_is_overstated=True,
                section=SECTION_INVENTORY,
                category="inventory_cache_value",
                category_label="库存明细剩余价值",
                root_cause="inventory_cache_missing",
                root_cause_label="按独立依据重算的库存剩余价值不为零，但未找到库存明细记录",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_product_doc(product) if product else {
                    "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                    "id": product_id, "no": f"#{product_id}", "found": False,
                    "name": None, "route": "/inventory-goods?tab=inventory",
                    "route_label": f"商品 #{product_id}", "lines": [],
                },
                related_transactions=[],
                related_vouchers=[],
                basis=breakdown,
                handling_entry=_handling("库存明细", [
                    {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
            )
            if cache_item is not None:
                items.append(cache_item)
            continue
        actual_value = to_decimal(cache_row.get("total_value"))
        cache_item = _difference_item(
            kind="money", expected=expected_value, actual=actual_value,
            higher_is_overstated=True,
            section=SECTION_INVENTORY,
            category="inventory_cache_value",
            category_label="库存明细剩余价值",
            root_cause="inventory_cache_value_mismatch",
            root_cause_label="按期初、有效入库、成本调整与已结转成本重算的剩余价值，与库存明细不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_product_doc(product) if product else {
                "kind": EntityType.PRODUCT.value, "kind_label": "商品",
                "id": product_id, "no": f"#{product_id}", "found": False,
                "name": None, "route": "/inventory-goods?tab=inventory",
                "route_label": f"商品 #{product_id}", "lines": [],
            },
            related_transactions=[],
            related_vouchers=[],
            basis=breakdown,
            handling_entry=_handling("库存明细", [
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        )
        if cache_item is not None:
            items.append(cache_item)

    # 总账存货余额（1403/1405）与应有剩余 + 未分摊期初金额比较
    unallocated = to_decimal(orders_section.get("_unallocated_opening_value", _ZERO))
    inventory_gl_scope = (
        "按商品独立重算的库存剩余价值合计加未分摊期初，"
        f"与总账存货科目（{RAW_MATERIALS}/{INVENTORY_GOODS}）余额比较"
    )
    inventory_gl_refs = _gl_source_refs(ctx, (RAW_MATERIALS, INVENTORY_GOODS))
    if ctx.ledger_id is not None and pending_inbound_products:
        gl_inventory_text = _format_money(
            ctx.gl_balance_prefix((RAW_MATERIALS, INVENTORY_GOODS)))
        pending_label = "存在入库成本待核的采购单，总账存货应有余额无法确定"
        items.append(_independent_item(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            category_label="总账存货余额",
            root_cause="inventory_gl_pending_review",
            root_cause_label=pending_label,
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            expected_value=None,
            actual_value=gl_inventory_text,
            actual_display=gl_inventory_text,
            difference_amount=None,
            direction=None,
            basis="存在入库成本待核的采购单（抵扣状态未登记或缺含税金额资料），"
                  "不按实际数反推总账存货应有余额",
            handling_entry=_handling("总账存货", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            ]),
            status=ITEM_PENDING,
            notes=["入库成本待核"],
        ))
        ctx.record_object_result(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            outcome=EVIDENCE_PENDING,
            expected=None,
            actual=gl_inventory_text,
            evidence_identity="independent",
            source_refs=inventory_gl_refs,
            reason=pending_label,
            scope=inventory_gl_scope,
        )
    elif ctx.ledger_id is not None:
        gl_inventory = ctx.gl_balance_prefix((RAW_MATERIALS, INVENTORY_GOODS))
        expected_gl = sum(expected_remaining.values(), _ZERO) + unallocated
        unverified_inventory_moves = []
        unverified_net = _ZERO
        for move in ctx.ledger_moves:
            if move.is_reversal:
                if move.reversed_entry_id in ctx.moves_by_id:
                    continue
            else:
                if move.id in ctx.reversed_ids:
                    continue
                if move.source_type in KNOWN_INVENTORY_SOURCES:
                    continue
            touches = False
            for line in ctx.lines_by_move.get(move.id, []):
                if ctx.account_codes.get(line.ledger_account_id) not in (
                    RAW_MATERIALS, INVENTORY_GOODS,
                ):
                    continue
                amount = signed_by_side(
                    to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
                if amount != _ZERO:
                    touches = True
                    unverified_net += amount
            if touches:
                unverified_inventory_moves.append(move)
        gl_item = _difference_item(
            kind="money", expected=expected_gl, actual=gl_inventory,
            higher_is_overstated=True,
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            category_label="总账存货余额",
            root_cause="inventory_gl_mismatch",
            root_cause_label="按独立依据重算的库存剩余价值，与总账存货科目余额不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=(
                f"按商品重算的应有剩余价值合计 {_format_money(sum(expected_remaining.values(), _ZERO))} 元"
                + (f" + 未分摊到商品的期初金额 {_format_money(unallocated)} 元" if unallocated != 0 else "")
                + f"，与总账存货科目（{RAW_MATERIALS}/{INVENTORY_GOODS}）余额比较"
            ),
            handling_entry=_handling("总账存货", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看库存明细", "route": "/inventory-goods?tab=inventory"},
            ]),
        )
        if gl_item is not None:
            items.append(gl_item)
        if gl_item is not None:
            inventory_outcome = EVIDENCE_DIFFERENCE
            inventory_reason = "按独立依据重算的库存剩余价值，与总账存货科目余额不一致"
        elif unverified_inventory_moves:
            inventory_outcome = EVIDENCE_UNCOVERED
            inventory_reason = (
                f"总账存货余额与应有数一致，但存在 {len(unverified_inventory_moves)} 张"
                f"无业务单据对应的凭证（存货净额 {_format_money(unverified_net)} 元），"
                "无法证明原错已排除"
            )
        else:
            inventory_outcome = EVIDENCE_MATCHED
            inventory_reason = "独立重算的应有余额与总账存货科目余额一致"
        ctx.record_object_result(
            section=SECTION_INVENTORY,
            category="inventory_gl_value",
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            outcome=inventory_outcome,
            expected=expected_gl,
            actual=gl_inventory,
            evidence_identity="independent",
            source_refs=inventory_gl_refs,
            reason=inventory_reason,
            scope=inventory_gl_scope,
        )
    else:
        skipped.append({
            "object": "总账存货余额",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["inventory_gl_value"],
        })

    if ctx.inventory_snapshot is None:
        skipped.append({
            "object": "库存明细剩余价值",
            "reason": "未提供库存缓存快照（按截止日期核对时跳过当前缓存）",
            "kind": SKIP_KIND_HISTORICAL_CUTOFF,
            "categories": ["inventory_cache_value"],
        })

    return {
        "key": SECTION_INVENTORY,
        "label": SECTION_LABELS[SECTION_INVENTORY],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "rounding_notes": rounding_notes,
        "coverage": {
            "scanned": {
                "tracked_products": len(product_ids),
                "purchase_orders": len(ctx.purchase_orders),
                "sale_orders": len(ctx.sale_orders),
                "adjustment_moves": sum(
                    1 for m in ctx.stock_moves
                    if m.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value
                ),
            },
            "skipped": skipped,
            "checked_categories": [
                "inbound_cost", "outbound_cost", "inventory_cache_value", "inventory_gl_value",
            ],
            "note": (
                "从期初、有效入库金额、成本调整与已结转成本重算剩余价值，再比库存明细与总账；"
                "仅有金额的期初单列在期初与报表分项，不假定数量为零。"
            ),
        },
    }


# ── 资金与往来 ──────────────────────────────────────────────


def _check_bank_flow(ctx: _Context, *, doc, expected_type: str, expected_amount: Decimal,
                     source_kind: str, category: str, category_label: str, root_cause: str,
                     root_cause_label: str, entry: dict, items: list, basis: str) -> None:
    bank_account_id = doc.bank_account_id
    tx_id = doc.bank_transaction_id
    doc_view = _receipt_doc(doc) if source_kind == EntityType.RECEIPT.value else _payment_doc(doc)
    if bank_account_id is None:
        if tx_id is not None:
            tx = ctx.bank_tx_by_id.get(tx_id)
            items.append(_independent_item(
                section=SECTION_FUNDS,
                category=category,
                category_label=category_label,
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[{
                    "kind": RelatedDocumentKind.BANK_TRANSACTION, "id": tx_id,
                    "found": tx is not None,
                    "amount": _format_money(tx.amount_l1) if tx else None,
                }],
                related_vouchers=[],
                expected_value=None,
                actual_value=_format_money(tx.amount_l1) if tx else None,
                actual_display=(
                    f"{tx.transaction_type} {_format_money(tx.amount_l1)}" if tx else "未找到"
                ),
                difference_amount=None,
                direction=DIRECTION_OVERSTATED,
                basis=basis,
                handling_entry=entry,
            ))
        return
    if tx_id is None:
        items.append(_independent_item(
            section=SECTION_FUNDS,
            category=category,
            category_label=category_label,
            root_cause=root_cause,
            root_cause_label=root_cause_label,
            ledger=ctx.ledger_view,
            earliest_date=doc_view["date"],
            source_document=doc_view,
            related_transactions=[],
            related_vouchers=[],
            expected_value=f"{expected_type} {_format_money(expected_amount)}",
            actual_value=None,
            actual_display="未找到",
            missing_actual=True,
            difference_amount=None,
            direction=DIRECTION_UNDERSTATED,
            basis=basis,
            handling_entry=entry,
        ))
        return
    tx = ctx.bank_tx_by_id.get(tx_id)
    if tx is None:
        items.append(_independent_item(
            section=SECTION_FUNDS,
            category=category,
            category_label=category_label,
            root_cause=root_cause,
            root_cause_label=root_cause_label,
            ledger=ctx.ledger_view,
            earliest_date=doc_view["date"],
            source_document=doc_view,
            related_transactions=[],
            related_vouchers=[],
            expected_value=f"{expected_type} {_format_money(expected_amount)}",
            actual_value=None,
            actual_display="未找到",
            missing_actual=True,
            difference_amount=None,
            direction=DIRECTION_UNDERSTATED,
            basis=basis,
            handling_entry=entry,
        ))
        return
    problems = []
    if tx.bank_account_id != bank_account_id:
        problems.append("银行账户不一致")
    if tx.transaction_type != expected_type:
        problems.append("资金方向不一致")
    if abs(to_decimal(tx.amount_l1) - expected_amount) > MONEY_TOLERANCE:
        problems.append("金额不一致")
    if tx.source_type != source_kind or tx.source_id != doc.id:
        problems.append("流水来源未指向本单据")
    if not problems:
        return
    actual_amount = to_decimal(tx.amount_l1)
    direction = (
        DIRECTION_OVERSTATED if actual_amount >= expected_amount else DIRECTION_UNDERSTATED
    )
    items.append(_independent_item(
        section=SECTION_FUNDS,
        category=category,
        category_label=category_label,
        root_cause=root_cause,
        root_cause_label=root_cause_label,
        ledger=ctx.ledger_view,
        earliest_date=doc_view["date"],
        source_document=doc_view,
        related_transactions=[{
            "kind": RelatedDocumentKind.BANK_TRANSACTION,
            "id": tx.id,
            "date": _iso_date(tx.transaction_date_l1),
            "transaction_type": tx.transaction_type,
            "amount": _format_money(tx.amount_l1),
            "bank_account_id": tx.bank_account_id,
            "source_type": tx.source_type,
            "source_id": tx.source_id,
        }],
        related_vouchers=[],
        expected_value=f"{expected_type} {_format_money(expected_amount)}",
        actual_value=f"{tx.transaction_type} {_format_money(tx.amount_l1)}",
        difference_amount=_format_money(abs(actual_amount - expected_amount)),
        direction=direction,
        basis=basis,
        handling_entry=entry,
        notes=problems,
    ))


def _check_cash_voucher_partner(ctx: _Context, items: list, *, order, cash, receipt: bool, mirror) -> None:
    """原单客商与收付款凭证独立比较，不以核销对象相符代替凭证客商相符。

    正向款项按应收贷方/应付借方逐行核对，合法预收预付或未分配仍可独立核对。
    红冲只认截止日前关联原凭证、同往来对象借贷等额对冲；单独冲红没有业务镜像
    或新的相符凭证时，不足以解除既有错账。未知客商不由金额、核销或名称猜测。
    """
    amount = to_decimal(cash.amount_l1)
    if ctx.ledger_id is None or amount <= _ZERO:
        return
    if receipt:
        doc, code, side = _receipt_doc(cash), ACCOUNTS_RECEIVABLE, "credit"
        order_kind, partner_type, partner_id = EntityType.SALE_ORDER.value, EntityType.CUSTOMER.value, order.customer_id
        withholding = _ZERO
    else:
        doc, code, side = _payment_doc(cash), ACCOUNTS_PAYABLE, "debit"
        order_kind, partner_type, partner_id = EntityType.PURCHASE_ORDER.value, EntityType.SUPPLIER.value, order.supplier_id
        withholding = to_decimal(cash.withholding_tax_amount_l1)
    cash_kind = doc["kind"]
    key = (cash_kind, cash.id)
    party = (partner_type, partner_id)
    pairs = [key, (order_kind, order.id), party]
    if receipt and cash.settled_entity_type == EntityType.INVOICE.value:
        pairs.append((EntityType.INVOICE.value, cash.settled_entity_id))
    original_amount = amount + withholding
    scope = "按原单客商和截止日前收付款生效结算科目分录独立核对，并按原凭证逐往来对象复核冲红"
    if partner_id is None:
        ctx.record_object_result(
            section=SECTION_FUNDS, category="settlement_voucher_partner", source_document=doc,
            outcome=EVIDENCE_UNCOVERED, expected=original_amount, source_refs=_source_ref_dicts(pairs),
            reason="原单缺少明确客商编号，不以核销、名称或余额猜测归属", scope=scope,
        )
        return

    def side_amount(line):
        return to_decimal(line.credit_l2 if side == "credit" else line.debit_l2)

    def signed_amount(line):
        return side_amount(line) - to_decimal(line.debit_l2 if side == "credit" else line.credit_l2)

    def settlement_lines(move):
        return [line for line in ctx.lines_by_move.get(move.id, [])
                if ctx.account_codes.get(line.ledger_account_id) == code]

    original_moves = ctx.originals_by_source.get(key, [])
    effective_moves = ctx.effective_originals(*key)
    lines = ctx.effective_settlement_lines(*key, code, side)
    actual = sum((side_amount(line) for line in lines
                  if (line.partner_type, line.partner_id) == party), _ZERO)
    wrong_lines = [line for line in lines if (line.partner_type, line.partner_id) != party]
    misplaced = sum((abs(side_amount(line)) for line in wrong_lines), _ZERO)
    wrong_parties = {(line.partner_type, line.partner_id) for line in wrong_lines}
    reversal_residual = _ZERO
    reversal_details = []
    refs = {move.id: move for move in original_moves}
    complete_original = any(
        sum((side_amount(line) for line in settlement_lines(move)), _ZERO) == original_amount
        for move in original_moves
    )

    for original in original_moves:
        reversals = ctx.reversals_by_original.get(original.id, [])
        if not reversals:
            continue
        # 正红两端按身份分别求净额，不能让不同客商等额串户相抵。
        balances = defaultdict(lambda: _ZERO)
        refs.update((move.id, move) for move in reversals)
        for move in [original, *reversals]:
            for line in settlement_lines(move):
                balances[(line.partner_type, line.partner_id)] += signed_amount(line)
        residual = {p: value for p, value in balances.items() if value != _ZERO}
        if residual:
            reversal_residual += max(
                sum((v for v in residual.values() if v > _ZERO), _ZERO),
                sum((-v for v in residual.values() if v < _ZERO), _ZERO),
            )
            wrong_parties.update(residual)
            reversal_details.append(f"原凭证 #{original.id} 未按往来对象等额对冲")

    exact_mirror = bool(
        mirror is not None
        and to_decimal(mirror.amount_l1) == -amount
        and mirror.settled_entity_type == cash.settled_entity_type
        and mirror.settled_entity_id == cash.settled_entity_id
        and (receipt or to_decimal(mirror.withholding_tax_amount_l1) == -withholding)
    )
    if exact_mirror:
        pairs.append((cash_kind, mirror.id))
    expected = _ZERO if exact_mirror else original_amount
    if misplaced or reversal_residual:
        outcome = EVIDENCE_DIFFERENCE
        reason = "收付款凭证的结算往来对象与原单不一致或冲红未按原对象等额对冲"
        expected_label = _partner_label(*party)
        actual_labels = "、".join(sorted(_partner_label(*p) for p in wrong_parties))
        detail = "；".join(reversal_details)
        items.append(_independent_item(
            section=SECTION_FUNDS, category="settlement_voucher_partner",
            category_label="收付款凭证往来对象", root_cause="settlement_voucher_partner_mismatch",
            root_cause_label=reason, ledger=ctx.ledger_view, earliest_date=doc["date"],
            source_document=doc, related_transactions=[],
            related_vouchers=ctx.voucher_views(list(refs.values())),
            expected_value=expected_label, actual_value=actual_labels,
            difference_amount=_format_money(misplaced + reversal_residual), direction=None,
            basis=(f"{doc['no']} 根据原{ '销售单' if receipt else '采购单' } #{order.id} 确定往来对象为"
                   f"{expected_label}，与该款项生效结算分录逐行比较；实际差异对象为{actual_labels}"
                   + (f"；{detail}" if detail else "") + "。不按核销链接或分户总额相抵。"),
            handling_entry=_handling(doc["kind_label"], [
                {"label": doc["route_label"], "route": doc["route"]},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        ))
    elif exact_mirror and not effective_moves and complete_original:
        outcome, reason = EVIDENCE_MATCHED, "业务镜像与各原凭证同往来对象等额冲红，原款项已无生效分录"
    elif mirror is None and lines and actual == expected:
        outcome, reason = EVIDENCE_MATCHED, "收付款生效结算分录的全部金额及客商与原单一致"
    else:
        outcome, reason = EVIDENCE_UNCOVERED, "缺少完整生效凭证或完整业务冲红依据，不能确认该款项客商"
    ctx.record_object_result(
        section=SECTION_FUNDS, category="settlement_voucher_partner", source_document=doc,
        outcome=outcome, expected=expected, actual=actual if original_moves else None,
        source_refs=_source_ref_dicts(pairs), reason=reason, scope=scope,
    )



def _check_settlement_target(ctx: _Context, items: list, *, order, cash, receipt: bool) -> None:
    """比较指定单据与实际核销的对方凭证。未分配的预收、预付不推定为错单。"""
    if ctx.ledger_id is None or to_decimal(cash.amount_l1) <= _ZERO:
        return
    if receipt:
        doc = _receipt_doc(cash)
        code, side = ACCOUNTS_RECEIVABLE, "credit"
        order_kind, label = EntityType.SALE_ORDER.value, "销售单"
        expected = to_decimal(cash.amount_l1)
    else:
        doc = _payment_doc(cash)
        code, side = ACCOUNTS_PAYABLE, "debit"
        order_kind, label = EntityType.PURCHASE_ORDER.value, "采购单"
        expected = to_decimal(cash.amount_l1) + to_decimal(cash.withholding_tax_amount_l1)
    cash_kind = doc["kind"]
    target = (order_kind, order.id)
    cash_moves = ctx.effective_originals(cash_kind, cash.id)
    pairs = [(cash_kind, cash.id), target]
    if receipt and cash.settled_entity_type == EntityType.INVOICE.value:
        pairs.append((EntityType.INVOICE.value, cash.settled_entity_id))
    refs = {move.id: move for move in cash_moves}
    allocated = _ZERO
    misplaced = _ZERO
    wrong = set()
    links = [
        link for line in ctx.effective_settlement_lines(cash_kind, cash.id, code, side)
        for link in ctx.cash_matches.get(line.id, ())
    ]
    plans = {
        confirmation[0] for move, amount, confirmation in links
        if confirmation and confirmation[1] == BASIS_LINKED_SALE_ORDER
        and (move.source_type, move.source_id) == target
    }
    for move, amount, confirmation in links:
        allocated += amount
        refs[move.id] = move
        source = (move.source_type, move.source_id)
        pairs.append(source)
        authorized = (confirmation and confirmation[0] in plans
                      and confirmation[1] == BASIS_BUSINESS_DATE_FIFO)
        if source != target and not authorized:
            misplaced += amount
            wrong.add(source)

    scope = f"按本账本截止日内的生效凭证及核销行，逐笔比较指定{label}与实际核销来源"
    if wrong:
        outcome = EVIDENCE_DIFFERENCE
        reason = f"{doc['kind_label']}指定的{label}与实际核销来源不一致"
        actual = "、".join(sorted(
            "凭证来源不完整" if not kind or ident is None else
            f"{label} #{ident}" if kind == order_kind else f"凭证来源 {kind} #{ident}"
            for kind, ident in wrong
        ))
        intended = f"{label} #{order.id}"
        items.append(_independent_item(
            section=SECTION_FUNDS, category="settlement_target",
            category_label="收付款核销对象", root_cause="settlement_target_mismatch",
            root_cause_label=reason, ledger=ctx.ledger_view, earliest_date=doc["date"],
            source_document=doc, related_transactions=[],
            related_vouchers=ctx.voucher_views(list(refs.values())),
            expected_value=intended, actual_value=actual,
            difference_amount=_format_money(misplaced), direction=None,
            basis=(f"{doc['no']} 指定{intended}，其中 {_format_money(misplaced)} 元实际核销到"
                   f"{actual}。按凭证分录与核销记录逐笔追溯，不按往来余额抵消。"),
            handling_entry=_handling(doc["kind_label"], [
                {"label": doc["route_label"], "route": doc["route"]},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        ))
    elif allocated == expected:
        outcome, reason = EVIDENCE_MATCHED, "全部核销金额均指向指定原单或同一方案逐笔确认的顺延订单"
    else:
        outcome, reason = EVIDENCE_UNCOVERED, "核销记录不足以确认整笔款项的对应关系"

    ctx.record_object_result(
        section=SECTION_FUNDS, category="settlement_target", source_document=doc,
        outcome=outcome, expected=expected, actual=allocated - misplaced if allocated > _ZERO else None,
        source_refs=_source_ref_dicts(pairs), reason=reason, scope=scope,
    )


def _build_funds(ctx: _Context) -> dict:
    items = []
    skipped = []
    notes = []

    # ── 收款逐笔：凭证 + 银行流水 ──
    mirror_of_receipt = {}
    for receipt in ctx.receipts:
        amount = to_decimal(receipt.amount_l1)
        desc = receipt.description or ""
        if amount < 0 and desc.startswith("冲销收款 #"):
            try:
                original_id = int(desc.split("#", 1)[1].strip())
            except (TypeError, ValueError):
                original_id = None
            if original_id is not None:
                mirror_of_receipt[original_id] = receipt

    for receipt in ctx.receipts:
        amount = to_decimal(receipt.amount_l1)
        is_mirror = amount < 0
        has_mirror = (not is_mirror) and receipt.id in mirror_of_receipt
        doc_view = _receipt_doc(receipt)
        entry = _handling("收款记录", [
            {"label": f"查看收款 #{receipt.id}", "route": "/funds/transactions"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            expected_voucher = _ZERO if (is_mirror or has_mirror) else amount
            actual_voucher = ctx.effective_settlement(
                EntityType.RECEIPT.value, receipt.id, ACCOUNTS_RECEIVABLE, "credit")
            if has_mirror:
                root_cause = "receipt_voucher_active_after_reversal"
                root_cause_label = "收款已冲销（存在红冲记录），但原收款凭证仍生效"
                basis = (
                    f"收款 #{receipt.id} 存在红冲记录（金额 {_format_money(receipt.amount_l1)} 元），"
                    "原凭证应已被反向，应收贷方生效金额应为 0"
                )
            elif is_mirror:
                root_cause = "receipt_mirror_voucher_unexpected"
                root_cause_label = "红冲镜像收款不应单独生成凭证"
                basis = "红冲镜像记录只冲资金流水与原凭证，不单独过账"
            else:
                root_cause = "receipt_voucher_amount_mismatch"
                root_cause_label = "按收款金额推导的生效凭证金额，与应收贷方分录不一致"
                basis = (
                    f"依据收款 #{receipt.id} 金额 {_format_money(amount)} 元，"
                    "与按来源生效的收款凭证（应收贷方）比较"
                )
            voucher_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="receipt_voucher",
                category_label="收款生效凭证金额",
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.RECEIPT.value, receipt.id), [])),
                basis=basis,
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)

        if is_mirror:
            expected_type = TransactionType.OUTFLOW
            expected_amount = abs(amount)
        else:
            expected_type = TransactionType.INFLOW
            expected_amount = amount
        _check_bank_flow(
            ctx, doc=receipt, expected_type=expected_type, expected_amount=expected_amount,
            source_kind=EntityType.RECEIPT.value,
            category="receipt_bank_flow",
            category_label="收款资金流水",
            root_cause="receipt_bank_flow_mismatch",
            root_cause_label="按收款记录推导的资金流水方向/金额/账户，与实际银行流水不一致",
            entry=entry, items=items,
            basis=f"依据收款 #{receipt.id}（金额 {_format_money(amount)} 元）核对对应银行流水的账户、方向、金额与来源指向",
        )

    # ── 付款逐笔：凭证 + 银行流水 ──
    mirror_of_payment = {}
    for payment in ctx.payments:
        amount = to_decimal(payment.amount_l1)
        desc = payment.description or ""
        if amount < 0 and desc.startswith("冲销付款 #"):
            try:
                original_id = int(desc.split("#", 1)[1].strip())
            except (TypeError, ValueError):
                original_id = None
            if original_id is not None:
                mirror_of_payment[original_id] = payment

    for payment in ctx.payments:
        amount = to_decimal(payment.amount_l1)
        withholding = to_decimal(payment.withholding_tax_amount_l1)
        is_mirror = amount < 0
        has_mirror = (not is_mirror) and payment.id in mirror_of_payment
        doc_view = _payment_doc(payment)
        entry = _handling("付款记录", [
            {"label": f"查看付款 #{payment.id}", "route": "/funds/transactions"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            if is_mirror or has_mirror:
                expected_voucher = _ZERO
            else:
                expected_voucher = amount + withholding
            actual_voucher = ctx.effective_debit_total(EntityType.PAYMENT.value, payment.id)
            if has_mirror:
                root_cause = "payment_voucher_active_after_reversal"
                root_cause_label = "付款已冲销（存在红冲记录），但原付款凭证仍生效"
                basis = (
                    f"付款 #{payment.id} 存在红冲记录，原凭证应已被反向，生效借方金额应为 0"
                )
            elif is_mirror:
                root_cause = "payment_mirror_voucher_unexpected"
                root_cause_label = "红冲镜像付款不应单独生成凭证"
                basis = "红冲镜像记录只冲资金流水与原凭证，不单独过账"
            else:
                root_cause = "payment_voucher_amount_mismatch"
                root_cause_label = "按付款金额与代扣个税推导的生效凭证金额，与借方分录不一致"
                basis = (
                    f"依据付款 #{payment.id} 金额 {_format_money(amount)} 元"
                    + (f" + 代扣个税 {_format_money(withholding)} 元" if withholding != 0 else "")
                    + "，与按来源生效的付款凭证借方合计比较"
                )
            voucher_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="payment_voucher",
                category_label="付款生效凭证金额",
                root_cause=root_cause,
                root_cause_label=root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=doc_view["date"],
                source_document=doc_view,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.PAYMENT.value, payment.id), [])),
                basis=basis,
                handling_entry=entry,
            )
            if voucher_item is not None:
                items.append(voucher_item)

        if is_mirror:
            expected_type = TransactionType.INFLOW
            expected_amount = abs(amount)
        else:
            expected_type = TransactionType.OUTFLOW
            expected_amount = amount
        _check_bank_flow(
            ctx, doc=payment, expected_type=expected_type, expected_amount=expected_amount,
            source_kind=EntityType.PAYMENT.value,
            category="payment_bank_flow",
            category_label="付款资金流水",
            root_cause="payment_bank_flow_mismatch",
            root_cause_label="按付款记录推导的资金流水方向/金额/账户，与实际银行流水不一致",
            entry=entry, items=items,
            basis=f"依据付款 #{payment.id}（金额 {_format_money(amount)} 元）核对对应银行流水的账户、方向、金额与来源指向",
        )

    # ── 现金流水逐笔凭证 ──
    for flow in ctx.cash_flows:
        amount = to_decimal(flow.amount_l1)
        flow_doc = {
            "kind": EntityType.CASH_FLOW.value,
            "kind_label": "现金流水",
            "id": flow.id,
            "no": f"现金流水 #{flow.id}",
            "found": True,
            "date": _iso_date(flow.transaction_date_l1),
            "status": None,
            "status_label": None,
            "route": "/cash-flows",
            "route_label": f"现金流水 #{flow.id}",
            "lines": [],
        }
        entry = _handling("现金流水", [
            {"label": f"查看现金流水 #{flow.id}", "route": "/cash-flows"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        if ctx.ledger_id is not None:
            expected_voucher = _ZERO if flow.is_reversed else amount
            actual_voucher = ctx.effective_debit_total(EntityType.CASH_FLOW.value, flow.id)
            if flow.is_reversed:
                flow_root_cause = "cash_flow_voucher_active_after_reversal"
                flow_root_cause_label = "现金流水已冲红（存在红冲记录），但原凭证仍生效"
            else:
                flow_root_cause = "cash_flow_voucher_mismatch"
                flow_root_cause_label = "按现金流水金额与冲红状态推导的生效凭证金额，与实际分录不一致"
            flow_item = _difference_item(
                kind="money", expected=expected_voucher,
                actual=actual_voucher,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="cash_flow_voucher",
                category_label="现金流水生效凭证金额",
                root_cause=flow_root_cause,
                root_cause_label=flow_root_cause_label,
                ledger=ctx.ledger_view,
                earliest_date=flow_doc["date"],
                source_document=flow_doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.CASH_FLOW.value, flow.id), [])),
                basis=(
                    f"依据现金流水 #{flow.id} 金额 {_format_money(amount)} 元"
                    f"（{'已冲红' if flow.is_reversed else '有效'}），与按来源生效的凭证借方合计比较"
                ),
                handling_entry=entry,
            )
            if flow_item is not None:
                items.append(flow_item)

    # ── 银行分户账载、独立应有数与全账1002分开；缓存并非外部独立凭据 ──
    bank_book = bank_book_evidence(ctx)
    for fee in bank_book.get("fee_source_comparisons",()):
        identity=fee.get("item_id")
        if type(identity) is not int or identity<=0:continue
        doc={"kind":EntityType.BANK_FEE_ENTRY.value,"kind_label":"银行原件补记费用/利息","id":identity,
             "no":f"银行调节原项 #{identity}","date":fee.get("date"),"found":True,"route":"/bank-reconcile",
             "route_label":"银行原件及调节表","name":None,"status":None,"status_label":None,"lines":[]}
        scope="同一明确银行原件行的实际L1发生额，分别比较原次银行资金流水及有来源的1002实际凭证；不同原件或来源不相抵"
        refs=_source_ref_dicts([(EntityType.BANK_FEE_ENTRY.value,identity)]+[
            (EntityType.BANK_ENTRY.value,ident) for ident in fee.get("transaction_ids",())])
        for label,side in (("实际银行流水","transaction"),("实际1002凭证","voucher")):
            outcome=fee[side+"_outcome"];expected=fee.get("expected");actual=fee.get(side+"_actual")
            if outcome==EVIDENCE_DIFFERENCE:
                delta=_format_money(abs(_parse_money(expected)-_parse_money(actual))) if expected is not None and actual is not None else None
                items.append(_independent_item(section=SECTION_FUNDS,category="bank_fee_source",
                    category_label="银行原件费用/利息来源",root_cause="bank_fee_source_mismatch",
                    root_cause_label=f"原银行原件与{label}的金额或来源关系不符",ledger=ctx.ledger_view,earliest_date=doc["date"],
                    source_document=doc,related_transactions=[],related_vouchers=ctx.voucher_views([
                        ctx.moves_by_id[ident] for ident in fee.get("voucher_ids",()) if ident in ctx.moves_by_id]),
                    expected_value=expected,actual_value=actual,difference_amount=delta,direction=None,
                    basis=fee["reason"],handling_entry=_handling("银行原件",[
                        {"label":"查看银行原件及调节表","route":"/bank-reconcile"},{"label":"查看总账凭证","route":"/finance/books"}]),
                    key_suffix=side))
            ctx.record_object_result(section=SECTION_FUNDS,category="bank_fee_source",source_document=doc,key_suffix=side,
                outcome=outcome,expected=expected,actual=actual,source_refs=refs,reason=fee["reason"],scope=scope+"；"+label)
    book_by_bank = {row["bank_account_id"]: row for row in bank_book["accounts"]}
    opening_cash_total = sum((to_decimal(ob.cash_balance_l1) for ob in ctx.opening_balances), _ZERO)
    for bank in ctx.bank_accounts:
        row = book_by_bank[bank.id]
        movement = row["movement"]
        doc = _bank_account_doc(bank)
        scope = "同账银行原始资金流水/已核原件费用与实际1002非期初分录逐户独立对拍，不用余额缓存或对账单期末猜分户"
        if movement["outcome"] == EVIDENCE_DIFFERENCE:
            expected_value, actual_value = _parse_money(movement["expected"]), _parse_money(movement["actual"])
            item = _independent_item(
                expected_value=movement["expected"], actual_value=movement["actual"],
                difference_amount=_format_money(abs(expected_value - actual_value)),
                direction=_direction(expected_value, actual_value, higher_is_overstated=True),
                section=SECTION_FUNDS, category="bank_account_book_movement",
                category_label="银行分户非期初账务金额", root_cause="bank_account_book_movement_mismatch",
                root_cause_label="独立原始银行业务净发生额与明确归属的实际1002凭证净发生额不一致",
                ledger=ctx.ledger_view, earliest_date=None, source_document=doc,
                related_transactions=[], related_vouchers=[], basis=scope,
                handling_entry=_handling("银行分户账务", [{"label": "查看银行流水", "route": "/bank-accounts"},
                                                          {"label": "查看凭证", "route": "/finance/books"}]),
            )
            if item is not None:
                items.append(item)
        ctx.record_object_result(section=SECTION_FUNDS, category="bank_account_book_movement", source_document=doc,
                                 outcome=movement["outcome"], expected=movement["expected"], actual=movement["actual"],
                                 evidence_identity=movement["evidence_identity"], scope=scope,
                                 source_refs=row["source_refs"], reason="明确分户仅在本次来源完整时对拍")
    if bank_book["unassigned_sources"]:
        skipped.append({"object": "完整银行分户余额", "reason": "存在未分配期初或凭证/原件来源，完整银行分户余额待核；已验证净发生额和全账1002单列",
                        "categories": [], "kind": "scope"})
    uncovered_movements = [row["bank_account_id"] for row in bank_book["accounts"]
                           if row["movement"]["outcome"] == EVIDENCE_UNCOVERED]
    if uncovered_movements:
        skipped.append({"object": "银行分户独立净发生额", "reason": "非期初来源不完整，不能确认同户净发生额",
                        "categories": ["bank_account_book_movement"], "source_ids": uncovered_movements, "kind": "scope"})

    if ctx.bank_balance_snapshot is not None:
        for bank_account in ctx.bank_accounts:
            expected = book_by_bank[bank_account.id]["transaction_book_expected"]
            if expected is None:
                skipped.append({"object": f"银行账户 #{bank_account.id} 缓存", "reason": "期初银行分户或流水事实不完整，不默认首户",
                                "categories": ["bank_account_balance"], "source_ids": [bank_account.id], "kind": "scope"})
                continue
            expected_balance = _parse_money(expected)
            actual_balance = ctx.bank_balance_snapshot.get(bank_account.id)
            actual_value = to_decimal(actual_balance) if actual_balance is not None else None
            doc = _bank_account_doc(bank_account)
            entry = _handling("银行账户", [
                {"label": f"查看银行账户 {bank_account.bank_name}", "route": "/bank-accounts"},
                {"label": "查看收付款流水", "route": "/funds/transactions"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            bank_item = _difference_item(
                kind="money", expected=expected_balance, actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_FUNDS,
                category="bank_account_balance",
                category_label="银行账户余额",
                root_cause="bank_account_balance_mismatch",
                root_cause_label="按明确期初分配与逐笔银行流水推导的缓存余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                basis=f"明确分户期初+本户银行流水净额 = {_format_money(expected_balance)} 元；仅核L4缓存一致性，非外部银行独立证据",
                handling_entry=entry,
            )
            if bank_item is not None:
                bank_item["evidence_identity"] = "cache_consistency"
                items.append(bank_item)
    else:
        skipped.append({
            "object": "银行账户余额",
            "reason": "未提供银行账户余额快照（按截止日期核对时跳过当前缓存）",
            "kind": SKIP_KIND_HISTORICAL_CUTOFF,
            "categories": ["bank_account_balance"],
        })

    # ── 总账资金：总账无分户依据，只确认汇总层级 ──
    if ctx.ledger_id is not None:
        total = bank_book["total"]
        full_bank = total["expected"] is not None and total["actual"] is not None
        residual = not full_bank and total["known_source_residual_comparable"]
        expected_gl_bank = _parse_money(total["expected"] if full_bank else total["known_expected_component"]) if (full_bank or residual) else None
        gl_bank = _parse_money(total["actual"] if full_bank else total["known_actual_component"]) if (full_bank or residual) else None
        scope = ("原始有效期初、银行资金流水、历史资金流水及已绑定原件补记手续费/利息，与全部实际1002过账金额独立比对"
                 if full_bank else "仅核已验证银行来源；未核原件手续费/利息在预期与实际两侧单列排除，非全账1002")
        gl_bank_item = _difference_item(
            kind="money", expected=expected_gl_bank, actual=gl_bank,
            higher_is_overstated=True,
            section=SECTION_FUNDS,
            category="gl_bank_balance",
            category_label="总账银行存款余额（汇总层级）",
            root_cause="gl_bank_balance_mismatch",
            root_cause_label="按期初银行余额与全部资金流水汇总推导的余额，与总账银行存款科目不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=scope,
            handling_entry=_handling("总账银行存款", [
                {"label": "查看总账凭证", "route": "/finance/books"},
                {"label": "查看银行账户", "route": "/bank-accounts"},
            ]),
        ) if expected_gl_bank is not None else None
        bank_balance_scope = "full_account" if full_bank else "known_bank_sources_only"
        if gl_bank_item is not None:
            gl_bank_item["balance_scope"] = bank_balance_scope
            items.append(gl_bank_item)
        bank_refs = ([(EntityType.OPENING_BALANCE.value, item.id) for item in ctx.opening_balances]
                     + [(EntityType.BANK_ENTRY.value, item.id) for item in ctx.bank_transactions]
                     + [(EntityType.CASH_FLOW.value, item.id) for item in ctx.cash_flows]
                     + [(EntityType.BANK_FEE_ENTRY.value, fee["item_id"]) for fee in bank_book.get("fee_source_comparisons",())])
        outcome = EVIDENCE_DIFFERENCE if gl_bank_item is not None else (
            EVIDENCE_MATCHED if full_bank and total["outcome"]==EVIDENCE_MATCHED and expected_gl_bank == gl_bank else EVIDENCE_UNCOVERED)
        ctx.record_object_result(section=SECTION_FUNDS, category="gl_bank_balance", source_document=_ledger_doc(ctx.ledger_id, ctx.account),
                                 outcome=outcome, expected=expected_gl_bank, actual=gl_bank,
                                 evidence_identity="independent" if full_bank or residual else "not_checked", scope=scope,
                                 source_refs=_source_ref_dicts(bank_refs), balance_scope=bank_balance_scope,
                                 reason="总账汇总独立核对，不作为分户余额证明")
        if not full_bank:
            skipped.append({"object": "总账银行存款核对", "reason": "原始银行来源未完整核实；已知来源差异仍保留，完整1002未核",
                            "categories": ["gl_bank_balance"], "kind": "scope"})

        gl_cash = ctx.gl_balances[CASH_ON_HAND]
        expected_cash = opening_cash_total
        for receipt in ctx.receipts:
            if receipt.bank_account_id is None:
                expected_cash += to_decimal(receipt.amount_l1)
        for payment in ctx.payments:
            if payment.bank_account_id is None and payment.payment_method != PaymentMethod.PRIVATE_ADVANCE:
                expected_cash -= to_decimal(payment.amount_l1)
        gl_cash_item = _difference_item(
            kind="money", expected=expected_cash, actual=gl_cash,
            higher_is_overstated=True,
            section=SECTION_FUNDS,
            category="gl_cash_balance",
            category_label="总账库存现金余额",
            root_cause="gl_cash_balance_mismatch",
            root_cause_label="按期初现金与无银行账户收付款推导的现金余额，与总账库存现金科目不一致",
            ledger=ctx.ledger_view,
            earliest_date=None,
            source_document=_ledger_doc(ctx.ledger_id, ctx.account),
            related_transactions=[],
            related_vouchers=[],
            basis=(
                f"期初现金余额 {_format_money(opening_cash_total)} 元 + 无银行账户收付款净额 = "
                f"{_format_money(expected_cash)} 元，与总账库存现金科目余额比较"
            ),
            handling_entry=_handling("总账库存现金", [
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
        )
        if gl_cash_item is not None:
            items.append(gl_cash_item)
    else:
        skipped.append({
            "object": "总账资金余额",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_bank_balance", "gl_cash_balance"],
        })

    # ── 往来对象：先逐单净额与状态，再比同范围总账 ──
    _check_receivables(ctx, items, skipped, mirror_of_receipt)
    _check_payables(ctx, items, skipped, mirror_of_payment)

    return {
        "key": SECTION_FUNDS,
        "label": SECTION_LABELS[SECTION_FUNDS],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "bank_book_evidence": bank_book,
        "coverage": {
            "scanned": {
                "receipts": len(ctx.receipts),
                "payments": len(ctx.payments),
                "bank_accounts": len(ctx.bank_accounts),
                "bank_transactions": len(ctx.bank_transactions),
                "cash_flow_transactions": len(ctx.cash_flows),
            },
            "skipped": skipped,
            "checked_categories": [
                "settlement_target", "settlement_voucher_partner", "receipt_voucher", "receipt_bank_flow", "payment_voucher",
                "payment_bank_flow", "cash_flow_voucher", "bank_account_balance", "bank_account_book_movement", "bank_fee_source",
                "gl_bank_balance", "gl_cash_balance", "sale_order_payment_status",
                "gl_receivable_balance", "receivable_by_customer",
                "purchase_order_payment_status", "gl_payable_balance",
                "payable_by_supplier",
            ],
            "note": (
                "逐笔核对收付、冲销、资金流水与凭证；银行分户与全账1002分别核对，未分配来源显式待核；"
                "超收挂预收、跨月未结清等正常业务不误拦。"
            ),
        },
    }


def _payment_status_item(
    *,
    ctx: _Context,
    order,
    purchase: bool,
    settled: Decimal,
    actual_status: str,
    category: str,
    category_label: str,
    root_cause: str,
    root_cause_label: str,
    doc: dict,
    related_transactions: list,
    entry: dict,
    earliest_date: Optional[str],
) -> Optional[dict]:
    """逐单结算状态核对项：按有效退货净额与累计收付款推导应有状态。

    应有状态统一走 services.settlement_status.derive_settlement（与单据状态写入口同源），
    标签取 enums.ENUM_LABELS["payment_status"]。退货金额无法核对（#477）或单据状态为
    待核时落待核事项（pending_review），不判成已证实差异；状态取值无法识别也不当作未结清。
    """
    total = to_decimal(order.total_price_l1)
    net = effective_order_total(
        ctx.db, ctx.account_id, order, purchase=purchase, gross_total=total,
        as_of=ctx.as_of)
    settled_label = "有效付款净额" if purchase else "有效收款净额"
    total_label = "采购单价税合计" if purchase else "订单价税合计"
    actual_label = PAYMENT_STATUS_LABELS.get(actual_status)
    common = {
        "section": SECTION_FUNDS,
        "category": category,
        "category_label": category_label,
        "ledger": ctx.ledger_view,
        "earliest_date": earliest_date,
        "source_document": doc,
        "related_transactions": related_transactions,
        "related_vouchers": [],
        "difference_amount": None,
        "handling_entry": entry,
    }
    if net["needs_review"]:
        return _independent_item(
            **common,
            root_cause=f"{category}_needs_review",
            root_cause_label="退货金额无法核对，应结总额未知，结算状态待核",
            expected_value=None,
            actual_value=actual_label,
            actual_display=actual_label or "无法识别的状态值",
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元；存在无法核对的退货证据"
                f"（{net['review_reason']}），应结总额未知，不推导应有状态"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：退货金额无法核对，不按原单总额判断结算状态是否一致。"],
        )
    expected_status = derive_settlement(net["effective_total"], settled)["status"]
    if actual_status == PaymentStatus.NEEDS_REVIEW:
        return _independent_item(
            **common,
            root_cause=f"{category}_needs_review",
            root_cause_label="单据结算状态为待核，按当前证据可推导应有状态",
            expected_value=PAYMENT_STATUS_LABELS[expected_status],
            actual_value=actual_label,
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元 与{total_label} "
                f"{_format_money(total)} 元扣除有效退货 {_format_money(net['returned_amount'])} 元后的"
                f"应结总额 {_format_money(net['effective_total'])} 元比较，可推导状态为"
                f"{PAYMENT_STATUS_LABELS[expected_status]}"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：单据状态为待核，按当前退货与收付款证据可推导应有状态，请核实后重算结算状态。"],
        )
    if actual_status not in PAYMENT_STATUS_RANK or actual_label is None:
        return _independent_item(
            **common,
            root_cause=f"{category}_unrecognized_status",
            root_cause_label="单据结算状态取值无法识别，不能确认状态是否一致",
            expected_value=PAYMENT_STATUS_LABELS[expected_status],
            actual_value=None,
            actual_display="无法识别的状态值",
            missing_actual=True,
            direction=None,
            basis=(
                f"{settled_label} {_format_money(settled)} 元 与{total_label} "
                f"{_format_money(total)} 元比较推导状态为 {PAYMENT_STATUS_LABELS[expected_status]}；"
                "单据状态取值不在已知范围内"
            ),
            status=ITEM_PENDING,
            notes=["分类待确认：单据结算状态取值无法识别，请核实数据。"],
        )
    if actual_status == expected_status:
        return None
    if net["returned_amount"] > 0:
        basis = (
            f"{settled_label} {_format_money(settled)} 元 与{total_label} {_format_money(total)} 元"
            f"扣除有效退货 {_format_money(net['returned_amount'])} 元后的应结总额 "
            f"{_format_money(net['effective_total'])} 元比较推导状态"
        )
    else:
        basis = (
            f"{settled_label} {_format_money(settled)} 元 与{total_label} "
            f"{_format_money(total)} 元比较推导状态"
        )
    if not purchase:
        basis += "；超收部分按预收挂账，不视为差异"
    expected_rank = PAYMENT_STATUS_RANK[expected_status]
    actual_rank = PAYMENT_STATUS_RANK[actual_status]
    return _independent_item(
        **common,
        root_cause=root_cause,
        root_cause_label=root_cause_label,
        expected_value=PAYMENT_STATUS_LABELS[expected_status],
        actual_value=actual_label,
        direction=(
            DIRECTION_OVERSTATED if actual_rank > expected_rank else DIRECTION_UNDERSTATED
        ),
        basis=basis,
    )


def _has_post_cutoff_activity(ctx: _Context, order_kind: str, order_id: int) -> bool:
    """截止日之后是否还有该单的收付款、退货或核销记录（#493）。

    单据的结算状态是当前值，不能拿今天的状态回填历史；截止日后仍有收付款或退货时，
    当前状态无法还原为截止日状态，只能列入跳过清单标未复核，不静默跳过也不误判差异。
    """
    if ctx.as_of is None:
        return False
    db = ctx.db
    cutoff_dt = end_of_day(datetime.combine(ctx.as_of, time.min))
    if order_kind == "sale":
        direct = db.query(models.Receipt.id).filter(
            models.Receipt.account_id == ctx.account_id,
            models.Receipt.settled_entity_type == EntityType.SALE_ORDER.value,
            models.Receipt.settled_entity_id == order_id,
            models.Receipt.receipt_date_l1 > cutoff_dt,
        ).first()
        if direct is not None:
            return True
        invoice_ids = [
            row[0] for row in db.query(models.Invoice.id).filter(
                models.Invoice.account_id == ctx.account_id,
                models.Invoice.related_order_type == EntityType.SALE_ORDER.value,
                models.Invoice.related_order_id == order_id,
            ).all()
        ]
        if invoice_ids:
            via_invoice = db.query(models.Receipt.id).filter(
                models.Receipt.account_id == ctx.account_id,
                models.Receipt.settled_entity_type == EntityType.INVOICE.value,
                models.Receipt.settled_entity_id.in_(invoice_ids),
                models.Receipt.receipt_date_l1 > cutoff_dt,
            ).first()
            if via_invoice is not None:
                return True
        order_type = EntityType.SALE_ORDER.value
    else:
        later_payment = db.query(models.Payment.id).filter(
            models.Payment.account_id == ctx.account_id,
            models.Payment.settled_entity_type == EntityType.PURCHASE_ORDER.value,
            models.Payment.settled_entity_id == order_id,
            models.Payment.payment_date_l1 > cutoff_dt,
        ).first()
        if later_payment is not None:
            return True
        order_type = EntityType.PURCHASE_ORDER.value
    allocation = db.query(models.ReturnAllocation.id).filter(
        models.ReturnAllocation.account_id == ctx.account_id,
        models.ReturnAllocation.order_type == order_type,
        models.ReturnAllocation.order_id == order_id,
        models.ReturnAllocation.return_date > ctx.as_of,
    ).first()
    if allocation is not None:
        return True
    if ctx.ledger_id is None:
        return False
    return_model = PurchaseReturn if order_kind == "purchase" else SaleReturn
    later_return = db.query(return_model.id).filter(
        return_model.ledger_id == ctx.ledger_id,
        return_model.original_order_id == order_id,
        return_model.return_date_l1 > cutoff_dt,
    ).first()
    return later_return is not None


def _check_sale_order_customers(ctx: _Context, items: list) -> list[dict]:
    """按销售单核对生效应收凭证的客户，分户余额缺资料时仍可独立核对。"""
    order_customer_scope = "逐单比较销售单原始客户与该单生效应收凭证行的往来对象，不按分户净额抵消"
    order_mismatches = []
    for order in ctx.sale_orders:
        if not order.customer_id:
            continue
        doc = _order_doc(
            order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
            date_value=order.sale_date_l1,
            lines=_order_lines_view(ctx.sale_items.get(order.id, []), ctx.products),
            route=f"/sales-customers?order_id={order.id}",
        )
        entry = _handling("销售单", [
            {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        effective_moves = ctx.effective_originals(EntityType.SALE_ORDER.value, order.id)
        order_refs = _source_ref_dicts(
            [(EntityType.SALE_ORDER.value, order.id)]
            + [(m.source_type, m.source_id) for m in effective_moves]
        )
        lines = ctx.effective_settlement_lines(
            EntityType.SALE_ORDER.value, order.id, ACCOUNTS_RECEIVABLE, "debit")
        if order.status != OrderStatus.COMPLETED:
            ctx.record_object_result(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_MATCHED if not lines else EVIDENCE_UNCOVERED,
                expected=_ZERO if not lines else to_decimal(order.total_price_l1),
                actual=sum((to_decimal(line.debit_l2) for line in lines), _ZERO),
                evidence_identity="independent",
                source_refs=order_refs,
                reason=(
                    "原销售单非完成状态且无生效应收凭证行"
                    if not lines else
                    "原销售单非完成状态但仍有生效应收凭证行，无法核对凭证客户归属"
                ),
                scope=order_customer_scope,
            )
            continue
        expected_amount = to_decimal(order.total_price_l1)
        if not lines:
            ctx.record_object_result(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_UNCOVERED if expected_amount != _ZERO else EVIDENCE_MATCHED,
                expected=expected_amount,
                actual=_ZERO,
                evidence_identity="independent",
                source_refs=order_refs,
                reason=(
                    "该销售单尚无生效应收凭证行，无法核对凭证客户归属"
                    if expected_amount != _ZERO else "该销售单应有应收为零且无生效应收凭证行"
                ),
                scope=order_customer_scope,
            )
            continue
        wrong_lines = [
            line for line in lines
            if line.partner_type != EntityType.CUSTOMER.value
            or line.partner_id != order.customer_id
        ]
        order_customer = ctx.customer(order.customer_id)
        expected_label = (
            f"客户 {order_customer.name}" if order_customer is not None
            else _partner_label(EntityType.CUSTOMER.value, order.customer_id)
        )
        actual_partners = "、".join(sorted({
            _partner_label(line.partner_type, line.partner_id) for line in lines
        }))
        actual_amount = sum((to_decimal(line.debit_l2) for line in lines), _ZERO)
        if not wrong_lines:
            ctx.record_object_result(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                source_document=doc,
                outcome=EVIDENCE_MATCHED,
                expected=expected_amount,
                actual=actual_amount,
                evidence_identity="independent",
                source_refs=order_refs,
                reason="销售单原始客户与该单生效应收凭证往来对象一致",
                scope=order_customer_scope,
            )
            continue
        misattributed = sum(
            (to_decimal(line.debit_l2) for line in wrong_lines), _ZERO)
        order_mismatches.append({
            "order": order,
            "order_customer_id": order.customer_id,
            "partner_ids": sorted({
                line.partner_id for line in wrong_lines
                if line.partner_type == EntityType.CUSTOMER.value and line.partner_id
            }),
            "misattributed": misattributed,
        })
        items.append(_independent_item(
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            category_label="分客户应收账款余额",
            root_cause="receivable_order_customer_mismatch",
            root_cause_label="销售单原始客户与该单生效应收凭证往来对象不一致",
            ledger=ctx.ledger_view,
            earliest_date=_iso_date(order.sale_date_l1),
            source_document=doc,
            related_transactions=[],
            related_vouchers=ctx.voucher_views(effective_moves),
            expected_value=expected_label,
            actual_value=actual_partners,
            difference_amount=_format_money(misattributed) if misattributed else None,
            direction=DIRECTION_UNDERSTATED if misattributed else None,
            basis=(
                f"销售单 {order.order_no} 原始客户为{expected_label}，"
                f"该单生效应收凭证行（科目 {ACCOUNTS_RECEIVABLE} 借方）所挂往来对象为{actual_partners}；"
                "逐单比较客户标识，不按分户净额抵消"
            ),
            handling_entry=entry,
        ))
        ctx.record_object_result(
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            source_document=doc,
            outcome=EVIDENCE_DIFFERENCE,
            expected=expected_amount,
            actual=actual_amount,
            evidence_identity="independent",
            source_refs=order_refs,
            reason="销售单原始客户与该单生效应收凭证往来对象不一致",
            scope=order_customer_scope,
        )
    return order_mismatches


def _customer_balance_skip(reason: str) -> dict:
    """分户余额与销售单共用核对分类，缺口仅适用于客户余额。"""
    return {
        "object": "应收账款分客户核对",
        "reason": reason,
        "categories": ["receivable_by_customer"],
        "source_kinds": [EntityType.CUSTOMER.value],
    }


_AGGREGATE_SOURCE_CONFLICT_CATEGORIES = frozenset({
    "receipt_voucher", "payment_voucher", "receipt_bank_flow", "payment_bank_flow",
    "settlement_target", "settlement_voucher_partner",
    "sale_order_payment_status", "purchase_order_payment_status",
    "order_voucher_amount", "order_voucher_partner", "return_voucher_amount", "return_voucher_partner",
    "opening_voucher_line", "opening_multiple_active", "receivable_by_customer", "payable_by_supplier",
    "cash_flow_voucher_missing", "cash_flow_voucher_mismatch", "cash_flow_unclassified",
    "bank_account_book_movement", "bank_fee_source",
})


def _aggregate_source_conflicts(items: list, sources: list) -> bool:
    """同一原单仍有独立不符时，汇总相等不得用于解除过去的差异。"""
    refs = {SourceRef.of(kind, entity_id) for kind, entity_id in sources}
    refs.discard(None)
    for item in items:
        source = item.get("source_document") or {}
        if (item.get("category") in _AGGREGATE_SOURCE_CONFLICT_CATEGORIES
                and item.get("status") in (ITEM_DIFFERENCE, ITEM_PENDING)
                and SourceRef.of(source.get("kind"), source.get("id")) in refs):
            return True
    return False


def _invalidate_aggregate_matches(ctx: _Context, items: list) -> None:
    """各域逐原单、分户核对都完成后，才能给汇总相等的结果最终正证。

    汇总行先于部分分户检查生成；凭证金额/往来身份也在订单与期初域产生。
    不借两边错额相抵，或跨客商抵消，给历史相等结果解除依据。
    """
    for row in ctx.object_results:
        category = row.get("category")
        if category not in ("gl_receivable_balance", "gl_payable_balance", "gl_bank_balance") or row["outcome"] != EVIDENCE_MATCHED:
            continue
        sources = [(ref.get("source_type"), ref.get("source_id"))
                   for ref in row.get("source_refs") or []]
        party_category = {"gl_receivable_balance": "receivable_by_customer", "gl_payable_balance": "payable_by_supplier",
                          "gl_bank_balance": "bank_account_book_movement"}[category]
        if (_aggregate_source_conflicts(items, sources)
                or any(item.get("category") == party_category
                       and item.get("status") in (ITEM_DIFFERENCE, ITEM_PENDING) for item in items)):
            row["outcome"] = EVIDENCE_UNCOVERED
            row["reason"] = "同范围原单、凭证或分户仍不符；汇总相等不是独立核清依据"


def _record_aggregate_balance(ctx: _Context, items: list, *, category: str,
                              expected: Decimal, actual: Decimal, difference_item,
                              sources: list, scope: str, balance_scope: str,
                              source_complete: bool = True) -> None:
    """保留精确的分项相符证据；期间总额相等不是不同原单抵消的核清依据。"""
    if difference_item is not None:
        difference_item["balance_scope"] = balance_scope
        outcome, reason = "difference", "当前独立范围存在差异"
    elif not source_complete or _aggregate_source_conflicts(items, sources):
        outcome, reason = "uncovered", "该范围存在未核原单或有效凭证差异；不得用汇总抵消销案"
    elif expected != actual:
        outcome, reason = "uncovered", "汇总差异在显示容差内，未取得严格相符证据"
    else:
        outcome, reason = "matched", "同所属账套、同原单定义和同范围分别取数，相符"
    ctx.record_object_result(
        section=SECTION_FUNDS, category=category,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        outcome=outcome, expected=expected, actual=actual,
        evidence_identity="independent", scope=scope, balance_scope=balance_scope,
        source_refs=_source_ref_dicts(sources), reason=reason,
    )


def _check_receivables(ctx: _Context, items: list, skipped: list, mirrors: dict) -> None:
    orders_by_id = {o.id: o for o in ctx.sale_orders}

    # 收款归属：直接挂销售单；或挂有效销项发票，经发票→销售单→客户追溯（带截止日约束）。
    # 无法归属的收款单列，不按客户名称、金额接近、日期相同或备注猜测归属。
    receipts_by_order = defaultdict(list)
    invoice_linked_by_order = defaultdict(list)
    unattributable_receipts = []
    invalid_invoice_orders = set()
    invoice_ids = sorted({
        r.settled_entity_id for r in ctx.receipts
        if r.settled_entity_type == EntityType.INVOICE.value and r.settled_entity_id
    })
    resolved_invoices = {}
    if invoice_ids:
        for _account_id, invoice_id, sale in invoice_linked_customer_sales(
            ctx.db, (ctx.account_id,), tuple(invoice_ids), as_of=ctx.as_of,
        ).all():
            resolved_invoices[invoice_id] = sale
    for receipt in ctx.receipts:
        if receipt.settled_entity_type == EntityType.SALE_ORDER.value and receipt.settled_entity_id:
            order = orders_by_id.get(receipt.settled_entity_id)
            if order is not None:
                receipts_by_order[order.id].append(receipt)
            else:
                unattributable_receipts.append((receipt, "挂销售单但该单不在本次核对范围"))
            continue
        if receipt.settled_entity_type == EntityType.INVOICE.value and receipt.settled_entity_id:
            sale = resolved_invoices.get(receipt.settled_entity_id)
            if sale is not None and sale.id in orders_by_id:
                invoice_linked_by_order[sale.id].append(receipt)
                continue
            invoice = ctx.db.query(models.Invoice).filter(
                models.Invoice.id == receipt.settled_entity_id,
                models.Invoice.account_id == ctx.account_id,
            ).first()
            if (invoice is not None
                    and invoice.related_order_type == EntityType.SALE_ORDER.value
                    and invoice.related_order_id in orders_by_id):
                invalid_invoice_orders.add(invoice.related_order_id)
            unattributable_receipts.append(
                (receipt, "挂发票但发票关联在截止日不成立或缺少有效销售单"))
            continue
        unattributable_receipts.append((receipt, "收款未挂销售单或有效发票"))

    # 逐单收款状态：按有效退货净额与有效收款（含可归属的挂票收款）推导，超收（预收）与跨期不误拦
    for order in ctx.sale_orders:
        order_receipts = (
            receipts_by_order.get(order.id, []) + invoice_linked_by_order.get(order.id, [])
        )
        for receipt in order_receipts:
            _check_cash_voucher_partner(ctx, items, order=order, cash=receipt, receipt=True,
                                        mirror=mirrors.get(receipt.id))
        if order.status != OrderStatus.COMPLETED:
            continue
        for receipt in order_receipts:
            _check_settlement_target(ctx, items, order=order, cash=receipt, receipt=True)
        net_received = sum(
            (to_decimal(r.amount_l1) for r in order_receipts), _ZERO)
        doc = _order_doc(
            order, kind=EntityType.SALE_ORDER.value, kind_label="销售单",
            date_value=order.sale_date_l1,
            lines=_order_lines_view(ctx.sale_items.get(order.id, []), ctx.products),
            route=f"/sales-customers?order_id={order.id}",
        )
        entry = _handling("销售单", [
            {"label": f"查看销售单 {order.order_no}", "route": f"/sales-customers?order_id={order.id}"},
            {"label": "查看收款流水", "route": "/funds/transactions"},
        ])
        item = _payment_status_item(
            ctx=ctx, order=order, purchase=False,
            settled=net_received, actual_status=order.payment_status,
            category="sale_order_payment_status",
            category_label="销售单收款状态",
            root_cause="sale_order_payment_status_mismatch",
            root_cause_label="按有效收款净额推导的收款状态，与单据记录状态不一致",
            doc=doc,
            related_transactions=[
                {
                    "kind": EntityType.RECEIPT.value, "id": r.id,
                    "date": _iso_date(r.receipt_date_l1),
                    "amount": _format_money(r.amount_l1),
                }
                for r in order_receipts
            ],
            entry=entry,
            earliest_date=_iso_date(order.sale_date_l1),
        )
        if item is None:
            continue
        if item["status"] == ITEM_DIFFERENCE:
            if unattributable_receipts:
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": "存在无法归属的收款，逐单收款状态无法独立推导，未复核",
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
            if order.id in invalid_invoice_orders:
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": "挂发票收款在截止日的发票关联不成立，逐单收款状态无法独立推导，未复核",
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
            if (ctx.as_of is not None
                    and _has_post_cutoff_activity(ctx, "sale", order.id)):
                skipped.append({
                    "object": f"销售单 {order.order_no} 收款状态",
                    "reason": (
                        "截止日后仍有收退款或退货记录，当前单据收款状态无法还原为截止日状态，"
                        "未复核"
                    ),
                    "categories": ["sale_order_payment_status"],
                    "source_ids": [order.id],
                })
                continue
        items.append(item)

    if ctx.ledger_id is None:
        skipped.append({
            "object": "应收账款总账核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_receivable_balance", "receivable_by_customer"],
        })
        return
    order_mismatches = _check_sale_order_customers(ctx, items)
    ar_lines = ctx.ar_gl_lines()
    known_sources = {
        EntityType.SALE_ORDER.value,
        EntityType.SALE_RETURN.value,
        EntityType.RECEIPT.value,
        EntityType.OPENING_BALANCE.value,
        EntityType.REVERSE_ENTRY.value,
    }
    unknown = set()
    for move, _line in ar_lines:
        source_type = move.source_type
        if source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, _journal_source(move),
                _journal_source(original) if original is not None else None)
            source_type = (fact.original_source.source_type if fact.status == CONFIRMED
                           else "reverse_entry:unknown")
        if source_type not in known_sources:
            unknown.add(source_type)
    if unknown:
        skipped.append({
            "object": "应收账款总账核对",
            "reason": f"总账应收存在其他来源（{'、'.join(sorted(str(x) for x in unknown))}），本次只核对订单、退货与收款的明细一致性",
            **({"kind": SKIP_KIND_KEY_FACT_MISSING}
               if "reverse_entry:unknown" in unknown or None in unknown else {}),
            "categories": ["gl_receivable_balance"],
        })
        skipped.append(_customer_balance_skip("总账应收含其他来源，无法独立推算分客户余额"))
        return

    # 汇总层级
    opening_ar = sum((to_decimal(ob.accounts_receivable_l1) for ob in ctx.opening_balances), _ZERO)
    orders_total = sum(
        (to_decimal(o.total_price_l1) for o in ctx.sale_orders
         if o.status == OrderStatus.COMPLETED), _ZERO)
    returns_total = sum(
        (to_decimal(r.total_with_tax_l1) for r in ctx.sale_returns if r.status == "posted"), _ZERO)
    receipts_total = sum((to_decimal(r.amount_l1) for r in ctx.receipts), _ZERO)
    expected_ar = opening_ar + orders_total - returns_total - receipts_total
    gl_ar = ctx.gl_balances[ACCOUNTS_RECEIVABLE]
    ar_item = _difference_item(
        kind="money", expected=expected_ar, actual=gl_ar,
        higher_is_overstated=True,
        section=SECTION_FUNDS,
        category="gl_receivable_balance",
        category_label="总账应收账款余额",
        root_cause="gl_receivable_balance_mismatch",
        root_cause_label="按销售单、销售退货与收款净额推导的应收余额，与总账应收科目余额不一致",
        ledger=ctx.ledger_view,
        earliest_date=None,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        related_transactions=[],
        related_vouchers=[],
        basis=(
            f"期初应收 {_format_money(opening_ar)} + 有效销售单价税合计 {_format_money(orders_total)} "
            f"- 有效销售退货 {_format_money(returns_total)} - 收款净额 {_format_money(receipts_total)} "
            f"= {_format_money(expected_ar)} 元，与总账应收科目余额比较"
        ),
        handling_entry=_handling("总账应收账款", [
            {"label": "查看总账凭证", "route": "/finance/books"},
            {"label": "查看销售单", "route": "/sales-customers"},
        ]),
    )
    if ar_item is not None:
        items.append(ar_item)
    ar_sources = (
        [(EntityType.OPENING_BALANCE.value, row.id) for row in ctx.opening_balances]
        + [(EntityType.SALE_ORDER.value, row.id) for row in ctx.sale_orders]
        + [(EntityType.SALE_RETURN.value, row.id) for row in ctx.sale_returns]
        + [(EntityType.RECEIPT.value, row.id) for row in ctx.receipts]
    )
    _record_aggregate_balance(
        ctx, items, category="gl_receivable_balance", expected=expected_ar, actual=gl_ar,
        difference_item=ar_item, sources=ar_sources, balance_scope="full_account",
        scope="按期初、销售单、销售退货及收款原单独立取数，与同账套总账应收科目比较",
    )

    if opening_ar != 0:
        skipped.append(_customer_balance_skip("期初应收账款无客户分户依据，无法独立推算分客户余额"))
        return
    if unattributable_receipts:
        detail = "；".join(
            f"收款 #{receipt.id} {_format_money(receipt.amount_l1)} 元（{reason}）"
            for receipt, reason in unattributable_receipts[:5]
        )
        if len(unattributable_receipts) > 5:
            detail += f" 等共 {len(unattributable_receipts)} 笔"
        skipped.append(_customer_balance_skip(
            f"存在无法归属到客户的收款（{detail}），无法独立推算分客户余额"
        ))
        return

    expected_by_customer = defaultdict(lambda: _ZERO)
    customer_refs = defaultdict(list)
    for order in ctx.sale_orders:
        if order.status == OrderStatus.COMPLETED and order.customer_id:
            expected_by_customer[order.customer_id] += to_decimal(order.total_price_l1)
            customer_refs[order.customer_id].append((EntityType.SALE_ORDER.value, order.id))
    for ret in ctx.sale_returns:
        if ret.status == "posted" and ret.customer_id:
            expected_by_customer[ret.customer_id] -= to_decimal(ret.total_with_tax_l1)
            customer_refs[ret.customer_id].append((EntityType.SALE_RETURN.value, ret.id))
    for order_id, attributed_receipts in (
        list(receipts_by_order.items()) + list(invoice_linked_by_order.items())
    ):
        order = orders_by_id.get(order_id)
        if order is None or not order.customer_id:
            continue
        for receipt in attributed_receipts:
            expected_by_customer[order.customer_id] -= to_decimal(receipt.amount_l1)
            customer_refs[order.customer_id].append((EntityType.RECEIPT.value, receipt.id))
            if (receipt.settled_entity_type == EntityType.INVOICE.value
                    and receipt.settled_entity_id):
                customer_refs[order.customer_id].append(
                    (EntityType.INVOICE.value, receipt.settled_entity_id))
    actual_by_customer = defaultdict(lambda: _ZERO)
    unassigned_ar_count = 0
    unassigned_ar_net = _ZERO
    for _move, line in ar_lines:
        if line.partner_type != EntityType.CUSTOMER.value:
            continue
        # partner_id 为 None/0 表示凭证未挂客户主数据（如仅有往来名称文本的快速单据）：
        # 不能静默跳过，计入显式缺口（行数与净额），分客户口径未覆盖部分只由汇总层级核对兜底。
        if not line.partner_id:
            unassigned_ar_count += 1
            unassigned_ar_net += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
            continue
        actual_by_customer[line.partner_id] += signed_by_side(
            to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
    if unassigned_ar_count:
        # 部分缺口：已挂客户的应收仍逐户比对，这里不声明 categories，
        # 避免把其他客户已复核的差异一并标成未复核
        skipped.append({
            "object": "应收账款分客户核对",
            "reason": (
                f"总账应收有 {unassigned_ar_count} 行未挂客户主数据（partner_id 为空/0），"
                f"净额 {_format_money(unassigned_ar_net)} 元未纳入分客户比对，"
                "仅由总账汇总层级核对；需分客户核对时请补挂客户"
            ),
        })

    customer_ids = sorted(set(expected_by_customer) | set(actual_by_customer))
    account_customer_ids = {
        row[0] for row in ctx.db.query(models.Customer.id).filter(
            models.Customer.account_id == ctx.account_id).all()
    }
    customer_scope = (
        "按客户汇总有效销售单、销售退货、直接挂订单收款及经有效销项发票追溯归属的收款净额，"
        "与总账应收分户余额比较"
    )
    for customer_id in sorted(set(customer_ids) | account_customer_ids):
        expected = expected_by_customer[customer_id] if customer_id in expected_by_customer else _ZERO
        actual = actual_by_customer[customer_id] if customer_id in actual_by_customer else _ZERO
        has_difference = abs(expected - actual) > MONEY_TOLERANCE
        customer = ctx.customer(customer_id)
        doc = {
            "kind": EntityType.CUSTOMER.value,
            "kind_label": "客户",
            "id": customer_id,
            "no": customer.name if customer else f"客户 #{customer_id}",
            "found": customer is not None,
            "name": customer.name if customer else None,
            "date": None,
            "status": None,
            "status_label": None,
            "route": "/sales-customers",
            "route_label": f"客户 {customer.name if customer else '#' + str(customer_id)}",
            "lines": [],
        }
        related_transactions = []
        notes = []
        for mismatch in order_mismatches:
            order = mismatch["order"]
            if mismatch["order_customer_id"] == customer_id:
                related_transactions.append({
                    "kind": EntityType.SALE_ORDER.value, "id": order.id,
                    "no": order.order_no, "date": _iso_date(order.sale_date_l1),
                    "amount": _format_money(mismatch["misattributed"]),
                })
                notes.append(
                    f"销售单 {order.order_no} 原单客户为本客户，应收取凭挂到其他往来对象")
            elif customer_id in mismatch["partner_ids"]:
                related_transactions.append({
                    "kind": EntityType.SALE_ORDER.value, "id": order.id,
                    "no": order.order_no, "date": _iso_date(order.sale_date_l1),
                    "amount": _format_money(mismatch["misattributed"]),
                })
                notes.append(
                    f"销售单 {order.order_no} 应收取凭挂到本客户，原单客户为其他客户")
        if has_difference:
            items.append(_independent_item(
                section=SECTION_FUNDS,
                category="receivable_by_customer",
                category_label="分客户应收账款余额",
                root_cause="receivable_by_customer_mismatch",
                root_cause_label="按该客户销售单、退货与可归属收款推导的应收余额，与总账分户余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=related_transactions,
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=_format_money(actual),
                difference_amount=_format_money(abs(actual - expected)),
                direction=_direction(expected, actual, higher_is_overstated=True),
                basis=(
                    "按客户汇总有效销售单、销售退货、订单挂账收款及经有效销项发票归属的收款净额，"
                    "与总账应收分户余额比较；负余额为超收挂预收"
                ),
                handling_entry=_handling("分客户应收", [
                    {"label": "查看总账凭证", "route": "/finance/books"},
                    {"label": "查看销售单", "route": "/sales-customers"},
                ]),
                notes=notes,
            ))
        involved_order_mismatch = any(
            mismatch["order_customer_id"] == customer_id
            or customer_id in mismatch["partner_ids"]
            for mismatch in order_mismatches
        )
        if has_difference:
            outcome = EVIDENCE_DIFFERENCE
            reason = "按该客户销售单、退货与可归属收款推导的应收余额，与总账分户余额不一致"
        elif involved_order_mismatch:
            outcome = EVIDENCE_UNCOVERED
            reason = "该客户存在逐单客户归属不符，分户净额相符不能证明明细已核清"
        elif unassigned_ar_count:
            outcome = EVIDENCE_UNCOVERED
            reason = (
                f"总账应收有 {unassigned_ar_count} 行未挂客户主数据，"
                "无法证明该客户不受这些行影响"
            )
        else:
            outcome = EVIDENCE_MATCHED
            reason = "按该客户销售单、退货与可归属收款推导的应收余额与总账分户余额一致"
        ctx.record_object_result(
            section=SECTION_FUNDS,
            category="receivable_by_customer",
            source_document=doc,
            outcome=outcome,
            expected=expected,
            actual=actual,
            evidence_identity="independent",
            source_refs=_source_ref_dicts(
                [(EntityType.CUSTOMER.value, customer_id)] + customer_refs.get(customer_id, [])
            ),
            reason=reason,
            scope=customer_scope,
        )


_AP_OTHER_SOURCE_LABELS = {
    EntityType.EXPENSE.value: "费用单",
    EntityType.FIXED_ASSET.value: "固定资产",
    EntityType.FIXED_ASSET_PURCHASE.value: "固定资产采购",
    "payment:fixed_asset": "固定资产付款",
    "payment:expense": "费用付款",
    "payment:salary": "工资付款",
    "payment:tax": "缴税付款",
    "payment:unknown": "付款（付款记录缺失或不在截止日范围内）",
    "payment:purchase_unknown": "采购类付款（核销对象未核实）",
    "reverse_entry:unknown": "冲红凭证（原凭证未核实）",
    "purchase_return:unknown": "采购退货（原采购责任科目未核实）",
}


def _ap_source_label(source: str) -> str:
    return _AP_OTHER_SOURCE_LABELS.get(source, source)


def _ap_payment_source(payment, order_map: dict, fixed_asset_ids: set, account_id: int) -> str:
    """采购类付款共用明确原单的归属事实，预期数仍从原订单/付款独立计算。"""
    if payment is None:
        return "payment:unknown"
    if payment.payment_type != PAYMENT_TYPE_PURCHASE:
        return f"payment:{payment.payment_type}"
    source = owned_document(EntityType.PAYMENT.value, payment.id,
                            payment.account_id, payment.payment_date_l1)
    declared = strict_document_ref(payment.settled_entity_type, payment.settled_entity_id)
    observed = None
    if payment.settled_entity_type == EntityType.PURCHASE_ORDER.value:
        order = order_map.get(payment.settled_entity_id)
        if order is not None:
            observed = owned_document(EntityType.PURCHASE_ORDER.value, order.id, order.account_id,
                                      order.purchase_date_l1)
    elif (payment.settled_entity_type == EntityType.FIXED_ASSET.value
          and payment.settled_entity_id in fixed_asset_ids):
        # 资产 ID 已在本账套独立查询确认；折旧日不能冒充真实付款日期。
        observed = owned_document(EntityType.FIXED_ASSET.value, payment.settled_entity_id, account_id)
    fact = assess_settlement_source(account_id, source, declared, observed)
    if not fact.confirmed:
        return "payment:purchase_unknown"
    if fact.observed_target.ref.matches(EntityType.PURCHASE_ORDER):
        return EntityType.PAYMENT.value
    return "payment:fixed_asset"


def _journal_source(move) -> JournalSource:
    return JournalSource(
        ledger_id=move.ledger_id, move_id=move.id,
        source=strict_document_ref(move.source_type, move.source_id),
        business_date=move.date_l1, is_reversal=bool(move.is_reversal),
        state=move.state, reversed_entry_id=move.reversed_entry_id,
    )


def _check_payables(ctx: _Context, items: list, skipped: list, mirrors: dict) -> None:
    order_map = {o.id: o for o in ctx.purchase_orders}
    payments_by_order = defaultdict(list)
    for payment in ctx.payments:
        if payment.settled_entity_type == EntityType.PURCHASE_ORDER.value and payment.settled_entity_id:
            payments_by_order[payment.settled_entity_id].append(payment)

    # 指定截止日也核对能复核的付款状态：按截止日前有效付款重算应有状态（#493）
    for order in ctx.purchase_orders:
        if order.payment_method == PaymentMethod.PRIVATE_ADVANCE:
            continue
        order_payments = [
            p for p in payments_by_order.get(order.id, [])
            if p.payment_type == PAYMENT_TYPE_PURCHASE
        ]
        for payment in order_payments:
            _check_cash_voucher_partner(ctx, items, order=order, cash=payment, receipt=False,
                                        mirror=mirrors.get(payment.id))
        if order.status != OrderStatus.COMPLETED:
            continue
        for payment in order_payments:
            _check_settlement_target(ctx, items, order=order, cash=payment, receipt=False)
        paid = sum((to_decimal(p.amount_l1) for p in order_payments), _ZERO)
        doc = _order_doc(
            order, kind=EntityType.PURCHASE_ORDER.value, kind_label="采购单",
            date_value=order.purchase_date_l1,
            lines=_order_lines_view(ctx.purchase_items.get(order.id, []), ctx.products),
            route=f"/supply-chain?order_id={order.id}",
        )
        entry = _handling("采购单", [
            {"label": f"查看采购单 {order.order_no}", "route": f"/supply-chain?order_id={order.id}"},
            {"label": "查看付款流水", "route": "/funds/transactions"},
        ])
        item = _payment_status_item(
            ctx=ctx, order=order, purchase=True,
            settled=paid, actual_status=order.payment_status,
            category="purchase_order_payment_status",
            category_label="采购单付款状态",
            root_cause="purchase_order_payment_status_mismatch",
            root_cause_label="按有效付款净额推导的付款状态，与单据记录状态不一致",
            doc=doc,
            related_transactions=[
                {
                    "kind": EntityType.PAYMENT.value, "id": p.id,
                    "date": _iso_date(p.payment_date_l1),
                    "amount": _format_money(p.amount_l1),
                }
                for p in order_payments
            ],
            entry=entry,
            earliest_date=_iso_date(order.purchase_date_l1),
        )
        if item is None:
            continue
        if (item["status"] == ITEM_DIFFERENCE and ctx.as_of is not None
                and _has_post_cutoff_activity(ctx, "purchase", order.id)):
            skipped.append({
                "object": f"采购单 {order.order_no} 付款状态",
                "reason": (
                    "截止日后仍有收付款或退货记录，当前单据付款状态无法还原为截止日状态，"
                    "未复核"
                ),
                "categories": ["purchase_order_payment_status"],
                "source_ids": [order.id],
            })
            continue
        items.append(item)

    if ctx.ledger_id is None:
        skipped.append({
            "object": "应付账款总账核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_payable_balance"],
        })
        return
    ap_lines = ctx.ap_gl_lines()
    asset_refs = {
        p.settled_entity_id for p in ctx.payments
        if p.payment_type == PAYMENT_TYPE_PURCHASE
        and p.settled_entity_type == EntityType.FIXED_ASSET.value
        and p.settled_entity_id
    }
    # 资产开始折旧日期不是付款业务日期；这里仅核实资产属于本账本，
    # 款项/凭证是否在截止日内由 ctx 的独立日期过滤决定。
    fixed_asset_ids = {row[0] for row in ctx.db.query(models.FixedAsset.id).filter(
        models.FixedAsset.account_id == ctx.account_id,
        models.FixedAsset.id.in_(asset_refs),
    )} if asset_refs else set()
    payment_sources = {
        p.id: _ap_payment_source(p, order_map, fixed_asset_ids, ctx.account_id) for p in ctx.payments
    }
    # 正向和冲销镜像均按原采购单认定应付科目。公司挂账采购后由个人代付，
    # 实际仍借 2202、贷 2241；已按个人垫付入账的采购清的是 2241。
    purchase_ap_payments = [
        p for p in ctx.payments
        if payment_sources[p.id] == EntityType.PAYMENT.value
        and order_map[p.settled_entity_id].payment_method != PaymentMethod.PRIVATE_ADVANCE
    ]
    purchase_sources = {
        EntityType.PURCHASE_ORDER.value,
        EntityType.PURCHASE_RETURN.value,
        EntityType.PURCHASE_INVOICE_SUPPLEMENT.value,
        EntityType.PAYMENT.value,
        EntityType.OPENING_BALANCE.value,
    }
    # 按来源分项：采购、退货与采购付款来源独立核对；费用/资产等其他来源单列跳过清单（#488）。
    return_scopes={ret.id:_purchase_return_expected_scope(ctx,ret,order_map)[0]
                   for ret in ctx.purchase_returns if ret.status=='posted'}
    purchase_ap_rets=[ret for ret in ctx.purchase_returns if return_scopes.get(ret.id)==ACCOUNTS_PAYABLE]
    unknown_return_ids={identity for identity,code in return_scopes.items() if code is None}
    purchase_ap_lines = []
    other_sources = defaultdict(lambda: _ZERO)
    for move, line in ap_lines:
        source_type, source_id = move.source_type, move.source_id
        if source_type == EntityType.REVERSE_ENTRY.value:
            original = ctx.moves_by_id.get(move.reversed_entry_id)
            fact = assess_reversal_origin(
                ctx.ledger_id, _journal_source(move),
                _journal_source(original) if original is not None else None)
            if fact.status == CONFIRMED:
                source_type, source_id = fact.original_source.source_type, fact.original_source.source_id
            else:
                source_type = "reverse_entry:unknown"
        if source_type == EntityType.PAYMENT.value:
            source_type = payment_sources.get(source_id, "payment:unknown")
        if source_type == EntityType.PURCHASE_RETURN.value and (
                source_id not in return_scopes or source_id in unknown_return_ids):
            source_type = "purchase_return:unknown"
        if source_type in purchase_sources:
            purchase_ap_lines.append((move, line))
        else:
            other_sources[source_type] += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
    if other_sources:
        detail = "、".join(
            f"{_ap_source_label(source)} {_format_money(balance)} 元"
            for source, balance in sorted(other_sources.items())
        )
        skipped.append({
            "object": "应付账款其他来源核对",
            "reason": (
                f"总账应付存在费用/资产等其他来源（{detail}），"
                "未纳入采购来源核对；采购、退货与付款来源继续独立核对"
            ),
        })

    opening_ap = sum((to_decimal(ob.accounts_payable_l1) for ob in ctx.opening_balances), _ZERO)
    orders_total = sum(
        (to_decimal(o.total_price_l1) for o in ctx.purchase_orders
         if o.status == OrderStatus.COMPLETED
         and o.payment_method != PaymentMethod.PRIVATE_ADVANCE), _ZERO)
    returns_total = sum(
        (to_decimal(r.total_with_tax_l1) for r in purchase_ap_rets), _ZERO)
    payments_total = sum((to_decimal(p.amount_l1) for p in purchase_ap_payments), _ZERO)
    # 总账应付余额为贷方余额：credit - debit；只取采购来源，与应有数同口径
    gl_ap = sum(
        (signed_by_side(to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
         for _move, line in purchase_ap_lines),
        _ZERO,
    )
    expected_ap = opening_ap + orders_total - returns_total - payments_total
    ap_item = _difference_item(
        kind="money", expected=expected_ap, actual=gl_ap,
        higher_is_overstated=True,
        section=SECTION_FUNDS,
        category="gl_payable_balance",
        category_label="总账应付账款余额",
        root_cause="gl_payable_balance_mismatch",
        root_cause_label="按采购单、采购退货与付款净额推导的应付余额，与总账应付科目余额不一致",
        ledger=ctx.ledger_view,
        earliest_date=None,
        source_document=_ledger_doc(ctx.ledger_id, ctx.account),
        related_transactions=[],
        related_vouchers=[],
        basis=(
            f"期初应付 {_format_money(opening_ap)} + 有效采购单价税合计 {_format_money(orders_total)} "
            f"- 有效采购退货 {_format_money(returns_total)} - 付款净额 {_format_money(payments_total)} "
            f"= {_format_money(expected_ap)} 元，与总账应付科目"
            f"{'采购来源' if other_sources else ''}贷方余额比较"
        ),
        handling_entry=_handling("总账应付账款", [
            {"label": "查看总账凭证", "route": "/finance/books"},
            {"label": "查看采购单", "route": "/supply-chain"},
        ]),
    )
    if ap_item is not None:
        items.append(ap_item)

    unlinked_payments = [
        p for p in ctx.payments if payment_sources[p.id] == "payment:purchase_unknown"
    ]
    unknown_sources = {"payment:unknown", "payment:purchase_unknown", "reverse_entry:unknown", "purchase_return:unknown"}
    ap_sources = (
        [(EntityType.OPENING_BALANCE.value, row.id) for row in ctx.opening_balances]
        + [(EntityType.PURCHASE_ORDER.value, row.id) for row in ctx.purchase_orders
           if row.payment_method != PaymentMethod.PRIVATE_ADVANCE]
        + [(EntityType.PURCHASE_RETURN.value, row.id) for row in ctx.purchase_returns]
        + [(EntityType.PAYMENT.value, row.id) for row in purchase_ap_payments]
    )
    # 任何已知的非采购分录仍说明全科目范围没有被独立重算。它的净额为零也
    # 不能把采购范围相符写成全2202独立相符；采购子范围仍有独立比对和历史依据。
    return_source_uncovered={ret.id for ret in purchase_ap_rets
                            if ctx.purchase_return_amount_coverage.get(ret.id)!=EVIDENCE_MATCHED}
    source_complete = not bool(unlinked_payments or unknown_return_ids or return_source_uncovered or unknown_sources.intersection(other_sources))
    balance_scope = "purchase_sources_only" if other_sources or not source_complete else "full_account"
    _record_aggregate_balance(
        ctx, items, category="gl_payable_balance", expected=expected_ap, actual=gl_ap,
        difference_item=ap_item, sources=ap_sources, balance_scope=balance_scope,
        source_complete=source_complete,
        scope="按期初应付、有效商品采购、采购退货及明确商品采购付款原单独立取数，与总账2202采购来源比较",
    )
    if return_source_uncovered:
        skipped.append({'object':'采购退货来源独立核对','reason':'部分采购退货原责任来源或凭证依据尚未完整；已知采购范围仍独立比金额，不能作为全范围相符证据',
                        'categories':['gl_payable_balance'],'source_ids':sorted(return_source_uncovered)})
    if unlinked_payments or unknown_return_ids or unknown_sources.intersection(other_sources):
        # 已确定采购来源仍按独立证据比对；无法追溯的旧来源不作为整账相符
        # 证明，也不把此前异常因核对范围缩小而标为已更正。
        skipped.append({
            "object": "应付账款未核来源",
            "reason": "存在未能核实原采购单、退货、资产或付款/冲红凭证的来源，采购范围不完整；已知采购仍独立核对",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": ["gl_payable_balance"],
        })

    if opening_ap != 0:
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": "期初应付账款无供应商分户依据，只确认总账汇总层级",
            "categories": ["payable_by_supplier"],
        })
        return
    if unlinked_payments or unknown_return_ids or unknown_sources.intersection(other_sources):
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": "存在原单或付款来源未核实的记录，分供应商口径无法独立归属，只核对已知采购汇总层级",
            "categories": ["payable_by_supplier"],
        })
        return
    expected_by_supplier = defaultdict(lambda: _ZERO)
    for order in ctx.purchase_orders:
        if (order.status == OrderStatus.COMPLETED and order.supplier_id
                and order.payment_method != PaymentMethod.PRIVATE_ADVANCE):
            expected_by_supplier[order.supplier_id] += to_decimal(order.total_price_l1)
    for ret in purchase_ap_rets:
        original=order_map[ret.original_order_id]
        if original.supplier_id:
            expected_by_supplier[original.supplier_id]-=to_decimal(ret.total_with_tax_l1)
    for payment in purchase_ap_payments:
        order = order_map[payment.settled_entity_id]
        if order.supplier_id:
            expected_by_supplier[order.supplier_id] -= to_decimal(payment.amount_l1)
    actual_by_supplier = defaultdict(lambda: _ZERO)
    unassigned_ap_count = 0
    unassigned_ap_net = _ZERO
    for _move, line in purchase_ap_lines:
        if line.partner_type != EntityType.SUPPLIER.value:
            continue
        # partner_id 为 None/0 表示凭证未挂供应商主数据（如仅有往来名称文本的快速单据）：
        # 不能静默跳过，计入显式缺口（行数与净额），分供应商口径未覆盖部分只由汇总层级核对兜底。
        if not line.partner_id:
            unassigned_ap_count += 1
            # 应付为贷方余额：credit - debit
            unassigned_ap_net += signed_by_side(
                to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
            continue
        # 应付为贷方余额：credit - debit
        actual_by_supplier[line.partner_id] += signed_by_side(
            to_decimal(line.debit_l2), to_decimal(line.credit_l2), "credit_net")
    if unassigned_ap_count:
        # 部分缺口：已挂供应商的应付仍逐户比对，这里不声明 categories，
        # 避免把其他供应商已复核的差异一并标成未复核
        skipped.append({
            "object": "应付账款分供应商核对",
            "reason": (
                f"总账应付有 {unassigned_ap_count} 行未挂供应商主数据（partner_id 为空/0），"
                f"净额 {_format_money(unassigned_ap_net)} 元未纳入分供应商比对，"
                "仅由总账汇总层级核对；需分供应商核对时请补挂供应商"
            ),
        })
    supplier_ids = sorted(set(expected_by_supplier) | set(actual_by_supplier))
    account_supplier_ids = {
        row[0] for row in ctx.db.query(models.Supplier.id).filter(
            models.Supplier.account_id == ctx.account_id).all()
    }
    supplier_refs = defaultdict(list)
    for order in ctx.purchase_orders:
        if order.supplier_id:
            supplier_refs[order.supplier_id].append((EntityType.PURCHASE_ORDER.value, order.id))
    for ret in purchase_ap_rets:
        original=order_map[ret.original_order_id]
        if original.supplier_id:
            supplier_refs[original.supplier_id].append((EntityType.PURCHASE_RETURN.value,ret.id))
    for payment in purchase_ap_payments:
        order = order_map[payment.settled_entity_id]
        if order.supplier_id:
            supplier_refs[order.supplier_id].append((EntityType.PAYMENT.value, payment.id))
    supplier_scope = "按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较"
    for supplier_id in sorted(set(supplier_ids) | account_supplier_ids):
        expected = expected_by_supplier[supplier_id] if supplier_id in expected_by_supplier else _ZERO
        actual = actual_by_supplier[supplier_id] if supplier_id in actual_by_supplier else _ZERO
        has_difference = abs(expected - actual) > MONEY_TOLERANCE
        supplier = ctx.db.query(models.Supplier).filter(
            models.Supplier.id == supplier_id,
            models.Supplier.account_id == ctx.account_id,
        ).first()
        doc = {
            "kind": EntityType.SUPPLIER.value,
            "kind_label": "供应商",
            "id": supplier_id,
            "no": supplier.name if supplier else f"供应商 #{supplier_id}",
            "found": supplier is not None,
            "name": supplier.name if supplier else None,
            "date": None,
            "status": None,
            "status_label": None,
            "route": "/supply-chain",
            "route_label": f"供应商 {supplier.name if supplier else '#' + str(supplier_id)}",
            "lines": [],
        }
        if has_difference:
            items.append(_independent_item(
                section=SECTION_FUNDS,
                category="payable_by_supplier",
                category_label="分供应商应付账款余额",
                root_cause="payable_by_supplier_mismatch",
                root_cause_label="按该供应商采购单、退货与付款推导的应付余额，与总账分户余额不一致",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=_format_money(actual),
                difference_amount=_format_money(abs(actual - expected)),
                direction=_direction(expected, actual, higher_is_overstated=True),
                basis="按供应商汇总有效采购单、采购退货与订单挂账付款净额，与总账应付分户余额比较",
                handling_entry=_handling("分供应商应付", [
                    {"label": "查看总账凭证", "route": "/finance/books"},
                    {"label": "查看采购单", "route": "/supply-chain"},
                ]),
            ))
        if has_difference:
            outcome = EVIDENCE_DIFFERENCE
            reason = "按该供应商采购单、退货与可归属付款推导的应付余额，与总账分户余额不一致"
        elif unassigned_ap_count:
            outcome = EVIDENCE_UNCOVERED
            reason = (
                f"总账应付有 {unassigned_ap_count} 行未挂供应商主数据，"
                "无法证明该供应商不受这些行影响"
            )
        else:
            outcome = EVIDENCE_MATCHED
            reason = "按该供应商采购单、退货与可归属付款推导的应付余额与总账分户余额一致"
        ctx.record_object_result(
            section=SECTION_FUNDS,
            category="payable_by_supplier",
            source_document=doc,
            outcome=outcome,
            expected=expected,
            actual=actual,
            evidence_identity="independent",
            source_refs=_source_ref_dicts(
                [(EntityType.SUPPLIER.value, supplier_id)] + supplier_refs.get(supplier_id, [])
            ),
            reason=reason,
            scope=supplier_scope,
        )


# ── 期初与报表 ──────────────────────────────────────────────


def _opening_expected_lines(opening) -> dict:
    """按期初字段与方向推导应有分录：负值按反方向落行（亏损方向）。"""
    lines = defaultdict(lambda: {"debit": _ZERO, "credit": _ZERO})
    for code, field in OPENING_DEBITS:
        value = to_decimal(getattr(opening, f"{field}_l1"))
        if value > 0:
            lines[code]["debit"] += value
        elif value < 0:
            lines[code]["credit"] += -value
    for code, field in OPENING_CREDITS:
        value = to_decimal(getattr(opening, f"{field}_l1"))
        if value > 0:
            lines[code]["credit"] += value
        elif value < 0:
            lines[code]["debit"] += -value
    return {code: (row["debit"], row["credit"]) for code, row in lines.items()}


def _opening_report_values(ctx: _Context, opening) -> dict:
    """报表解释口径：只含期初生效凭证、不含起始日及其后日常业务。

    只认 opening_balance 源凭证：期初日期之前的其他业务凭证（如 12 月购置固定资产）
    属于期初日前的日常业务，不应被算进「期初只计一次」的解释里。
    """
    start = datetime.combine(opening.date_l1, time.min)
    view = LedgerSnapshot(
        ctx.db, ctx.account_id,
        bs_cutoff=start, opening_at=start,
        only_source_types=(EntityType.OPENING_BALANCE.value,),
    )
    expected_assets = (
        to_decimal(opening.cash_balance_l1)
        + to_decimal(opening.bank_balance_l1)
        + to_decimal(opening.accounts_receivable_l1)
        + to_decimal(opening.inventory_value_l1)
        + to_decimal(opening.fixed_assets_original_l1)
        - to_decimal(opening.accumulated_depreciation_l1)
        + to_decimal(opening.intangible_assets_original_l1)
        - to_decimal(opening.accumulated_amortization_l1)
    )
    expected_liabilities = (
        to_decimal(opening.accounts_payable_l1)
        + to_decimal(opening.tax_payable_l1)
        + to_decimal(opening.long_term_borrowings_l1)
    )
    expected_equity = to_decimal(opening.paid_in_capital_l1) + to_decimal(opening.retained_earnings_l1)
    mode = "report_engine"
    try:
        result = ReportEngine().execute(BALANCE_SHEET, view)
        actual_assets = to_decimal(result.get("total_assets"))
        actual_liabilities = to_decimal(result.get("total_liabilities"))
        actual_equity = to_decimal(result.get("total_equity"))
        actual_retained = to_decimal(result.get("retained_earnings"))
    except BusinessError as exc:
        if exc.code != ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
            raise
        mode = "ledger_balances"
        actual_assets = (
            view.bal(CASH_ON_HAND) + view.bal(BANK_DEPOSITS) + view.bal(ACCOUNTS_RECEIVABLE)
            + view.bal(INVENTORY_GOODS) + view.bal(FIXED_ASSETS) + view.bal(ACCUMULATED_DEPRECIATION)
            + view.bal(INTANGIBLE_ASSETS) + view.bal(ACCUMULATED_AMORTIZATION)
        )
        actual_liabilities = (
            view.crd(ACCOUNTS_PAYABLE) + view.crd(TAXES_PAYABLE) + view.crd(LONG_TERM_LOANS)
        )
        actual_retained = (
            view.crd(PROFIT_FOR_YEAR) + view.crd(PROFIT_DISTRIBUTION) + view.crd(RETAINED_EARNINGS)
        )
        actual_equity = (
            view.crd(PAID_IN_CAPITAL) + view.crd(CAPITAL_RESERVE) + view.crd(SURPLUS_RESERVE)
            + actual_retained
        )
    return {
        "mode": mode,
        "opening_balance_id": opening.id,
        "opening_date": _iso_date(opening.date_l1),
        "expected": {
            "total_assets": _parse_money(expected_assets),
            "total_liabilities": _parse_money(expected_liabilities),
            "total_equity": _parse_money(expected_equity),
            "retained_earnings": _parse_money(to_decimal(opening.retained_earnings_l1)),
        },
        "actual": {
            "total_assets": _parse_money(actual_assets),
            "total_liabilities": _parse_money(actual_liabilities),
            "total_equity": _parse_money(actual_equity),
            "retained_earnings": _parse_money(actual_retained),
        },
    }


# ── 现金流：逐笔凭证核对、未分类单列与差额解释 ──────────────────────


def _signed_flow_amount(direction: str, amount) -> Decimal:
    value = to_decimal(amount)
    return value if direction == TransactionType.INFLOW else -value


def _parse_reversal_doc_id(description: Optional[str], prefix: str) -> Optional[int]:
    text = (description or "").strip()
    if not text.startswith(prefix):
        return None
    tail = text[len(prefix):].strip()
    if not tail.isdigit():
        return None
    return int(tail)


def _flow_voucher_expectation(*, kind: str, signed_amount: Decimal, is_reversed: bool) -> Decimal:
    """流水应有凭证净影响：现金流水冲红后归零；银行流水冲销是独立镜像行，各自对应正向/冲红凭证。"""
    if kind == EntityType.CASH_FLOW.value and is_reversed:
        return _ZERO
    return signed_amount


def _diff_breakdown(diff: Decimal, components: list) -> tuple:
    explained = sum((to_decimal(row["amount"]) for row in components), _ZERO)
    residual = _parse_money(to_decimal(diff) - explained)
    return _parse_money(explained), residual, abs(residual) <= MONEY_TOLERANCE


def _date_of(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _move_within_end(move, end_dt: datetime) -> bool:
    day = move.date_l1
    if day is None:
        return False
    if isinstance(day, datetime):
        return day <= end_dt
    if isinstance(day, date):
        return datetime.combine(day, time.min) <= end_dt
    return False


def _move_monetary_effect(ctx: _Context, move) -> Decimal:
    total = _ZERO
    for line in ctx.lines_by_move.get(move.id, []):
        code = ctx.account_codes.get(line.ledger_account_id)
        if code not in (CASH_ON_HAND, BANK_DEPOSITS):
            continue
        total += signed_by_side(to_decimal(line.debit_l2), to_decimal(line.credit_l2), "net")
    return total


def _bank_flow_doc(tx) -> dict:
    return {
        "kind": EntityType.BANK_ENTRY.value,
        "kind_label": "银行流水",
        "id": tx.id,
        "no": tx.reference_no or f"银行流水 #{tx.id}",
        "found": True,
        "date": _iso_date(tx.transaction_date_l1),
        "status": None,
        "status_label": None,
        "route": "/bank-accounts",
        "route_label": f"银行流水 #{tx.id}",
        "lines": [],
    }


def _cash_flow_doc(flow) -> dict:
    return {
        "kind": EntityType.CASH_FLOW.value,
        "kind_label": "现金流水",
        "id": flow.id,
        "no": f"现金流水 #{flow.id}",
        "found": True,
        "date": _iso_date(flow.transaction_date_l1),
        "status": None,
        "status_label": None,
        "route": "/cash-flows",
        "route_label": f"现金流水 #{flow.id}",
        "lines": [],
    }


def _bank_flow_voucher_moves(
    ctx: _Context,
    tx,
    *,
    originals_by_key: dict,
    reversal_by_original: dict,
    repayment_by_tx: dict,
    seen: Optional[set] = None,
) -> tuple:
    """返回（该银行流水对应的凭证列表, 是否缺少应有凭证）。

    正向流水找同来源的正向凭证；冲销镜像流水找原凭证的冲红凭证；
    手录流水没有来源，若经利息/手续费识别过账则凭证挂在 bank_entry + 流水 id。
    """
    st = tx.source_type
    sid = tx.source_id
    if st == EntityType.REVERSAL.value:
        orig = ctx.bank_tx_by_id.get(sid)
        if orig is None:
            return [], True
        seen = set() if seen is None else seen
        if tx.id in seen or orig.id in seen:
            return [], True
        seen.add(tx.id)
        orig_moves, _ = _bank_flow_voucher_moves(
            ctx, orig, originals_by_key=originals_by_key,
            reversal_by_original=reversal_by_original,
            repayment_by_tx=repayment_by_tx, seen=seen,
        )
        if not orig_moves:
            return [], True
        rev = reversal_by_original.get(orig_moves[0].id)
        if rev is None:
            return [], True
        return [rev], False
    if st in (EntityType.RECEIPT.value, EntityType.PAYMENT.value):
        if st == EntityType.RECEIPT.value:
            doc = ctx.receipts_by_id.get(sid)
            prefix = "冲销收款 #"
        else:
            doc = ctx.payments_by_id.get(sid)
            prefix = "冲销付款 #"
        if doc is not None and to_decimal(doc.amount_l1) < 0:
            original_id = _parse_reversal_doc_id(doc.description, prefix)
            if original_id is not None:
                orig_moves = originals_by_key.get((st, original_id), [])
                if not orig_moves:
                    return [], True
                rev = reversal_by_original.get(orig_moves[0].id)
                if rev is None:
                    return [], True
                return [rev], False
        moves = originals_by_key.get((st, sid), [])
        return moves, len(moves) == 0
    if st == EntityType.PERSONAL_ADVANCE_REPAYMENT.value:
        moves = originals_by_key.get((EntityType.PERSONAL_ADVANCE_REPAY.value, sid), [])
        return moves, len(moves) == 0
    if st == EntityType.BANK_ENTRY.value:
        moves = originals_by_key.get((EntityType.BANK_ENTRY.value, sid), [])
        return moves, len(moves) == 0
    if st is None:
        repayment = repayment_by_tx.get(tx.id)
        if repayment is not None:
            moves = originals_by_key.get(
                (EntityType.PERSONAL_ADVANCE_REPAY.value, repayment.id), [])
            return moves, len(moves) == 0
        moves = originals_by_key.get((EntityType.BANK_ENTRY.value, tx.id), [])
        return moves, len(moves) == 0
    if sid is not None:
        moves = originals_by_key.get((st, sid), [])
        return moves, len(moves) == 0
    return [], True


def _business_dates(ctx: _Context) -> list:
    days: list = []

    def add(value) -> None:
        day = _date_of(value)
        if day is not None:
            days.append(day)

    for opening in ctx.opening_balances:
        add(opening.date_l1)
    for tx in ctx.bank_transactions:
        add(tx.transaction_date_l1)
    for flow in ctx.cash_flows:
        add(flow.transaction_date_l1)
    for move in ctx.ledger_moves:
        add(move.date_l1)
    for receipt in ctx.receipts:
        add(receipt.receipt_date_l1)
    for payment in ctx.payments:
        add(payment.payment_date_l1)
    return days


def _cash_flow_period(
    ctx: _Context, start_date: Optional[date], end_date: Optional[date]
) -> tuple:
    if end_date is not None:
        end = end_date
    elif ctx.as_of is not None:
        end = ctx.as_of
    else:
        end = date.today()
        days = _business_dates(ctx)
        if days and max(days) > end:
            end = max(days)
    if ctx.as_of is not None and end > ctx.as_of:
        raise BusinessError(
            code=ErrorCode.RECONCILIATION_QUERY_INVALID,
            data={"details": "现金流核对截止日不能晚于 as_of"},
        )
    if start_date is not None:
        start = start_date
    else:
        days = [day for day in _business_dates(ctx) if day <= end]
        start = min(days) if days else end
    if start > end:
        raise BusinessError(
            code=ErrorCode.RECONCILIATION_QUERY_INVALID,
            data={"details": "现金流核对开始日期不能晚于结束日期"},
        )
    return start, end


def _cash_flow_section(
    *, items: list, unclassified: list, balance_diff: Optional[dict],
    scanned: dict, skipped: list, notes: list, period: dict,
) -> dict:
    return {
        "key": SECTION_CASH_FLOW,
        "label": SECTION_LABELS[SECTION_CASH_FLOW],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "period": period,
        "balance_diff": balance_diff,
        "unclassified_flows": unclassified,
        "coverage": {
            "scanned": scanned,
            "skipped": skipped,
            "checked_categories": [
                "cash_flow_unclassified", "cash_flow_voucher_missing",
                "cash_flow_voucher_mismatch", "cash_balance_diff_unexplained",
            ],
            "note": (
                "逐笔确认已确认分类流水是否有对应凭证、凭证金额是否与流水一致；"
                "未确认分类的流水单独列出，不当作已确认分类，也不直接判成错账；"
                "现金流差额只作查找线索，按已列事项解释后仍无法解释的部分列为待核。"
            ),
        },
        "notes": notes,
    }


def _build_cash_flow(
    ctx: _Context, *, start_date: Optional[date] = None, end_date: Optional[date] = None
) -> dict:
    items: list = []
    skipped: list = []
    notes: list = []
    unclassified: list = []
    scanned = {
        "bank_transactions": 0,
        "cash_flow_transactions": 0,
        "flows": 0,
        "classified_flows": 0,
        "unclassified_flows": 0,
    }
    start, end = _cash_flow_period(ctx, start_date, end_date)
    period = {"start": start.isoformat(), "end": end.isoformat()}
    if ctx.ledger_id is None:
        skipped.append({
            "object": "现金流核对",
            "reason": "本账本尚未建总账",
            "kind": SKIP_KIND_KEY_FACT_MISSING,
            "categories": [
                "cash_flow_unclassified", "cash_flow_voucher_missing",
                "cash_flow_voucher_mismatch", "cash_balance_diff_unexplained",
            ],
        })
        return _cash_flow_section(
            items=items, unclassified=unclassified, balance_diff=None,
            scanned=scanned, skipped=skipped, notes=notes, period=period,
        )

    start_dt = datetime.combine(start, time.min)
    end_dt = end_of_day(datetime.combine(end, time.min))
    snapshot = LedgerSnapshot(
        ctx.db, ctx.account_id, bs_cutoff=end_dt,
        period_start=start_dt, period_end=end_dt,
    )

    statement_values = None
    credibility = None
    try:
        statement_values = ReportEngine(confirmed_classification_only=True).execute(
            CASH_FLOW, snapshot, trace=False, source_mode=ReportSourceMode.INVOICE)
        credibility = cash_flow_credibility(snapshot, statement_values)
    except BusinessError as exc:
        if exc.code != ErrorCode.TRUTH_SOURCE_FIELD_MISSING:
            raise
        skipped.append({
            "object": "现金流量表差额",
            "reason": f"现金流量表取数未通过：{exc.message}",
            "kind": SKIP_KIND_READ_FAILURE,
            "categories": ["cash_balance_diff_unexplained"],
        })

    originals_by_key: dict = defaultdict(list)
    reversal_by_original: dict = {}
    for move in ctx.ledger_moves:
        if not _move_within_end(move, end_dt):
            continue
        if move.is_reversal:
            if move.reversed_entry_id:
                reversal_by_original[move.reversed_entry_id] = move
        else:
            originals_by_key[(move.source_type, move.source_id)].append(move)

    repayment_by_tx: dict = {}
    for repayment in ctx.db.query(models.PersonalAdvanceRepayment).filter(
        models.PersonalAdvanceRepayment.account_id == ctx.account_id,
        models.PersonalAdvanceRepayment.is_reversed == False,  # noqa: E712
    ).all():
        if repayment.bank_transaction_id:
            repayment_by_tx[repayment.bank_transaction_id] = repayment

    bank_flows = list(snapshot.bank_transactions())
    cash_flows = list(snapshot.cash_flow_transactions())
    scanned["bank_transactions"] = len(bank_flows)
    scanned["cash_flow_transactions"] = len(cash_flows)
    scanned["flows"] = len(bank_flows) + len(cash_flows)

    flow_records: list = []
    for kind, flow in (
        [(EntityType.BANK_ENTRY.value, row) for row in bank_flows]
        + [(EntityType.CASH_FLOW.value, row) for row in cash_flows]
    ):
        flow_date = _iso_date(flow.transaction_date_l1)
        if kind == EntityType.BANK_ENTRY.value:
            direction = flow.transaction_type
            amount = to_decimal(flow.amount_l1)
            signed = _signed_flow_amount(direction, amount)
            code = classify_confirmed_bank_transaction(snapshot, flow)
            doc = _bank_flow_doc(flow)
            entry = _handling("银行流水", [
                {"label": f"查看银行流水 #{flow.id}", "route": "/bank-accounts"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            moves, missing = _bank_flow_voucher_moves(
                ctx, flow, originals_by_key=originals_by_key,
                reversal_by_original=reversal_by_original,
                repayment_by_tx=repayment_by_tx,
            )
            voucher_effect = sum((_move_monetary_effect(ctx, m) for m in moves), _ZERO)
            expected = _flow_voucher_expectation(
                kind=kind, signed_amount=signed, is_reversed=bool(flow.is_reversed))
            txn_kind = RelatedDocumentKind.BANK_TRANSACTION
            description = flow.description or ""
            bank_account_id = flow.bank_account_id
        else:
            direction = flow.type
            amount = to_decimal(flow.amount_l1)
            signed = _signed_flow_amount(direction, amount)
            code = classify_confirmed_cash_flow(snapshot, flow)
            doc = _cash_flow_doc(flow)
            entry = _handling("现金流水", [
                {"label": f"查看现金流水 #{flow.id}", "route": "/cash-flows"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ])
            orig_moves = originals_by_key.get((EntityType.CASH_FLOW.value, flow.id), [])
            if flow.is_reversed:
                moves = list(orig_moves)
                voucher_effect = _ZERO
                for move in orig_moves:
                    voucher_effect += _move_monetary_effect(ctx, move)
                    rev = reversal_by_original.get(move.id)
                    if rev is not None:
                        voucher_effect += _move_monetary_effect(ctx, rev)
                        moves.append(rev)
                missing = False
            else:
                moves = list(orig_moves)
                missing = len(orig_moves) == 0
                voucher_effect = sum((_move_monetary_effect(ctx, m) for m in moves), _ZERO)
            expected = _flow_voucher_expectation(
                kind=kind, signed_amount=signed, is_reversed=bool(flow.is_reversed))
            txn_kind = RelatedDocumentKind.CASH_FLOW_TRANSACTION
            description = flow.description or ""
            bank_account_id = None

        txn_view = {
            "kind": txn_kind,
            "id": flow.id,
            "found": True,
            "date": flow_date,
            "direction": direction,
            "amount": _format_money(amount),
            "signed_amount": _format_money(signed),
            "description": description,
            "bank_account_id": bank_account_id,
        }
        flow_records.append({
            "kind": kind,
            "id": flow.id,
            "code": code,
            "signed": signed,
            "expected": expected,
            "voucher_effect": voucher_effect,
            "moves": moves,
            "doc": doc,
        })

        if code is None:
            scanned["unclassified_flows"] += 1
            unclassified.append({
                "flow_kind": kind,
                "flow_kind_label": (
                    "银行流水" if kind == EntityType.BANK_ENTRY.value else "现金流水"
                ),
                "id": flow.id,
                "date": flow_date,
                "direction": direction,
                "amount": _format_money(amount),
                "signed_amount": _format_money(signed),
                "description": description,
                "bank_account_id": bank_account_id,
                "has_voucher": len(moves) > 0,
                "source_document": doc,
                "reason": "未找到确认分类依据（关联单据、对方科目或人工认领），不当作已确认分类",
            })
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_flow_unclassified",
                category_label="未分类流水",
                root_cause="cash_flow_unclassified",
                root_cause_label="流水缺少确认分类依据，不计入现金流量表金额",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=ctx.voucher_views(moves),
                expected_value=_format_money(signed),
                actual_value=None,
                actual_display="未确认分类",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis=(
                    f"流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元）"
                    "未找到确认分类依据，不当作已确认分类"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
                status=ITEM_PENDING,
                notes=["未分类流水单独列出，不当作已确认分类；确认分类后再按已确认流水核对凭证。"],
            ))
            continue

        scanned["classified_flows"] += 1
        if missing:
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_flow_voucher_missing",
                category_label="现金流缺凭证",
                root_cause="cash_flow_voucher_missing",
                root_cause_label="已确认分类的流水未找到对应已过账凭证",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=[],
                expected_value=_format_money(expected),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=_direction(expected, _ZERO, higher_is_overstated=True),
                basis=(
                    f"依据流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元，"
                    f"确认分类 {code}）核对对应凭证的货币资金科目净影响，"
                    f"应有 {_format_money(expected)} 元，未找到已过账凭证"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
            ))
            continue
        if abs(voucher_effect - expected) > MONEY_TOLERANCE:
            delta = voucher_effect - expected
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_flow_voucher_mismatch",
                category_label="现金流凭证金额不符",
                root_cause="cash_flow_voucher_amount_mismatch",
                root_cause_label="已确认分类流水的凭证金额与流水金额不一致",
                ledger=ctx.ledger_view,
                earliest_date=flow_date,
                source_document=doc,
                related_transactions=[txn_view],
                related_vouchers=ctx.voucher_views(moves),
                expected_value=_format_money(expected),
                actual_value=_format_money(voucher_effect),
                difference_amount=_format_money(abs(delta)),
                direction=_direction(expected, voucher_effect, higher_is_overstated=True),
                basis=(
                    f"依据流水 #{flow.id}（{flow_date}，{direction} {_format_money(amount)} 元，"
                    f"确认分类 {code}）核对对应凭证的货币资金科目净影响："
                    f"流水应有 {_format_money(expected)} 元，凭证实际 {_format_money(voucher_effect)} 元"
                ),
                handling_entry=entry,
                key_suffix=f"{kind}:{flow.id}",
            ))

    balance_diff = None
    if credibility is not None and statement_values is not None:
        diff = _parse_money(credibility["cash_balance_diff"])
        classified_diff = sum(
            (row["expected"] - row["voucher_effect"]
             for row in flow_records if row["code"] is not None),
            _ZERO,
        )
        unclassified_effect = sum(
            (row["voucher_effect"] for row in flow_records if row["code"] is None),
            _ZERO,
        )
        cash_on_hand_net = _ZERO
        for receipt in ctx.receipts:
            receipt_day = _date_of(receipt.receipt_date_l1)
            if (receipt.bank_account_id is None and receipt_day is not None
                    and start <= receipt_day <= end):
                cash_on_hand_net += to_decimal(receipt.amount_l1)
        for payment in ctx.payments:
            payment_day = _date_of(payment.payment_date_l1)
            if (payment.bank_account_id is None
                    and payment.payment_method != PaymentMethod.PRIVATE_ADVANCE
                    and payment_day is not None and start <= payment_day <= end):
                cash_on_hand_net -= to_decimal(payment.amount_l1)
        opening_in_period = _ZERO
        for opening in ctx.opening_balances:
            opening_day = _date_of(opening.date_l1)
            if opening_day is not None and start < opening_day <= end:
                opening_in_period += (
                    to_decimal(opening.cash_balance_l1) + to_decimal(opening.bank_balance_l1)
                )
        components = [
            {
                "code": "cash_on_hand",
                "label": "库存现金收付（无银行流水）",
                "amount": _format_money(-cash_on_hand_net),
                "note": "现金收付款计入总账货币资金，但现金流量表只统计银行流水与现金流水",
            },
            {
                "code": "opening_balance",
                "label": "期初货币资金（期间内新增）",
                "amount": _format_money(-opening_in_period),
                "note": "期初余额不是当期现金流，落在核对期间内时形成差额",
            },
            {
                "code": "flow_voucher_differences",
                "label": "已确认分类流水的凭证差异",
                "amount": _format_money(classified_diff),
                "note": "流水金额与对应凭证货币资金净影响的差额，已在逐笔明细列出",
            },
            {
                "code": "unclassified_flows",
                "label": "未分类流水对应的凭证",
                "amount": _format_money(-unclassified_effect),
                "note": "未确认分类流水不进现金流量表金额，其已过账凭证仍影响总账货币资金",
            },
        ]
        explained, residual, explained_ok = _diff_breakdown(diff, components)
        ending_cash = to_decimal(statement_values["ending_cash"])
        balance_diff = {
            "cash_balance_diff": _format_money(diff),
            "beginning_cash": _format_money(to_decimal(statement_values["beginning_cash"])),
            "ending_cash": _format_money(ending_cash),
            "ledger_ending": _format_money(ending_cash - diff),
            "net_cash_flow": _format_money(to_decimal(statement_values["net_cash_flow"])),
            "explained": explained_ok,
            "explained_amount": _format_money(explained),
            "unexplained_amount": _format_money(residual),
            "components": components,
            "note": (
                "差额=现金流量表期末现金-总账货币资金；非零只作查找线索，"
                "按已列事项逐项解释后仍剩余的才列为待核，不直接判成错账。"
            ),
        }
        if not explained_ok:
            items.append(_independent_item(
                section=SECTION_CASH_FLOW,
                category="cash_balance_diff_unexplained",
                category_label="现金流差额待核",
                root_cause="cash_balance_diff_unexplained",
                root_cause_label="现金流量表差额扣减已列解释事项后仍有无法解释的部分",
                ledger=ctx.ledger_view,
                earliest_date=None,
                source_document=_ledger_doc(ctx.ledger_id, ctx.account),
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(diff),
                actual_value=_format_money(explained),
                difference_amount=_format_money(abs(residual)),
                direction=DIRECTION_OVERSTATED if residual > 0 else DIRECTION_UNDERSTATED,
                basis=(
                    f"现金流量表差额 {_format_money(diff)} 元，逐笔凭证差异、未分类流水凭证、"
                    f"库存现金收付与期间内期初合计可解释 {_format_money(explained)} 元，"
                    f"剩余 {_format_money(residual)} 元未能由已列事项解释"
                ),
                handling_entry=_handling("现金流差额", [
                    {"label": "查看现金流量表", "route": "/financial-reports"},
                    {"label": "查看总账凭证", "route": "/finance/books"},
                ]),
                key_suffix=f"{start.isoformat()}:{end.isoformat()}",
                status=ITEM_PENDING,
            ))

    notes.append(
        "现金流核对期间默认从最早业务日期到截止日；差额与逐笔凭证差异、未分类流水分开列示。"
    )
    return _cash_flow_section(
        items=items, unclassified=unclassified, balance_diff=balance_diff,
        scanned=scanned, skipped=skipped, notes=notes, period=period,
    )


def _build_opening(ctx: _Context, unallocated_ref: list) -> dict:
    items = []
    skipped = []
    notes = []
    obs = ctx.opening_balances
    explanation_summary = None
    rollforward = None

    if len(obs) > 1:
        latest = obs[-1]
        doc = _opening_doc(latest)
        items.append(_independent_item(
            section=SECTION_OPENING,
            category="opening_multiple_active",
            category_label="存在多份未冲红期初",
            root_cause="opening_multiple_active",
            root_cause_label="同一账本存在多份未冲红期初余额，不能保证仅一个有效期初影响报表",
            ledger=ctx.ledger_view,
            earliest_date=_iso_date(obs[0].date_l1),
            source_document=doc,
            related_transactions=[],
            related_vouchers=[],
            expected_value="1 份有效期初",
            actual_value=f"{len(obs)} 份",
            difference_amount=None,
            direction=None,
            basis="按账本未冲红期初列表核对；报表按期初日取最新一份，旧期初应已冲红或更正",
            handling_entry=_handling("期初余额", [
                {"label": "查看期初余额", "route": "/financial-reports"},
                {"label": "查看总账凭证", "route": "/finance/books"},
            ]),
            status=ITEM_PENDING,
            notes=[
                f"期初 #{ob.id}：{_iso_date(ob.date_l1)}" for ob in obs
            ],
        ))

    unallocated_total = _ZERO
    opening_items_total = _ZERO
    opening_bank_total = _ZERO
    for opening in obs:
        doc = _opening_doc(opening)
        entry = _handling("期初余额", [
            {"label": f"查看期初余额 {_iso_date(opening.date_l1)}", "route": "/financial-reports"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        opening_bank_total += to_decimal(opening.bank_balance_l1)

        # 1) 生效凭证逐行核对（含负值反方向）
        expected_lines = _opening_expected_lines(opening)
        effective = ctx.effective_originals(EntityType.OPENING_BALANCE.value, opening.id)
        has_any_voucher = bool(
            ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id)))
        actual_lines = defaultdict(lambda: {"debit": _ZERO, "credit": _ZERO})
        for move in effective:
            for line in ctx.lines_by_move.get(move.id, []):
                code = ctx.account_codes.get(line.ledger_account_id)
                if not code:
                    continue
                actual_lines[code]["debit"] += to_decimal(line.debit_l2)
                actual_lines[code]["credit"] += to_decimal(line.credit_l2)
        if ctx.ledger_id is not None:
            all_codes = sorted(set(expected_lines) | set(actual_lines))
            for code in all_codes:
                exp_debit, exp_credit = expected_lines.get(code, (_ZERO, _ZERO))
                act_debit = actual_lines[code]["debit"] if code in actual_lines else _ZERO
                act_credit = actual_lines[code]["credit"] if code in actual_lines else _ZERO
                exp_net = exp_debit - exp_credit
                act_net = act_debit - act_credit
                if abs(exp_net - act_net) <= MONEY_TOLERANCE:
                    continue
                if not effective and not has_any_voucher:
                    actual_value = None
                    missing = True
                    diff_amount = None
                    direction = DIRECTION_UNDERSTATED
                else:
                    actual_value = _format_money(act_net)
                    missing = False
                    diff_amount = _format_money(abs(act_net - exp_net))
                    direction = (
                        DIRECTION_OVERSTATED if act_net > exp_net else DIRECTION_UNDERSTATED
                    )
                items.append(_independent_item(
                    section=SECTION_OPENING,
                    category="opening_voucher_line",
                    category_label="期初生效凭证科目金额",
                    root_cause="opening_voucher_line_mismatch",
                    root_cause_label="按期初字段与方向推导的分录净额，与按来源生效的期初凭证科目净额不一致",
                    ledger=ctx.ledger_view,
                    earliest_date=_iso_date(opening.date_l1),
                    source_document=doc,
                    related_transactions=[],
                    related_vouchers=ctx.voucher_views(
                        ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id), [])),
                    expected_value=_format_money(exp_net),
                    actual_value=actual_value,
                    actual_display=actual_value if actual_value is not None else "未找到",
                    missing_actual=missing,
                    difference_amount=diff_amount,
                    direction=direction,
                    basis=(
                        f"按期初 #{opening.id} 字段推导科目 {code} 应为"
                        f"借 {_format_money(exp_debit)} / 贷 {_format_money(exp_credit)}（净额 {_format_money(exp_net)}），"
                        "与生效期初凭证比较；负值按反方向落行"
                    ),
                    handling_entry=entry,
                    key_suffix=f"code:{code}",
                    notes=[f"科目：{code}"],
                ))

        # 2) 期初库存明细（仅有金额的期初单列，不假定数量为零）
        item_moves = [
            m for m in ctx.stock_moves
            if m.source_type == EntityType.PRODUCT_OPENING.value and m.source_id == opening.id
        ]
        item_value = sum((_signed_move_value(m) for m in item_moves), _ZERO)
        opening_items_total += item_value
        declared_inventory = to_decimal(opening.inventory_value_l1)
        if declared_inventory > 0 and not item_moves:
            items.append(_independent_item(
                section=SECTION_OPENING,
                category="opening_amount_only",
                category_label="仅有金额的期初",
                root_cause="opening_inventory_amount_only",
                root_cause_label="期初登记了库存金额但未找到商品明细，库存数量无法独立核对",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(declared_inventory),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis="仅有金额的期初单列待核，不假定数量为零；未分摊金额单独计入总账存货核对口径",
                handling_entry=entry,
                status=ITEM_PENDING,
                notes=[
                    "仅有金额的期初：不假定数量为零，库存数量不做核对。",
                    f"该金额 {_format_money(declared_inventory)} 元未分摊到商品，单独计入总账存货核对。",
                ],
            ))
            unallocated_total += declared_inventory
        elif abs(item_value - declared_inventory) > MONEY_TOLERANCE:
            diff = declared_inventory - item_value
            actual_value = _format_money(item_value) if item_moves else None
            items.append(_independent_item(
                section=SECTION_OPENING,
                category="opening_inventory_items",
                category_label="期初库存明细金额",
                root_cause="opening_inventory_items_mismatch",
                root_cause_label="按已确认期初版本库存金额，与期初入库明细合计不一致",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(declared_inventory),
                actual_value=actual_value,
                actual_display=actual_value if actual_value is not None else "未找到",
                missing_actual=actual_value is None,
                difference_amount=_format_money(abs(diff)),
                direction=DIRECTION_OVERSTATED if diff < 0 else DIRECTION_UNDERSTATED,
                basis="依据已确认期初版本的库存金额，与期初入库明细（商品数量×成本）合计比较",
                handling_entry=entry,
                notes=[f"期初 #{opening.id} 库存金额 {_format_money(declared_inventory)} 元，明细合计 {_format_money(item_value)} 元"],
            ))
            unallocated_total += diff

        # 3) 期初银行余额未落账户
        if to_decimal(opening.bank_balance_l1) > 0 and not ctx.bank_accounts:
            items.append(_independent_item(
                section=SECTION_OPENING,
                category="opening_bank_unallocated",
                category_label="期初银行余额未落账户",
                root_cause="opening_bank_unallocated",
                root_cause_label="期初登记了银行存款但账本没有银行账户，期初资金无分户依据",
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=[],
                expected_value=_format_money(opening.bank_balance_l1),
                actual_value=None,
                actual_display="未找到",
                missing_actual=True,
                difference_amount=None,
                direction=None,
                basis="期初银行余额应有对应银行账户承接；没有账户时只确认总账汇总层级",
                handling_entry=entry,
                status=ITEM_PENDING,
                notes=["期初银行余额已入总账 1002，但账本没有银行账户可承接余额。"],
            ))

    unallocated_ref.append(unallocated_total)

    # 4) 报表解释单独校验期初只计一次（单一有效期初时执行）
    if len(obs) == 1 and ctx.ledger_id is not None:
        opening = obs[0]
        explanation = _opening_report_values(ctx, opening)
        explanation_summary = {
            "checked": True,
            "mode": explanation["mode"],
            "opening_balance_id": opening.id,
            "opening_date": explanation["opening_date"],
            "total_assets": _format_money(explanation["actual"]["total_assets"]),
            "total_liabilities": _format_money(explanation["actual"]["total_liabilities"]),
            "total_equity": _format_money(explanation["actual"]["total_equity"]),
            "retained_earnings": _format_money(explanation["actual"]["retained_earnings"]),
            "expected": {
                key: _format_money(value) for key, value in explanation["expected"].items()
            },
            "actual": {
                key: _format_money(value) for key, value in explanation["actual"].items()
            },
        }
        doc = _opening_doc(opening)
        entry = _handling("期初余额", [
            {"label": f"查看期初余额 {_iso_date(opening.date_l1)}", "route": "/financial-reports"},
            {"label": "查看总账凭证", "route": "/finance/books"},
        ])
        for field_key, label in (
            ("total_assets", "报表解释资产总计"),
            ("total_liabilities", "报表解释负债合计"),
            ("total_equity", "报表解释所有者权益合计"),
            ("retained_earnings", "报表解释留存收益"),
        ):
            expected_value = explanation["expected"][field_key]
            actual_value = explanation["actual"][field_key]
            diff_item = _difference_item(
                kind="money", expected=expected_value, actual=actual_value,
                higher_is_overstated=True,
                section=SECTION_OPENING,
                category="opening_report_explanation",
                category_label=label,
                root_cause="opening_report_explanation_mismatch",
                root_cause_label=(
                    "报表解释按期初生效凭证计算的期初数，与按期初字段推导的应有数不一致；"
                    "期初只应计一次，重复凭证或多份期初会让期初数翻倍"
                ),
                ledger=ctx.ledger_view,
                earliest_date=_iso_date(opening.date_l1),
                source_document=doc,
                related_transactions=[],
                related_vouchers=ctx.voucher_views(
                    ctx.originals_by_source.get((EntityType.OPENING_BALANCE.value, opening.id), [])),
                basis=(
                    f"报表解释口径只含期初当日生效凭证（{explanation['mode']}）："
                    f"按期初 #{opening.id} 字段推导应为 {_format_money(expected_value)} 元，"
                    f"实际报表解释为 {_format_money(actual_value)} 元"
                ),
                handling_entry=entry,
                key_suffix=field_key,
                notes=[f"字段：{label}"],
            )
            if diff_item is not None:
                items.append(diff_item)

    # 5) 期初叠加后续业务概览（只读）
    if obs:
        current_inventory = None
        if ctx.inventory_snapshot is not None:
            current_inventory = sum(
                (to_decimal(row.get("total_value")) for row in ctx.inventory_snapshot.values()), _ZERO)
        current_bank = None
        if ctx.bank_balance_snapshot is not None:
            current_bank = sum(
                (to_decimal(v) for v in ctx.bank_balance_snapshot.values()), _ZERO)
        rollforward = {
            "opening_inventory_items_value": _format_money(opening_items_total),
            "opening_inventory_unallocated_value": _format_money(unallocated_total),
            "opening_bank_balance": _format_money(opening_bank_total),
            "current_inventory_value": _format_money(current_inventory) if current_inventory is not None else None,
            "current_bank_balance": _format_money(current_bank) if current_bank is not None else None,
            "note": "期初叠加后续业务的逐项核对见库存成本与资金往来分项",
        }

    if not obs:
        notes.append("账本未登记期初余额，期初核对无需执行。")

    return {
        "key": SECTION_OPENING,
        "label": SECTION_LABELS[SECTION_OPENING],
        "status": _section_status(items),
        "summary": _item_summary(items),
        "items": items,
        "report_explanation": explanation_summary,
        "rollforward": rollforward,
        "coverage": {
            "scanned": {
                "active_openings": len(obs),
                "opening_item_moves": sum(
                    1 for m in ctx.stock_moves
                    if m.source_type == EntityType.PRODUCT_OPENING.value
                ),
            },
            "skipped": skipped,
            "checked_categories": (
                [
                    "opening_multiple_active", "opening_voucher_line",
                    "opening_amount_only", "opening_inventory_items",
                    "opening_bank_unallocated",
                ] + (
                    ["opening_report_explanation"]
                    if len(obs) == 1 and ctx.ledger_id is not None else []
                )
                if obs else []
            ),
            "note": (
                "以已确认期初版本为依据核对生效凭证、资金与库存，报表解释单独校验期初只计一次，"
                "亏损方向按负值反方向核对；核对只读，不改历史记录。"
            ),
        },
        "notes": notes,
    }


# ── 汇总 ──────────────────────────────────────────────


def _section_status(items: list) -> str:
    if any(item["status"] == ITEM_DIFFERENCE for item in items):
        return STATUS_DIFFERENCES
    if any(item["status"] == ITEM_PENDING for item in items):
        return STATUS_NEEDS_REVIEW
    return STATUS_PASSED


def _item_summary(items: list) -> dict:
    differences = sum(1 for item in items if item["status"] == ITEM_DIFFERENCE)
    pending = sum(1 for item in items if item["status"] == ITEM_PENDING)
    return {
        "total": len(items),
        "differences": differences,
        "pending": pending,
    }


def _overall_status(items: list) -> str:
    if any(item["status"] == ITEM_DIFFERENCE for item in items):
        return STATUS_DIFFERENCES
    if any(item["status"] == ITEM_PENDING for item in items):
        return STATUS_NEEDS_REVIEW
    return STATUS_PASSED


def _checked_categories(sections: dict) -> list:
    """仅排除整类跳过的分类。按来源类型或原单限定的缺口由历史回放逐项处理。"""
    checked = []
    for key in SECTION_KEYS:
        coverage = sections[key]["coverage"]
        declared = coverage.get("checked_categories") or []
        blocked = set()
        for row in coverage.get("skipped") or []:
            if row.get("source_kinds") or row.get("source_ids"):
                continue
            blocked.update(row.get("categories") or [])
        checked.extend(category for category in declared if category not in blocked)
    return checked


def reconcile(
    db: Session,
    account_id: int,
    *,
    as_of: Optional[date] = None,
    inventory_snapshot: Optional[dict] = None,
    bank_balance_snapshot: Optional[dict] = None,
    cash_flow_start: Optional[date] = None,
    cash_flow_end: Optional[date] = None,
) -> dict[str, Any]:
    """执行跨单据独立核对（只读）。

    inventory_snapshot: {product_id: {"quantity", "average_cost", "total_value"}}，
        由出口层从 Inventory L4 缓存读取后传入；按截止日期核对时传 None 跳过当前缓存比较。
    bank_balance_snapshot: {bank_account_id: balance}，由出口层从 BankAccount L4 缓存读取后传入。
    cash_flow_start / cash_flow_end: 现金流核对期间（仅作用于现金流分项）；不传默认从最早业务日期到截止日。
    """
    ctx = _Context(
        db, account_id, as_of=as_of,
        inventory_snapshot=inventory_snapshot,
        bank_balance_snapshot=bank_balance_snapshot,
    )
    orders = _build_orders(ctx)
    unallocated_ref = []
    opening = _build_opening(ctx, unallocated_ref)
    # 期初事实先确认，库存比较只执行一次；否则同对象可能留下前后不同的独立结果。
    unallocated_value = unallocated_ref[0] if unallocated_ref else _ZERO
    inventory = _build_inventory(ctx, {**orders, "_unallocated_opening_value": unallocated_value})
    funds = _build_funds(ctx)
    cash_flow = _build_cash_flow(
        ctx, start_date=cash_flow_start, end_date=cash_flow_end)

    sections = {
        SECTION_ORDERS: orders,
        SECTION_INVENTORY: inventory,
        SECTION_FUNDS: funds,
        SECTION_CASH_FLOW: cash_flow,
        SECTION_OPENING: opening,
    }
    for section in sections.values():
        section.pop("_unallocated_opening_value", None)
    all_items = [item for key in SECTION_KEYS for item in sections[key]["items"]]
    _invalidate_aggregate_matches(ctx, all_items)

    by_direction = {DIRECTION_OVERSTATED: 0, DIRECTION_UNDERSTATED: 0}
    for item in all_items:
        direction = item.get("difference_direction")
        if item["status"] == ITEM_DIFFERENCE and direction in by_direction:
            by_direction[direction] += 1

    by_section = {}
    for key in SECTION_KEYS:
        section_summary = sections[key]["summary"]
        by_section[key] = {
            "label": SECTION_LABELS[key],
            "status": sections[key]["status"],
            "total": section_summary["total"],
            "differences": section_summary["differences"],
            "pending": section_summary["pending"],
        }

    skipped = []
    for key in SECTION_KEYS:
        for row in sections[key]["coverage"]["skipped"]:
            skipped.append({"section": key, **row})

    checked_categories = _checked_categories(sections)

    return {
        "check": CHECK_NAME,
        "check_label": CHECK_LABEL,
        "read_only": True,
        "writes": [],
        **observation_brief(),
        "status": _overall_status(all_items),
        "ledger": ctx.ledger_view,
        "as_of": as_of.isoformat() if as_of else None,
        "scope": (
            "销售、采购、退货；库存成本；资金与往来；现金流；期初与报表。"
            "独立依据来自原单、有效退货与获准撤销记录、期初版本、收付款与资金流水，"
            "不从过账函数复制结果；现金流按已确认分类逐笔核对凭证并解释差额；"
            "核对只读，不改业务数据与报表原值。"
        ),
        "summary": {
            "total": len(all_items),
            "differences": sum(1 for item in all_items if item["status"] == ITEM_DIFFERENCE),
            "pending": sum(1 for item in all_items if item["status"] == ITEM_PENDING),
            "by_section": by_section,
            "by_direction": by_direction,
        },
        "sections": sections,
        "items": all_items,
        # 内部对象级结果：差异项之外，为每个已比对对象留下相符/差异/待核/未覆盖结论与来源
        "object_results": list(ctx.object_results),
        "coverage": {
            "sections": [SECTION_LABELS[key] for key in SECTION_KEYS],
            "skipped": skipped,
            "checked_categories": checked_categories,
            "note": (
                "每条差异列出账本、最早发生日期、原单及行、关联流水与凭证、应有值、实际值、差额方向、"
                "依据与处理入口；缺失记录标「未找到」，不补零、不发假链接；"
                "相反方向分开列出，同一根因按原单与商品归并，不跨单抵消。"
            ),
        },
        "ai_instruction": (
            "观察期（试运行）只报告，不显示全量通过；核对只读，不自动修改业务数据或报表原值。"
            "status=passed 只表示本次已核范围相符；differences_found 表示存在已证实的差异，"
            "需从对应原单入口核实后按正式业务接口更正；needs_review 表示存在待核事项（如仅有金额的期初、"
            "未分类流水、无法解释的现金流差额），不按已证实错账处理。总账无分户依据时只确认汇总层级。"
        ),
    }
