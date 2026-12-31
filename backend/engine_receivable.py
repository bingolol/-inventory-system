"""应收应付引擎"""
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from models_finance import (
    LedgerAccount, AccountMove, AccountMoveLine, AccountPartialReconcile,
)
from accounting_engine import AccountingError, AccountingErrorCode
from lineage import reads, writes
from operation_result import EntityType
from utils.price import zero_if_absent


RECONCILABLE_ACCOUNT_TYPES = ("asset_receivable", "liability_payable")


def _residual(line: AccountMoveLine) -> Decimal:
    # A 类（§2.9）：分录行只有借/贷一方，amount_residual_l2 的 NULL 会计上就是 0（无残额）
    return zero_if_absent(line.amount_residual_l2)


class ReceivableEngine:
    """应收应付引擎 - 由 JournalEngine 内部调用"""

    def __init__(self, db: Session):
        self.db = db

    def reconcile(self, ledger_id: int, debit_line_id: int, credit_line_id: int, amount: Decimal):
        debit_line = self.db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMoveLine.id == debit_line_id,
            AccountMove.ledger_id == ledger_id,
        ).first()

        credit_line = self.db.query(AccountMoveLine).join(AccountMove).filter(
            AccountMoveLine.id == credit_line_id,
            AccountMove.ledger_id == ledger_id,
        ).first()

        if not debit_line or not credit_line:
            raise AccountingError(AccountingErrorCode.LINE_NOT_FOUND,
                "核销行不存在或不属于当前账本")

        self._apply_reconcile(ledger_id, debit_line, credit_line, amount)

    # 核销金额由调用方按剩余应付/应收定好传入，本函数只负责把这笔 L2 核销记录落库
    @writes(AccountPartialReconcile.amount_l2)
    def _apply_reconcile(self, ledger_id: int, debit_line: AccountMoveLine,
                         credit_line: AccountMoveLine, amount: Decimal):
        self.db.add(AccountPartialReconcile(
            ledger_id=ledger_id,
            debit_move_id=debit_line.id,
            credit_move_id=credit_line.id,
            amount_l2=amount,
        ))

        debit_line.amount_residual_l2 = _residual(debit_line) - amount
        credit_line.amount_residual_l2 = _residual(credit_line) - amount

        if debit_line.amount_residual_l2 <= 0:
            debit_line.reconciled = True
        if credit_line.amount_residual_l2 <= 0:
            credit_line.reconciled = True

    @staticmethod
    def _document_key(entity_type, entity_id):
        """关联单据键；other/空类型表示没有可识别的业务单据。"""
        if not entity_type or entity_type == "other" or entity_id is None:
            return None
        return (entity_type, entity_id)

    def link_keys_for_moves(self, move_ids) -> dict:
        """按凭证来源解析关联业务单据键，用于同单优先排序与消费资格。"""
        ids = list({int(move_id) for move_id in move_ids})
        if not ids:
            return {}

        rows = self.db.query(
            AccountMove.id, AccountMove.source_type, AccountMove.source_id, AccountMove.ledger_id, AccountMove.move_type,
        ).filter(AccountMove.id.in_(ids)).all()

        receipt_ids = {row.source_id for row in rows
                       if row.source_type == EntityType.RECEIPT.value and row.source_id is not None}
        payment_ids = {row.source_id for row in rows
                       if row.source_type == EntityType.PAYMENT.value and row.source_id is not None}

        from models import Receipt, Payment

        receipt_links = {}
        if receipt_ids:
            for receipt in self.db.query(
                Receipt.id, Receipt.settled_entity_type, Receipt.settled_entity_id,
            ).filter(Receipt.id.in_(receipt_ids)).all():
                receipt_links[receipt.id] = self._document_key(
                    receipt.settled_entity_type, receipt.settled_entity_id)

        payment_links = {}
        if payment_ids:
            for payment in self.db.query(
                Payment.id, Payment.settled_entity_type, Payment.settled_entity_id,
            ).filter(Payment.id.in_(payment_ids)).all():
                payment_links[payment.id] = self._document_key(
                    payment.settled_entity_type, payment.settled_entity_id)

        keys = {}
        for row in rows:
            if row.source_type == EntityType.SALE_ORDER.value:
                keys[row.id] = (EntityType.SALE_ORDER.value, row.source_id)
            elif row.source_type == EntityType.PURCHASE_ORDER.value:
                keys[row.id] = (EntityType.PURCHASE_ORDER.value, row.source_id)
            elif row.source_type == EntityType.EXPENSE.value:
                keys[row.id] = (EntityType.EXPENSE.value, row.source_id)
            elif row.source_type in (EntityType.FIXED_ASSET.value,
                                      EntityType.FIXED_ASSET_PURCHASE.value):
                # 直接路由与采购路径并存两种来源，业务键统一为 ("fixed_asset", id)
                keys[row.id] = (EntityType.FIXED_ASSET.value, row.source_id)
            elif row.source_type == EntityType.RECEIPT.value:
                keys[row.id] = receipt_links.get(row.source_id)
            elif row.source_type == EntityType.PAYMENT.value:
                keys[row.id] = payment_links.get(row.source_id)
            else:
                keys[row.id] = None
        return keys

    def candidate_lines(self, move: AccountMove, line: AccountMoveLine,
                        account_type: str):
        """返回同账本、同往来、方向相反的未结分录，按业务日期排序。

        只做候选查询，不修改任何分录；预演与自动核销共用同一候选查询，
        自动核销另按关联单据资格过滤（见 _candidate_allowed）。
        """
        # A 类（§2.9）：分录行只有借/贷一方，debit_l2 的 NULL 会计上就是 0（该行在贷方）
        return self.candidate_lines_for_identity(
            ledger_id=move.ledger_id, partner_id=line.partner_id, partner_type=line.partner_type,
            account_type=account_type, is_debit=zero_if_absent(line.debit_l2) > 0,
            exclude_line_id=line.id, exclude_move_id=move.id,
        )

    def candidate_lines_for_identity(self, *, ledger_id, partner_id, partner_type,
                                     account_type, is_debit, exclude_line_id=None, exclude_move_id=None):
        """Same actual pre-write/execute candidate query, no synthetic ORM move needed."""
        query = self.db.query(AccountMoveLine, AccountMove.date_l1).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(
            AccountMoveLine.partner_id == partner_id,
            AccountMoveLine.partner_type == partner_type,
            LedgerAccount.account_type == account_type,
            LedgerAccount.ledger_id == ledger_id,
            AccountMoveLine.reconciled == False,
            AccountMoveLine.amount_residual_l2 > 0,
            AccountMove.ledger_id == ledger_id,
            AccountMove.state == "posted",
        )
        if exclude_line_id is not None:
            query = query.filter(AccountMoveLine.id != exclude_line_id)
        if exclude_move_id is not None:
            query = query.filter(AccountMoveLine.move_id != exclude_move_id)
        if is_debit:
            query = query.filter(AccountMoveLine.credit_l2 > 0)
        else:
            query = query.filter(AccountMoveLine.debit_l2 > 0)
        return query.order_by(
            AccountMove.date_l1.asc(), AccountMoveLine.id.asc(),
        ).all()

    def linked_key_sets_for_moves(self, move_ids) -> dict:
        """按凭证来源解析关联业务单据键集合，供自动核销做资格判断。

        与 link_keys_for_moves 的单键语义分开：一笔付款可分摊多张费用，
        付款凭证的关联键是多个 (“expense”, 费用ID) 的集合。
        """
        ids = list({int(move_id) for move_id in move_ids})
        if not ids:
            return {}

        rows = self.db.query(
            AccountMove.id, AccountMove.source_type, AccountMove.source_id,
            AccountMove.ledger_id, AccountMove.move_type,
        ).filter(AccountMove.id.in_(ids)).all()

        receipt_ids = {row.source_id for row in rows
                       if row.source_type == EntityType.RECEIPT.value and row.source_id is not None}
        payment_ids = {row.source_id for row in rows
                       if row.source_type == EntityType.PAYMENT.value and row.source_id is not None}

        from models import ExpensePaymentAllocation, Payment, Receipt

        receipt_keys = {}
        if receipt_ids:
            receipts = self.db.query(
                Receipt.id, Receipt.account_id, Receipt.settled_entity_type, Receipt.settled_entity_id,
            ).filter(Receipt.id.in_(receipt_ids)).all()
            invoice_refs = [(r.account_id, r.settled_entity_id) for r in receipts
                            if r.settled_entity_type == EntityType.INVOICE.value]
            invoice_sales = {}
            if invoice_refs:
                from services.receivable_status import invoice_linked_customer_sales

                account_ids, invoice_ids = zip(*invoice_refs)
                invoice_sales = {(aid, iid): sale.id for aid, iid, sale in
                                 invoice_linked_customer_sales(self.db, set(account_ids), set(invoice_ids)).all()}
            for receipt in receipts:
                key = self._document_key(receipt.settled_entity_type, receipt.settled_entity_id)
                receipt_keys[receipt.id] = {key} if key else set()
                if receipt.settled_entity_type == EntityType.INVOICE.value:
                    order_id = invoice_sales.get((receipt.account_id, receipt.settled_entity_id))
                    if order_id is not None:
                        receipt_keys[receipt.id].add((EntityType.SALE_ORDER.value, order_id))

        payment_keys = {}
        if payment_ids:
            for payment in self.db.query(
                Payment.id, Payment.settled_entity_type, Payment.settled_entity_id,
            ).filter(Payment.id.in_(payment_ids)).all():
                key = self._document_key(payment.settled_entity_type, payment.settled_entity_id)
                payment_keys[payment.id] = {key} if key else set()
            for row in self.db.query(
                ExpensePaymentAllocation.payment_id, ExpensePaymentAllocation.expense_id,
            ).filter(ExpensePaymentAllocation.payment_id.in_(payment_ids)).all():
                payment_keys.setdefault(row.payment_id, set()).add(
                    (EntityType.EXPENSE.value, row.expense_id))

        keys = {}
        for row in rows:
            if row.source_id is None:
                keys[row.id] = set()
            elif row.source_type == EntityType.SALE_ORDER.value:
                keys[row.id] = {(EntityType.SALE_ORDER.value, row.source_id)}
            elif row.source_type == EntityType.PURCHASE_ORDER.value:
                keys[row.id] = {(EntityType.PURCHASE_ORDER.value, row.source_id)}
            elif row.source_type in (EntityType.SALE_RETURN.value, EntityType.PURCHASE_RETURN.value):
                # A return subtracts the actual original order, never a
                # different FIFO document of the same customer/supplier.
                from models import SaleOrder,PurchaseOrder
                from models_finance import SaleReturn,PurchaseReturn
                from finance_integration import get_existing_ledger_id
                sale = row.source_type == EntityType.SALE_RETURN.value
                model,original_model = (SaleReturn,SaleOrder) if sale else (PurchaseReturn,PurchaseOrder)
                ret = self.db.query(model).filter_by(id=row.source_id,ledger_id=row.ledger_id).one_or_none()
                original = self.db.get(original_model,ret.original_order_id) if ret and ret.original_order_id else None
                if original is not None and get_existing_ledger_id(self.db,original.account_id)==row.ledger_id:
                    keys[row.id] = {((EntityType.SALE_ORDER if sale else EntityType.PURCHASE_ORDER).value,original.id)}
                else:
                    # Unknown legacy return authority is not an unapplied amount.
                    keys[row.id] = set()
            elif row.source_type == EntityType.EXPENSE.value:
                keys[row.id] = {(EntityType.EXPENSE.value, row.source_id)}
            elif row.source_type in (EntityType.FIXED_ASSET.value,
                                      EntityType.FIXED_ASSET_PURCHASE.value):
                keys[row.id] = {(EntityType.FIXED_ASSET.value, row.source_id)}
            elif row.source_type == EntityType.PURCHASE_INVOICE_SUPPLEMENT.value or (
                 row.source_type==EntityType.INVOICE.value and row.move_type in (EntityType.SALE_RETURN.value,EntityType.PURCHASE_RETURN.value)):
                from models import Invoice,SaleOrder,PurchaseOrder
                from finance_integration import get_existing_ledger_id
                invoice=self.db.get(Invoice,row.source_id)
                source=invoice
                if invoice is not None and row.source_type==EntityType.INVOICE.value:
                    source=self.db.get(Invoice,invoice.related_original_invoice_id) if invoice.is_red_invoice and invoice.related_original_invoice_id else None
                    if source is None or source.account_id!=invoice.account_id or source.is_red_invoice:source=None
                kind=(EntityType.SALE_ORDER.value if row.move_type==EntityType.SALE_RETURN.value else EntityType.PURCHASE_ORDER.value)
                model=SaleOrder if kind==EntityType.SALE_ORDER.value else PurchaseOrder
                original=self.db.get(model,source.related_order_id) if source and source.related_order_type==kind and source.related_order_id else None
                keys[row.id]=({(kind,original.id)} if invoice and source and original and original.account_id==invoice.account_id
                              and get_existing_ledger_id(self.db,invoice.account_id)==row.ledger_id else set())
            elif row.source_type == EntityType.PERSONAL_ADVANCE.value:
                # The actual original payable, not another balance of the same partner.
                from models import PersonalAdvance, Expense, PurchaseOrder, FixedAsset
                from finance_integration import get_existing_ledger_id
                advance = self.db.get(PersonalAdvance, row.source_id)
                source_models = {EntityType.EXPENSE.value: Expense, EntityType.PURCHASE_ORDER.value: PurchaseOrder,
                                 EntityType.FIXED_ASSET.value: FixedAsset}
                model = source_models.get(advance.settled_entity_type) if advance is not None else None
                source = self.db.get(model, advance.settled_entity_id) if model and advance.settled_entity_id else None
                keys[row.id] = ({(advance.settled_entity_type, source.id)}
                    if source is not None and source.account_id == advance.account_id
                    and get_existing_ledger_id(self.db, advance.account_id) == row.ledger_id else set())
            elif row.source_type == EntityType.RECEIPT.value:
                keys[row.id] = receipt_keys.get(row.source_id, set())
            elif row.source_type == EntityType.PAYMENT.value:
                keys[row.id] = payment_keys.get(row.source_id, set())
            else:
                keys[row.id] = set()
        return keys

    @staticmethod
    def _candidate_allowed(candidate: AccountMoveLine, link_key_sets: dict,
                           new_keys: set, only_linked_target: bool) -> bool:
        """候选消费资格（按业务单据键集合判断）。

        only_linked_target=True：本凭证是已关联收付款，只能冲关联单据；
        False：收付款只能被其关联单据消费，其他凭证不得抢占。
        """
        keys = link_key_sets.get(candidate.move_id) or set()
        if candidate.move.source_type in (EntityType.SALE_RETURN.value,EntityType.PURCHASE_RETURN.value):
            return bool(keys & new_keys)
        if only_linked_target or candidate.move.source_type == EntityType.PERSONAL_ADVANCE.value:
            return bool(keys & new_keys)
        if not keys or (keys & new_keys):
            return True
        return candidate.move.source_type not in (EntityType.RECEIPT.value,
                                                   EntityType.PAYMENT.value)

    def auto_reconcile(self, move: AccountMove, priority_move_ids=None) -> int:
        """按“同一业务单据优先、其余业务日期先发生先核销”对冲未核销往来行。

        收付款一旦明确关联某张业务单据，只能被该单消费；其他单据不得按
        FIFO 占用，避免新单据把历史收付款改冲到自己的未结额上。收付款自身
        过账时，超出关联单据剩余额的部分保留为未分摊预收/预付/待核。
        关联键来自业务单据，不依赖录入先后；跨客户/跨账本仍严格隔离。
        priority_move_ids 可额外指定优先凭证；常规过账由关联键自动确定。
        返回建立的核销笔数。
        """
        explicit_ids = {int(move_id) for move_id in (priority_move_ids or [])}
        explicit_ids.discard(move.id)
        new_keys = self.linked_key_sets_for_moves({move.id}).get(move.id) or set()
        is_return = (move.source_type in (EntityType.SALE_RETURN.value,EntityType.PURCHASE_RETURN.value,EntityType.PURCHASE_INVOICE_SUPPLEMENT.value)
                     or (move.source_type==EntityType.INVOICE.value and move.move_type in (EntityType.SALE_RETURN.value,EntityType.PURCHASE_RETURN.value)))
        if is_return and not new_keys:
            from errors import BusinessError,ErrorCode
            raise BusinessError(ErrorCode.TRUTH_SOURCE_FIELD_MISSING,data={
                "field":"original_order_id","field_label":"退货同账实际原单核销来源"})

        applied = 0
        for line in move.line_ids:
            account = self.db.get(LedgerAccount, line.ledger_account_id)
            if not account or account.account_type not in RECONCILABLE_ACCOUNT_TYPES:
                continue
            if not line.partner_id or not line.partner_type:
                continue

            remaining = _residual(line)
            if remaining <= 0:
                continue

            # A 类（§2.9）：分录行只有借/贷一方，debit_l2 的 NULL 会计上就是 0（该行在贷方）
            is_debit = zero_if_absent(line.debit_l2) > 0
            rows = self.candidate_lines(move, line, account.account_type)
            link_key_sets = self.linked_key_sets_for_moves(
                {candidate.move_id for candidate, _ in rows}
            )
            # 已关联的收付款只冲本单：超额部分保留为未分摊预收/预付/待核，
            # 不再 FIFO 改冲其他单据；其他单据也不得抢占已关联收付款。
            only_linked_target = (
                bool(new_keys)
                and (move.source_type in (EntityType.RECEIPT.value, EntityType.PAYMENT.value,
                                          EntityType.SALE_RETURN.value, EntityType.PURCHASE_RETURN.value)
                     or (move.is_reversal and move.source_type in
                         (EntityType.SALE_ORDER.value, EntityType.PURCHASE_ORDER.value))))
            if move.source_type == EntityType.PERSONAL_ADVANCE.value or is_return:
                only_linked_target = True
            rows = [
                row for row in rows
                if self._candidate_allowed(
                    row[0], link_key_sets, new_keys, only_linked_target)
            ]

            rows.sort(key=lambda row: (
                0 if (row[0].move_id in explicit_ids
                      or (new_keys and (link_key_sets.get(row[0].move_id) or set()) & new_keys))
                else 1,
                row[1],
                row[0].id,
            ))

            for candidate, _move_date in rows:
                if remaining <= 0:
                    break
                candidate_residual = _residual(candidate)
                if candidate_residual <= 0:
                    continue
                amount = min(remaining, candidate_residual)
                if is_debit:
                    self._apply_reconcile(move.ledger_id, line, candidate, amount)
                else:
                    self._apply_reconcile(move.ledger_id, candidate, line, amount)
                remaining -= amount
                applied += 1

        return applied

    # 撤销核销要按原核销金额回补双方分录的剩余额
    @reads(AccountPartialReconcile.amount_l2)
    def unreconcile_records(self, ledger_id: int, record_ids) -> int:
        """定向撤销指定核销记录，恢复双方分录剩余额（保留已过账凭证）。

        只删除 AccountPartialReconcile 记录，不冲销任何凭证；找不到的记录跳过，
        返回实际撤销条数。用于补核销方案的可回退操作。
        """
        ids = [int(record_id) for record_id in record_ids]
        if not ids:
            return 0
        records = self.db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.ledger_id == ledger_id,
            AccountPartialReconcile.id.in_(ids),
        ).order_by(AccountPartialReconcile.id.asc()).all()

        for record in records:
            amount = Decimal(str(record.amount_l2))
            for line_id in (record.debit_move_id, record.credit_move_id):
                line = self.db.get(AccountMoveLine, line_id)
                if line is None:
                    continue
                line.amount_residual_l2 = _residual(line) + amount
                line.reconciled = _residual(line) <= 0
            self.db.delete(record)

        self.db.flush()
        return len(records)

    def unreconcile_move(self, ledger_id: int, move_id: int) -> int:
        """撤销某张凭证参与的全部核销，恢复对应分录的剩余额（用于红冲）。"""
        line_ids = [row[0] for row in self.db.query(AccountMoveLine.id).filter(
            AccountMoveLine.move_id == move_id,
        ).all()]
        if not line_ids:
            return 0

        record_ids = [row[0] for row in self.db.query(
            AccountPartialReconcile.id,
        ).filter(
            AccountPartialReconcile.ledger_id == ledger_id,
            or_(
                AccountPartialReconcile.debit_move_id.in_(line_ids),
                AccountPartialReconcile.credit_move_id.in_(line_ids),
            ),
        ).order_by(AccountPartialReconcile.id.asc()).all()]
        return self.unreconcile_records(ledger_id, record_ids)

    def get_partner_balance(self, partner_id: int, partner_type: str,
                            account_type: str = None, as_of: str = None) -> Decimal:
        query = self.db.query(
            func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
            func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
        ).filter(
            AccountMoveLine.partner_id == partner_id,
            AccountMoveLine.partner_type == partner_type,
        )

        if account_type:
            query = query.join(LedgerAccount).filter(
                LedgerAccount.account_type == account_type
            )

        if as_of:
            query = query.filter(
                AccountMoveLine.move_id.in_(
                    self.db.query(AccountMove.id).filter(AccountMove.date_l1 <= as_of)
                )
            )

        debit, credit = query.first()
        return Decimal(str(debit)) - Decimal(str(credit))

    def _line_move_dates(self, line_ids) -> dict:
        """批量取分录所属凭证的业务日期（SQLite 单语句参数上限内分批）。"""
        dates = {}
        ids = list(line_ids)
        for start in range(0, len(ids), 900):
            chunk = ids[start:start + 900]
            rows = self.db.query(AccountMoveLine.id, AccountMove.date_l1).join(
                AccountMove, AccountMove.id == AccountMoveLine.move_id,
            ).filter(AccountMoveLine.id.in_(chunk)).all()
            dates.update({row.id: row.date_l1 for row in rows})
        return dates

    # 账龄重建按核销记录金额冲减欠款，业务生效日取分录日期较晚者
    @reads(AccountPartialReconcile.amount_l2)
    def get_aging_report(self, partner_id: int, partner_type: str,
                         as_of_date: str, account_type: str = "asset_receivable") -> dict:
        """按截止日重建账龄：只采用截止日前已发生的核销，不读当前核销结果。

        核销的业务生效日取两条分录所属凭证日期的较晚者；晚于截止日的付款
        不得冲减历史账龄，否则会出现“3 月余额 101、3 月账龄全为 0”。
        """
        as_of = datetime.strptime(as_of_date, "%Y-%m-%d").date()
        d30 = as_of - timedelta(days=30)
        d60 = as_of - timedelta(days=60)
        d90 = as_of - timedelta(days=90)

        aging = {
            "0-30": Decimal("0"),
            "31-60": Decimal("0"),
            "61-90": Decimal("0"),
            "90+": Decimal("0"),
        }

        filters = (
            AccountMoveLine.partner_id == partner_id,
            AccountMoveLine.partner_type == partner_type,
            LedgerAccount.account_type == account_type,
            AccountMove.date_l1 <= as_of,
        )
        rows = self.db.query(
            AccountMoveLine.id,
            AccountMoveLine.debit_l2,
            AccountMoveLine.credit_l2,
            AccountMove.date_l1,
        ).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(*filters).all()
        if not rows:
            return aging

        candidate_ids = select(AccountMoveLine.id).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).where(*filters)

        records = self.db.query(AccountPartialReconcile).filter(
            or_(
                AccountPartialReconcile.debit_move_id.in_(candidate_ids),
                AccountPartialReconcile.credit_move_id.in_(candidate_ids),
            ),
        ).all()

        involved = {row.id for row in rows}
        for record in records:
            involved.add(record.debit_move_id)
            involved.add(record.credit_move_id)
        move_dates = self._line_move_dates(involved)

        applied = {row.id: Decimal("0") for row in rows}
        for record in records:
            debit_date = move_dates.get(record.debit_move_id)
            credit_date = move_dates.get(record.credit_move_id)
            if debit_date is None or credit_date is None:
                continue
            if max(debit_date, credit_date) > as_of:
                continue
            amount = Decimal(str(record.amount_l2))
            if record.debit_move_id in applied:
                applied[record.debit_move_id] += amount
            if record.credit_move_id in applied:
                applied[record.credit_move_id] += amount

        # 应收借方/应付贷方为欠款增加，反向分录冲减所在区间；
        # 剩余额按“原始金额 - 截止日前核销”重建，而不是当前剩余额。
        for row in rows:
            # A 类（§2.9）：分录行只有借/贷一方，另一侧的 NULL 会计上就是 0
            debit = zero_if_absent(row.debit_l2)
            credit = zero_if_absent(row.credit_l2)
            initial = debit if debit > 0 else credit
            residual = initial - applied[row.id]
            if residual == 0:
                continue

            is_debit = debit > 0
            if account_type == "liability_payable":
                signed = residual if not is_debit else -residual
            else:
                signed = residual if is_debit else -residual

            if row.date_l1 >= d30:
                bucket = "0-30"
            elif row.date_l1 >= d60:
                bucket = "31-60"
            elif row.date_l1 >= d90:
                bucket = "61-90"
            else:
                bucket = "90+"
            aging[bucket] += signed

        return aging
