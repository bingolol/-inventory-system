"""应收应付引擎"""
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import func, case, or_, select
from sqlalchemy.orm import Session
from models_finance import (
    LedgerAccount, AccountMove, AccountMoveLine, AccountPartialReconcile,
)
from accounting_engine import AccountingError, AccountingErrorCode


RECONCILABLE_ACCOUNT_TYPES = ("asset_receivable", "liability_payable")


def _residual(line: AccountMoveLine) -> Decimal:
    return Decimal(str(line.amount_residual_l2 or 0))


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

    def auto_reconcile(self, move: AccountMove, priority_move_id: int = None) -> int:
        """按“关联单据优先、再先发生先核销”对冲同往来对象相反方向的未核销行。

        关联单据允许跨业务日期（预收/历史补录）；无关联时只冲抵本凭证业务日期
        及以前的欠款，避免倒挂收款抢配其他未来发票。返回建立的核销笔数。
        """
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

            is_debit = Decimal(str(line.debit_l2 or 0)) > 0
            query = self.db.query(AccountMoveLine).join(
                AccountMove, AccountMove.id == AccountMoveLine.move_id,
            ).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
            ).filter(
                AccountMoveLine.id != line.id,
                AccountMoveLine.move_id != move.id,
                AccountMoveLine.partner_id == line.partner_id,
                AccountMoveLine.partner_type == line.partner_type,
                LedgerAccount.account_type == account.account_type,
                AccountMoveLine.reconciled == False,
                AccountMoveLine.amount_residual_l2 > 0,
                AccountMove.ledger_id == move.ledger_id,
            )
            # 关联单据允许跨业务日期（预收/历史补录），其余只冲抵本凭证日期及以前的欠款，
            # 避免一张倒挂收款自动抢配其他未来发票。
            if priority_move_id is not None:
                query = query.filter(or_(
                    AccountMoveLine.move_id == priority_move_id,
                    AccountMove.date_l1 <= move.date_l1,
                ))
            else:
                query = query.filter(AccountMove.date_l1 <= move.date_l1)
            if is_debit:
                query = query.filter(AccountMoveLine.credit_l2 > 0)
            else:
                query = query.filter(AccountMoveLine.debit_l2 > 0)

            order_by = []
            if priority_move_id is not None:
                order_by.append(case(
                    (AccountMoveLine.move_id == priority_move_id, 0), else_=1,
                ).asc())
            order_by.extend([AccountMove.date_l1.asc(), AccountMoveLine.id.asc()])

            for candidate in query.order_by(*order_by).all():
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

    def unreconcile_move(self, ledger_id: int, move_id: int) -> int:
        """撤销某张凭证参与的全部核销，恢复对应分录的剩余额（用于红冲）。"""
        line_ids = [row[0] for row in self.db.query(AccountMoveLine.id).filter(
            AccountMoveLine.move_id == move_id,
        ).all()]
        if not line_ids:
            return 0

        records = self.db.query(AccountPartialReconcile).filter(
            AccountPartialReconcile.ledger_id == ledger_id,
            or_(
                AccountPartialReconcile.debit_move_id.in_(line_ids),
                AccountPartialReconcile.credit_move_id.in_(line_ids),
            ),
        ).all()

        for record in records:
            amount = Decimal(str(record.amount_l2))
            for line_id in (record.debit_move_id, record.credit_move_id):
                line = self.db.get(AccountMoveLine, line_id)
                if line is None:
                    continue
                line.amount_residual_l2 = _residual(line) + amount
                line.reconciled = False
            self.db.delete(record)

        self.db.flush()
        return len(records)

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
            debit = Decimal(str(row.debit_l2 or 0))
            credit = Decimal(str(row.credit_l2 or 0))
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
