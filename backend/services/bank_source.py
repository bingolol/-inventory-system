"""Bank transaction source and recognition identity (scoped to one account)."""

from errors import BusinessError, ErrorCode
from models import BankTransaction, Payment, PersonalAdvanceRepayment, Receipt
from models_finance import AccountMove
from operation_result import EntityType
from services.accounting_periods import get_ledger
from services.bank_voucher_source import (resolve_bank_voucher_owner, resolve_bank_voucher_owners)  # noqa: F401


def get_bank_transaction(db, account_id, tx_id, *, lock=False):
    q = db.query(BankTransaction).filter_by(account_id=account_id, id=tx_id)
    return (q.with_for_update() if lock else q).first()


def active_repayment(db, tx):
    return (
        db.query(PersonalAdvanceRepayment)
        .filter_by(account_id=tx.account_id, bank_transaction_id=tx.id, is_reversed=False)
        .first()
    )


def original_bank_move(db, tx):
    ledger = get_ledger(db, tx.account_id)
    if ledger is None:
        return None
    return (
        db.query(AccountMove)
        .filter_by(ledger_id=ledger.id, source_type=EntityType.BANK_ENTRY.value, source_id=tx.id, is_reversal=False)
        .first()
    )


def reject_linked(tx):
    raise BusinessError(
        code=ErrorCode.BANK_TRANSACTION_ALREADY_LINKED,
        data={"bank_transaction_id": tx.id},
        ai_instruction="STOP_RETRYING. 请核对并通过原业务单据的正式更正或冲红入口处理，不能再次认领或单独冲红银行流水。",
    )


def require_bank_voucher_reversal_evidence(db, account_id, source_type, source_id, original, reversal_date=None):
    """Voucher-only repair is allowed only after the matching bank event was reversed."""
    from account_codes import BANK_DEPOSITS
    from enums import TransactionType
    from models import Payment, Receipt
    from models_finance import AccountMoveLine, LedgerAccount
    from utils import _d

    if original is None or source_type not in (
        EntityType.BANK_ENTRY.value,
        EntityType.RECEIPT.value,
        EntityType.PAYMENT.value,
    ):
        return
    lines = (
        db.query(AccountMoveLine)
        .join(
            LedgerAccount,
            LedgerAccount.id == AccountMoveLine.ledger_account_id,
        )
        .filter(
            AccountMoveLine.move_id == original.id,
            LedgerAccount.ledger_id == original.ledger_id,
            LedgerAccount.code.like(BANK_DEPOSITS + "%"),
        )
        .all()
    )
    # Only bank-backed receipt/payment vouchers are in scope. Fail closed on a
    # partly missing bank link, but leave genuinely non-bank sources alone.
    doc = None
    if source_type != EntityType.BANK_ENTRY.value:
        model = Receipt if source_type == EntityType.RECEIPT.value else Payment
        doc = db.query(model).filter_by(account_id=account_id, id=source_id).first()
        if not lines and (doc is None or (doc.bank_account_id is None and doc.bank_transaction_id is None)):
            return

    def fail():
        raise BusinessError(
            code=ErrorCode.JOURNAL_REVERSAL_INVALID,
            data={
                "details": "该银行来源凭证不能单独冲红：未证明对应原资金已完整冲销。"
                "请使用原收付款/银行流水的正式冲红入口；只有已确认资金镜像漏冲凭证"
                "才可从凭证补冲。",
                "source_type": source_type,
                "source_id": source_id,
            },
        )

    if not lines:
        fail()
    if source_type == EntityType.BANK_ENTRY.value:
        tx = get_bank_transaction(db, account_id, source_id)
        if tx is None or not tx.is_reversed or tx.source_type is not None:
            fail()
        mirrors = (
            db.query(BankTransaction)
            .filter_by(
                account_id=account_id, source_type=EntityType.REVERSAL.value, source_id=source_id, is_reversed=False
            )
            .all()
        )
        if len(mirrors) != 1:
            fail()
        mirror = mirrors[0]
    else:
        is_receipt = source_type == EntityType.RECEIPT.value
        model = Receipt if is_receipt else Payment
        date_field = "receipt_date_l1" if is_receipt else "payment_date_l1"
        type_field = "receipt_type" if is_receipt else "payment_type"
        method_field = "receipt_method" if is_receipt else "payment_method"
        direction = TransactionType.INFLOW if is_receipt else TransactionType.OUTFLOW
        label = "收款" if is_receipt else "付款"
        if doc is None or doc.amount_l1 <= 0:
            fail()
        tx = get_bank_transaction(db, account_id, doc.bank_transaction_id)
        if (
            tx is None
            or tx.source_type != source_type
            or tx.source_id != doc.id
            or tx.bank_account_id != doc.bank_account_id
            or tx.transaction_type != direction
            or tx.amount_l1 != doc.amount_l1
            or tx.transaction_date_l1.date() != getattr(doc, date_field).date()
        ):
            fail()
        docs = db.query(model).filter_by(account_id=account_id, description=f"冲销{label} #{source_id}").all()
        if len(docs) != 1:
            fail()
        reverse_doc = docs[0]
        if (
            reverse_doc.amount_l1 != -doc.amount_l1
            or reverse_doc.bank_account_id != doc.bank_account_id
            or getattr(reverse_doc, type_field) != getattr(doc, type_field)
            or getattr(reverse_doc, method_field) != getattr(doc, method_field)
            or reverse_doc.settled_entity_type != doc.settled_entity_type
            or reverse_doc.settled_entity_id != doc.settled_entity_id
        ):
            fail()
        if not is_receipt and (
            doc.withholding_tax_amount_l1 is None
            or reverse_doc.withholding_tax_amount_l1 != -doc.withholding_tax_amount_l1
        ):
            fail()
        mirror = get_bank_transaction(db, account_id, reverse_doc.bank_transaction_id)
        if (
            mirror is None
            or mirror.source_type != source_type
            or mirror.source_id != reverse_doc.id
            or mirror.transaction_date_l1.date() != getattr(reverse_doc, date_field).date()
        ):
            fail()

    if (
        mirror.id == tx.id
        or mirror.is_reversed
        or mirror.bank_account_id != tx.bank_account_id
        or mirror.amount_l1 != tx.amount_l1
        or tx.amount_l1 <= 0
        or tx.transaction_type not in (TransactionType.INFLOW, TransactionType.OUTFLOW)
        or mirror.transaction_type
        != (TransactionType.OUTFLOW if tx.transaction_type == TransactionType.INFLOW else TransactionType.INFLOW)
        or tx.transaction_date_l1.date() != original.date_l1
        or mirror.transaction_date_l1.date() != (reversal_date or original.date_l1)
    ):
        fail()
    signed_amount = _d(tx.amount_l1) if tx.transaction_type == TransactionType.INFLOW else -_d(tx.amount_l1)
    bank_amount = sum((_d(line.debit_l2) - _d(line.credit_l2) for line in lines), _d(0))
    if bank_amount != signed_amount:
        fail()


def resolve_bank_sources(db, account_id, transactions):
    """One scoped batch read for page, MCP, and write-locked action eligibility.

    Only explicit persisted links nominate sources. Amount/direction/date merely
    validate an existing link; they never search for or guess a matching business.
    """
    from collections import defaultdict
    from sqlalchemy import and_, or_
    from enums import TransactionType
    from models import BankAccount, BankTransactionClassification, FixedAsset, IntangibleAsset, OpeningBalance, ProjectCostEntry
    from services.accounting_periods import is_period_closed, period_label

    rows = list(transactions)
    if not rows:
        return {}
    ids = {tx.id for tx in rows}
    visible = {tx.id: tx for tx in rows if tx.account_id == account_id}
    account_ids = {
        row[0]
        for row in db.query(BankAccount.id).filter(
            BankAccount.account_id == account_id,
            BankAccount.id.in_({tx.bank_account_id for tx in visible.values()}),
        )
    }
    all_txs = dict(visible)
    raw_original_ids = {
        tx.source_id
        for tx in visible.values()
        if tx.source_type == EntityType.REVERSAL.value and tx.source_id is not None
    }
    raw_mirrors = (
        db.query(BankTransaction)
        .filter(
            BankTransaction.account_id == account_id,
            or_(
                BankTransaction.id.in_(raw_original_ids),
                and_(BankTransaction.source_type == EntityType.REVERSAL.value, BankTransaction.source_id.in_(ids)),
            ),
        )
        .all()
    )
    all_txs.update({tx.id: tx for tx in raw_mirrors})

    docs = {}
    for kind, model, label in (
        (EntityType.RECEIPT.value, Receipt, "收款"),
        (EntityType.PAYMENT.value, Payment, "付款"),
    ):
        explicit = {tx.source_id for tx in visible.values() if tx.source_type == kind and tx.source_id is not None}
        found = (
            db.query(model)
            .filter(
                model.account_id == account_id,
                or_(
                    model.bank_transaction_id.in_(ids),
                    model.id.in_(explicit),
                    and_(model.source_type == EntityType.BANK_ENTRY.value, model.source_id.in_(ids)),
                ),
            )
            .all()
        )
        # Exact, system-defined reversal link from the established reversal contract.
        # This is not free-text or fuzzy matching; all accompanying relationships
        # and bank facts below must independently agree.
        reversal_keys = {f"冲销{label} #{doc.id}" for doc in found if doc.amount_l1 > 0}
        others = (
            db.query(model)
            .filter(
                model.account_id == account_id,
                model.description.in_(reversal_keys),
            )
            .all()
            if reversal_keys
            else []
        )
        docs[kind] = {doc.id: doc for doc in (*found, *others)}

    repayment_ids = {
        tx.source_id
        for tx in visible.values()
        if tx.source_type == EntityType.PERSONAL_ADVANCE_REPAYMENT.value and tx.source_id is not None
    }
    repayments = (
        db.query(PersonalAdvanceRepayment)
        .filter(
            PersonalAdvanceRepayment.account_id == account_id,
            or_(PersonalAdvanceRepayment.bank_transaction_id.in_(ids), PersonalAdvanceRepayment.id.in_(repayment_ids)),
        )
        .all()
    )
    additional_bank_ids = {
        doc.bank_transaction_id
        for group in docs.values()
        for doc in group.values()
        if doc.bank_transaction_id is not None
    }
    additional_bank_ids.update(
        doc.source_id
        for group in docs.values()
        for doc in group.values()
        if doc.source_type == EntityType.BANK_ENTRY.value and doc.source_id is not None
    )
    remaining = additional_bank_ids - all_txs.keys()
    if remaining:
        extra_txs = (
            db.query(BankTransaction)
            .filter(
                BankTransaction.account_id == account_id,
                BankTransaction.id.in_(remaining),
            )
            .all()
        )
        all_txs.update({tx.id: tx for tx in extra_txs})

    ledger = get_ledger(db, account_id)
    originals = defaultdict(list)
    reversed_move_ids = set()
    if ledger is not None:
        bank_moves = (
            db.query(AccountMove)
            .filter(
                AccountMove.ledger_id == ledger.id,
                AccountMove.source_type == EntityType.BANK_ENTRY.value,
                AccountMove.source_id.in_(ids),
            )
            .all()
        )
        for move in bank_moves:
            if move.is_reversal and move.state == "posted":
                reversed_move_ids.add(move.reversed_entry_id)
            elif not move.is_reversal:
                originals[move.source_id].append(move)

        # Follow explicit reversed_entry_id even if old source columns disagree.
        # A posted reverse pointing to this entry with inconsistent linkage is
        # a conflict, never evidence that the row is still freely claimable.
        original_ids = {move.id for group in originals.values() for move in group}
        bad_reversal_ids = set()
        for reversed_move in db.query(AccountMove).filter(
            AccountMove.ledger_id == ledger.id,
            AccountMove.reversed_entry_id.in_(original_ids),
            AccountMove.is_reversal == True,
            AccountMove.state == "posted",
        ):
            reversed_move_ids.add(reversed_move.reversed_entry_id)
            if not any(
                item.id == reversed_move.reversed_entry_id
                and item.source_type == reversed_move.source_type
                and item.source_id == reversed_move.source_id
                for group in originals.values() for item in group
            ):
                bad_reversal_ids.add(reversed_move.reversed_entry_id)
    else:
        bad_reversal_ids = set()

    other_sources = {}
    for kind, model in (
        (EntityType.FIXED_ASSET_DISPOSAL.value, FixedAsset),
        (EntityType.INTANGIBLE_ASSET_DISPOSAL.value, IntangibleAsset),
        (EntityType.PROJECT_COST_ENTRY.value, ProjectCostEntry),
        (EntityType.OPENING_BALANCE.value, OpeningBalance),
    ):
        refs = {tx.source_id for tx in visible.values() if tx.source_type == kind and tx.source_id is not None}
        if refs:
            other_sources[kind] = {
                source[0] for source in db.query(model.id).filter(model.account_id == account_id, model.id.in_(refs))
            }
    active_classes = defaultdict(list)
    for claim in db.query(BankTransactionClassification).filter(
        BankTransactionClassification.account_id == account_id,
        BankTransactionClassification.bank_transaction_id.in_(ids),
        BankTransactionClassification.is_active == True,
    ):
        active_classes[claim.bank_transaction_id].append(claim.id)

    period_cache = {}
    action_names = (
        "recognize_interest",
        "recognize_fee",
        "create_unallocated_repayment",
        "reverse",
        "classify",
        "revoke_classification",
    )

    def ref(kind, identity):
        return {"entity_type": kind, "entity_id": identity}

    def matching_mirror(original, mirror):
        return (
            original is not None
            and mirror is not None
            and mirror.id != original.id
            and mirror.account_id == original.account_id == account_id
            and mirror.bank_account_id == original.bank_account_id
            and mirror.amount_l1 == original.amount_l1
            and original.transaction_type in (TransactionType.INFLOW, TransactionType.OUTFLOW)
            and mirror.transaction_type != original.transaction_type
            and mirror.transaction_type in (TransactionType.INFLOW, TransactionType.OUTFLOW)
        )

    def closed_period(day):
        label = period_label(day)
        if label not in period_cache:
            period_cache[label] = is_period_closed(db, account_id, day)
        return label if period_cache[label] else None

    result = {}
    for tx in rows:
        refs, active_refs = {}, {}
        status = "unclaimed"
        original_id = reversal_id = voucher_id = allocation_status = None
        issues = False
        unknown = tx.id not in visible or tx.bank_account_id not in account_ids or ledger is None
        explicit_kind, explicit_id = tx.source_type, tx.source_id
        if (explicit_kind is None) != (explicit_id is None):
            unknown = True

        candidates = originals[tx.id]
        move = candidates[0] if len(candidates) == 1 else None
        if len(candidates) > 1:
            issues = True
        if tx.amount_l1 is None or tx.amount_l1 <= 0:
            unknown = True
        if move is not None:
            voucher_id = move.id
            if move.move_type != EntityType.BANK_FEE_ENTRY.value or (
                tx.transaction_date_l1 is None or move.date_l1 != tx.transaction_date_l1.date()
            ):
                issues = True
            if move.id in bad_reversal_ids:
                issues = True
            if move.state != "posted":
                unknown = True
            else:
                active_refs[(EntityType.BANK_ENTRY.value, tx.id)] = ref(EntityType.BANK_ENTRY.value, tx.id)

        mirrors = [r for r in raw_mirrors if r.source_type == EntityType.REVERSAL.value and r.source_id == tx.id]
        if len(mirrors) > 1:
            issues = True
        elif mirrors:
            if matching_mirror(tx, mirrors[0]):
                reversal_id = mirrors[0].id
                status = "reversed"
            else:
                issues = True
        if tx.is_reversed and reversal_id is None:
            unknown = True
        if move is not None and move.id in reversed_move_ids and reversal_id is None:
            issues = True  # voucher alone was reversed: never do a second independent claim
        if reversal_id is not None and move is not None and move.id not in reversed_move_ids:
            issues = True  # historic missed GL reversal; correction must follow evidence
        if explicit_kind == EntityType.REVERSAL.value:
            original = all_txs.get(explicit_id)
            if matching_mirror(original, tx):
                original_id = original.id
                refs[(EntityType.BANK_ENTRY.value, original.id)] = ref(EntityType.BANK_ENTRY.value, original.id)
                status = "reversal"
            else:
                unknown = True

        for kind, group in docs.items():
            label = "收款" if kind == EntityType.RECEIPT.value else "付款"
            primary = [
                doc
                for doc in group.values()
                if doc.bank_transaction_id == tx.id
                or (doc.amount_l1 > 0 and doc.source_type == EntityType.BANK_ENTRY.value and doc.source_id == tx.id)
            ]
            if explicit_kind == kind and explicit_id not in {doc.id for doc in primary}:
                unknown = True
            for doc in primary:
                expected_direction = (
                    TransactionType.INFLOW if (kind == EntityType.RECEIPT.value) == (doc.amount_l1 > 0)
                    else TransactionType.OUTFLOW
                )
                if (
                    doc.bank_transaction_id not in (None, tx.id)
                    or doc.bank_account_id != tx.bank_account_id
                    or abs(doc.amount_l1) != tx.amount_l1
                    or tx.transaction_type != expected_direction
                    or (tx.source_type == kind and tx.source_id != doc.id)
                ):
                    issues = True
                item = ref(kind, doc.id)
                refs[(kind, doc.id)] = item
                active_refs[(kind, doc.id)] = item
                if doc.amount_l1 < 0:
                    status = "reversal"
                    origin = all_txs.get(doc.source_id) if doc.source_type == EntityType.BANK_ENTRY.value else None
                    if matching_mirror(origin, tx):
                        original_id = origin.id
                    # Missing legacy origin is visible but never guessed.
                else:
                    opposite = [
                        r for r in group.values() if r.description == f"冲销{label} #{doc.id}" and r.amount_l1 < 0
                    ]
                    if len(opposite) > 1:
                        issues = True
                    elif opposite:
                        reverse_doc = opposite[0]
                        mirror = all_txs.get(reverse_doc.bank_transaction_id)
                        if (
                            matching_mirror(tx, mirror)
                            and mirror.source_type == kind
                            and mirror.source_id == reverse_doc.id
                            and reverse_doc.amount_l1 == -doc.amount_l1
                        ):
                            reversal_id = mirror.id
                            status = "reversed"
                        else:
                            issues = True

        linked_repay = [r for r in repayments if r.bank_transaction_id == tx.id and not r.is_reversed]
        if explicit_kind == EntityType.PERSONAL_ADVANCE_REPAYMENT.value:
            if not any(r.id == explicit_id and r.bank_transaction_id == tx.id for r in repayments):
                unknown = True
            elif not linked_repay and reversal_id is None:
                unknown = True
            elif not linked_repay and reversal_id is not None:
                refs[(explicit_kind, explicit_id)] = ref(explicit_kind, explicit_id)
        for repayment in linked_repay:
            item = ref(EntityType.PERSONAL_ADVANCE_REPAYMENT.value, repayment.id)
            refs[(item["entity_type"], item["entity_id"])] = item
            active_refs[(item["entity_type"], item["entity_id"])] = item
            allocation_status = repayment.allocation_status
            if (
                repayment.bank_account_id != tx.bank_account_id
                or repayment.amount_l1 != tx.amount_l1
                or tx.transaction_type != TransactionType.OUTFLOW
                or (explicit_kind == EntityType.PERSONAL_ADVANCE_REPAYMENT.value and explicit_id != repayment.id)
            ):
                issues = True
            if status == "unclaimed":
                status = "unallocated_repayment" if repayment.advance_id is None else "linked_document"

        if explicit_kind == EntityType.BANK_FEE_ENTRY.value:
            from services.bank_fee_source import fee_receipt
            try:
                fee = fee_receipt(db, account_id, explicit_id)
            except BusinessError:
                fee = None
            if fee is None or fee[4].id != tx.id:
                unknown = True
            else:
                source = ref(explicit_kind, explicit_id)
                refs[(explicit_kind, explicit_id)] = source
                active_refs[(explicit_kind, explicit_id)] = source
                voucher_id = fee[3].id
                status = "linked_document"
        if explicit_kind not in (
            None,
            EntityType.REVERSAL.value,
            EntityType.RECEIPT.value,
            EntityType.PAYMENT.value,
            EntityType.PERSONAL_ADVANCE_REPAYMENT.value,
            EntityType.BANK_FEE_ENTRY.value,
        ):
            if explicit_id in other_sources.get(explicit_kind, set()):
                item = ref(explicit_kind, explicit_id)
                refs[(explicit_kind, explicit_id)] = item
                active_refs[(explicit_kind, explicit_id)] = item
            else:
                unknown = True
        if len(active_refs) > 1 or len(active_classes[tx.id]) > 1:
            issues = True
        refs.update(active_refs)
        if issues:
            status = "conflict"
        elif unknown:
            status = "unknown"
        elif status == "unclaimed" and active_refs:
            status = EntityType.BANK_ENTRY.value if move is not None else "linked_document"

        source_refs = [refs[key] for key in sorted(refs)]
        source_ref = source_refs[0] if len(source_refs) == 1 else None
        closed = None
        if status not in ("unknown", "conflict") and tx.transaction_date_l1 is not None:
            closed = closed_period(tx.transaction_date_l1)
            if move is not None and closed is None:
                closed = closed_period(move.date_l1)
        actions = {}
        for action in action_names:
            reason = None
            if status == "unknown":
                reason = ErrorCode.DATA_INTEGRITY_ERROR.value
            elif status == "conflict":
                reason = ErrorCode.BANK_TRANSACTION_ALREADY_LINKED.value
            elif status in ("reversed", EntityType.REVERSAL.value):
                reason = ErrorCode.BANK_TRANSACTION_REVERSED.value
            elif closed:
                reason = ErrorCode.PERIOD_CLOSED.value
            elif action == "reverse" and status not in ("unclaimed", EntityType.BANK_ENTRY.value):
                reason = ErrorCode.BANK_TRANSACTION_ALREADY_LINKED.value
            elif action in ("recognize_interest", "recognize_fee", "create_unallocated_repayment"):
                if status != "unclaimed":
                    reason = ErrorCode.BANK_TRANSACTION_ALREADY_LINKED.value
                elif (
                    action == "recognize_interest"
                    and tx.transaction_type != TransactionType.INFLOW
                    or (action == "recognize_fee" and tx.transaction_type != TransactionType.OUTFLOW)
                ):
                    reason = ErrorCode.BANK_TRANSACTION_DIRECTION_MISMATCH.value
                elif action == "create_unallocated_repayment" and tx.transaction_type != TransactionType.OUTFLOW:
                    reason = ErrorCode.BANK_TRANSACTION_NOT_OUTFLOW.value
            elif action == "revoke_classification" and not active_classes[tx.id]:
                reason = ErrorCode.VALIDATION_ERROR.value
            actions[action] = {
                "allowed": reason is None,
                "reason_code": reason,
                "source_ref": source_ref,
                "period": closed if reason == ErrorCode.PERIOD_CLOSED.value else None,
            }
        result[tx.id] = {
            "status": status,
            "source_refs": source_refs,
            "voucher_id": voucher_id,
            "original_transaction_id": original_id,
            "reversal_transaction_id": reversal_id,
            "repayment_allocation_status": allocation_status,
            "actions": actions,
        }
    return result


def require_bank_source_status(db, tx, allowed_statuses):
    """The same factual authority used by reads; call inside already-held write lock.

    Historic, mismatched, or multiple sources are never treated as an unclaimed
    row. Existing read-only replay is an explicit allowed status at its caller.
    """
    authority = resolve_bank_sources(db, tx.account_id, [tx])[tx.id]
    status = authority["status"]
    if status in allowed_statuses:
        return authority
    if status in ("reversed", EntityType.REVERSAL.value):
        raise BusinessError(code=ErrorCode.BANK_TRANSACTION_REVERSED,
                            data={"bank_transaction_id": tx.id})
    if status == "unknown":
        raise BusinessError(
            code=ErrorCode.DATA_INTEGRITY_ERROR,
            data={"bank_transaction_id": tx.id, "source_status": status,
                  "details": "银行流水来源待核，不能证明其未被业务单据认领；请先核对原始单据及凭证。"},
        )
    reject_linked(tx)
