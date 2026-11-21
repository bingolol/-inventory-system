"""银行对账引擎 — 匹配、调节、确认"""
import logging
from datetime import datetime, timedelta, date
from decimal import Decimal
from typing import List, Dict, Optional

from sqlalchemy.orm import Session

from utils import to_decimal, Q2
from utils.price import MONEY_TOLERANCE, ROUND_HALF_UP
from enums import INVOICE_DIRECTION_VALUES
from utils.period import month_period_of, period_bounds
from errors import BusinessError, ErrorCode
from account_codes import BANK_DEPOSITS
from lineage import writes, derives, reads
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem
from models_finance import AccountMoveLine
from operation_result import EntityType

logger = logging.getLogger("inventory")

FEE_KEYWORDS = ["手续费", "管理费", "service charge", "fee", "利息", "interest", "结息"]


def _seed_direction(seed_item: Dict) -> str:
    """对账项方向必须由调用方显式给出：缺值拒绝，不按流入猜测（G-40，#177）。"""
    direction = seed_item.get("direction")
    if direction not in INVOICE_DIRECTION_VALUES:
        raise BusinessError(
            code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
            data={"field": "direction", "field_label": "对账项方向",
                  "value": direction},
        )
    return direction


class BankReconcileEngine:

    def __init__(self, db: Session, account_id: int, bank_account_id: int, period: str):
        import models, models_bank
        bank_acct = db.query(models.BankAccount).filter(
            models.BankAccount.id == bank_account_id,
            models.BankAccount.account_id == account_id,
        ).first()
        if not bank_acct:
            raise BusinessError(code=ErrorCode.BANK_ACCOUNT_NOT_FOUND,
                                data={"bank_account_id": bank_account_id})
        self.db = db
        self.account_id = account_id
        self.bank_account_id = bank_account_id
        self.period = period
        self.period_start, self.period_end = period_bounds(period)
        self._models = models
        self._models_bank = models_bank
        self._match_group_counter = 0

    # ═══════════════════════════════════════════════════
    # create_reconciliation — 创建调节表 + seed
    # ═══════════════════════════════════════════════════

    @writes(BankReconciliation.statement_balance_l1)
    @writes(ReconciliationItem.amount_l2)
    def create_reconciliation(self, seed: List[Dict]):
        mb = self._models_bank
        cutoff = datetime.combine(self.period_end, datetime.max.time())
        book_balance = self._read_book_balance(cutoff)
        existing = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.bank_account_id == self.bank_account_id,
            mb.BankReconciliation.account_id == self.account_id,
            mb.BankReconciliation.period == self.period,
        ).first()
        if existing:
            return existing
        rec = mb.BankReconciliation(
            bank_account_id=self.bank_account_id, account_id=self.account_id,
            period=self.period, book_balance_l4=book_balance, statement_balance_l1=Decimal("0"),
            adjusted_book_l4=book_balance, adjusted_statement_l4=Decimal("0"),
            balanced=False, status="matching" if seed else "draft",
        )
        self.db.add(rec); self.db.flush()
        for s in seed:
            self.db.add(mb.ReconciliationItem(
                reconciliation_id=rec.id, item_type=s["item_type"],
                amount_l2=Decimal(str(s["amount"])),
                direction=_seed_direction(s),
                source_dates=s.get("source_dates", []), notes=s.get("notes",""),
                resolved=False,
            ))
        self.db.flush()
        return rec

    # ═══════════════════════════════════════════════════
    # run_matching — 完整 4 轮匹配 + 跨期滚动 + 费用标记
    # ═══════════════════════════════════════════════════

    # 四轮勾对读取对账单原文：期末余额定调节表起点，逐行金额与日期做 1:1/组合匹配
    @reads(BankStatement.closing_balance_l1)
    @reads(BankStatementLine.amount_l1)
    @reads(BankStatementLine.transaction_date_l1)
    @writes(BankReconciliation.statement_balance_l1)
    def run_matching(self):
        m = self._models; mb = self._models_bank

        bank_txns = self.db.query(m.BankTransaction).filter(
            m.BankTransaction.bank_account_id == self.bank_account_id,
            m.BankTransaction.account_id == self.account_id,
            m.BankTransaction.transaction_date_l1 >= self.period_start,
            m.BankTransaction.transaction_date_l1 <= self.period_end,
        ).all()

        stmt = self.db.query(mb.BankStatement).filter(
            mb.BankStatement.bank_account_id == self.bank_account_id,
            mb.BankStatement.account_id == self.account_id,
            mb.BankStatement.period_start == self.period_start,
        ).first()
        if not stmt:
            return
        # 调节表起点是银行原文期末余额；只录了期初的对账单没有这个起点，
        # 显式报缺值，不拿 0 或期初顶替（0 是金额值不是空值）
        if stmt.closing_balance_l1 is None:
            raise BusinessError(
                code=ErrorCode.TRUTH_SOURCE_FIELD_MISSING,
                data={"field": "BankStatement.closing_balance_l1",
                      "field_label": f"对账单 {stmt.id} 的期末余额（银行调节表起点）"},
            )

        stmt_lines = self.db.query(mb.BankStatementLine).filter(
            mb.BankStatementLine.statement_id == stmt.id,
        ).all()

        rec = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.bank_account_id == self.bank_account_id,
            mb.BankReconciliation.account_id == self.account_id,
            mb.BankReconciliation.period == self.period,
        ).first()
        if not rec:
            return

        rec.statement_balance_l1 = stmt.closing_balance_l1

        matched_tx_ids = set()
        matched_stmt_ids = set()

        # ── Round 1: 1:1 ----
        for sl in stmt_lines:
            if sl.id in matched_stmt_ids: continue
            sl_amount = Decimal(str(sl.amount_l1))
            sl_dir = "in" if sl_amount >= 0 else "out"
            for tx in bank_txns:
                if tx.id in matched_tx_ids: continue
                tx_amount = Decimal(str(tx.amount_l1))
                tx_dir = "in" if tx.transaction_type == "inflow" else "out"
                if sl_dir != tx_dir: continue
                if abs(abs(sl_amount) - abs(tx_amount)) > MONEY_TOLERANCE: continue
                sl_d = sl.transaction_date_l1; tx_d = tx.transaction_date_l1
                sl_date = sl_d.date() if hasattr(sl_d, 'hour') else sl_d
                tx_date = tx_d.date() if hasattr(tx_d, 'hour') else tx_d
                if abs((sl_date - tx_date).days) > 3: continue
                sl.matched_tx_ids = [tx.id]
                matched_tx_ids.add(tx.id); matched_stmt_ids.add(sl.id)
                break

        # ── Round 2: N:1 ----
        unmatched_tx = [tx for tx in bank_txns if tx.id not in matched_tx_ids]
        unmatched_sl = [sl for sl in stmt_lines if sl.id not in matched_stmt_ids]
        self._run_combo_n1(unmatched_tx, unmatched_sl, matched_tx_ids, matched_stmt_ids, "in")
        self._run_combo_n1(unmatched_tx, unmatched_sl, matched_tx_ids, matched_stmt_ids, "out")

        # ── 清除旧未达项（只删未冲销的，避免已生成凭证的项被重建导致重入账） ----
        self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec.id,
            mb.ReconciliationItem.resolved == False,
            mb.ReconciliationItem.item_type.in_([
                "bank_received_not_book", "bank_paid_not_book",
                "book_received_not_bank", "book_paid_not_bank",
            ]),
        ).delete(synchronize_session=False)

        # ── 未达账项 ----
        self._create_unmatched_items(rec, stmt_lines, matched_stmt_ids, bank_txns, matched_tx_ids)
        self.db.flush()

        # ── 费用扫描 ----
        self._scan_fees(rec, stmt_lines, matched_stmt_ids)

        # ── 跨期滚动 ----
        self._cross_month_rollover()

        # ── 计算调节后余额 ----
        self._recalc_balances(rec)

        rec.status = "balanced" if rec.balanced else "matching"
        self.db.flush()

    # ── N:1 combo helper ──

    def _run_combo_n1(self, unmatched_tx, unmatched_sl, matched_tx_ids, matched_stmt_ids, direction):
        m = self._models; mb = self._models_bank
        utx = [tx for tx in unmatched_tx
               if (tx.transaction_type == "inflow") == (direction == "in")
               and tx.id not in matched_tx_ids]
        usl = [sl for sl in unmatched_sl
               if (Decimal(str(sl.amount_l1)) >= 0) == (direction == "in")
               and sl.id not in matched_stmt_ids]
        if len(utx) < 2 or not usl:
            return

        for sl in usl:
            sl_amount = abs(Decimal(str(sl.amount_l1)))
            sl_d = sl.transaction_date_l1
            sl_date = sl_d.date() if hasattr(sl_d, 'hour') else sl_d

            # 回溯 + 剪枝 (≤10 笔)
            for r in range(2, min(len(utx) + 1, 11)):
                if self._try_combo(utx, sl, sl_amount, sl_date, r, matched_tx_ids, matched_stmt_ids):
                    break

    def _try_combo(self, utx, sl, target, sl_date, size, matched_tx_ids, matched_stmt_ids):
        from itertools import combinations
        for combo in combinations(utx, size):
            if any(tx.id in matched_tx_ids for tx in combo):
                continue
            total = sum(abs(Decimal(str(tx.amount_l1))) for tx in combo)
            if abs(total - target) > MONEY_TOLERANCE:
                continue
            dates = []
            for tx in combo:
                tx_d = tx.transaction_date_l1
                dates.append(tx_d.date() if hasattr(tx_d, 'hour') else tx_d)
            max_date = max(dates)
            min_date = min(dates)
            # 4 checks
            if sl_date < max_date:  # 先后
                continue
            if (sl_date - max_date).days > 3:  # 延迟
                continue
            if (max_date - min_date).days > 15:  # 跨度
                continue
            # match!
            self._match_group_counter += 1
            gid = self._match_group_counter
            tx_ids = [tx.id for tx in combo]
            sl.matched_tx_ids = tx_ids
            sl.match_group_id = gid
            for tx in combo:
                matched_tx_ids.add(tx.id)
            matched_stmt_ids.add(sl.id)
            return True
        return False

    # ── 未达项 + 费用扫描 ──

    @reads(BankStatementLine.amount_l1)
    @reads(BankStatementLine.transaction_date_l1)
    @writes(ReconciliationItem.amount_l2)
    def _create_unmatched_items(self, rec, stmt_lines, matched_stmt_ids, bank_txns, matched_tx_ids):
        mb = self._models_bank
        # 收集已有未达项的 source_id（避免重复创建）
        existing = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec.id,
            mb.ReconciliationItem.resolved == False,
        ).all()
        existing_sources = set()
        for item in existing:
            for sid in (item.source_ids or []):
                existing_sources.add(str(sid))
        for sl in stmt_lines:
            if sl.id in matched_stmt_ids: continue
            if str(sl.id) in existing_sources: continue
            amt = abs(Decimal(str(sl.amount_l1)))
            itype = "bank_received_not_book" if Decimal(str(sl.amount_l1)) >= 0 else "bank_paid_not_book"
            self.db.add(mb.ReconciliationItem(
                reconciliation_id=rec.id, item_type=itype, amount_l2=amt,
                direction="in" if Decimal(str(sl.amount_l1)) >= 0 else "out",
                source_ids=[sl.id], source_dates=[sl.transaction_date_l1.isoformat()],
            ))
        for tx in bank_txns:
            if tx.id in matched_tx_ids: continue
            if str(tx.id) in existing_sources: continue
            amt = Decimal(str(tx.amount_l1))
            itype = "book_received_not_bank" if tx.transaction_type == "inflow" else "book_paid_not_bank"
            self.db.add(mb.ReconciliationItem(
                reconciliation_id=rec.id, item_type=itype, amount_l2=abs(amt),
                direction="in" if tx.transaction_type == "inflow" else "out",
                source_ids=[tx.id], source_dates=[tx.transaction_date_l1.isoformat()],
            ))

    def _scan_fees(self, rec, stmt_lines, matched_stmt_ids):
        mb = self._models_bank
        items = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec.id,
            mb.ReconciliationItem.item_type.in_(["bank_paid_not_book", "bank_received_not_book"]),
        ).all()
        for it in items:
            if not it.source_ids:
                continue
            sl = self.db.query(mb.BankStatementLine).filter(
                mb.BankStatementLine.id == it.source_ids[0],
            ).first()
            if sl:
                desc = (sl.description or "").lower()
                if any(kw.lower() in desc for kw in FEE_KEYWORDS):
                    sl.is_fee = True
                    it.action = "generate_entry"

    # ── 跨期滚动 ──

    @reads(BankStatementLine.amount_l1)
    @reads(BankStatementLine.transaction_date_l1)
    def _cross_month_rollover(self):
        mb = self._models_bank
        # 上月
        prev_dt = period_bounds(self.period)[0] - timedelta(days=1)
        prev_period = month_period_of(prev_dt)
        prev_rec = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.bank_account_id == self.bank_account_id,
            mb.BankReconciliation.account_id == self.account_id,
            mb.BankReconciliation.period == prev_period,
            mb.BankReconciliation.status == "confirmed",
        ).first()
        if not prev_rec:
            return

        prev_items = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == prev_rec.id,
            mb.ReconciliationItem.item_type.in_(["book_paid_not_bank", "book_received_not_bank"]),
            mb.ReconciliationItem.resolved == False,
        ).all()

        stmt = self.db.query(mb.BankStatement).filter(
            mb.BankStatement.bank_account_id == self.bank_account_id,
            mb.BankStatement.account_id == self.account_id,
            mb.BankStatement.period_start == self.period_start,
        ).first()
        if not stmt:
            return

        stmt_lines = self.db.query(mb.BankStatementLine).filter(
            mb.BankStatementLine.statement_id == stmt.id,
        ).all()

        for pi in prev_items:
            for sl in stmt_lines:
                sl_amt = abs(Decimal(str(sl.amount_l1)))
                sl_dir = "in" if Decimal(str(sl.amount_l1)) >= 0 else "out"
                if pi.direction != sl_dir: continue
                if abs(sl_amt - pi.amount_l2) > MONEY_TOLERANCE: continue
                sl_date = sl.transaction_date_l1.date() if hasattr(sl.transaction_date_l1, 'hour') else sl.transaction_date_l1
                prev_dates = pi.source_dates or []
                if prev_dates:
                    prev_last_str = prev_dates[-1]
                    if 'T' in prev_last_str:
                        prev_last_str = prev_last_str.split('T')[0]
                    prev_last = datetime.strptime(prev_last_str, "%Y-%m-%d").date()
                    if (sl_date - prev_last).days < 0 or (sl_date - prev_last).days > 10:
                        continue
                pi.resolved = True
                pi.resolved_in = self.period
                break

    # ── 调节后余额 ──

    # book_balance_l4 不进 from_fields：L4 不许当下游真相源（TS02），账载侧改成它自己的
    # 取数字段——也就是 _read_book_balance 所汇总的凭证行借贷双方。
    @derives(BankReconciliation.adjusted_book_l4,
             from_fields=[AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
                          ReconciliationItem.amount_l2])
    @derives(BankReconciliation.adjusted_statement_l4,
             from_fields=[BankReconciliation.statement_balance_l1,
                          ReconciliationItem.amount_l2])
    def _recalc_balances(self, rec):
        mb = self._models_bank
        items = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec.id, mb.ReconciliationItem.resolved == False,
        ).all()
        adj_book = rec.book_balance_l4
        adj_stmt = rec.statement_balance_l1
        for it in items:
            amt = it.amount_l2
            if it.item_type in ("bank_received_not_book",):
                adj_book += amt
            elif it.item_type in ("bank_paid_not_book",):
                adj_book -= amt
            elif it.item_type in ("book_received_not_bank",):
                adj_stmt += amt
            elif it.item_type in ("book_paid_not_bank",):
                adj_stmt -= amt
            elif it.item_type == "adjustment":
                # adjustment: direction="in" 调整statement（对账单少了收入）
                #             direction="out" 调整book（系统少了支出）
                if it.direction == "in":
                    adj_stmt += amt
                else:
                    adj_book -= amt
        rec.adjusted_book_l4 = adj_book
        rec.adjusted_statement_l4 = adj_stmt
        rec.balanced = abs(adj_book - adj_stmt) <= MONEY_TOLERANCE

    # ═══════════════════════════════════════════════════
    # force_match — 手动强制匹配
    # ═══════════════════════════════════════════════════

    # 强制匹配的金额勾稽读取对账单逐行发生额
    @reads(BankStatementLine.amount_l1)
    def force_match(self, rec_id: int, stmt_line_ids: List[int],
                    bank_tx_ids: List[int], reason: str):
        m = self._models; mb = self._models_bank

        stmt_lines = self.db.query(mb.BankStatementLine).filter(
            mb.BankStatementLine.id.in_(stmt_line_ids),
        ).all()
        txs = self.db.query(m.BankTransaction).filter(
            m.BankTransaction.id.in_(bank_tx_ids),
            m.BankTransaction.account_id == self.account_id,
        ).all()

        sl_total = sum(abs(Decimal(str(sl.amount_l1))) for sl in stmt_lines)
        tx_total = sum(abs(Decimal(str(tx.amount_l1))) for tx in txs)
        if abs(sl_total - tx_total) > MONEY_TOLERANCE:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"金额不匹配: 对账单 {sl_total} vs 系统 {tx_total}"})

        self._match_group_counter += 1
        gid = self._match_group_counter
        for sl in stmt_lines:
            sl.matched_tx_ids = bank_tx_ids
            sl.match_group_id = gid

        # 审计日志
        from crud.base import log_op
        log_op(self.db, self.account_id, "force_match", "bank_reconciliation", rec_id,
             f"强制匹配: stmt={stmt_line_ids} tx={bank_tx_ids} reason={reason}",
             operator="user")
        self.db.flush()

    # ═══════════════════════════════════════════════════
    # confirm — 确认锁定
    # ═══════════════════════════════════════════════════

    def confirm(self, rec_id: int, operator: str):
        mb = self._models_bank
        rec = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.id == rec_id, mb.BankReconciliation.account_id == self.account_id,
        ).first()
        if not rec:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR, data={"details": "调节表不存在"})
        if not rec.balanced:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"调节不平: book={rec.adjusted_book_l4} stmt={rec.adjusted_statement_l4}"})

        # 检查未处理的费用/利息项——必须先调 generate-entry 才能确认
        pending = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec_id,
            mb.ReconciliationItem.resolved == False,
            mb.ReconciliationItem.action == "generate_entry",
        ).all()
        if pending:
            item_ids = [it.id for it in pending]
            total = sum(abs(it.amount_l2) for it in pending)
            raise BusinessError(
                code=ErrorCode.VALIDATION_ERROR,
                
                data={**{"pending_item_ids": item_ids}, "details": f"有 {len(pending)} 笔未达项需要先生成凭证（合计 {total} 元），"
                        f"请先调用 POST /api/bank/reconciliation/{rec_id}/generate-entry"},
            )

        rec.status = "confirmed"
        rec.confirmed_at = datetime.now()
        rec.confirmed_by = operator
        self.db.flush()

    # ═══════════════════════════════════════════════════
    # generate_entries — 对未达项生成会计凭证
    # ═══════════════════════════════════════════════════

    def generate_entries(self, rec_id: int) -> list:
        mb = self._models_bank

        rec = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.id == rec_id,
            mb.BankReconciliation.account_id == self.account_id,
        ).first()

        items = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec_id,
            mb.ReconciliationItem.resolved == False,
            mb.ReconciliationItem.action == "generate_entry",
        ).all()

        from finance_integration import post_bank_fee_journal

        generated = []
        for it in items:
            direction = "out" if it.item_type == "bank_paid_not_book" else "in"
            post_bank_fee_journal(
                self.db, self.account_id, abs(it.amount_l2), direction,
                self.period + "-15", EntityType.BANK_FEE_ENTRY.value, it.id,
            )
            it.resolved = True
            generated.append(it.id)
        self.db.flush()
        # 重算调节后余额（已冲销项需要从 balanced 计算中移除）
        if rec:
            cutoff = datetime.combine(self.period_end, datetime.max.time())
            rec.book_balance_l4 = self._read_book_balance(cutoff)
            self._recalc_balances(rec)
        return generated

    # ═══════════════════════════════════════════════════
    # _read_book_balance
    # ═══════════════════════════════════════════════════

    @derives(BankReconciliation.book_balance_l4,
             from_fields=[AccountMoveLine.debit_l2, AccountMoveLine.credit_l2])
    def _read_book_balance(self, cutoff: datetime) -> Decimal:
        from models_finance import Ledger, LedgerAccount, AccountMove, AccountMoveLine
        from sqlalchemy import func as sqlfunc

        account = self.db.query(self._models.Account).filter(
            self._models.Account.id == self.account_id).first()
        ledger = account and self.db.query(Ledger).filter(Ledger.code == account.code).first()
        if not ledger:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "账本不存在，无法计算银行账面余额"})
        d = to_decimal(self.db.query(sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.debit_l2), 0)).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == BANK_DEPOSITS,
            AccountMove.date_l1 <= cutoff).scalar())
        c = to_decimal(self.db.query(sqlfunc.coalesce(sqlfunc.sum(AccountMoveLine.credit_l2), 0)).join(
            LedgerAccount, AccountMoveLine.ledger_account_id == LedgerAccount.id
        ).join(AccountMove, AccountMoveLine.move_id == AccountMove.id).filter(
            LedgerAccount.ledger_id == ledger.id, LedgerAccount.code == BANK_DEPOSITS,
            AccountMove.date_l1 <= cutoff).scalar())
        return (d - c).quantize(Q2, rounding=ROUND_HALF_UP)
