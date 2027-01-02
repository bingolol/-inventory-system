"""银行对账引擎 — 匹配、调节、确认"""
import logging
from services.reconciliation_inputs import (
    book_rows, freeze_inputs, plan_revision_matches, plan_statement_matches,
    reconciliation_lines_snapshot, seed_direction as _seed_direction,
)
from services.bank_account_source import require_bank_account
from services.bank_reconciliation_source import reconciliation_inputs, calculate_reconciliation_balances
from datetime import datetime, timedelta
from decimal import Decimal
from typing import List, Dict

from sqlalchemy.orm import Session

from utils.price import MONEY_TOLERANCE
from utils.period import period_bounds
from errors import BusinessError, ErrorCode
from lineage import writes, derives, reads
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem
from models_finance import AccountMoveLine

logger = logging.getLogger("inventory")

class BankReconcileEngine:

    def __init__(self, db: Session, account_id: int, bank_account_id: int, period: str, statement_id=None):
        import models, models_bank
        require_bank_account(db, account_id, bank_account_id)
        self.db = db
        self.account_id = account_id
        self.bank_account_id = bank_account_id
        self.period = period
        self.period_start, self.period_end = period_bounds(period)
        self._models = models
        self._models_bank = models_bank
        self._match_group_counter = 0
        self.statement_id = statement_id
        self.created_new_reconciliation = False

    # ═══════════════════════════════════════════════════
    # create_reconciliation — 创建调节表 + seed
    # ═══════════════════════════════════════════════════

    def reconciliation_inputs(self, seed: List[Dict], replaces_id=None, reason=None):
        facts = reconciliation_inputs(
            self.db, self.account_id, self.bank_account_id, self.period,
            self.statement_id, seed, replaces_id, reason)
        self.statement_id = facts[0].id
        return facts

    @reads(BankStatement.closing_balance_l1)
    @writes(BankReconciliation.statement_balance_l1)
    @writes(ReconciliationItem.amount_l2)
    def create_reconciliation(self, seed: List[Dict], replaces_id=None, reason=None, operator=None):
        mb = self._models_bank
        statement, book_balance, seed_fingerprint, prior = self.reconciliation_inputs(seed, replaces_id, reason)
        self.created_new_reconciliation = False
        if prior is not None:
            return prior
        rec = mb.BankReconciliation(
            bank_account_id=self.bank_account_id, account_id=self.account_id,
            period=self.period, statement_id=statement.id, seed_fingerprint=seed_fingerprint,
            seed_payload=freeze_inputs(seed, book_rows(self.db, self.account_id, self.bank_account_id, self.period)),
            supersedes_id=replaces_id, correction_reason=reason.strip() if replaces_id else None,
            correction_operator=operator if replaces_id else None,
            book_balance_l4=book_balance, statement_balance_l1=statement.closing_balance_l1,
            adjusted_book_l4=book_balance, adjusted_statement_l4=statement.closing_balance_l1,
            balanced=False, status="matching" if seed else "draft",
        )
        self.db.add(rec)
        self.db.flush()
        if replaces_id:
            old = self.db.get(mb.BankReconciliation,replaces_id)
            lines = self.db.query(mb.BankStatementLine).filter_by(statement_id=statement.id).all()
            old.archived_matches = reconciliation_lines_snapshot(lines)
            old.superseded_by_id = rec.id
            self.db.flush()
        self.created_new_reconciliation = True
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
    def run_matching(self):
        mb = self._models_bank

        bank_txns = book_rows(self.db, self.account_id, self.bank_account_id, self.period)

        from services.bank_statement_source import require_statement
        stmt = require_statement(self.db, self.account_id, self.bank_account_id,
                                 self.period, self.statement_id)
        self.statement_id = stmt.id

        stmt_lines = self.db.query(mb.BankStatementLine).filter(
            mb.BankStatementLine.statement_id == stmt.id,
        ).all()

        rec = self.db.query(mb.BankReconciliation).filter(
            mb.BankReconciliation.bank_account_id == self.bank_account_id,
            mb.BankReconciliation.account_id == self.account_id,
            mb.BankReconciliation.period == self.period,
            mb.BankReconciliation.statement_id == stmt.id,
            mb.BankReconciliation.superseded_by_id.is_(None),
        ).one_or_none()
        if not rec or not self.created_new_reconciliation:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "仅对本次新建且已绑定原件的调节表执行自动匹配；既有表不重复匹配"})

        # The L1 statement snapshot belongs to the initial creation only.
        # Matching must not silently repair a different recorded original.
        if rec.statement_balance_l1 != stmt.closing_balance_l1:
            raise BusinessError(
                code=ErrorCode.DATA_INTEGRITY_ERROR,
                data={"details": "调节表原件期末余额快照与实际绑定原件不一致，不能覆盖原事实。",
                      "reconciliation_id": rec.id, "statement_id": stmt.id},
            )

        proposed = plan_revision_matches(bank_txns, stmt_lines) if rec.supersedes_id else plan_statement_matches(bank_txns, stmt_lines)
        self._match_group_counter = max((sl.match_group_id or 0 for sl in stmt_lines), default=0)
        matched_tx_ids = {tx_id for ids in proposed.values() for tx_id in ids}
        matched_stmt_ids = set(proposed)
        for sl in stmt_lines:
            if sl.id not in proposed:
                continue
            ids = proposed[sl.id]
            if tuple(sl.matched_tx_ids or ()) == tuple(ids):
                continue
            sl.matched_tx_ids = list(ids)
            if len(ids) > 1:
                self._match_group_counter += 1
                sl.match_group_id = self._match_group_counter

        # 这里只运行本次新建调节表。原次明确种子为独立待核事实，
        # 不能误当旧派生项删除。已确认/旧调节表不经此路径重算。

        # ── 未达账项 ----
        self._create_unmatched_items(rec, stmt_lines, matched_stmt_ids, bank_txns, matched_tx_ids)
        self.db.flush()

        # 摘要提示仅在读侧显示，不修改原件、不产生会计授权。

        # Prior confirmed evidence stays immutable. Unknown cross-period
        # matches require explicit verified source reconciliation, not FIFO.

        # ── 计算调节后余额 ----
        self._recalc_balances(rec)

        rec.status = "balanced" if rec.balanced else "matching"
        self.db.flush()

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
        existing_stmt_ids = {str(sid) for item in existing
                             if item.item_type in ("bank_received_not_book", "bank_paid_not_book")
                             for sid in item.source_ids or []}
        existing_tx_ids = {str(sid) for item in existing
                           if item.item_type in ("book_received_not_bank", "book_paid_not_bank")
                           for sid in item.source_ids or []}
        for sl in stmt_lines:
            if sl.id in matched_stmt_ids: continue
            if str(sl.id) in existing_stmt_ids: continue
            amt = abs(Decimal(str(sl.amount_l1)))
            itype = "bank_received_not_book" if Decimal(str(sl.amount_l1)) >= 0 else "bank_paid_not_book"
            self.db.add(mb.ReconciliationItem(
                reconciliation_id=rec.id, item_type=itype, amount_l2=amt,
                direction="in" if Decimal(str(sl.amount_l1)) >= 0 else "out",
                source_ids=[sl.id], source_dates=[sl.transaction_date_l1.isoformat()],
            ))
        for tx in bank_txns:
            if tx.id in matched_tx_ids: continue
            if str(tx.id) in existing_tx_ids: continue
            amt = Decimal(str(tx.amount_l1))
            itype = "book_received_not_bank" if tx.transaction_type == "inflow" else "book_paid_not_bank"
            self.db.add(mb.ReconciliationItem(
                reconciliation_id=rec.id, item_type=itype, amount_l2=abs(amt),
                direction="in" if tx.transaction_type == "inflow" else "out",
                source_ids=[tx.id], source_dates=[tx.transaction_date_l1.isoformat()],
            ))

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
        adj_book,adj_stmt,balanced=calculate_reconciliation_balances(self.db,rec)
        rec.adjusted_book_l4 = adj_book
        rec.adjusted_statement_l4 = adj_stmt
        rec.balanced = balanced

    # ═══════════════════════════════════════════════════
    # force_match — 手动强制匹配
    # ═══════════════════════════════════════════════════

    # 强制匹配的金额勾稽读取对账单逐行发生额
    @reads(BankStatementLine.amount_l1)
    def force_match(self, rec_id: int, stmt_line_ids: List[int],
                    bank_tx_ids: List[int], reason: str):
        from services.bank_statement_source import require_reconciliation_statement
        m = self._models; mb = self._models_bank
        rec = self.db.query(mb.BankReconciliation).filter_by(
            id=rec_id, account_id=self.account_id, bank_account_id=self.bank_account_id,
        ).one_or_none()
        if rec is None or rec.status == "confirmed" or rec.superseded_by_id:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "调节表不存在或已确认；不能重写匹配"})
        statement = require_reconciliation_statement(self.db, rec)
        if not reason or not reason.strip() or not stmt_line_ids or not bank_tx_ids:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "强制匹配必须给出两侧实际来源ID及原因"})
        if len(set(stmt_line_ids)) != len(stmt_line_ids) or len(set(bank_tx_ids)) != len(bank_tx_ids):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "强制匹配不能重复同一来源行"})
        stmt_lines = self.db.query(mb.BankStatementLine).filter(
            mb.BankStatementLine.id.in_(stmt_line_ids),
            mb.BankStatementLine.statement_id == statement.id,
        ).all()
        txs = self.db.query(m.BankTransaction).filter(
            m.BankTransaction.id.in_(bank_tx_ids),
            m.BankTransaction.account_id == self.account_id,
            m.BankTransaction.bank_account_id == self.bank_account_id,
            m.BankTransaction.transaction_date_l1 >= datetime.combine(self.period_start, datetime.min.time()),
            m.BankTransaction.transaction_date_l1 < datetime.combine(self.period_end + timedelta(days=1), datetime.min.time()),
        ).all()
        if len(stmt_lines) != len(stmt_line_ids) or len(txs) != len(bank_tx_ids):
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "强制匹配存在非本银行、非本月或非本绑定原件的来源"})
        tx_set = set(bank_tx_ids)
        if all(set(sl.matched_tx_ids or []) == tx_set for sl in stmt_lines):
            return False
        if any(sl.matched_tx_ids for sl in stmt_lines) or any(
            tx_set.intersection(other.matched_tx_ids or [])
            for other in self.db.query(mb.BankStatementLine).filter_by(statement_id=statement.id)
            if other.id not in stmt_line_ids
        ):
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
                                data={"details": "来源行已匹配其他业务，不覆盖既有匹配"})
        sl_amounts = [Decimal(str(sl.amount_l1)) for sl in stmt_lines]
        tx_amounts = [Decimal(str(tx.amount_l1)) * (1 if tx.transaction_type == "inflow" else -1) for tx in txs]
        signs = {x > 0 for x in sl_amounts + tx_amounts if x != 0}
        if len(signs) > 1 or abs(sum(sl_amounts) - sum(tx_amounts)) > MONEY_TOLERANCE:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                                data={"details": "实际方向或金额不匹配，不能强制将不同资金来源勾对"})
        other_lines = self.db.query(mb.BankStatementLine).filter_by(statement_id=statement.id).all()
        gid = max((sl.match_group_id or 0 for sl in other_lines), default=0) + 1
        for sl in stmt_lines:
            sl.matched_tx_ids = list(bank_tx_ids)
            sl.match_group_id = gid
        items = self.db.query(mb.ReconciliationItem).filter_by(reconciliation_id=rec.id).all()
        for item in items:
            if item.item_type in ("bank_received_not_book", "bank_paid_not_book"):
                selected = set(stmt_line_ids)
            elif item.item_type in ("book_received_not_bank", "book_paid_not_bank"):
                selected = tx_set
            else:
                continue
            source_ids = set(item.source_ids or [])
            if source_ids and source_ids.issubset(selected):
                if item.resolved and item.action == "generate_entry":
                    raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,
                                        data={"details": "原银行差异已生成凭证，不能另作强制匹配"})
                item.resolved = True
                item.resolved_in = self.period
        self.db.flush()
        self._recalc_balances(rec)
        rec.status = "balanced" if rec.balanced else "matching"
        self.db.flush()
        return True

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
        from services.bank_statement_source import require_reconciliation_statement
        require_reconciliation_statement(self.db, rec)
        if rec.superseded_by_id:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"历史调节表只读"})
        if rec.status == "confirmed":
            return
        if not rec.balanced:
            raise BusinessError(code=ErrorCode.VALIDATION_ERROR,
                data={"details": f"调节不平: book={rec.adjusted_book_l4} stmt={rec.adjusted_statement_l4}"})

        # 检查未处理的费用/利息项——必须先调 generate-entry 才能确认
        pending = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec_id,
            mb.ReconciliationItem.resolved == False,
            mb.ReconciliationItem.action == "generate_entry",
            mb.ReconciliationItem.fee_kind.is_not(None),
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
