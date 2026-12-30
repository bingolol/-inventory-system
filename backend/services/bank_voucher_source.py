"""Bank ownership of posted journal sources at a cutoff, never a balance calculation.

Used by the bank book read and the independent auditor. Source IDs nominate
ownership; no name, amount, current balance, statement total or latest-date guess
can supply a missing relationship. The action resolver is deliberately separate:
its current-state claim eligibility is not historical journal ownership.
"""
from collections import defaultdict
from datetime import date, datetime

from domain.settlement_source import CONFIRMED, JournalSource, assess_reversal_origin, strict_document_ref
from operation_result import EntityType
from services.accounting_periods import get_ledger

KNOWN = "known"
UNKNOWN = "unknown"
CONFLICT = "conflict"


def _day(value):
    return value.date() if isinstance(value, datetime) else value if isinstance(value, date) else None


def _move_source(move):
    return JournalSource(
        ledger_id=move.ledger_id, move_id=move.id,
        source=strict_document_ref(move.source_type, move.source_id),
        business_date=_day(move.date_l1), is_reversal=bool(move.is_reversal),
        state=move.state, reversed_entry_id=move.reversed_entry_id,
    )


def resolve_bank_voucher_owners(db, account_id, moves, cutoff):
    """Resolve one account's posted moves without reading other accounts' records.

    Returns {move_id: {status, bank_account_id, owner_kind, allocations,
    source_ref, original_move_id, business_date, reason}}. ``cutoff`` is the actual accounting day (not a
    report display month); None means current/all persisted facts. An explicit
    bank linkage must exist as of the move and cutoff. A reversal inherits its
    original journal source only after proving the posted same-ledger pointer.
    No money is compared here; the two consumers compute amounts independently.
    """
    import models
    from models import (BankAccount, BankTransaction, CashFlowTransaction, FixedAsset,
                        IntangibleAsset, OpeningBalance, Payment, PersonalAdvanceRepayment,
                        ProjectCostEntry, Receipt)
    from models_bank import BankReconciliation, BankStatement, ReconciliationItem
    from models_finance import AccountMove

    rows = list(moves)
    if not rows:
        return {}
    end = _day(cutoff)
    if cutoff is not None and end is None:
        raise ValueError("bank voucher ownership needs an actual accounting date")
    ledger = get_ledger(db, account_id)
    ledger_id = ledger.id if ledger is not None else None
    bank_ids = {row[0] for row in db.query(BankAccount.id).filter_by(account_id=account_id)}
    originals = {move.id: move for move in rows if not move.is_reversal and move.ledger_id == ledger_id}
    original_ids = {move.reversed_entry_id for move in rows if move.is_reversal and move.reversed_entry_id}
    if ledger_id is not None and original_ids - originals.keys():
        originals.update({move.id: move for move in db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger_id,
            AccountMove.id.in_(original_ids - originals.keys())).all()})
    valid_sources = defaultdict(set)
    for move in originals.values():
        ref = strict_document_ref(move.source_type, move.source_id)
        if ref is not None:
            valid_sources[ref.source_type].add(ref.normalized_id)

    by_kind = {
        EntityType.RECEIPT.value: Receipt,
        EntityType.PAYMENT.value: Payment,
        EntityType.PERSONAL_ADVANCE_REPAY.value: PersonalAdvanceRepayment,
        EntityType.PERSONAL_ADVANCE_REPAYMENT.value: PersonalAdvanceRepayment,
        EntityType.OPENING_BALANCE.value: OpeningBalance,
        EntityType.FIXED_ASSET_DISPOSAL.value: FixedAsset,
        EntityType.INTANGIBLE_ASSET_DISPOSAL.value: IntangibleAsset,
        EntityType.PROJECT_COST_ENTRY.value: ProjectCostEntry,
        EntityType.CASH_FLOW.value: CashFlowTransaction,
    }
    docs = {}
    for kind, model in by_kind.items():
        ids = valid_sources.get(kind)
        if ids:
            docs.update({(kind, doc.id): doc for doc in db.query(model).filter(
                model.account_id == account_id, model.id.in_(ids)).all()})
    opening_allocations = defaultdict(list)
    allocation_model = getattr(models, "OpeningBalanceBankAllocation", None)
    opening_ids = valid_sources.get(EntityType.OPENING_BALANCE.value, ())
    if allocation_model is not None and opening_ids:
        for allocation in db.query(allocation_model).filter(
                allocation_model.account_id == account_id,
                allocation_model.opening_balance_id.in_(opening_ids)).all():
            opening_allocations[allocation.opening_balance_id].append(allocation)
    # The journal name PERSONAL_ADVANCE_REPAY and bank event name
    # PERSONAL_ADVANCE_REPAYMENT are the existing explicitly declared aliases.
    alternate = {EntityType.PERSONAL_ADVANCE_REPAY.value: EntityType.PERSONAL_ADVANCE_REPAYMENT.value}
    linked_txs = defaultdict(list)
    tx_by_id = {}
    all_refs = {(alternate.get(kind, kind), sid)
                for kind, ids in valid_sources.items() for sid in ids}
    nominated_tx_ids = set(valid_sources.get(EntityType.BANK_ENTRY.value, ()))
    for doc in docs.values():
        tx_id = getattr(doc, "bank_transaction_id", None)
        if tx_id is not None:
            nominated_tx_ids.add(tx_id)
        if getattr(doc, "source_type", None) == EntityType.BANK_ENTRY.value:
            if doc.source_id is not None:
                nominated_tx_ids.add(doc.source_id)
    # Batch scope is one ledger. A missing/future/foreign ID never becomes an
    # ownership claim; unsupported source families remain explicit gaps.
    txs = db.query(BankTransaction).filter(BankTransaction.account_id == account_id).all()
    for tx in txs:
        if tx.id in nominated_tx_ids:
            tx_by_id[tx.id] = tx
        key = (tx.source_type, tx.source_id)
        if key in all_refs:
            linked_txs[key].append(tx)

    rec_items = {}
    fee_ids = valid_sources.get(EntityType.BANK_FEE_ENTRY.value, ())
    if fee_ids:
        rec_items = {item.id: (item, rec) for item, rec in db.query(ReconciliationItem, BankReconciliation).join(
            BankReconciliation, ReconciliationItem.reconciliation_id == BankReconciliation.id).filter(
                BankReconciliation.account_id == account_id, ReconciliationItem.id.in_(fee_ids)).all()}
    statements = {}
    statement_ids = {getattr(rec, "statement_id", None) for _item, rec in rec_items.values()}
    statement_ids.discard(None)
    if statement_ids:
        statements = {stmt.id: stmt for stmt in db.query(BankStatement).filter(
            BankStatement.account_id == account_id, BankStatement.id.in_(statement_ids)).all()}

    def fact(status, move, root=None, ref=None, bank=None, reason=None, *, allocations=None):
        return {
            "status": status, "bank_account_id": bank if status == KNOWN else None,
            "owner_kind": "opening_allocations" if allocations is not None else "single",
            "allocations": list(allocations or []),
            "source_ref": ref.to_dict() if ref is not None else None,
            "original_move_id": root.id if root is not None else None,
            "business_date": _day(move.date_l1), "reason": reason,
        }

    def for_move(move):
        day = _day(move.date_l1)
        if ledger_id is None or day is None:
            return fact(UNKNOWN, move, reason="缺少可验证总账或凭证日期")
        if move.ledger_id != ledger_id:
            return fact(CONFLICT, move, reason="凭证不属于该账本总账")
        if move.state != "posted" or (end is not None and day > end):
            return fact(UNKNOWN, move, reason="凭证尚未过账或不在实际截止日范围")
        root = move
        if move.is_reversal:
            root = originals.get(move.reversed_entry_id)
            reverse = assess_reversal_origin(ledger_id, _move_source(move),
                                            _move_source(root) if root is not None else None)
            if reverse.status != CONFIRMED:
                return fact(reverse.status, move, root, reason=reverse.reason)
            if reverse.original_date > day:
                return fact(CONFLICT, move, root, reverse.original_source, reason="冲红日期早于原凭证")
        ref = strict_document_ref(root.source_type, root.source_id)
        if ref is None:
            return fact(UNKNOWN, move, root, reason="原凭证缺少可回查业务来源")
        kind, ident = ref.source_type, ref.normalized_id
        root_day = _day(root.date_l1)

        def out(status, reason, bank=None):
            if status == KNOWN and bank not in bank_ids:
                return fact(UNKNOWN, move, root, ref, reason="来源银行账户缺失或未属于当前账本")
            return fact(status, move, root, ref, bank, reason)

        def check_txs(candidates, *, expected_ref=None, declared_bank=None):
            if not candidates:
                return out(UNKNOWN, "找不到明确同账银行流水关联")
            if any(_day(tx.transaction_date_l1) is None or _day(tx.transaction_date_l1) > root_day
                   for tx in candidates):
                return out(UNKNOWN, "明确来源流水日期晚于原凭证或日期未知")
            owners = {tx.bank_account_id for tx in candidates}
            if len(owners) != 1:
                return out(CONFLICT, "同一凭证来源有多银行账户，不能按余额或金额分配")
            bank = next(iter(owners))
            if declared_bank is not None and declared_bank != bank:
                return out(CONFLICT, "原单声明银行与实际关联流水的银行不同")
            if expected_ref is not None and any(
                    (tx.source_type, tx.source_id) not in (expected_ref, (None, None))
                    for tx in candidates):
                return out(CONFLICT, "银行流水明确指向其他业务来源")
            return out(KNOWN, "按同账明确原单/银行流水关联归属", bank)

        if kind == EntityType.BANK_ENTRY.value:
            tx = tx_by_id.get(ident)
            return check_txs([tx] if tx is not None else [])
        if kind == EntityType.BANK_FEE_ENTRY.value:
            pair = rec_items.get(ident)
            if pair is None:
                return out(UNKNOWN, "未找到同账未达项/调节表")
            _item, rec = pair
            stmt_id = getattr(rec, "statement_id", None)
            if stmt_id is None:
                return out(UNKNOWN, "历史调节表缺少明确银行原件绑定")
            stmt = statements.get(stmt_id)
            if stmt is None or stmt.bank_account_id != rec.bank_account_id:
                return out(CONFLICT, "调节表绑定原件与银行账户归属冲突")
            if rec.period != root_day.strftime("%Y-%m"):
                return out(CONFLICT, "原调节项所属期与凭证业务期不同")
            # The GL owner is the explicitly linked reconciliation's bank.
            # Independent auditor separately decides whether its source statement
            # amounts actually establish the expected fee; no amount is used here.
            return out(KNOWN, "原调节项明确归属于该银行账户", rec.bank_account_id)
        doc = docs.get((kind, ident))
        if doc is None:
            return out(UNKNOWN, "原业务单据未找到或该来源族尚未覆盖")
        if kind == EntityType.OPENING_BALANCE.value:
            if getattr(doc, "bank_allocation_status", None) != "allocated":
                return out(UNKNOWN, "期初无明确持久银行分配，不能按首户或当前余额推断")
            allocations = opening_allocations.get(doc.id, ())
            owners = {row.bank_account_id for row in allocations}
            if not allocations:
                return out(UNKNOWN, "期初分户事实缺失")
            if not owners <= bank_ids or len(owners) != len(allocations):
                return out(CONFLICT, "期初分户银行不属于本账本或同户有矛盾分配")
            return fact(KNOWN, move, root, ref,
                        bank=next(iter(owners)) if len(owners) == 1 else None,
                        reason="期初原始分户事实；金额总和及实际凭证由各核对方分别确认",
                        allocations=[{"allocation_id": row.id, "bank_account_id": row.bank_account_id,
                                      "amount_l1": row.amount_l1} for row in allocations])
        key = (alternate.get(kind, kind), ident)
        candidates = list(linked_txs.get(key, ()))
        tx_ids = {tx.id for tx in candidates}
        explicit = getattr(doc, "bank_transaction_id", None)
        declared_link = (getattr(doc, "source_id", None)
                         if getattr(doc, "source_type", None) == EntityType.BANK_ENTRY.value else None)
        if explicit is not None and declared_link is not None and explicit != declared_link:
            return out(CONFLICT, "原单内两个银行流水指针相互冲突")
        for link in (explicit, declared_link):
            if link is None:
                continue
            tx = tx_by_id.get(link)
            if tx is None:
                return out(UNKNOWN, "原单明确银行流水指针在当前账本查不到")
            if link not in tx_ids:
                tx_ids.add(link)
                candidates.append(tx)
        return check_txs(candidates, expected_ref=key, declared_bank=getattr(doc, "bank_account_id", None))

    return {move.id: for_move(move) for move in rows}


def resolve_bank_voucher_owner(db, account_id, move, cutoff):
    """One-move convenience wrapper over the only batch ownership resolver."""
    return resolve_bank_voucher_owners(db, account_id, [move], cutoff)[move.id]
