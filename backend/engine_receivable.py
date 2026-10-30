"""应收应付引擎"""
from datetime import datetime, timedelta
from decimal import Decimal
from sqlalchemy import func, case, or_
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

        返回建立的核销笔数。核销只调整分录剩余额，不影响总账余额。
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
                AccountMove.date_l1 <= move.date_l1,
            )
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

    def get_aging_report(self, partner_id: int, partner_type: str,
                         as_of_date: str, account_type: str = "asset_receivable") -> dict:
        as_of = datetime.strptime(as_of_date, "%Y-%m-%d").date()
        d30 = as_of - timedelta(days=30)
        d60 = as_of - timedelta(days=60)
        d90 = as_of - timedelta(days=90)

        bucket = case(
            (AccountMove.date_l1 >= d30, "0-30"),
            (AccountMove.date_l1 >= d60, "31-60"),
            (AccountMove.date_l1 >= d90, "61-90"),
            else_="90+",
        )

        # 应收借方/应付贷方为欠款增加，反向分录应冲减所在区间，
        # 否则未核销的收款会与发票同向相加（101+101=202）。
        if account_type == "liability_payable":
            signed = case(
                (AccountMoveLine.credit_l2 > 0, AccountMoveLine.amount_residual_l2),
                else_=-AccountMoveLine.amount_residual_l2,
            )
        else:
            signed = case(
                (AccountMoveLine.debit_l2 > 0, AccountMoveLine.amount_residual_l2),
                else_=-AccountMoveLine.amount_residual_l2,
            )

        rows = self.db.query(
            bucket.label("bucket"),
            func.coalesce(func.sum(signed), 0).label("total"),
        ).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(
            AccountMoveLine.partner_id == partner_id,
            AccountMoveLine.partner_type == partner_type,
            LedgerAccount.account_type == account_type,
            AccountMoveLine.reconciled == False,
            AccountMove.date_l1 <= as_of,
        ).group_by("bucket").all()

        aging = {
            "0-30": Decimal("0"),
            "31-60": Decimal("0"),
            "61-90": Decimal("0"),
            "90+": Decimal("0"),
        }
        for row in rows:
            aging[row.bucket] = Decimal(str(row.total))

        return aging
