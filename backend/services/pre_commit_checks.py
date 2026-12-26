"""写入提交前检查：同一事务内业务写完后核对受影响的原单、库存、资金、往来和凭证。

口径：
- 受影响范围来自本次事务内 flush 的写入对象（uow 最外层收集），不扫描全账；
- 只核对受影响对象及其直接关联记录，查询按对象标识过滤；
- 嵌套操作在最外层提交前检查完整结果，内层不检查、不提交；
- 检查只读，失败由 uow 整笔回滚并按现有机制记录拒绝原因；
- 原单、库存、资金与往来沿用跨单据独立核对口径，凭证与发票复用 runtime_checks 规则。
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

import models
from account_codes import ACCOUNTS_PAYABLE, ACCOUNTS_RECEIVABLE, OTHER_PAYABLES
from domain.pre_commit_scope import (  # noqa: F401 - re-export 给测试与上层使用
    TOUCHED_KEY,
    TRACKED_TABLES,
    clear_touched,
    note_flush,
    reset_touched,
)
from enums import OrderStatus, TransactionType
from models import Inventory
from models_finance import (
    AccountMove,
    AccountMoveLine,
    Ledger,
    LedgerAccount,
    PurchaseReturn,
    SaleReturn,
    SaleReturnItem,
)
from operation_result import EntityType
from utils import Q2, to_decimal
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP

_ZERO = Decimal("0")

_SOURCE_TARGETS = {
    EntityType.SALE_ORDER.value: "sale_orders",
    EntityType.PURCHASE_ORDER.value: "purchase_orders",
    EntityType.SALE_RETURN.value: "sale_returns",
    EntityType.PURCHASE_RETURN.value: "purchase_returns",
    EntityType.RECEIPT.value: "receipts",
    EntityType.PAYMENT.value: "payments",
    EntityType.CASH_FLOW.value: "cash_flows",
    EntityType.INVOICE.value: "invoices",
    EntityType.EXPENSE.value: "expenses",
    EntityType.FIXED_ASSET.value: "fixed_assets",
    EntityType.BANK_ENTRY.value: "bank_transactions",
    EntityType.OPENING_BALANCE.value: "opening_balances",
    EntityType.PURCHASE_INVOICE_SUPPLEMENT.value: "invoices",
}

_ACCOUNT_MODELS = (
    ("sale_orders", models.SaleOrder),
    ("purchase_orders", models.PurchaseOrder),
    ("receipts", models.Receipt),
    ("payments", models.Payment),
    ("bank_accounts", models.BankAccount),
    ("opening_balances", models.OpeningBalance),
    ("expenses", models.Expense),
    ("invoices", models.Invoice),
    ("fixed_assets", models.FixedAsset),
)

_AFFECTED_KEYS = (
    "sale_orders",
    "purchase_orders",
    "sale_returns",
    "purchase_returns",
    "products",
    "receipts",
    "payments",
    "bank_accounts",
    "bank_transactions",
    "cash_flows",
    "opening_balances",
    "expenses",
    "invoices",
    "moves",
    "fixed_assets",
)


def _money(value) -> Decimal:
    return to_decimal(value).quantize(Q2, rounding=ROUND_HALF_UP)


def _fmt(value) -> Optional[str]:
    if value is None:
        return None
    return str(_money(value))


def _fmt_qty(value) -> str:
    qty = to_decimal(value)
    if qty == qty.to_integral_value():
        return str(int(qty))
    return str(qty)


# ── 受影响范围扩展 ────────────────────────────────────────────────


def _ids(touched: dict, table: str) -> set:
    entry = touched.get(table)
    if not entry:
        return set()
    return set(entry.get("ids") or ())


def _add(affected: dict, key: str, values) -> None:
    target = affected[key]
    for value in values:
        if value is not None:
            target.add(int(value))


def _collect_source(affected: dict, source_type, source_id) -> None:
    if not source_type or source_id is None:
        return
    source_type = str(source_type)
    if source_type in _SOURCE_TARGETS:
        _add(affected, _SOURCE_TARGETS[source_type], [source_id])
        return
    if source_type == f"{EntityType.SALE_ORDER.value}_reversal":
        _add(affected, "sale_orders", [source_id])
    elif source_type == f"{EntityType.PURCHASE_ORDER.value}_reversal":
        _add(affected, "purchase_orders", [source_id])


def _resolve_account_id(db: Session, affected: dict) -> Optional[int]:
    audit = db.info.get("audit") or {}
    if audit.get("account_id"):
        return int(audit["account_id"])
    for key, model in _ACCOUNT_MODELS:
        ids = affected.get(key) or set()
        if not ids:
            continue
        row = db.query(model.account_id).filter(model.id.in_(ids)).first()
        if row is not None and row[0] is not None:
            return int(row[0])
    return None


def build_affected(db: Session, touched: dict) -> dict:
    """把原始 touched 表/标识扩展为受影响对象范围（只按对象标识查询关联记录）。"""
    affected = {key: set() for key in _AFFECTED_KEYS}
    for table, key in (
        ("sale_orders", "sale_orders"),
        ("purchase_orders", "purchase_orders"),
        ("sale_returns", "sale_returns"),
        ("purchase_returns", "purchase_returns"),
        ("receipts", "receipts"),
        ("payments", "payments"),
        ("bank_accounts", "bank_accounts"),
        ("bank_transactions", "bank_transactions"),
        ("cash_flow_transactions", "cash_flows"),
        ("opening_balances", "opening_balances"),
        ("expenses", "expenses"),
        ("invoices", "invoices"),
        ("account_moves", "moves"),
        ("fixed_assets", "fixed_assets"),
    ):
        _add(affected, key, _ids(touched, table))

    # 子表反查主表
    sale_item_ids = _ids(touched, "sale_items")
    if sale_item_ids:
        rows = db.query(models.SaleItem.order_id).filter(
            models.SaleItem.id.in_(sale_item_ids)).all()
        _add(affected, "sale_orders", [row[0] for row in rows])
    purchase_item_ids = _ids(touched, "purchase_items")
    if purchase_item_ids:
        rows = db.query(models.PurchaseItem.order_id).filter(
            models.PurchaseItem.id.in_(purchase_item_ids)).all()
        _add(affected, "purchase_orders", [row[0] for row in rows])
    return_item_ids = _ids(touched, "sale_return_items")
    if return_item_ids:
        rows = db.query(SaleReturnItem.return_id).filter(
            SaleReturnItem.id.in_(return_item_ids)).all()
        _add(affected, "sale_returns", [row[0] for row in rows])
    move_line_ids = _ids(touched, "account_move_lines")
    if move_line_ids:
        rows = db.query(AccountMoveLine.move_id).filter(
            AccountMoveLine.id.in_(move_line_ids)).all()
        _add(affected, "moves", [row[0] for row in rows])
    depreciation_ids = _ids(touched, "fixed_asset_depreciations")
    if depreciation_ids:
        rows = db.query(models.FixedAssetDepreciation.asset_id).filter(
            models.FixedAssetDepreciation.id.in_(depreciation_ids)).all()
        _add(affected, "fixed_assets", [row[0] for row in rows])
    invoice_item_ids = _ids(touched, "invoice_items")
    if invoice_item_ids:
        rows = db.query(models.InvoiceItem.invoice_id).filter(
            models.InvoiceItem.id.in_(invoice_item_ids)).all()
        _add(affected, "invoices", [row[0] for row in rows])

    # 库存与流水
    inv_ids = _ids(touched, "inventory")
    if inv_ids:
        rows = db.query(Inventory.product_id).filter(Inventory.id.in_(inv_ids)).all()
        _add(affected, "products", [row[0] for row in rows])
    stock_move_ids = _ids(touched, "stock_moves")
    if stock_move_ids:
        moves = db.query(models.StockMove).filter(
            models.StockMove.id.in_(stock_move_ids)).all()
        for move in moves:
            _add(affected, "products", [move.product_id])
            _collect_source(affected, move.source_type, move.source_id)
            _collect_source(affected, move.cause_source_type, move.cause_source_id)
            if move.source_type in (
                f"{EntityType.SALE_ORDER.value}_reversal",
                f"{EntityType.PURCHASE_ORDER.value}_reversal",
            ) and move.ref_source_id is not None:
                _collect_source(affected, move.source_type, move.ref_source_id)
    alloc_ids = _ids(touched, "return_allocations")
    if alloc_ids:
        allocations = db.query(models.ReturnAllocation).filter(
            models.ReturnAllocation.id.in_(alloc_ids)).all()
        for alloc in allocations:
            _collect_source(affected, alloc.order_type, alloc.order_id)
            _collect_source(affected, alloc.return_type, alloc.return_id)

    # 退货单
    if affected["sale_returns"]:
        returns = db.query(SaleReturn).filter(
            SaleReturn.id.in_(affected["sale_returns"])).all()
        for ret in returns:
            _add(affected, "sale_orders", [ret.original_order_id])
            _add(affected, "receipts", [ret.receipt_id])
            _add(affected, "moves", [ret.move_id])
    if affected["purchase_returns"]:
        returns = db.query(PurchaseReturn).filter(
            PurchaseReturn.id.in_(affected["purchase_returns"])).all()
        for ret in returns:
            _add(affected, "purchase_orders", [ret.original_order_id])
            _add(affected, "payments", [ret.payment_id])
            _add(affected, "moves", [ret.move_id])

    # 收付款
    if affected["receipts"]:
        receipts = db.query(models.Receipt).filter(
            models.Receipt.id.in_(affected["receipts"])).all()
        for receipt in receipts:
            _add(affected, "bank_accounts", [receipt.bank_account_id])
            _add(affected, "bank_transactions", [receipt.bank_transaction_id])
            _collect_source(affected, receipt.source_type, receipt.source_id)
            _collect_source(affected, receipt.settled_entity_type, receipt.settled_entity_id)
    if affected["payments"]:
        payments = db.query(models.Payment).filter(
            models.Payment.id.in_(affected["payments"])).all()
        for payment in payments:
            _add(affected, "bank_accounts", [payment.bank_account_id])
            _add(affected, "bank_transactions", [payment.bank_transaction_id])
            _collect_source(affected, payment.source_type, payment.source_id)
            _collect_source(affected, payment.settled_entity_type, payment.settled_entity_id)

    # 银行流水与现金流水
    if affected["bank_transactions"]:
        txs = db.query(models.BankTransaction).filter(
            models.BankTransaction.id.in_(affected["bank_transactions"])).all()
        for tx in txs:
            _add(affected, "bank_accounts", [tx.bank_account_id])
            _collect_source(affected, tx.source_type, tx.source_id)
    if affected["cash_flows"]:
        flows = db.query(models.CashFlowTransaction).filter(
            models.CashFlowTransaction.id.in_(affected["cash_flows"])).all()
        for flow in flows:
            _collect_source(affected, flow.source_type, flow.source_id)

    # 发票
    if affected["invoices"]:
        invoices = db.query(models.Invoice).filter(
            models.Invoice.id.in_(affected["invoices"])).all()
        for invoice in invoices:
            _collect_source(affected, invoice.related_order_type, invoice.related_order_id)
            _add(affected, "invoices", [invoice.related_original_invoice_id])

    # 凭证来源反查原单；冲红凭证把原凭证及其来源一并纳入
    if affected["moves"]:
        moves = db.query(AccountMove).filter(
            AccountMove.id.in_(affected["moves"])).all()
        reversed_origin_ids = set()
        for move in moves:
            _collect_source(affected, move.source_type, move.source_id)
            if move.is_reversal and move.reversed_entry_id:
                reversed_origin_ids.add(move.reversed_entry_id)
        if reversed_origin_ids:
            originals = db.query(AccountMove).filter(
                AccountMove.id.in_(reversed_origin_ids)).all()
            for move in originals:
                _add(affected, "moves", [move.id])
                _collect_source(affected, move.source_type, move.source_id)

    # 期初余额影响主银行账户余额口径
    if affected["opening_balances"]:
        account_id = _resolve_account_id(db, affected)
        if account_id is not None:
            primary = db.query(models.BankAccount).filter(
                models.BankAccount.account_id == account_id,
            ).order_by(models.BankAccount.id.asc()).first()
            if primary is not None:
                _add(affected, "bank_accounts", [primary.id])

    account_id = _resolve_account_id(db, affected)
    result = {key: sorted(values) for key, values in affected.items()}
    result["account_id"] = account_id
    return result


# ── 违规构造 ──────────────────────────────────────────────────────


def _violation(
    message: str,
    *,
    category: str,
    object_type: str,
    object_id: Any,
    field: Optional[str] = None,
    expected: Any = None,
    actual: Any = None,
    detail: Optional[dict] = None,
):
    from rules.dsl import RuleViolation

    payload = {
        "category": category,
        "object_type": object_type,
        "object_id": object_id,
        "expected": expected,
        "actual": actual,
    }
    if detail:
        payload.update(detail)
    return RuleViolation(
        rule_id="PRE_COMMIT",
        rule_name="写入提交前检查",
        severity="ERROR",
        message=message,
        field=field,
        fix_hint="写入结果未通过提交前核对，整笔已回滚；请核对受影响单据及其关联流水、资金与凭证。",
        detail=payload,
    )


def _runtime_violations(db: Session, rule_id: str, context: dict) -> list:
    from rules.runtime_checks import validate_rules_runtime

    return validate_rules_runtime(db, rule_id, context)


# ── 总账来源与生效凭证 ────────────────────────────────────────────


def _resolve_ledger_id(db: Session, account_id: Optional[int]) -> Optional[int]:
    if account_id is None:
        return None
    account = db.query(models.Account).filter(models.Account.id == account_id).first()
    if account is None:
        return None
    ledger = db.query(Ledger).filter(Ledger.code == account.code).first()
    return ledger.id if ledger is not None else None


def _source_moves(db: Session, ledger_id: Optional[int], source_type: str,
                  source_id: int) -> list:
    if ledger_id is None:
        return []
    return db.query(AccountMove).filter(
        AccountMove.ledger_id == ledger_id,
        AccountMove.source_type == source_type,
        AccountMove.source_id == source_id,
        AccountMove.state == "posted",
    ).order_by(AccountMove.id.asc()).all()


def _effective_originals(moves: list) -> list:
    reversed_ids = {
        move.reversed_entry_id
        for move in moves
        if move.is_reversal and move.reversed_entry_id
    }
    return [
        move for move in moves
        if not move.is_reversal and move.id not in reversed_ids
    ]


def _account_side_sum(db: Session, ledger_id: int, moves: list,
                      codes, side: str) -> Decimal:
    """结算侧科目合计；codes 可为单个科目代码或科目代码集合（如应付+个人垫款）。"""
    if not moves:
        return _ZERO
    code_list = [codes] if isinstance(codes, str) else list(codes)
    column = AccountMoveLine.credit_l2 if side == "credit" else AccountMoveLine.debit_l2
    rows = db.query(column).join(
        LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
    ).filter(
        AccountMoveLine.move_id.in_([move.id for move in moves]),
        LedgerAccount.ledger_id == ledger_id,
        LedgerAccount.code.in_(code_list),
    ).all()
    return sum((to_decimal(row[0]) for row in rows), _ZERO)


def _effective_settlement(db: Session, ledger_id: Optional[int], source_type: str,
                          source_id: int, codes, side: str) -> Optional[Decimal]:
    """按来源生效凭证的结算侧金额；无凭证返回 None（未找到），全被冲红返回 0。"""
    moves = _source_moves(db, ledger_id, source_type, source_id)
    if not moves:
        return None
    originals = [move for move in moves if not move.is_reversal]
    if not originals:
        return None
    effective = _effective_originals(moves)
    if not effective:
        return _ZERO
    return _account_side_sum(db, ledger_id, effective, codes, side)


def _effective_debit_total(db: Session, ledger_id: Optional[int], source_type: str,
                           source_id: int) -> Optional[Decimal]:
    moves = _source_moves(db, ledger_id, source_type, source_id)
    if not moves:
        return None
    originals = [move for move in moves if not move.is_reversal]
    if not originals:
        return None
    effective = _effective_originals(moves)
    if not effective:
        return _ZERO
    total = db.query(AccountMoveLine.debit_l2).filter(
        AccountMoveLine.move_id.in_([move.id for move in effective]),
    ).all()
    return sum((to_decimal(row[0]) for row in total), _ZERO)


def _compare_amount(violations: list, *, actual: Optional[Decimal], expected: Decimal,
                    category: str, object_type: str, object_id: Any,
                    label: str, missing_label: str) -> None:
    if actual is None:
        if expected != _ZERO:
            violations.append(_violation(
                f"{label} 应有金额 {_fmt(expected)}，{missing_label}",
                category=category,
                object_type=object_type,
                object_id=object_id,
                expected=_fmt(expected),
                actual=None,
            ))
        return
    diff = actual - expected
    if abs(diff) > MONEY_TOLERANCE:
        violations.append(_violation(
            f"{label} 应有金额 {_fmt(expected)}，实际 {_fmt(actual)}，差 {_fmt(diff)}",
            category=category,
            object_type=object_type,
            object_id=object_id,
            expected=_fmt(expected),
            actual=_fmt(actual),
        ))


# ── 库存与银行 ────────────────────────────────────────────────────


def _check_inventory(db: Session, account_id: Optional[int], affected: dict,
                     snapshot: dict) -> list:
    violations = []
    product_ids = affected.get("products") or []
    if account_id is None or not product_ids:
        return violations
    products = {
        row.id: row for row in db.query(models.Product).filter(
            models.Product.id.in_(product_ids)).all()
    }
    inventories = snapshot.get("inventory") or {}
    moves = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.product_id.in_(product_ids),
    ).all()
    qty_by_product = defaultdict(lambda: _ZERO)
    opening_products = set()
    for move in moves:
        qty_by_product[move.product_id] += to_decimal(move.quantity_l1)
        if move.source_type in (
            EntityType.OPENING_BALANCE.value,
            EntityType.PRODUCT_OPENING.value,
        ):
            opening_products.add(move.product_id)

    for product_id in product_ids:
        product = products.get(product_id)
        if product is None or not product.track_inventory_l3:
            continue
        inv = inventories.get(product_id)
        # 没有期初流水的商品（历史建档库存等无期初来源）无法用流水推导绝对数量，
        # 只核对其余自洽项；有期初流水才核对数量 == 流水汇总。
        if product_id in opening_products:
            expected_qty = qty_by_product[product_id]
            if inv is None:
                if expected_qty != _ZERO:
                    violations.append(_violation(
                        f"商品 {product.name}（#{product_id}）出入库流水净数量 {_fmt_qty(expected_qty)}，但库存记录未找到",
                        category="inventory_quantity",
                        object_type="product",
                        object_id=product_id,
                        expected=_fmt_qty(expected_qty),
                        actual=None,
                    ))
                continue
            actual_qty = to_decimal(inv["quantity"])
            diff_qty = actual_qty - expected_qty
            if diff_qty != _ZERO:
                violations.append(_violation(
                    f"商品 {product.name}（#{product_id}）库存数量 {_fmt_qty(actual_qty)} "
                    f"与出入库流水汇总 {_fmt_qty(expected_qty)} 不一致",
                    category="inventory_quantity",
                    object_type="product",
                    object_id=product_id,
                    expected=_fmt_qty(expected_qty),
                    actual=_fmt_qty(actual_qty),
                ))
        if inv is None:
            continue
        violations.extend(_runtime_violations(db, "AS-03", {"product_id": product_id}))
    return violations


def _check_bank_balances(db: Session, account_id: Optional[int], affected: dict,
                         snapshot: dict) -> list:
    violations = []
    bank_ids = affected.get("bank_accounts") or []
    if account_id is None or not bank_ids:
        return violations
    accounts = db.query(models.BankAccount).filter(
        models.BankAccount.id.in_(bank_ids),
        models.BankAccount.account_id == account_id,
    ).order_by(models.BankAccount.id.asc()).all()
    if not accounts:
        return violations
    bank_snapshot = snapshot.get("bank_balances") or {}
    tx_snapshot = snapshot.get("bank_transactions") or {}
    for account in accounts:
        txs = tx_snapshot.get(account.id) or []
        if not txs:
            # 账户尚无流水时初始余额无法从流水推导，不做绝对余额核对。
            continue
        previous_after = None
        for tx in txs:
            amount = to_decimal(tx["amount"])
            if tx["type"] == TransactionType.INFLOW:
                signed = amount
            else:
                signed = -amount
            after = to_decimal(tx["balance_after"])
            if previous_after is not None:
                expected_after = previous_after + signed
                diff = after - expected_after
                if abs(diff) > MONEY_TOLERANCE:
                    violations.append(_violation(
                        f"银行流水 #{tx['id']} 交易后余额 {_fmt(after)} 与上一笔余额加本次"
                        f"发生额 {_fmt(expected_after)} 不一致",
                        category="bank_balance",
                        object_type="bank_transaction",
                        object_id=tx["id"],
                        field="BankTransaction.balance_after_l4",
                        expected=_fmt(expected_after),
                        actual=_fmt(after),
                    ))
            previous_after = after
        actual = to_decimal(bank_snapshot[account.id])
        diff = actual - previous_after
        if abs(diff) > MONEY_TOLERANCE:
            violations.append(_violation(
                f"银行账户 {account.bank_name}（#{account.id}）余额 {_fmt(actual)} "
                f"与最后一笔流水交易后余额 {_fmt(previous_after)} 不一致",
                category="bank_balance",
                object_type="bank_account",
                object_id=account.id,
                field="BankAccount.balance_l4",
                expected=_fmt(previous_after),
                actual=_fmt(actual),
            ))
    return violations


# ── 收付款与现金流水 ──────────────────────────────────────────────


def _check_fund_bank_flow(db: Session, doc, *, account_id: int, source_kind: str,
                          expected_type: str, expected_amount: Decimal,
                          label: str) -> list:
    violations = []
    if doc.bank_account_id is None:
        if doc.bank_transaction_id is not None:
            # 历史遗留形态：旧版个人垫款付款生成了银行流水但未回填银行账户；
            # 流水存在且来源指向本单据时视为可更正的旧数据（冲红时回填账户），不阻断。
            tx = db.query(models.BankTransaction).filter(
                models.BankTransaction.id == doc.bank_transaction_id,
                models.BankTransaction.account_id == account_id,
            ).first()
            if tx is None or tx.source_type != source_kind or tx.source_id != doc.id:
                violations.append(_violation(
                    f"{label} #{doc.id} 未填银行账户却关联银行流水 #{doc.bank_transaction_id}",
                    category="bank_flow",
                    object_type=source_kind,
                    object_id=doc.id,
                    detail={"bank_transaction_id": doc.bank_transaction_id},
                ))
        return violations
    if doc.bank_transaction_id is None:
        violations.append(_violation(
            f"{label} #{doc.id} 缺少对应银行流水",
            category="bank_flow",
            object_type=source_kind,
            object_id=doc.id,
            expected=f"{expected_type} {_fmt(expected_amount)}",
            actual=None,
        ))
        return violations
    tx = db.query(models.BankTransaction).filter(
        models.BankTransaction.id == doc.bank_transaction_id,
        models.BankTransaction.account_id == account_id,
    ).first()
    if tx is None:
        violations.append(_violation(
            f"{label} #{doc.id} 的银行流水 #{doc.bank_transaction_id} 未找到",
            category="bank_flow",
            object_type=source_kind,
            object_id=doc.id,
            expected=f"{expected_type} {_fmt(expected_amount)}",
            actual=None,
        ))
        return violations
    problems = []
    if tx.bank_account_id != doc.bank_account_id:
        problems.append("银行账户不一致")
    if tx.transaction_type != expected_type:
        problems.append("资金方向不一致")
    if abs(to_decimal(tx.amount_l1) - expected_amount) > MONEY_TOLERANCE:
        problems.append("金额不一致")
    if tx.source_type != source_kind or tx.source_id != doc.id:
        problems.append("流水来源未指向本单据")
    if problems:
        violations.append(_violation(
            f"{label} #{doc.id} 与银行流水 #{tx.id} 不一致：{'、'.join(problems)}",
            category="bank_flow",
            object_type=source_kind,
            object_id=doc.id,
            expected=f"{expected_type} {_fmt(expected_amount)}",
            actual=f"{tx.transaction_type} {_fmt(tx.amount_l1)}",
            detail={"bank_transaction_id": tx.id, "problems": problems},
        ))
    return violations


def _check_receipts(db: Session, account_id: Optional[int], ledger_id: Optional[int],
                    affected: dict) -> list:
    violations = []
    ids = affected.get("receipts") or []
    if account_id is None or not ids:
        return violations
    receipts = db.query(models.Receipt).filter(
        models.Receipt.id.in_(ids),
        models.Receipt.account_id == account_id,
    ).all()
    for receipt in receipts:
        amount = to_decimal(receipt.amount_l1)
        is_mirror = amount < 0
        has_mirror = False
        if not is_mirror:
            has_mirror = db.query(models.Receipt.id).filter(
                models.Receipt.account_id == account_id,
                models.Receipt.amount_l1 < 0,
                models.Receipt.description == f"冲销收款 #{receipt.id}",
            ).first() is not None
        if ledger_id is not None:
            expected_voucher = _ZERO if (is_mirror or has_mirror) else amount
            actual_voucher = _effective_settlement(
                db, ledger_id, EntityType.RECEIPT.value, receipt.id,
                ACCOUNTS_RECEIVABLE, "credit",
            )
            _compare_amount(
                violations, actual=actual_voucher, expected=expected_voucher,
                category="receipt_voucher", object_type=EntityType.RECEIPT.value,
                object_id=receipt.id,
                label=f"收款 #{receipt.id} 生效凭证（应收贷方）",
                missing_label="未找到生效收款凭证",
            )
        violations.extend(_check_fund_bank_flow(
            db, receipt, account_id=account_id, source_kind=EntityType.RECEIPT.value,
            expected_type=TransactionType.OUTFLOW if is_mirror else TransactionType.INFLOW,
            expected_amount=abs(amount), label="收款",
        ))
    return violations


def _check_payments(db: Session, account_id: Optional[int], ledger_id: Optional[int],
                    affected: dict) -> list:
    violations = []
    ids = affected.get("payments") or []
    if account_id is None or not ids:
        return violations
    payments = db.query(models.Payment).filter(
        models.Payment.id.in_(ids),
        models.Payment.account_id == account_id,
    ).all()
    for payment in payments:
        amount = to_decimal(payment.amount_l1)
        withholding = to_decimal(payment.withholding_tax_amount_l1)
        is_mirror = amount < 0
        has_mirror = False
        if not is_mirror:
            has_mirror = db.query(models.Payment.id).filter(
                models.Payment.account_id == account_id,
                models.Payment.amount_l1 < 0,
                models.Payment.description == f"冲销付款 #{payment.id}",
            ).first() is not None
        if ledger_id is not None:
            expected_voucher = _ZERO if (is_mirror or has_mirror) else amount + withholding
            actual_voucher = _effective_debit_total(
                db, ledger_id, EntityType.PAYMENT.value, payment.id)
            _compare_amount(
                violations, actual=actual_voucher, expected=expected_voucher,
                category="payment_voucher", object_type=EntityType.PAYMENT.value,
                object_id=payment.id,
                label=f"付款 #{payment.id} 生效凭证（借方合计）",
                missing_label="未找到生效付款凭证",
            )
        violations.extend(_check_fund_bank_flow(
            db, payment, account_id=account_id, source_kind=EntityType.PAYMENT.value,
            expected_type=TransactionType.INFLOW if is_mirror else TransactionType.OUTFLOW,
            expected_amount=abs(amount), label="付款",
        ))
    return violations


def _check_cash_flows(db: Session, account_id: Optional[int], ledger_id: Optional[int],
                      affected: dict) -> list:
    violations = []
    ids = affected.get("cash_flows") or []
    if account_id is None or ledger_id is None or not ids:
        return violations
    flows = db.query(models.CashFlowTransaction).filter(
        models.CashFlowTransaction.id.in_(ids),
        models.CashFlowTransaction.account_id == account_id,
    ).all()
    for flow in flows:
        expected_voucher = _ZERO if flow.is_reversed else to_decimal(flow.amount_l1)
        actual_voucher = _effective_debit_total(
            db, ledger_id, EntityType.CASH_FLOW.value, flow.id)
        _compare_amount(
            violations, actual=actual_voucher, expected=expected_voucher,
            category="cash_flow_voucher", object_type=EntityType.CASH_FLOW.value,
            object_id=flow.id,
            label=f"现金流水 #{flow.id} 生效凭证（借方合计）",
            missing_label="未找到生效凭证",
        )
    return violations


# ── 原单（销售、采购、退货） ──────────────────────────────────────


def _is_cascade_order(db: Session, account_id: int, order, order_kind: str) -> bool:
    reverse_type = f"{order_kind}_reversal"
    move = db.query(models.StockMove.id).filter(
        models.StockMove.account_id == account_id,
        models.StockMove.source_type == reverse_type,
        models.StockMove.ref_source_id == order.id,
        models.StockMove.cause_source_type == EntityType.INVOICE.value,
    ).first()
    if move is not None:
        return True
    red_invoice = db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.is_red_invoice == True,  # noqa: E712
        models.Invoice.related_order_type == order_kind,
        models.Invoice.related_order_id == order.id,
    ).first()
    if red_invoice is not None:
        return True
    # 无行红票只填 related_original_invoice_id 时不带订单关联：沿原票回溯到本单，
    # 红票冲了挂在本单的原票即属级联冲红（原单状态保留，凭证与库存由级联冲回）。
    red_original_ids = db.query(models.Invoice.related_original_invoice_id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.is_red_invoice == True,  # noqa: E712
        models.Invoice.related_original_invoice_id.isnot(None),
    )
    return db.query(models.Invoice.id).filter(
        models.Invoice.account_id == account_id,
        models.Invoice.id.in_(red_original_ids),
        models.Invoice.related_order_type == order_kind,
        models.Invoice.related_order_id == order.id,
    ).first() is not None


def _product_map(db: Session, product_ids) -> dict:
    ids = [pid for pid in set(product_ids) if pid is not None]
    if not ids:
        return {}
    return {
        row.id: row for row in db.query(models.Product).filter(
            models.Product.id.in_(ids)).all()
    }


def _check_order(db: Session, account_id: int, ledger_id: Optional[int], order, *,
                 order_kind: str, order_label: str, items: list, sign: int,
                 amount_codes, amount_side: str) -> list:
    violations = []
    if _is_cascade_order(db, account_id, order, order_kind):
        return violations
    products = _product_map(db, [row.product_id for row in items])
    status = order.status or OrderStatus.COMPLETED
    active = status == OrderStatus.COMPLETED
    expected_qty = defaultdict(lambda: _ZERO)
    for row in items:
        product = products.get(row.product_id)
        if product is None or not product.track_inventory_l3:
            continue
        expected_qty[row.product_id] += (
            to_decimal(row.quantity_l1) * sign if active else _ZERO
        )
    reverse_type = f"{order_kind}_reversal"
    moves = db.query(models.StockMove).filter(
        models.StockMove.account_id == account_id,
        or_(
            and_(
                models.StockMove.source_type == order_kind,
                models.StockMove.source_id == order.id,
            ),
            and_(
                models.StockMove.source_type == reverse_type,
                models.StockMove.source_id == order.id,
                models.StockMove.cause_source_type.is_(None),
            ),
        ),
    ).all()
    actual_qty = defaultdict(lambda: _ZERO)
    for move in moves:
        actual_qty[move.product_id] += to_decimal(move.quantity_l1)
    for product_id in sorted(set(expected_qty) | set(actual_qty)):
        expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
        actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
        if expected != actual:
            violations.append(_violation(
                f"{order_label} {order.order_no}（#{order.id}）商品 #{product_id} "
                f"应有净数量 {_fmt_qty(expected)}，出入库流水汇总 {_fmt_qty(actual)}",
                category="order_quantity",
                object_type=order_kind,
                object_id=order.id,
                expected=_fmt_qty(expected),
                actual=_fmt_qty(actual),
                detail={"product_id": product_id},
            ))
    if ledger_id is not None:
        expected_amount = to_decimal(order.total_price_l1) if active else _ZERO
        actual_amount = _effective_settlement(
            db, ledger_id, order_kind, order.id, amount_codes, amount_side)
        _compare_amount(
            violations, actual=actual_amount, expected=expected_amount,
            category="order_voucher_amount", object_type=order_kind,
            object_id=order.id,
            label=f"{order_label} {order.order_no}（#{order.id}）生效凭证金额",
            missing_label="未找到生效凭证",
        )
    return violations


def _check_sale_orders(db: Session, account_id: Optional[int], ledger_id: Optional[int],
                       affected: dict) -> list:
    violations = []
    ids = affected.get("sale_orders") or []
    if account_id is None or not ids:
        return violations
    orders = db.query(models.SaleOrder).filter(
        models.SaleOrder.id.in_(ids),
        models.SaleOrder.account_id == account_id,
    ).all()
    for order in orders:
        items = db.query(models.SaleItem).filter(
            models.SaleItem.order_id == order.id).all()
        violations.extend(_check_order(
            db, account_id, ledger_id, order,
            order_kind=EntityType.SALE_ORDER.value, order_label="销售单",
            items=items, sign=-1,
            amount_codes=ACCOUNTS_RECEIVABLE, amount_side="debit",
        ))
    return violations


def _check_purchase_orders(db: Session, account_id: Optional[int],
                           ledger_id: Optional[int], affected: dict) -> list:
    violations = []
    ids = affected.get("purchase_orders") or []
    if account_id is None or not ids:
        return violations
    orders = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id.in_(ids),
        models.PurchaseOrder.account_id == account_id,
    ).all()
    for order in orders:
        items = db.query(models.PurchaseItem).filter(
            models.PurchaseItem.order_id == order.id).all()
        violations.extend(_check_order(
            db, account_id, ledger_id, order,
            order_kind=EntityType.PURCHASE_ORDER.value, order_label="采购单",
            items=items, sign=1,
            amount_codes=(ACCOUNTS_PAYABLE, OTHER_PAYABLES), amount_side="credit",
        ))
    return violations


def _check_sale_returns(db: Session, account_id: Optional[int], ledger_id: Optional[int],
                        affected: dict) -> list:
    violations = []
    ids = affected.get("sale_returns") or []
    if account_id is None or not ids:
        return violations
    returns = db.query(SaleReturn).filter(SaleReturn.id.in_(ids)).all()
    for ret in returns:
        if ret.status != "posted":
            continue
        items = db.query(SaleReturnItem).filter(
            SaleReturnItem.return_id == ret.id).all()
        products = _product_map(db, [row.product_id for row in items])
        allocations = {
            row.product_id: row for row in db.query(models.ReturnAllocation).filter(
                models.ReturnAllocation.account_id == account_id,
                models.ReturnAllocation.return_type == EntityType.SALE_RETURN.value,
                models.ReturnAllocation.return_id == ret.id,
            ).all()
        }
        expected_qty = defaultdict(lambda: _ZERO)
        tracked = set()
        for row in items:
            product = products.get(row.product_id)
            if product is None or not product.track_inventory_l3:
                continue
            tracked.add(row.product_id)
            expected_qty[row.product_id] += to_decimal(row.quantity_l1)
        moves = db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == f"{EntityType.SALE_ORDER.value}_reversal",
            models.StockMove.cause_source_type == EntityType.SALE_RETURN.value,
            models.StockMove.cause_source_id == ret.id,
        ).all()
        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in moves:
            actual_qty[move.product_id] += to_decimal(move.quantity_l1)
            actual_cost[move.product_id] += abs(to_decimal(move.total_cost_l2))
        for product_id in sorted(tracked | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            if expected != actual:
                violations.append(_violation(
                    f"销售退货单 {ret.return_no}（#{ret.id}）商品 #{product_id} "
                    f"应有退货入库数量 {_fmt_qty(expected)}，流水汇总 {_fmt_qty(actual)}",
                    category="sale_return_quantity",
                    object_type=EntityType.SALE_RETURN.value,
                    object_id=ret.id,
                    expected=_fmt_qty(expected),
                    actual=_fmt_qty(actual),
                    detail={"product_id": product_id},
                ))
            if product_id not in tracked:
                continue
            allocation = allocations.get(product_id)
            if allocation is None:
                violations.append(_violation(
                    f"销售退货单 {ret.return_no}（#{ret.id}）商品 #{product_id} 缺少退货分摊记录",
                    category="return_allocation_missing",
                    object_type=EntityType.SALE_RETURN.value,
                    object_id=ret.id,
                    expected=None,
                    actual=None,
                    detail={"product_id": product_id},
                ))
                continue
            expected_cost = to_decimal(allocation.current_cost)
            actual_cost_value = actual_cost[product_id] if product_id in actual_cost else _ZERO
            diff = actual_cost_value - expected_cost
            if abs(diff) > MONEY_TOLERANCE:
                violations.append(_violation(
                    f"销售退货单 {ret.return_no}（#{ret.id}）商品 #{product_id} "
                    f"退货成本应为 {_fmt(expected_cost)}，流水成本 {_fmt(actual_cost_value)}",
                    category="sale_return_cost",
                    object_type=EntityType.SALE_RETURN.value,
                    object_id=ret.id,
                    expected=_fmt(expected_cost),
                    actual=_fmt(actual_cost_value),
                    detail={"product_id": product_id},
                ))
        if ledger_id is not None:
            expected_amount = to_decimal(ret.total_with_tax_l1)
            actual_amount = _effective_settlement(
                db, ledger_id, EntityType.SALE_RETURN.value, ret.id,
                ACCOUNTS_RECEIVABLE, "credit",
            )
            _compare_amount(
                violations, actual=actual_amount, expected=expected_amount,
                category="return_voucher_amount",
                object_type=EntityType.SALE_RETURN.value, object_id=ret.id,
                label=f"销售退货单 {ret.return_no}（#{ret.id}）生效凭证金额",
                missing_label="未找到生效凭证",
            )
        violations.extend(_check_return_exceeds_sale_order(db, ret))
    return violations


def _check_return_exceeds_sale_order(db: Session, ret) -> list:
    violations = []
    if not ret.original_order_id:
        return violations
    order = db.query(models.SaleOrder).filter(
        models.SaleOrder.id == ret.original_order_id).first()
    if order is None:
        return violations
    orig_items = db.query(models.SaleItem).filter(
        models.SaleItem.order_id == order.id).all()
    orig_qty = defaultdict(lambda: _ZERO)
    orig_amount = defaultdict(lambda: _ZERO)
    for row in orig_items:
        orig_qty[row.product_id] += to_decimal(row.quantity_l1)
        orig_amount[row.product_id] += to_decimal(row.total_price_l1)
    returns = db.query(SaleReturn).filter(
        SaleReturn.ledger_id == ret.ledger_id,
        SaleReturn.original_order_id == order.id,
        SaleReturn.status == "posted",
    ).all()
    if not returns:
        return violations
    rows = db.query(SaleReturnItem).filter(
        SaleReturnItem.return_id.in_([row.id for row in returns])).all()
    cum_qty = defaultdict(lambda: _ZERO)
    cum_amount = defaultdict(lambda: _ZERO)
    for row in rows:
        cum_qty[row.product_id] += to_decimal(row.quantity_l1)
        cum_amount[row.product_id] += to_decimal(row.total_price_l1)
    for product_id, qty in sorted(cum_qty.items()):
        expected = orig_qty[product_id] if product_id in orig_qty else _ZERO
        if qty > expected:
            violations.append(_violation(
                f"销售单 {order.order_no}（#{order.id}）商品 #{product_id} "
                f"累计退货数量 {_fmt_qty(qty)} 超过原单数量 {_fmt_qty(expected)}",
                category="return_exceeds_order",
                object_type=EntityType.SALE_RETURN.value,
                object_id=ret.id,
                expected=_fmt_qty(expected),
                actual=_fmt_qty(qty),
                detail={"order_id": order.id, "product_id": product_id},
            ))
    for product_id, amount in sorted(cum_amount.items()):
        expected = orig_amount[product_id] if product_id in orig_amount else _ZERO
        if amount > expected + MONEY_TOLERANCE:
            violations.append(_violation(
                f"销售单 {order.order_no}（#{order.id}）商品 #{product_id} "
                f"累计退货不含税金额 {_fmt(amount)} 超过原单行金额 {_fmt(expected)}",
                category="return_exceeds_order_amount",
                object_type=EntityType.SALE_RETURN.value,
                object_id=ret.id,
                expected=_fmt(expected),
                actual=_fmt(amount),
                detail={"order_id": order.id, "product_id": product_id},
            ))
    return violations


def _check_purchase_returns(db: Session, account_id: Optional[int],
                            ledger_id: Optional[int], affected: dict) -> list:
    violations = []
    ids = affected.get("purchase_returns") or []
    if account_id is None or not ids:
        return violations
    returns = db.query(PurchaseReturn).filter(PurchaseReturn.id.in_(ids)).all()
    for ret in returns:
        if ret.status != "posted":
            continue
        allocations = db.query(models.ReturnAllocation).filter(
            models.ReturnAllocation.account_id == account_id,
            models.ReturnAllocation.return_type == EntityType.PURCHASE_RETURN.value,
            models.ReturnAllocation.return_id == ret.id,
        ).all()
        expected_qty = defaultdict(lambda: _ZERO)
        expected_cost = defaultdict(lambda: _ZERO)
        for row in allocations:
            expected_qty[row.product_id] -= to_decimal(row.quantity)
            expected_cost[row.product_id] += to_decimal(row.current_cost)
        moves = db.query(models.StockMove).filter(
            models.StockMove.account_id == account_id,
            models.StockMove.source_type == f"{EntityType.PURCHASE_ORDER.value}_reversal",
            models.StockMove.cause_source_type == EntityType.PURCHASE_RETURN.value,
            models.StockMove.cause_source_id == ret.id,
        ).all()
        actual_qty = defaultdict(lambda: _ZERO)
        actual_cost = defaultdict(lambda: _ZERO)
        for move in moves:
            actual_qty[move.product_id] += to_decimal(move.quantity_l1)
            actual_cost[move.product_id] += abs(to_decimal(move.total_cost_l2))
        for product_id in sorted(set(expected_qty) | set(actual_qty)):
            expected = expected_qty[product_id] if product_id in expected_qty else _ZERO
            actual = actual_qty[product_id] if product_id in actual_qty else _ZERO
            if expected != actual:
                violations.append(_violation(
                    f"采购退货单 {ret.return_no}（#{ret.id}）商品 #{product_id} "
                    f"应有退货出库数量 {_fmt_qty(expected)}，流水汇总 {_fmt_qty(actual)}",
                    category="purchase_return_quantity",
                    object_type=EntityType.PURCHASE_RETURN.value,
                    object_id=ret.id,
                    expected=_fmt_qty(expected),
                    actual=_fmt_qty(actual),
                    detail={"product_id": product_id},
                ))
            expected_cost_value = (
                expected_cost[product_id] if product_id in expected_cost else _ZERO
            )
            actual_cost_value = (
                actual_cost[product_id] if product_id in actual_cost else _ZERO
            )
            diff = actual_cost_value - expected_cost_value
            if abs(diff) > MONEY_TOLERANCE:
                violations.append(_violation(
                    f"采购退货单 {ret.return_no}（#{ret.id}）商品 #{product_id} "
                    f"退货成本应为 {_fmt(expected_cost_value)}，流水成本 {_fmt(actual_cost_value)}",
                    category="purchase_return_cost",
                    object_type=EntityType.PURCHASE_RETURN.value,
                    object_id=ret.id,
                    expected=_fmt(expected_cost_value),
                    actual=_fmt(actual_cost_value),
                    detail={"product_id": product_id},
                ))
        if ledger_id is not None:
            expected_amount = to_decimal(ret.total_with_tax_l1)
            actual_amount = _effective_settlement(
                db, ledger_id, EntityType.PURCHASE_RETURN.value, ret.id,
                ACCOUNTS_PAYABLE, "debit",
            )
            _compare_amount(
                violations, actual=actual_amount, expected=expected_amount,
                category="return_voucher_amount",
                object_type=EntityType.PURCHASE_RETURN.value, object_id=ret.id,
                label=f"采购退货单 {ret.return_no}（#{ret.id}）生效凭证金额",
                missing_label="未找到生效凭证",
            )
        violations.extend(_check_return_exceeds_purchase_order(db, ret, account_id))
    return violations


def _check_return_exceeds_purchase_order(db: Session, ret, account_id: int) -> list:
    violations = []
    if not ret.original_order_id:
        return violations
    order = db.query(models.PurchaseOrder).filter(
        models.PurchaseOrder.id == ret.original_order_id).first()
    if order is None:
        return violations
    orig_items = db.query(models.PurchaseItem).filter(
        models.PurchaseItem.order_id == order.id).all()
    orig_qty = defaultdict(lambda: _ZERO)
    for row in orig_items:
        orig_qty[row.product_id] += to_decimal(row.quantity_l1)
    returns = db.query(PurchaseReturn).filter(
        PurchaseReturn.ledger_id == ret.ledger_id,
        PurchaseReturn.original_order_id == order.id,
        PurchaseReturn.status == "posted",
    ).all()
    if not returns:
        return violations
    rows = db.query(models.ReturnAllocation).filter(
        models.ReturnAllocation.account_id == account_id,
        models.ReturnAllocation.return_type == EntityType.PURCHASE_RETURN.value,
        models.ReturnAllocation.return_id.in_([row.id for row in returns]),
    ).all()
    cum_qty = defaultdict(lambda: _ZERO)
    for row in rows:
        cum_qty[row.product_id] += to_decimal(row.quantity)
    for product_id, qty in sorted(cum_qty.items()):
        expected = orig_qty[product_id] if product_id in orig_qty else _ZERO
        if qty > expected:
            violations.append(_violation(
                f"采购单 {order.order_no}（#{order.id}）商品 #{product_id} "
                f"累计退货数量 {_fmt_qty(qty)} 超过原单数量 {_fmt_qty(expected)}",
                category="return_exceeds_order",
                object_type=EntityType.PURCHASE_RETURN.value,
                object_id=ret.id,
                expected=_fmt_qty(expected),
                actual=_fmt_qty(qty),
                detail={"order_id": order.id, "product_id": product_id},
            ))
    return violations


# ── 统一入口 ──────────────────────────────────────────────────────


def collect_violations(db: Session, affected: dict, snapshot: Optional[dict] = None) -> list:
    """按受影响范围做局部核对，返回 RuleViolation 列表；不跑全账。

    snapshot 为出口层（commands/pre_commit_snapshot.py）读取的受影响对象
    L4 缓存（库存数量/价值、银行余额与流水链）；服务层不直接读 L4 列。
    缺快照时不静默跳过，抛错由规则入口转为违规并整笔回滚。
    """
    if snapshot is None:
        raise ValueError("缺少受影响对象 L4 快照，无法核对库存与银行余额")
    violations = []
    account_id = affected.get("account_id")
    ledger_id = _resolve_ledger_id(db, account_id)

    move_ids = affected.get("moves") or []
    if move_ids:
        moves = db.query(AccountMove).filter(AccountMove.id.in_(move_ids)).all()
        for move in moves:
            violations.extend(_runtime_violations(db, "AS-01", {"move_id": move.id}))
            if move.is_reversal:
                violations.extend(_runtime_violations(db, "AS-15", {"move_id": move.id}))

    invoice_ids = affected.get("invoices") or []
    if invoice_ids:
        invoices = db.query(models.Invoice).filter(
            models.Invoice.id.in_(invoice_ids)).all()
        for invoice in invoices:
            violations.extend(_runtime_violations(db, "AS-02", {"invoice_id": invoice.id}))
            if invoice.is_red_invoice:
                violations.extend(_runtime_violations(db, "AS-06", {"invoice_id": invoice.id}))

    violations.extend(_check_inventory(db, account_id, affected, snapshot))
    violations.extend(_check_bank_balances(db, account_id, affected, snapshot))
    violations.extend(_check_receipts(db, account_id, ledger_id, affected))
    violations.extend(_check_payments(db, account_id, ledger_id, affected))
    violations.extend(_check_cash_flows(db, account_id, ledger_id, affected))
    violations.extend(_check_sale_orders(db, account_id, ledger_id, affected))
    violations.extend(_check_purchase_orders(db, account_id, ledger_id, affected))
    violations.extend(_check_sale_returns(db, account_id, ledger_id, affected))
    violations.extend(_check_purchase_returns(db, account_id, ledger_id, affected))
    return violations


def has_affected_objects(affected: dict) -> bool:
    if not affected:
        return False
    return any(affected.get(key) for key in _AFFECTED_KEYS)


def run_pre_commit_checks(db: Session, snapshot: Optional[dict] = None) -> Optional[dict]:
    """读取受影响范围并交给规则入口；无写入对象则跳过。

    正常提交路径由命令层接线（commands/pre_commit_guard.py）读取 L4 快照后调用；
    直接调用时缺快照会由规则入口报违规（不静默放行）。
    """
    from rules.runtime_checks import enforce_pre_commit

    touched = db.info.get(TOUCHED_KEY)
    if not touched:
        return None
    affected = build_affected(db, touched)
    if not has_affected_objects(affected):
        return None
    enforce_pre_commit(db, affected, snapshot=snapshot)
    return affected
