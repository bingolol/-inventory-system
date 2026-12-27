"""已确认业务单据的 SQLite 写保护。开发态安装与发行版只读核验共用声明。"""

import re

from sqlalchemy import UniqueConstraint

from enums import EntityType, InvoiceReviewStatus, OrderStatus


def _changed(model, *writable):
    """列默认锁定。只放行后续业务产生的状态、缓存与一次性关联。"""
    columns = model.__table__.columns
    unknown = set(writable).difference(columns.keys())
    if unknown:
        raise ValueError(f"{model.__tablename__} 无此列 {sorted(unknown)}")
    return "(" + " OR ".join(
        f'NEW."{col.name}" IS NOT OLD."{col.name}"'
        for col in columns if col.name not in writable
    ) + ")"


def _guard(model, event, condition):
    table = model.__tablename__
    name = f"trg_posted_{table}_{event.lower()}"
    return name, (
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} WHEN {condition} "
        f"BEGIN SELECT RAISE(ABORT, '已确认单据禁止改写或物理删除：{table}'); END"
    )


def _replacement(model, sealed, *, updating=False):
    """SQLite 默认连接的 REPLACE 可能不触发 DELETE。按主键和唯一索引查找被替换的原单。"""
    table = model.__table__
    keys = [table.primary_key]
    keys.extend(sorted(
        [key for key in table.constraints if isinstance(key, UniqueConstraint)]
        + [idx for idx in table.indexes if idx.unique],
        key=lambda key: key.name,
    ))
    conflicts = []
    for key in keys:
        match = [f'prior."{col.name}" = NEW."{col.name}"' for col in key.columns]
        if updating:
            match.append("prior.id <> OLD.id")
        # 部分唯一索引只约束同时满足索引条件的新旧行。期初冲红后同日重录须放行。
        where = key.dialect_kwargs.get("sqlite_where")
        if where is not None:
            for alias in ("prior", "NEW"):
                clause = re.sub(r"\b\w+\b", lambda m: f"{alias}.{m[0]}"
                                if m[0] in table.columns else m[0], str(where))
                match.append(f"({clause})")
        match.append(f"({sealed.replace('OLD.', 'prior.')})")
        conflicts.append(f"EXISTS (SELECT 1 FROM {table.name} AS prior WHERE {' AND '.join(match)})")
    return " OR ".join(conflicts)


def _lock(model, condition, *, sealed="1"):
    guard = f"({sealed}) AND ({condition})"
    if sealed != "1":
        guard += f" OR ({_replacement(model, sealed, updating=True)})"
    yield _guard(model, "UPDATE", guard)
    yield _guard(model, "DELETE", sealed)
    yield _guard(model, "INSERT", _replacement(model, sealed))


def _lock_lines(model, parent, fk, sealed, *, cost_condition=None):
    """同时检查旧单和新单，防止从草稿把明细调入已确认单。"""
    def frozen(row):
        return (
            f"EXISTS (SELECT 1 FROM {parent.__tablename__} AS header "
            f"WHERE header.id={row}.{fk} AND ({sealed}))"
        )

    yield _guard(model, "DELETE", frozen("OLD"))
    yield _guard(model, "INSERT", (
        f"{frozen('NEW')} OR EXISTS (SELECT 1 FROM {model.__tablename__} AS prior "
        f"WHERE prior.id=NEW.id AND {frozen('prior')})"
    ))
    condition = f"({frozen('OLD')} OR {frozen('NEW')})"
    if cost_condition is not None:
        condition += f" AND ({_changed(model, 'unit_cost_l2')} OR {cost_condition})"
    yield _guard(model, "UPDATE", (
        f"({condition}) OR (NEW.id IS NOT OLD.id AND EXISTS (SELECT 1 FROM "
        f"{model.__tablename__} AS prior WHERE prior.id=NEW.id AND {frozen('prior')}))"
    ))


def _journal(kind, identity):
    return (
        f"EXISTS (SELECT 1 FROM account_moves WHERE source_type='{kind.value}' "
        f"AND source_id={identity})"
    )


def _active_journal(kind):
    return (
        f"EXISTS (SELECT 1 FROM account_moves src WHERE src.source_type='{kind.value}' "
        "AND src.source_id=OLD.id AND src.is_reversal=0 AND src.state='posted' "
        "AND NOT EXISTS (SELECT 1 FROM account_moves rev WHERE rev.reversed_entry_id=src.id "
        "AND rev.ledger_id=src.ledger_id AND rev.is_reversal=1 AND rev.state='posted'))"
    )


def _orders(order, line, kind):
    pending, completed = OrderStatus.PENDING, OrderStatus.COMPLETED
    cancelled, suspended = OrderStatus.CANCELLED, OrderStatus.SUSPENDED
    # 待处理的历史单据也可能已有下游记录，与业务层的草稿边界一致。
    sale = kind == EntityType.SALE_ORDER
    cash = "receipts" if sale else "payments"
    returns = "sale_returns" if sale else "purchase_returns"
    references = [
        ("invoices", "related_order_type", "related_order_id"),
        ("stock_moves", "source_type", "source_id"),
        (cash, "settled_entity_type", "settled_entity_id"),
    ]
    if not sale:
        references.append(("personal_advances", "settled_entity_type", "settled_entity_id"))
    sealed = " OR ".join([
        f"OLD.status IS NOT '{pending}'", "OLD.auto_generated_from IS NOT NULL",
        _journal(kind, "OLD.id"),
        f"EXISTS (SELECT 1 FROM {returns} WHERE original_order_id=OLD.id)",
        *(f"EXISTS (SELECT 1 FROM {table} WHERE account_id=OLD.account_id "
          f"AND {source}='{kind.value}' AND {identity}=OLD.id)"
          for table, source, identity in references),
    ])
    # 删除标记最后写。尚有原凭证未冲销时禁止单独改状态。
    active = _active_journal(kind)
    invalid_transition = (
        f"NEW.status IS NOT OLD.status AND NOT ("
        f"(OLD.status IS '{completed}' AND NEW.status IS '{cancelled}' AND NOT {active}) OR "
        f"(OLD.status IS '{suspended}' AND "
        f"(NEW.status IS '{completed}' OR NEW.status IS '{cancelled}')))"
    )
    yield from _lock(order, (
        f"{_changed(order, 'status', 'payment_status')} OR ({invalid_transition}) "
        f"OR (OLD.status IS '{cancelled}' AND NEW.payment_status IS NOT OLD.payment_status)"
    ), sealed=sealed)
    # 销售出库计算成本发生在确认后、生成第一张凭证前，成本为零同样锁定。
    cost_condition = None
    if kind == EntityType.SALE_ORDER:
        cost_condition = (
            f"{_journal(kind, 'OLD.order_id')} OR NOT EXISTS "
            f"(SELECT 1 FROM sale_orders WHERE id=OLD.order_id AND status='{completed}')"
        )
    yield from _lock_lines(line, order, "order_id", sealed.replace("OLD.", "header."),
                           cost_condition=cost_condition)


def _cash(model, kind):
    # 首次登记时先取得单号，银行流水随后写入。仅允许同账本、同账户、
    # 反向指向本单的流水一次性回填；冲销单保留原始来源。
    new_bank = (
        "OLD.bank_transaction_id IS NULL AND NEW.bank_transaction_id IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM bank_transactions b "
        "WHERE b.id=NEW.bank_transaction_id AND b.account_id=OLD.account_id "
        "AND b.bank_account_id=OLD.bank_account_id AND b.amount_l1=abs(OLD.amount_l1) "
        f"AND b.source_type='{kind.value}' AND b.source_id=OLD.id)"
    )
    same_source = "NEW.source_id IS OLD.source_id AND NEW.source_type IS OLD.source_type"
    new_source = (
        "OLD.source_type IS NULL AND OLD.source_id IS NULL "
        f"AND NEW.source_type IS '{EntityType.BANK_ENTRY.value}' "
        "AND NEW.source_id IS NEW.bank_transaction_id"
    )
    yield from _lock(model, (
        f"{_changed(model, 'bank_transaction_id', 'source_type', 'source_id')} OR NOT ("
        f"(NEW.bank_transaction_id IS OLD.bank_transaction_id AND {same_source}) OR "
        f"({new_bank} AND (({same_source}) OR ({new_source}))))"
    ))


def _reversible(model, *writable, journal=None):
    # 已冲红的单据保留原文和冲红时间，不能靠改标记重新生效。
    yield from _lock(model, (
        f"{_changed(model, 'is_reversed', *writable)} "
        "OR (NEW.is_reversed IS NOT OLD.is_reversed AND NEW.is_reversed IS NOT 1)"
        + (f" OR (NEW.is_reversed IS 1 AND OLD.is_reversed IS NOT 1 AND {_active_journal(journal)})"
           if journal else "")
        + (" OR (OLD.is_reversed IS 1 AND NEW.reversed_at IS NOT OLD.reversed_at)"
           if "reversed_at" in writable else "")
    ))


def posted_document_triggers():
    import models as m
    import models_finance as f

    yield from _orders(m.SaleOrder, m.SaleItem, EntityType.SALE_ORDER)
    yield from _orders(m.PurchaseOrder, m.PurchaseItem, EntityType.PURCHASE_ORDER)
    yield from _cash(m.Receipt, EntityType.RECEIPT)
    yield from _cash(m.Payment, EntityType.PAYMENT)
    yield from _reversible(m.OpeningBalance, "updated_at", journal=EntityType.OPENING_BALANCE)
    yield from _reversible(m.Expense, "payment_status", "payment_id", "reversed_at",
                           journal=EntityType.EXPENSE)
    yield from _reversible(m.CashFlowTransaction, "reversed_at", journal=EntityType.CASH_FLOW)
    yield from _reversible(m.PersonalAdvance, "repayment_status", "paid_amount_l4",
                           "updated_at", "reversed_at")
    yield from _reversible(m.PersonalAdvanceRepaymentAllocation, "reversed_at")
    yield from _lock(m.PersonalAdvanceRepayment, (
        f"{_changed(m.PersonalAdvanceRepayment, 'bank_transaction_id', 'allocation_status', 'is_reversed', 'reversed_at')} "
        "OR (OLD.is_reversed IS 1 AND (NEW.is_reversed IS NOT 1 "
        "OR NEW.reversed_at IS NOT OLD.reversed_at)) "
        "OR (OLD.bank_transaction_id IS NOT NULL "
        "AND NEW.bank_transaction_id IS NOT OLD.bank_transaction_id)"
    ))
    yield from _lock(m.FixedAsset, _changed(
        m.FixedAsset, "asset_code", "name", "category", "salvage_rate_l3", "useful_life_l3",
        "depreciation_method_l3", "status", "accumulated_depreciation_l4", "updated_at"))
    yield from _lock(m.IntangibleAsset, _changed(
        m.IntangibleAsset, "asset_code", "name", "category", "useful_life_l3",
        "status", "accumulated_amortization_l4", "updated_at"))
    yield from _invoices(m.Invoice, m.InvoiceItem)
    yield from _lock_lines(f.SaleReturnItem, f.SaleReturn, "return_id", "header.status IS NOT 'draft'")
    for model in (m.ExpensePaymentAllocation, m.ReturnAllocation):
        yield from _lock(model, "1")
    for model, cash in ((f.SaleReturn, "receipt_id"), (f.PurchaseReturn, "payment_id")):
        yield from _lock(model, _changed(model, "refund_status", cash),
                         sealed="OLD.status IS NOT 'draft'")


def can_edit_invoice(invoice):
    """待核红票可补行，未挂单、未入账的蓝票仍可编辑。"""
    if invoice.is_reversed or invoice.booked_date_l1 is not None:
        return False
    if invoice.is_red_invoice:
        return (invoice.review_status_l1 == InvoiceReviewStatus.PENDING
                and invoice.related_original_invoice_id is not None)
    return invoice.related_order_id is None and invoice.related_original_invoice_id is None


def _invoices(invoice, line):
    sealed = (
        "OLD.is_reversed IS 1 OR OLD.booked_date_l1 IS NOT NULL OR "
        "(OLD.is_red_invoice IS 1 AND (OLD.related_original_invoice_id IS NULL OR "
        f"OLD.review_status_l1 IS NOT '{InvoiceReviewStatus.PENDING}')) OR "
        "(OLD.is_red_invoice IS NOT 1 AND (OLD.related_order_id IS NOT NULL "
        "OR OLD.related_original_invoice_id IS NOT NULL))"
    )
    yield from _lock(invoice, (
        f"{_changed(invoice, 'certification_status_l3', 'certification_date_l3', 'booked_date_l1', 'is_reversed', 'reversed_at')} "
        "OR OLD.is_reversed IS 1 OR OLD.booked_date_l1 IS NOT NULL "
        "OR (OLD.certification_date_l3 IS NOT NULL AND "
        "(NEW.certification_date_l3 IS NOT OLD.certification_date_l3 "
        "OR NEW.certification_status_l3 IS NOT OLD.certification_status_l3)) "
        "OR (NEW.is_reversed IS NOT OLD.is_reversed AND NEW.is_reversed IS NOT 1)"
    ), sealed=sealed)
    yield from _lock_lines(line, invoice, "invoice_id", sealed.replace("OLD.", "header."))
