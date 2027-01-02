"""Read-only partner balance and historical aging, based on actual posted journal facts.

The caller supplies the verified permanent GL ledger. No reconciliation writes or
current residual cache are used to reconstruct a historical cutoff.
"""
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from lineage import reads
from models_finance import LedgerAccount, AccountMove, AccountMoveLine, AccountPartialReconcile
from utils.price import zero_if_absent


class ReceivableAgingReads:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def _partner_scope_filters(ledger_id, partner_id, partner_type, account_type, as_of):
        filters = [
            AccountMove.ledger_id == ledger_id,
            LedgerAccount.ledger_id == ledger_id,
            AccountMove.state == "posted",
            AccountMoveLine.partner_id == partner_id,
            AccountMoveLine.partner_type == partner_type,
        ]
        if account_type is not None:
            filters.append(LedgerAccount.account_type == account_type)
        if as_of is not None:
            filters.append(AccountMove.date_l1 <= as_of)
        return filters

    def get_partner_balance(self, partner_id: int, partner_type: str,
                            account_type: str = None, as_of: str = None, *, ledger_id: int) -> Decimal:
        query = self.db.query(
            func.coalesce(func.sum(AccountMoveLine.debit_l2), 0),
            func.coalesce(func.sum(AccountMoveLine.credit_l2), 0),
        ).join(
            AccountMove, AccountMove.id == AccountMoveLine.move_id,
        ).join(
            LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
        ).filter(*self._partner_scope_filters(ledger_id, partner_id, partner_type, account_type, as_of))
        debit, credit = query.first()
        return Decimal(str(debit)) - Decimal(str(credit))

    def _line_reconcile_facts(self, line_ids) -> dict:
        """分批读取核销双方的真实归属、状态、方向和业务日期。"""
        facts = {}
        ids = list(line_ids)
        for start in range(0, len(ids), 900):
            chunk = ids[start:start + 900]
            rows = self.db.query(
                AccountMoveLine.id, AccountMove.date_l1, AccountMove.state,
                AccountMove.ledger_id.label("move_ledger_id"),
                LedgerAccount.ledger_id.label("account_ledger_id"),
                LedgerAccount.account_type, AccountMoveLine.partner_id, AccountMoveLine.partner_type,
                AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
            ).join(
                AccountMove, AccountMove.id == AccountMoveLine.move_id,
            ).join(
                LedgerAccount, LedgerAccount.id == AccountMoveLine.ledger_account_id,
            ).filter(AccountMoveLine.id.in_(chunk)).all()
            facts.update({row.id: row for row in rows})
        return facts

    @staticmethod
    def _invalid_aging_relation():
        from errors import BusinessError, ErrorCode
        return BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,
                             data={"details": "当前账套截止日前的原核销关系无法核实，请先核对双方实际凭证。"})
    # 账龄重建按核销记录金额冲减欠款，业务生效日取分录日期较晚者
    @reads(AccountPartialReconcile.amount_l2)
    def get_aging_report(self, partner_id: int, partner_type: str,
                         as_of_date: str, account_type: str = "asset_receivable", *, ledger_id: int) -> dict:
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

        filters = self._partner_scope_filters(ledger_id, partner_id, partner_type, account_type, as_of)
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
            AccountPartialReconcile.ledger_id == ledger_id,
            or_(
                AccountPartialReconcile.debit_move_id.in_(candidate_ids),
                AccountPartialReconcile.credit_move_id.in_(candidate_ids),
            ),
        ).all()

        involved = {row.id for row in rows}
        for record in records:
            involved.add(record.debit_move_id)
            involved.add(record.credit_move_id)
        facts = self._line_reconcile_facts(involved)

        applied = {row.id: Decimal("0") for row in rows}
        for record in records:
            debit = facts.get(record.debit_move_id)
            credit = facts.get(record.credit_move_id)
            if debit is None or credit is None or debit.date_l1 is None or credit.date_l1 is None:
                raise self._invalid_aging_relation()
            # 未来生效的核销不参与历史账龄；双方实际业务日期可核实后才排除。
            if max(debit.date_l1, credit.date_l1) > as_of:
                continue
            if (record.debit_move_id == record.credit_move_id
                    or any(line.move_ledger_id != ledger_id or line.account_ledger_id != ledger_id
                           or line.account_type != account_type or line.state != "posted"
                           or line.partner_id != partner_id or line.partner_type != partner_type
                           for line in (debit, credit))
                    or debit.debit_l2 is None or debit.debit_l2 <= 0
                    or credit.credit_l2 is None or credit.credit_l2 <= 0
                    or record.amount_l2 is None or record.amount_l2 <= 0):
                raise self._invalid_aging_relation()
            amount = record.amount_l2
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
