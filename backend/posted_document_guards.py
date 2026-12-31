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


def _opening_binding_evidence(row):
    """Physical evidence for the one permitted existing opening state transition.

    A persisted original voucher supplies the GL identity. The application additionally
    verifies permanent ledger authorization and observes the exact command effects.
    Never derive the original ledger from an editable code or a bank's current balance.
    """
    original = (
        "src.source_type='opening_balance' AND src.is_reversal=0 AND src.state='posted' "
        f"AND src.source_id={row}.id AND date(src.date_l1)=date({row}.date_l1) "
    )
    return (
        f"(SELECT count(*) FROM account_moves src WHERE {original})=1 AND "
        f"EXISTS (SELECT 1 FROM account_moves src WHERE {original} AND "
        "NOT EXISTS (SELECT 1 FROM account_moves rev WHERE rev.ledger_id=src.ledger_id "
        "AND rev.reversed_entry_id=src.id AND rev.is_reversal=1 AND rev.state='posted') "
        "AND NOT EXISTS (SELECT 1 FROM account_periods p WHERE p.ledger_id=src.ledger_id "
        f"AND date({row}.date_l1) BETWEEN p.date_start AND p.date_end AND "
        "(lower(p.state) IN ('closed','closing') OR p.cost_closed=1 OR p.profit_closed=1)) "
        "AND NOT EXISTS (SELECT 1 FROM account_moves close_move WHERE "
        "close_move.ledger_id=src.ledger_id AND close_move.source_type='period_close' "
        "AND close_move.state='posted' AND close_move.is_reversal=0 "
        f"AND strftime('%Y-%m',close_move.date_l1)=strftime('%Y-%m',{row}.date_l1) "
        "AND NOT EXISTS (SELECT 1 FROM account_moves rev WHERE "
        "rev.ledger_id=close_move.ledger_id AND rev.reversed_entry_id=close_move.id "
        "AND rev.is_reversal=1 AND rev.state='posted')) "
        "AND (SELECT round(coalesce(sum(l.debit_l2-l.credit_l2),0),2) "
        "FROM account_move_lines l JOIN ledger_accounts a ON a.id=l.ledger_account_id "
        "WHERE l.move_id=src.id AND a.ledger_id=src.ledger_id AND a.code='1002')="
        f"{row}.bank_balance_l1) "
        f"AND NOT EXISTS (SELECT 1 FROM bank_transactions WHERE account_id={row}.account_id) "
        f"AND NOT EXISTS (SELECT 1 FROM bank_reconciliations WHERE account_id={row}.account_id) "
        "AND NOT EXISTS (SELECT 1 FROM account_moves m JOIN account_move_lines l ON l.move_id=m.id "
        "JOIN ledger_accounts a ON a.id=l.ledger_account_id WHERE "
        "a.ledger_id=m.ledger_id AND a.code='1002' AND m.state='posted' "
        f"AND m.ledger_id=(SELECT src.ledger_id FROM account_moves src WHERE {original}) "
        "AND (m.source_type IS NULL OR m.source_type<>'opening_balance'))"
    )


def _opening_allocations(opening, allocation):
    total = (
        "SELECT round(coalesce(sum(amount_l1),0),2) FROM opening_balance_bank_allocations "
        "WHERE opening_balance_id=OLD.id"
    )
    wrong_owner = (
        "EXISTS (SELECT 1 FROM opening_balance_bank_allocations a "
        "LEFT JOIN bank_accounts b ON b.id=a.bank_account_id WHERE a.opening_balance_id=OLD.id "
        "AND (a.account_id<>OLD.account_id OR b.account_id IS NOT OLD.account_id "
        "OR a.amount_l1<=0 OR round(a.amount_l1,2)<>a.amount_l1))"
    )
    valid_bind = (
        "OLD.bank_allocation_status IS 'pending' AND NEW.bank_allocation_status IS 'allocated' "
        "AND OLD.is_reversed=0 AND NEW.is_reversed IS OLD.is_reversed AND OLD.bank_balance_l1>0 "
        f"AND ({total})=OLD.bank_balance_l1 AND NOT ({wrong_owner}) "
        f"AND {_opening_binding_evidence('OLD')}"
    )
    yield from _lock(opening, (
        f"{_changed(opening, 'is_reversed', 'updated_at', 'bank_allocation_status')} "
        "OR (NEW.is_reversed IS NOT OLD.is_reversed AND NEW.is_reversed IS NOT 1) "
        f"OR (NEW.is_reversed IS 1 AND OLD.is_reversed IS NOT 1 AND {_active_journal(EntityType.OPENING_BALANCE)}) "
        f"OR (NEW.bank_allocation_status IS NOT OLD.bank_allocation_status AND NOT ({valid_bind}))"
    ))
    # Existing allocation facts may never be updated/deleted/replaced. Creation can
    # append only before its original voucher locks it; pending can append only
    # within a legal explicit binding. T7 verifies whole-transaction exact balance.
    valid_insert = (
        "EXISTS (SELECT 1 FROM opening_balances ob JOIN bank_accounts b ON b.id=NEW.bank_account_id "
        "WHERE ob.id=NEW.opening_balance_id AND ob.account_id=NEW.account_id "
        "AND b.account_id=NEW.account_id AND ob.is_reversed=0 AND ob.bank_balance_l1>0 "
        "AND NEW.amount_l1>0 AND round(NEW.amount_l1,2)=NEW.amount_l1 "
        "AND round(NEW.amount_l1+coalesce((SELECT sum(a.amount_l1) FROM opening_balance_bank_allocations a "
        "WHERE a.opening_balance_id=ob.id),0),2)<=ob.bank_balance_l1 "
        "AND ((ob.bank_allocation_status='allocated' AND NOT EXISTS (SELECT 1 FROM account_moves m "
        "WHERE m.source_type='opening_balance' AND m.source_id=ob.id)) OR "
        f"(ob.bank_allocation_status='pending' AND {_opening_binding_evidence('ob')})))"
    )
    yield _guard(allocation, "INSERT", f"({_replacement(allocation, '1')}) OR NOT ({valid_insert})")
    yield _guard(allocation, "UPDATE", "1")
    yield _guard(allocation, "DELETE", "1")


def posted_document_triggers():
    import models as m
    import models_finance as f

    # Tax declaration version references are typed by the immutable source_type.
    tax_refs = " OR ".join(
        f"(NEW.source_type='{kind}' AND EXISTS (SELECT 1 FROM {model.__tablename__} d JOIN accounts a ON a.id=d.account_id JOIN ledgers l ON l.account_uid=a.ledger_uid WHERE d.id=NEW.tax_declaration_id AND l.id=NEW.ledger_id))"
        for kind, model in ((EntityType.VAT_TRANSFER_OUT.value, f.VATDeclaration), (EntityType.TAX_SURCHARGE.value, f.SurchargeDeclaration)))
    yield ("trg_check_tax_declaration_voucher_owner", "CREATE TRIGGER trg_check_tax_declaration_voucher_owner BEFORE INSERT ON account_moves WHEN NEW.tax_declaration_id IS NOT NULL AND NOT (" + tax_refs + ") BEGIN SELECT RAISE(ABORT, '税凭证与明确申报版本归属不符'); END")

    yield ("trg_check_period_voucher_owner", "CREATE TRIGGER trg_check_period_voucher_owner BEFORE INSERT ON account_moves WHEN NEW.account_period_id IS NOT NULL AND (NEW.tax_declaration_id IS NOT NULL OR NOT EXISTS (SELECT 1 FROM account_periods p WHERE p.id=NEW.account_period_id AND p.ledger_id=NEW.ledger_id AND p.date_end=NEW.date_l1)) BEGIN SELECT RAISE(ABORT, '会计派生凭证与真实所属期间不一致'); END")

    # 独立 SQLite 连接不一定启用递归触发器。替换写入必须在删除原记录之前拦住。
    for model in (m.StockMove, f.AccountMove, m.BankTransaction, m.FixedAssetDepreciation,
                  m.IntangibleAssetAmortization, f.AccountMoveLine):
        condition = _replacement(model, "1")
        if model is f.AccountMoveLine:
            condition += (" OR EXISTS (SELECT 1 FROM account_moves "
                          "WHERE id=NEW.move_id AND state='posted')")
        yield _guard(model, "INSERT", condition)
        if model in (f.AccountMove, m.BankTransaction):
            yield _guard(model, "UPDATE", _replacement(model, "1", updating=True))

    yield from _orders(m.SaleOrder, m.SaleItem, EntityType.SALE_ORDER)
    yield from _orders(m.PurchaseOrder, m.PurchaseItem, EntityType.PURCHASE_ORDER)
    yield from _cash(m.Receipt, EntityType.RECEIPT)
    yield from _cash(m.Payment, EntityType.PAYMENT)
    yield from _opening_allocations(m.OpeningBalance, m.OpeningBalanceBankAllocation)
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
    # Declaration versions: all source/date/amount fields are immutable. A single
    # current -> historical transition is allowed; INSERT must be a valid new
    # original or a same-account/same-period successor of the deactivated record.
    for model in (f.VATDeclaration, f.SurchargeDeclaration, f.IncomeTaxDeclaration):
        table = model.__tablename__
        yield _guard(model, "UPDATE", f"{_changed(model, 'is_current')} OR (NEW.is_current IS NOT OLD.is_current AND NOT (OLD.is_current IS 1 AND NEW.is_current IS 0))")
        yield _guard(model, "DELETE", "1")
        lineage = (f"NEW.is_current IS NOT 1 OR (NEW.supersedes_id IS NULL AND EXISTS (SELECT 1 FROM {table} p WHERE p.account_id=NEW.account_id AND p.period=NEW.period)) OR "
                   f"(NEW.supersedes_id IS NOT NULL AND (NOT EXISTS (SELECT 1 FROM {table} p WHERE p.id=NEW.supersedes_id AND p.account_id=NEW.account_id AND p.period=NEW.period AND p.is_current=0) OR trim(coalesce(NEW.revision_reason,''))='' OR trim(coalesce(NEW.source_evidence,''))='' OR NEW.revision_request_digest IS NULL))")
        if model is f.SurchargeDeclaration:
            lineage += (" OR NOT EXISTS (SELECT 1 FROM vat_declarations v WHERE v.id=NEW.vat_declaration_id AND v.account_id=NEW.account_id AND v.period=NEW.period)")
        yield _guard(model, "INSERT", f"({_replacement(model, '1')}) OR ({lineage})")
    # The explicit original payment-registration association is never changed to a
    # different declaration. Historical NULLs stay unknown until an allowed explicit
    # one-time source assignment (no backfill by date, amount or current ID).
    payment = f.TaxPaymentRegistration
    references = " OR ".join(f"(NEW.tax_type='{kind}' AND EXISTS (SELECT 1 FROM {model.__tablename__} d WHERE d.id=NEW.declaration_id AND d.account_id=NEW.account_id AND d.period=NEW.tax_period))"
                             for kind, model in (("vat", f.VATDeclaration), ("surcharge", f.SurchargeDeclaration), ("income_tax", f.IncomeTaxDeclaration)))
    invalid = f"NEW.declaration_id IS NOT NULL AND NOT ({references})"
    yield _guard(payment, "INSERT", f"({invalid}) OR ({_replacement(payment, '1')})")
    known_fields = ('declared_amount_l1','tax_office_query_date_l1','personal_payment_date_l1','payer_name_l1','source_evidence','declared_source_evidence','declared_date','date_relation_note')
    immutable_known = ' OR '.join(f"(NEW.{field} IS NOT OLD.{field} AND OLD.{field} IS NOT NULL AND trim(CAST(OLD.{field} AS TEXT))<>'')" for field in known_fields)
    immutable_root = _changed(payment,'declaration_id','declared_amount_l1','tax_office_query_date_l1','personal_payment_date_l1','payer_name_l1','source_evidence','declared_source_evidence','declared_date','date_relation_note','unverified_fields','verification_status','status','payment_id','updated_at')
    yield _guard(payment, "UPDATE", f"{immutable_root} OR {immutable_known} OR (NEW.declaration_id IS NOT OLD.declaration_id AND NOT (OLD.declaration_id IS NULL AND OLD.status='registered' AND NEW.declaration_id IS NOT NULL AND NOT ({invalid}))) OR NEW.status NOT IN ('registered','converted') OR (NEW.status='registered' AND NEW.payment_id IS NOT NULL) OR (NEW.status='converted' AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.id=NEW.payment_id AND p.account_id=NEW.account_id AND p.tax_type=NEW.tax_type AND p.tax_period=NEW.tax_period AND p.amount_l1=NEW.amount_l1 AND p.tax_declaration_id IS NEW.declaration_id)) OR (OLD.status IS 'converted' AND (NEW.status IS NOT OLD.status OR NEW.payment_id IS NOT OLD.payment_id))")
    yield _guard(payment,'DELETE','1')
    from models_tax_evidence import HistoricalTaxEvidence
    yield from _lock(HistoricalTaxEvidence,'1')
    identity=m.TaxpayerTypeHistory
    # Confirm/correct creates a new actual basis; only the old successor pointer may change once.
    yield _guard(identity,'UPDATE',f"{_changed(identity,'superseded_by_id')} OR (NEW.superseded_by_id IS NOT OLD.superseded_by_id AND NOT (OLD.superseded_by_id IS NULL AND NEW.superseded_by_id IS NOT NULL AND NEW.superseded_by_id<>OLD.id AND EXISTS (SELECT 1 FROM taxpayer_type_history h WHERE h.id=NEW.superseded_by_id AND h.account_id=OLD.account_id AND h.confirmation_status='confirmed')))" )

    # Fixed reports, original file bytes, reviews, receipt claims and source
    # links are append-only evidence, including independent SQLite writers.
    from models_reporting import ReportVersion,ReportEvidence,ReportEvidenceReview,ReportReceiptClaim,ReportSourceLink
    for model in (ReportVersion,ReportEvidence,ReportEvidenceReview,ReportReceiptClaim,ReportSourceLink):
        yield from _lock(model,"1")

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


def declared_triggers():
    """安装与发行版校验共用完整声明，包含原始流水与分录保护。"""
    triggers = _immutable_update_triggers()
    triggers += _immutable_delete_triggers()
    triggers += _row_constraint_triggers()
    triggers.extend(posted_document_triggers())
    return triggers


def _immutable_update_triggers():
    """真相源表禁止 UPDATE；错误更正走红冲。触发器名沿用既有硬编码名。

    分录行例外：核销推进（reconciled、amount_residual_l2）是生产流程的合法
    UPDATE（engine_receivable.py），触发器用 WHEN 只拦账务事实字段变化。
    """
    entries = [
        ("trg_immutable_stock_moves", "stock_moves",
         "StockMove 是库存真相源，禁止 UPDATE，错误更正请通过红冲调整单实现"),
        ("trg_immutable_account_moves", "account_moves",
         "AccountMove 是会计凭证真相源，禁止 UPDATE，错误更正请通过红字冲销实现",
         # WHEN 只拦账务事实字段：purchase_order_ref 是关联引用（#331），补齐缺失
         # 引用（NULL→非 NULL，存量回填）放行；已写入的引用被锁定，改动或清空仍拦。
         "NEW.id IS NOT OLD.id OR NEW.ledger_id IS NOT OLD.ledger_id "
         "OR NEW.journal_id IS NOT OLD.journal_id "
         "OR NEW.name IS NOT OLD.name "
         "OR NEW.move_type IS NOT OLD.move_type "
         "OR NEW.date_l1 IS NOT OLD.date_l1 "
         # 明细写完才能过账。只接受一次草稿转过账，已过账凭证不能重新打开。
         "OR (NEW.state IS NOT OLD.state AND NOT (OLD.state IS 'draft' AND NEW.state IS 'posted' "
         "AND EXISTS (SELECT 1 FROM account_move_lines WHERE move_id=OLD.id))) "
         "OR NEW.ref IS NOT OLD.ref "
         "OR NEW.source_type IS NOT OLD.source_type "
         "OR NEW.source_id IS NOT OLD.source_id "
         "OR NEW.tax_declaration_id IS NOT OLD.tax_declaration_id "
         "OR NEW.account_period_id IS NOT OLD.account_period_id "
         "OR NEW.amount_total_l2 IS NOT OLD.amount_total_l2 "
         "OR NEW.amount_untaxed_l2 IS NOT OLD.amount_untaxed_l2 "
         "OR NEW.amount_tax_l2 IS NOT OLD.amount_tax_l2 "
         "OR NEW.operator_id IS NOT OLD.operator_id "
         "OR NEW.posted_at IS NOT OLD.posted_at "
         "OR NEW.reversed_entry_id IS NOT OLD.reversed_entry_id "
         "OR NEW.is_reversal IS NOT OLD.is_reversal "
         "OR (OLD.purchase_order_ref IS NOT NULL "
         "AND NEW.purchase_order_ref IS NOT OLD.purchase_order_ref)"),
        ("trg_immutable_depreciations", "fixed_asset_depreciations",
         "FixedAssetDepreciation 是折旧真相源，禁止 UPDATE"),
        ("trg_immutable_bank_transactions", "bank_transactions",
         "BankTransaction 是银行流水真相源，禁止修改账务事实，错误更正请通过红冲实现",
         "NEW.id IS NOT OLD.id OR NEW.account_id IS NOT OLD.account_id "
         "OR NEW.bank_account_id IS NOT OLD.bank_account_id "
         "OR NEW.transaction_type IS NOT OLD.transaction_type "
         "OR NEW.amount_l1 IS NOT OLD.amount_l1 "
         "OR NEW.balance_after_l4 IS NOT OLD.balance_after_l4 "
         "OR NEW.transaction_date_l1 IS NOT OLD.transaction_date_l1 "
         "OR NEW.description IS NOT OLD.description "
         "OR NEW.reference_no IS NOT OLD.reference_no "
         "OR NEW.flow_category_l2 IS NOT OLD.flow_category_l2 "
         "OR NEW.cash_flow_item_code_l2 IS NOT OLD.cash_flow_item_code_l2 "
         "OR NEW.source_type IS NOT OLD.source_type "
         "OR NEW.source_id IS NOT OLD.source_id "
         "OR NEW.client_request_id_l1 IS NOT OLD.client_request_id_l1 "
         "OR (OLD.is_reversed IS 1 AND (NEW.is_reversed IS NOT 1 "
         "OR NEW.reversed_at IS NOT OLD.reversed_at))"),
        ("trg_immutable_amortizations", "intangible_asset_amortizations",
         "IntangibleAssetAmortization 是摊销流水真相源，禁止 UPDATE"),
        ("trg_immutable_account_move_lines", "account_move_lines",
         "分录行是借贷金额与往来对象真相源，禁止 UPDATE，错误更正请通过红字冲销实现",
         "NEW.id IS NOT OLD.id OR NEW.debit_l2 IS NOT OLD.debit_l2 "
         "OR NEW.credit_l2 IS NOT OLD.credit_l2 "
         "OR NEW.amount_currency_l2 IS NOT OLD.amount_currency_l2 "
         "OR NEW.move_id IS NOT OLD.move_id "
         "OR NEW.ledger_account_id IS NOT OLD.ledger_account_id "
         "OR NEW.currency_id IS NOT OLD.currency_id "
         "OR NEW.name IS NOT OLD.name "
         "OR NEW.partner_id IS NOT OLD.partner_id "
         "OR NEW.partner_type IS NOT OLD.partner_type "
         "OR NEW.product_id IS NOT OLD.product_id "
         "OR NEW.display_type IS NOT OLD.display_type"),
    ]
    return [
        (trg_name, _immutable_update_trigger_sql(trg_name, table, msg, when))
        for trg_name, table, msg, *rest in entries
        for when in [rest[0] if rest else None]
    ]


def _immutable_delete_triggers():
    """真相源表禁止 DELETE，历史完整性保护。"""
    entries = [
        ("stock_moves", "StockMove 是库存真相源"),
        ("account_moves", "AccountMove 是会计凭证真相源"),
        ("fixed_asset_depreciations", "FixedAssetDepreciation 是折旧真相源"),
        ("bank_transactions", "BankTransaction 是银行流水真相源"),
        ("intangible_asset_amortizations", "IntangibleAssetAmortization 是摊销流水真相源"),
        ("account_move_lines", "分录行是借贷金额与往来对象真相源"),
    ]
    return [
        (f"trg_immutable_delete_{table}", _delete_trigger_sql(table, f"{desc}，禁止 DELETE，历史完整性保护"))
        for table, desc in entries
    ]


def _row_constraint_triggers():
    """行级约束（存储层防线矩阵 CHECK 项）：SQLite 不支持 ALTER TABLE ADD CHECK，
    以 BEFORE INSERT/UPDATE 触发器 + RAISE(ABORT) 落地，语义等价于 CHECK。
    WHERE 条件对 NULL 天然放行（NULL 比较结果非真）。

    触发器名与建表 SQL 由同一条 (表, 事件, 规则) 生成：两处各写一遍会让声明名与
    实际安装名分叉，按声明名核对防线的判据就会误判。
    """
    return [
        (f"trg_check_{table}_{event}", _row_constraint_sql(table, event, rules))
        for table, event, rules in _ROW_CONSTRAINTS
    ]


# (表, 事件, [(中止消息, WHERE 条件)])：一行对应一个触发器
_ROW_CONSTRAINTS = [
    ("account_move_lines", "INSERT", [
        ("分录行借贷互斥：同一行 debit_l2 与 credit_l2 不得同时非零",
         "NEW.debit_l2 != 0 AND NEW.credit_l2 != 0"),
        ("分录行借贷金额非负：debit_l2 与 credit_l2 不得为负",
         "NEW.debit_l2 < 0 OR NEW.credit_l2 < 0"),
    ]),
    ("account_move_lines", "UPDATE", [
        ("分录行借贷互斥：同一行 debit_l2 与 credit_l2 不得同时非零",
         "NEW.debit_l2 != 0 AND NEW.credit_l2 != 0"),
        ("分录行借贷金额非负：debit_l2 与 credit_l2 不得为负",
         "NEW.debit_l2 < 0 OR NEW.credit_l2 < 0"),
    ]),
    ("inventory", "INSERT", [
        ("库存行非负：quantity_l4 与 average_cost_l4 不得为负",
         "NEW.quantity_l4 < 0 OR NEW.average_cost_l4 < 0"),
    ]),
    ("inventory", "UPDATE", [
        ("库存行非负：quantity_l4 与 average_cost_l4 不得为负",
         "NEW.quantity_l4 < 0 OR NEW.average_cost_l4 < 0"),
    ]),
    ("payments", "INSERT", [
        ("付款金额不得为 0：正数为付款、负数为红冲，0 不是有效付款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("payments", "UPDATE", [
        ("付款金额不得为 0：正数为付款、负数为红冲，0 不是有效付款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("receipts", "INSERT", [
        ("收款金额不得为 0：正数为收款、负数为红冲，0 不是有效收款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("receipts", "UPDATE", [
        ("收款金额不得为 0：正数为收款、负数为红冲，0 不是有效收款事实",
         "NEW.amount_l1 = 0"),
    ]),
    ("personal_advance_repayments", "INSERT", [
        ("偿还金额必须大于 0：0 不是有效偿还事实",
         "NEW.amount_l1 <= 0"),
        ("待分配偿还必须关联已有银行流水：advance_id 为空时 bank_transaction_id 不得为空",
         "NEW.advance_id IS NULL AND NEW.bank_transaction_id IS NULL"),
    ]),
    ("personal_advance_repayments", "UPDATE", [
        ("偿还金额必须大于 0：0 不是有效偿还事实",
         "NEW.amount_l1 <= 0"),
        ("待分配偿还必须关联已有银行流水：advance_id 为空时 bank_transaction_id 不得为空",
         "NEW.advance_id IS NULL AND NEW.bank_transaction_id IS NULL"),
    ]),
]


def _immutable_update_trigger_sql(trg_name, table, msg, when=None):
    when_clause = f"WHEN {when} " if when else ""
    return (
        f"CREATE TRIGGER {trg_name} "
        f"BEFORE UPDATE ON {table} "
        f"{when_clause}"
        f"BEGIN "
        f"SELECT RAISE(ABORT, '{msg}'); "
        f"END"
    )


def _delete_trigger_sql(table, msg):
    return (
        f"CREATE TRIGGER trg_immutable_delete_{table} "
        f"BEFORE DELETE ON {table} "
        f"BEGIN "
        f"SELECT RAISE(ABORT, '{msg}'); "
        f"END"
    )


def _row_constraint_sql(table, event, rules):
    """一个触发器管同表同事件的多条行级规则，逐条 SELECT RAISE。

    rules: [(消息, WHERE 条件)]，条件命中即中止写入。
    """
    checks = " ".join(
        f"SELECT RAISE(ABORT, '{msg}') WHERE {cond};" for msg, cond in rules
    )
    return (
        f"CREATE TRIGGER trg_check_{table}_{event} "
        f"BEFORE {event} ON {table} "
        f"BEGIN {checks} END"
    )
