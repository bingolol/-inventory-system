"""银行对账引擎 — 匹配、调节、确认"""
import logging
import hashlib
import json
from datetime import datetime, timedelta
from decimal import Decimal
from typing import List, Dict

from sqlalchemy.orm import Session

from utils.price import MONEY_TOLERANCE
from enums import INVOICE_DIRECTION_VALUES
from utils.period import period_bounds
from errors import BusinessError, ErrorCode
from lineage import writes, derives, reads
from models_bank import BankReconciliation, BankStatement, BankStatementLine, ReconciliationItem
from models_finance import AccountMoveLine
from models import OpeningBalanceBankAllocation

logger = logging.getLogger("inventory")

@reads(BankStatementLine.amount_l1)
def fee_suggestion(line):
    """Only a read-side hint, never authorization or a posting classification."""
    import re
    text = (line.description or "").lower()
    if line.amount_l1 < 0 and ("手续费" in text or re.search(r"\b(?:bank fee|transfer fee|service charge|fee)\b", text)):
        return "bank_fee"
    if line.amount_l1 > 0 and ("结息" in text or "利息" in text or re.search(r"\binterest\b", text)):
        return "interest_income"
    return None


def active_reconciliations(db, account_id, bank_account_id, period):
    return db.query(BankReconciliation).filter_by(account_id=account_id,
        bank_account_id=bank_account_id, period=period, superseded_by_id=None).all()


def reconciliation_lines_snapshot(lines):
    return [{"line_id": line.id, "matched_tx_ids": list(line.matched_tx_ids or []),
             "match_group_id": line.match_group_id, "is_fee": bool(line.is_fee)}
            for line in sorted(lines, key=lambda row: row.id)]


def plan_revision_matches(bank_txns, stmt_lines):
    """Retain previously established same-source matches only when actual sides still prove them.
    A correction does not silently overwrite a prior manual or fee-generated match."""
    tx_by_id = {tx.id: tx for tx in bank_txns}
    groups = {}
    for line in stmt_lines:
        ids = tuple(line.matched_tx_ids or ())
        if ids:
            if len(set(ids)) != len(ids) or any(i not in tx_by_id for i in ids):
                raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配的真实资金来源已不可核，请人工处理，不覆盖原证据"})
            groups.setdefault(tuple(sorted(ids)), []).append(line)
    used = set()
    kept = {}
    for ids, lines in groups.items():
        if used.intersection(ids):
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配存在重复资金来源"})
        bank = [Decimal(str(line.amount_l1)) for line in lines]
        book = [Decimal(str(tx_by_id[i].amount_l1)) * (1 if tx_by_id[i].transaction_type=="inflow" else -1) for i in ids]
        if len({x>0 for x in bank+book if x})>1 or abs(sum(bank)-sum(book))>MONEY_TOLERANCE:
            raise BusinessError(code=ErrorCode.DATA_INTEGRITY_ERROR,data={"details":"原匹配方向或金额已不一致，不能重算覆盖"})
        used.update(ids)
        for line in lines:
            kept[line.id]=tuple(line.matched_tx_ids)
    kept.update(plan_statement_matches([tx for tx in bank_txns if tx.id not in used],
        [line for line in stmt_lines if line.id not in kept]))
    return kept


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


def plan_statement_matches(bank_txns, stmt_lines):
    """One pure source matcher. Ambiguous candidates remain unrecognized."""
    from itertools import combinations
    from collections import Counter

    def day(value):
        return value.date() if hasattr(value, "hour") else value

    def exact_candidates(sl):
        amount = Decimal(str(sl.amount_l1))
        return [tx for tx in bank_txns if (amount >= 0) == (tx.transaction_type == "inflow")
                and abs(abs(amount) - abs(Decimal(str(tx.amount_l1)))) <= MONEY_TOLERANCE
                and abs((day(sl.transaction_date_l1) - day(tx.transaction_date_l1)).days) <= 3]

    # A transaction that has multiple plausible originals never auto-matches.
    candidates = {sl.id: exact_candidates(sl) for sl in stmt_lines}
    use = Counter(tx.id for rows in candidates.values() for tx in rows)
    result = {sid: (rows[0].id,) for sid, rows in candidates.items() if len(rows) == 1 and use[rows[0].id] == 1}
    blocked = {tx.id for rows in candidates.values() for tx in rows}
    # Do not turn ambiguous exact rows into a guessed combination, or choose
    # one combination when a source also belongs to another plausible group.
    combos = {}
    for sl in stmt_lines:
        if candidates[sl.id]:
            continue
        amount = Decimal(str(sl.amount_l1)); sl_day = day(sl.transaction_date_l1)
        pool = [tx for tx in bank_txns if tx.id not in blocked
                and (amount >= 0) == (tx.transaction_type == "inflow")
                and 0 <= (sl_day - day(tx.transaction_date_l1)).days <= 18
                and abs(Decimal(str(tx.amount_l1))) <= abs(amount) + MONEY_TOLERANCE]
        if len(pool) > 10:
            # Not exhaustively provable inside bounded work; keep as evidence.
            combos[sl.id] = ()
            blocked.update(tx.id for tx in pool)
            continue
        found = []
        for size in range(2, len(pool)+1):
            for group in combinations(pool,size):
                ds = [day(tx.transaction_date_l1) for tx in group]
                if (sl_day-max(ds)).days > 3 or (max(ds)-min(ds)).days > 15:
                    continue
                if abs(sum(abs(Decimal(str(tx.amount_l1))) for tx in group) - abs(amount)) <= MONEY_TOLERANCE:
                    found.append(tuple(tx.id for tx in group))
        combos[sl.id] = tuple(found)
    counts = Counter(tx_id for groups in combos.values() for group in groups for tx_id in group)
    for sid, groups in combos.items():
        if len(groups) == 1 and all(counts[tx_id] == 1 and tx_id not in blocked for tx_id in groups[0]):
            result[sid] = groups[0]
    return result


class BankReconcileEngine:

    def __init__(self, db: Session, account_id: int, bank_account_id: int, period: str, statement_id=None):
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
        self.statement_id = statement_id
        self.created_new_reconciliation = False

    # ═══════════════════════════════════════════════════
    # create_reconciliation — 创建调节表 + seed
    # ═══════════════════════════════════════════════════

    def reconciliation_inputs(self, seed: List[Dict], replaces_id=None, reason=None):
        from services.bank_statement_source import require_statement
        mb = self._models_bank
        statement = require_statement(self.db, self.account_id, self.bank_account_id,
                                      self.period, self.statement_id)
        self.statement_id = statement.id
        cutoff = datetime.combine(self.period_end, datetime.max.time())
        book_balance = self._read_book_balance(cutoff)
        seed_fingerprint = hashlib.sha256(json.dumps(
            seed, sort_keys=True, ensure_ascii=False, default=str,
            separators=(",", ":"),
        ).encode()).hexdigest()
        existing = active_reconciliations(self.db, self.account_id, self.bank_account_id, self.period)
        if replaces_id is not None:
            from services.accounting_periods import is_period_closed
            # The HTTP route may have loaded the predecessor before BEGIN IMMEDIATE.
            # Re-read actual committed linkage under the write lock; the identity
            # map from that earlier read cannot decide a concurrent replay.
            old = self.db.get(mb.BankReconciliation, replaces_id, populate_existing=True)
            if (old is None or old.account_id != self.account_id or old.bank_account_id != self.bank_account_id
                    or old.period != self.period or old.statement_id != statement.id or not (reason or "").strip()):
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"更正必须指定同银行、同月、同原件的原调节表及原因"})
            if old.superseded_by_id:
                successor = self.db.get(mb.BankReconciliation, old.superseded_by_id, populate_existing=True)
                if (len(existing)==1 and successor is not None and existing[0].id==successor.id
                        and successor.supersedes_id==old.id and successor.correction_reason==reason.strip()
                        and successor.seed_fingerprint==seed_fingerprint):
                    return statement, book_balance, seed_fingerprint, successor
                raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY,data={"details":"原调节表已更正；请读取当前版本，不重复或改变原因"})
            if len(existing)!=1 or existing[0].id!=old.id or old.seed_fingerprint!=seed_fingerprint:
                raise BusinessError(code=ErrorCode.VALIDATION_ERROR,data={"details":"原调节表或种子事实不唯一，不能覆盖"})
            if is_period_closed(self.db, self.account_id, self.period_end):
                raise BusinessError(code=ErrorCode.PERIOD_CLOSED,data={"period":self.period,"action":"更正银行调节表"})
            return statement, book_balance, seed_fingerprint, None
        if existing:
            if len(existing) == 1 and existing[0].statement_id == statement.id:
                if existing[0].seed_fingerprint != seed_fingerprint:
                    raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
                        "details": "同一银行原件已有调节表，但原次未达项目事实不同或未知，请核对正式更正",
                    })
                return statement, book_balance, seed_fingerprint, existing[0]
            raise BusinessError(code=ErrorCode.DUPLICATE_ENTRY, data={
                "details": "该银行该月已有不同原件或历史未绑定的调节记录，保留旧记录待核；不能自动替换或重复生成",
            })
        return statement, book_balance, seed_fingerprint, None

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
            period=self.period, statement_id=statement.id, seed_fingerprint=seed_fingerprint, seed_payload=seed,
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
    @writes(BankReconciliation.statement_balance_l1)
    def run_matching(self):
        m = self._models; mb = self._models_bank

        bank_txns = self.db.query(m.BankTransaction).filter(
            m.BankTransaction.bank_account_id == self.bank_account_id,
            m.BankTransaction.account_id == self.account_id,
            m.BankTransaction.transaction_date_l1 >= datetime.combine(self.period_start, datetime.min.time()),
            m.BankTransaction.transaction_date_l1 < datetime.combine(self.period_end + timedelta(days=1), datetime.min.time()),
        ).all()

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

        rec.statement_balance_l1 = stmt.closing_balance_l1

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
        adj_book,adj_stmt,balanced=self.calculate_balances(rec)
        rec.adjusted_book_l4 = adj_book
        rec.adjusted_statement_l4 = adj_stmt
        rec.balanced = balanced

    def calculate_balances(self,rec):
        """Canonical read-only view of the explicitly owned bank's actual adjusted balances."""
        mb = self._models_bank
        items = self.db.query(mb.ReconciliationItem).filter(
            mb.ReconciliationItem.reconciliation_id == rec.id, mb.ReconciliationItem.resolved == False,
        ).all()
        adj_book = self._read_book_balance(datetime.combine(self.period_end, datetime.max.time()))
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
        return adj_book,adj_stmt,abs(adj_book-adj_stmt)<=MONEY_TOLERANCE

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

    # ═══════════════════════════════════════════════════
    # generate_entries — 对未达项生成会计凭证
    # ═══════════════════════════════════════════════════

    # ═══════════════════════════════════════════════════
    # _read_book_balance
    # ═══════════════════════════════════════════════════

    @derives(BankReconciliation.book_balance_l4,
             from_fields=[AccountMoveLine.debit_l2, AccountMoveLine.credit_l2,
                          OpeningBalanceBankAllocation.amount_l1])
    def _read_book_balance(self, cutoff: datetime) -> Decimal:
        from services.bank_book_balance import require_bank_book_balance
        day = cutoff.date() if isinstance(cutoff, datetime) else cutoff
        return require_bank_book_balance(self.db, self.account_id, self.bank_account_id, day)
